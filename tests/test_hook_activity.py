import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from http.server import ThreadingHTTPServer

from token_tv.hook_activity import HookActivityStore
from token_tv.activity import ActivityStore
from token_tv.hook_client import normalize, main, owner_pid
from token_tv.install_hooks import install
from token_tv.live import handler
from token_tv.state import UsageStore


def event(sid, name, **values):
    return dict(provider='codex', session_id=sid, event=name, **values)


class HookTests(unittest.TestCase):
    def source(self, sessions=None):
        source = Mock()
        source.sessions = sessions or {}
        source.codex_terminals = {}
        source.snapshot.return_value = {p: {'available': True} for p in ('claude', 'codex')}
        return source

    def test_claude_open_prompt_permission_and_stop_lifecycle(self):
        store = HookActivityStore(self.source())
        for name, extra, expected in (
            ('SessionStart', {}, 'idle'),
            ('UserPromptSubmit', {}, 'working'),
            ('PermissionRequest', {'tool_name': 'Bash'}, 'waiting'),
            ('PostToolUse', {'tool_name': 'Bash'}, 'working'),
            ('Stop', {}, 'idle'),
        ):
            payload = normalize('claude', dict(session_id='claude-test', hook_event_name=name, **extra))
            store.apply(payload)
            self.assertEqual(store.snapshot()['claude']['state'], expected)

    def test_hook_sessions_priority_and_one_stop_cannot_stop_the_other(self):
        store = HookActivityStore(self.source())
        store.apply(event('a', 'UserPromptSubmit', turn_id='a'))
        store.apply(event('b', 'UserPromptSubmit', turn_id='b'))
        store.apply(event('a', 'Stop', turn_id='a'))
        self.assertEqual(store.snapshot()['codex']['counts']['working'], 1)
        store.apply(event('b', 'PermissionRequest', tool_name='Bash'))
        self.assertEqual(store.snapshot()['codex']['state'], 'waiting')
        store.apply(event('b', 'PostToolUse', tool_name='Bash'))
        self.assertEqual(store.snapshot()['codex']['state'], 'working')
        store.apply(event('b', 'Stop', turn_id='b'))
        self.assertEqual(store.snapshot()['codex']['state'], 'idle')

    def test_newer_terminal_record_recovers_missing_stop_without_stopping_other_jobs(self):
        source = self.source({('codex', 'a'): {'status': 'idle'}})
        source.codex_terminals = {'a': ('turn-a', 'task_complete')}
        store = HookActivityStore(source)
        with patch('token_tv.hook_activity.time.time', return_value=100):
            store.apply(event('a', 'UserPromptSubmit', turn_id='turn-a'))
            store.apply(event('a', 'SubagentStart', agent_id='child', turn_id='turn-child'))
        store.refresh()
        self.assertEqual(store.sessions[('codex', 'a')]['state'].status, 'idle')
        self.assertEqual(store.snapshot()['codex']['counts']['working'], 1)
        store.apply(event('a', 'SubagentStop', agent_id='child', turn_id='turn-child'))
        self.assertEqual(store.snapshot()['codex']['state'], 'idle')

    def test_idle_without_terminal_or_other_turn_completion_does_not_clear_current_hook_work(self):
        source = self.source({('codex', 'a'): {'status': 'idle'}})
        store = HookActivityStore(source)
        with patch('token_tv.hook_activity.time.time', return_value=100):
            store.apply(event('a', 'UserPromptSubmit', turn_id='new-turn'))
        for terminals in ({}, {'a': ('old-turn', 'task_complete')}):
            source.codex_terminals = terminals
            store.refresh()
            self.assertEqual(store.snapshot()['codex']['state'], 'working')

    def test_async_question_survives_stop_and_partial_answers(self):
        store = HookActivityStore(self.source())
        store.apply(event('a', 'UserPromptSubmit', turn_id='a'))
        store.apply(event('a', 'PreToolUse', tool_name='request_user_input_async', call_id='q', question_count=2))
        store.apply(event('a', 'PostToolUse', call_id='q', question_pending=True))
        store.apply(event('a', 'Stop', turn_id='a'))
        self.assertEqual(store.snapshot()['codex']['state'], 'waiting')
        for index in (0, 1):
            store.apply(event('a', 'UserPromptSubmit', turn_id='b', answered_items=[{'call_id': 'q', 'index': index}]))
            self.assertEqual(store.snapshot()['codex']['state'], 'waiting' if index == 0 else 'working')

    def test_new_prompt_replaces_old_question_waiting_but_not_other_sessions(self):
        store = HookActivityStore(self.source())
        for sid in ('a', 'b'):
            store.apply(event(sid, 'UserPromptSubmit', turn_id='old'))
            store.apply(event(sid, 'PreToolUse', tool_name='request_user_input_async', call_id='q'))
            store.apply(event(sid, 'Stop', turn_id='old'))
        store.apply(event('a', 'UserPromptSubmit', turn_id='new'))
        self.assertEqual(store.sessions[('codex', 'a')]['state'].status, 'working')
        self.assertEqual(store.sessions[('codex', 'b')]['state'].status, 'waiting')

    def test_child_stop_and_root_session_end(self):
        store = HookActivityStore(self.source())
        store.apply(event('a', 'UserPromptSubmit'))
        store.apply(event('a', 'SubagentStart', agent_id='child'))
        store.apply(event('a', 'Stop'))
        self.assertEqual(store.snapshot()['codex']['state'], 'working')
        store.apply(event('a', 'SubagentStop', agent_id='child'))
        self.assertEqual(store.snapshot()['codex']['state'], 'idle')
        store.apply(event('a', 'SessionEnd'))
        self.assertEqual(store.sessions, {})

    def test_periodic_sync_cleans_closed_sessions_but_keeps_live_hook_waiting(self):
        source = self.source({('codex', 'a'): {'status': 'working'}})
        store = HookActivityStore(source)
        store.refresh()
        store.apply(event('a', 'PermissionRequest', tool_name='Bash'))
        store.refresh()
        self.assertEqual(store.snapshot()['codex']['state'], 'waiting')
        source.sessions = {}
        store.refresh()
        self.assertEqual(store.snapshot()['codex']['state'], 'idle')

    def test_forced_exit_does_not_leave_a_working_transcript_in_the_aggregate(self):
        source = self.source({('codex', 'a'): {'status': 'working'}, ('codex', 'b'): {'status': 'working'}})
        alive = {12, 13}
        store = HookActivityStore(source, alive=lambda pid: pid in alive)
        for sid, pid in [('a', 12), ('b', 13)]:
            store.apply(event(sid, 'UserPromptSubmit', pid=pid))
        alive.remove(12)
        store.refresh()
        self.assertEqual(store.snapshot()['codex']['counts']['working'], 1)
        store.refresh()
        self.assertEqual(store.snapshot()['codex']['counts']['working'], 1)
        alive.remove(13)
        store.refresh()
        self.assertEqual(store.snapshot()['codex']['state'], 'idle')

    def test_live_hook_owner_without_local_database_survives_sync_until_stop(self):
        store = HookActivityStore(self.source(), alive=lambda pid: pid == 12)
        store.apply(event('remote', 'UserPromptSubmit', pid=12))
        store.refresh()
        self.assertEqual(store.snapshot()['codex']['state'], 'working')
        store.apply(event('remote', 'Stop', pid=12))
        store.refresh()
        self.assertEqual(store.snapshot()['codex']['state'], 'idle')

    def test_pid_is_the_cli_owner_rather_than_the_temporary_python_or_shell(self):
        parents = {5: (4, 'python.exe'), 4: (3, 'python.exe'), 3: (2, 'cmd.exe'), 2: (1, 'codex.exe')}
        self.assertEqual(owner_pid(parents, 5), 2)

    def test_untracked_codex_working_waits_for_matching_terminal_without_timeout(self):
        source = self.source({('codex', 'indexed'): {'status': 'working'}})
        store = HookActivityStore(source, alive=lambda pid: True)
        with patch('token_tv.hook_activity.time.monotonic', return_value=100):
            store.apply(event('missing', 'UserPromptSubmit', pid=12))
            store.apply(event('indexed', 'UserPromptSubmit', pid=12))
        with patch('token_tv.hook_activity.time.monotonic', return_value=1901):
            store.refresh()
        self.assertEqual(store.snapshot()['codex']['counts']['working'], 2)
        store.sessions[('codex', 'missing')]['state'].turn_id = 'turn-missing'
        source.codex_terminals = {'missing': ('turn-missing', 'turn_aborted')}
        store.refresh()
        self.assertEqual(store.snapshot()['codex']['counts']['working'], 1)

    def test_archived_rollout_clears_only_after_explicit_matching_completion(self):
        sid = '01a1c8ea-dc9d-7181-837e-2a3025783441'
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / 'archived_sessions'
            archive.mkdir()
            path = archive / f'rollout-sample-{sid}.jsonl'
            start = {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'a'}}
            end = {'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 'a'}}
            source = ActivityStore(codex_home=directory, claude_home=directory)
            store = HookActivityStore(source, alive=lambda pid: True)
            store.apply(event(sid, 'UserPromptSubmit', pid=12, turn_id='a'))
            path.write_text(json.dumps(start) + '\n', encoding='utf-8')
            store.refresh()
            self.assertEqual(store.sessions[('codex', sid)]['state'].status, 'working')
            with path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(end) + '\n')
            store.refresh()
            self.assertEqual(store.sessions[('codex', sid)]['state'].status, 'idle')

    def test_child_tool_events_use_the_child_identity_without_restarting_the_parent(self):
        store = HookActivityStore(self.source())
        store.apply(event('root', 'UserPromptSubmit'))
        store.apply(event('root', 'Stop'))
        payload = normalize('claude', {'session_id': 'root', 'hook_event_name': 'PreToolUse',
            'tool_name': 'Bash', 'transcript_path': 'C:/sessions/root/subagents/agent-child.jsonl'})
        store.apply(payload)
        self.assertFalse(store.sessions[('codex', 'root')]['state'].active)
        self.assertEqual(store.snapshot()['claude']['state'], 'working')

    def test_child_waiting_survives_periodic_sync_when_only_parent_metadata_exists(self):
        source = self.source({('codex', 'root'): {'status': 'working'}})
        store = HookActivityStore(source)
        store.apply(event('root', 'UserPromptSubmit'))
        store.apply(event('root', 'SubagentStart', agent_id='child'))
        store.apply(event('root', 'PermissionRequest', agent_id='child', tool_name='Bash'))
        store.refresh()
        self.assertEqual(store.snapshot()['codex']['state'], 'waiting')
        store.apply(event('root', 'SubagentStop', agent_id='child'))
        self.assertEqual(store.snapshot()['codex']['state'], 'working')

    def test_client_excludes_prompt_and_tool_content_and_never_blocks_when_server_is_down(self):
        payload = {'session_id': 'a', 'hook_event_name': 'PreToolUse', 'tool_name': 'AskUserQuestion',
                   'tool_use_id': 'q', 'prompt': 'PRIVATE PROMPT', 'tool_input': {'questions': [{'text': 'PRIVATE QUESTION'}]}}
        value = normalize('claude', payload)
        self.assertNotIn('PRIVATE', json.dumps(value))
        self.assertEqual(value['question_count'], 1)
        with patch('sys.argv', ['hook_client', 'claude']), patch('sys.stdin', io.StringIO(json.dumps(payload))), \
             patch('token_tv.hook_client.urlopen', side_effect=OSError('offline')):
            main()

    def test_client_lifecycle_event_does_not_send_an_empty_tool_name(self):
        for name in ('SessionStart', 'UserPromptSubmit', 'Stop', 'SessionEnd'):
            payload = normalize('claude', {'session_id': 'a', 'hook_event_name': name})
            self.assertNotIn('tool_name', payload)

    def test_installer_preserves_other_hooks_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'settings.json'
            original = {'extra': 'keep', 'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'other'}]}]}}
            path.write_text(json.dumps(original), encoding='utf-8')
            for _ in range(2):
                install(path, 'claude', 'D:/python.exe', root / 'backups')
            actual = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(actual['extra'], 'keep')
            self.assertEqual(len(actual['hooks']['Stop']), 2)
            self.assertEqual(actual['hooks']['Stop'][0], original['hooks']['Stop'][0])
            self.assertEqual(json.loads((root / 'backups' / 'claude-hooks-original.json').read_text())['hooks'], original['hooks'])

    def test_http_hook_wakes_display_without_querying_accounts_and_rejects_private_payloads(self):
        store = HookActivityStore(self.source())
        preferences = Mock()
        fetch = Mock()
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler(UsageStore([], fetch=fetch), preferences, store))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            root = f'http://127.0.0.1:{server.server_port}/activity/event'
            request = Request(root, data=json.dumps(event('a', 'UserPromptSubmit')).encode(),
                              headers={'Content-Type': 'application/json'})
            with urlopen(request) as response:
                self.assertEqual(response.status, 200)
            self.assertEqual(store.snapshot()['codex']['state'], 'working')
            preferences.changed.set.assert_called_once()
            fetch.assert_not_called()
            for data, origin in [(dict(event('a', 'Stop'), prompt='private'), None),
                                 (event('a', 'Stop'), 'https://unrelated.example')]:
                headers = {'Content-Type': 'application/json'}
                if origin:
                    headers['Origin'] = origin
                with self.assertRaises(HTTPError):
                    urlopen(Request(root, data=json.dumps(data).encode(), headers=headers))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
