import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen
from unittest.mock import Mock

from token_tv.activity import ActivityStore, SessionState, Transcript, aggregate
from token_tv.live import handler
from token_tv.state import UsageStore


def event(kind, **values):
    return {'type': 'event_msg', 'timestamp': '2026-10-12T00:00:00Z',
            'payload': dict(type=kind, **values)}


def call(name, call_id, **arguments):
    return {'type': 'response_item', 'payload': {'type': 'function_call', 'name': name,
            'call_id': call_id, 'arguments': json.dumps(arguments)}}


def output(call_id, value):
    return {'type': 'response_item', 'payload': {'type': 'function_call_output',
            'call_id': call_id, 'output': json.dumps(value)}}


def append(path, *records):
    with path.open('a', encoding='utf-8') as stream:
        for record in records:
            stream.write(json.dumps(record) + '\n')


class ActivityTests(unittest.TestCase):
    def test_priority_is_waiting_then_working_then_idle(self):
        self.assertEqual(aggregate(['working', 'idle', 'waiting']), 'waiting')
        self.assertEqual(aggregate(['idle', 'working']), 'working')
        self.assertEqual(aggregate([]), 'idle')

    def test_async_question_waits_for_every_answer_even_after_turn_finishes(self):
        state = SessionState('codex')
        state.consume(event('task_started', turn_id='a'))
        state.consume(call('request_user_input_async', 'q', questions=[{}, {}]))
        state.consume(output('q', {'accepted': True}))
        state.consume(event('task_complete', turn_id='a'))
        self.assertEqual(state.status, 'waiting')
        for index, expected in ((0, 'waiting'), (1, 'idle')):
            answers = [{'questionItemId': json.dumps(['request_user_input_async', 'q', index]), 'answer': 'yes'}]
            text = '<send_user_message_question_reply>\n' + json.dumps(answers) + '\n</send_user_message_question_reply>'
            state.consume({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                           'content': [{'type': 'input_text', 'text': text}]}})
            self.assertEqual(state.status, expected)

    def test_sync_question_and_permission_resume_when_the_matching_event_arrives(self):
        state = SessionState('codex')
        state.consume(event('task_started', turn_id='a'))
        state.consume(call('request_user_input', 'q', questions=[{}]))
        state.consume(output('different', {}))
        self.assertEqual(state.status, 'waiting')
        state.consume(output('q', {'answers': {}}))
        self.assertEqual(state.status, 'working')
        state.consume(event('exec_approval_request', call_id='exec'))
        self.assertEqual(state.status, 'waiting')
        state.consume(event('exec_command_begin', call_id='exec'))
        self.assertEqual(state.status, 'working')

    def test_old_completion_cannot_end_a_new_turn_and_interrupt_clears_questions(self):
        state = SessionState('codex')
        state.consume(event('task_started', turn_id='new'))
        state.consume(event('task_complete', turn_id='old'))
        self.assertEqual(state.status, 'working')
        state.consume(call('request_user_input_async', 'q', questions=[{}]))
        state.consume(event('turn_aborted', turn_id='new'))
        self.assertEqual(state.status, 'idle')

    def test_claude_matches_question_results_and_uses_actual_end_turn(self):
        state = SessionState('claude')
        state.consume({'type': 'user', 'message': {'content': 'start'}})
        state.consume({'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'id': 'q', 'name': 'AskUserQuestion', 'input': {'questions': [{}]}}]}})
        state.consume({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'other'}]}})
        self.assertEqual(state.status, 'waiting')
        state.consume({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'q'}]}})
        self.assertEqual(state.status, 'working')
        state.consume({'type': 'assistant', 'message': {'content': [], 'stop_reason': 'end_turn'}})
        self.assertEqual(state.status, 'idle')

    def test_partial_json_is_retried_and_truncated_files_are_reloaded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'rollout.jsonl'
            append(path, event('task_started', turn_id='a'))
            reader = Transcript(path, 'codex')
            self.assertEqual(reader.refresh().status, 'working')
            ending = json.dumps(event('task_complete', turn_id='a'))
            with path.open('a', encoding='utf-8') as stream:
                stream.write(ending[:15])
            self.assertEqual(reader.refresh().status, 'working')
            with path.open('a', encoding='utf-8') as stream:
                stream.write(ending[15:] + '\n')
            self.assertEqual(reader.refresh().status, 'idle')
            path.write_text(json.dumps(event('task_started', turn_id='b')) + '\n', encoding='utf-8')
            self.assertEqual(reader.refresh().status, 'working')

    def test_all_codex_threads_are_aggregated_and_one_completion_does_not_set_idle(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            sessions = home / 'sessions'
            sessions.mkdir()
            paths = [sessions / f'{name}.jsonl' for name in ('a', 'b')]
            for path in paths:
                append(path, event('task_started', turn_id=path.stem, started_at=100))
            with closing(sqlite3.connect(home / 'state_5.sqlite')) as db:
                db.execute('CREATE TABLE threads (rollout_path TEXT, archived INTEGER, updated_at INTEGER)')
                db.executemany('INSERT INTO threads VALUES (?,0,100)', [(str(path),) for path in paths])
                db.commit()
            store = ActivityStore(codex_home=home, claude_home=home / 'claude', process_probe=lambda: 0)
            self.assertTrue(store.refresh())
            self.assertEqual(store.snapshot()['codex']['state'], 'working')
            append(paths[0], event('task_complete', turn_id='a'))
            self.assertFalse(store.refresh())
            self.assertEqual(store.snapshot()['codex']['counts']['working'], 1)
            self.assertEqual(store.snapshot()['codex']['state'], 'working')
            append(paths[1], call('request_user_input', 'q', questions=[{}]))
            self.assertTrue(store.refresh())
            self.assertEqual(store.snapshot()['codex']['state'], 'waiting')
            append(paths[1], output('q', {}), event('task_complete', turn_id='b'))
            self.assertTrue(store.refresh())
            self.assertEqual(store.snapshot()['codex']['state'], 'idle')

    def test_closed_claude_sessions_and_subagents_do_not_leave_waiting_behind(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / 'sessions').mkdir()
            project = home / 'projects' / 'demo'
            project.mkdir(parents=True)
            registry = home / 'sessions' / '123.json'
            registry.write_text(json.dumps({'sessionId': 'abc', 'pid': 123}), encoding='utf-8')
            append(project / 'abc.jsonl', {'type': 'assistant', 'message': {'stop_reason': 'end_turn'}})
            children = project / 'abc' / 'subagents'
            children.mkdir(parents=True)
            append(children / 'child.jsonl', {'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': 'q', 'name': 'AskUserQuestion', 'input': {}}]}})
            alive = [True]
            store = ActivityStore(codex_home=home / 'codex', claude_home=home, alive=lambda _: alive[0])
            store.refresh()
            self.assertEqual(store.snapshot()['claude']['state'], 'waiting')
            alive[0] = False
            store.refresh()
            self.assertEqual(store.snapshot()['claude']['state'], 'idle')

    def test_missing_sources_are_unknown_and_do_not_export_transcript_text(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ActivityStore(codex_home=directory, claude_home=directory)
            store.refresh()
            self.assertEqual(store.snapshot()['codex']['state'], 'unknown')
            self.assertEqual(store.snapshot()['claude']['state'], 'unknown')
            self.assertNotIn('questions', json.dumps(store.snapshot()))

    def test_native_claude_registry_aggregates_all_sessions_without_transcripts(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            registry = home / 'sessions'
            registry.mkdir()
            alive = {1, 2}
            store = ActivityStore(codex_home=home / 'codex', claude_home=home, alive=lambda pid: pid in alive)

            def save(pid, status):
                (registry / f'{pid}.json').write_text(json.dumps(
                    {'sessionId': f'session-{pid}', 'pid': pid, 'status': status}), encoding='utf-8')

            save(1, 'busy')
            save(2, 'busy')
            store.refresh()
            self.assertEqual(store.snapshot()['claude']['counts']['working'], 2)
            save(1, 'idle')
            store.refresh()
            self.assertEqual(store.snapshot()['claude']['state'], 'working')
            self.assertEqual(store.snapshot()['claude']['counts']['working'], 1)
            save(1, 'waiting')
            store.refresh()
            self.assertEqual(store.snapshot()['claude']['state'], 'waiting')
            alive.remove(1)
            save(2, 'idle')
            store.refresh()
            self.assertEqual(store.snapshot()['claude']['state'], 'idle')
            self.assertEqual(store.readers, {})

    def test_native_idle_overrides_old_unresolved_question_transcripts(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / 'sessions').mkdir()
            (home / 'sessions' / '123.json').write_text(json.dumps(
                {'sessionId': 'abc', 'pid': 123, 'status': 'idle'}), encoding='utf-8')
            project = home / 'projects' / 'demo'
            project.mkdir(parents=True)
            append(project / 'abc.jsonl', {'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': 'q', 'name': 'AskUserQuestion', 'input': {}}]}})
            store = ActivityStore(codex_home=home / 'codex', claude_home=home, alive=lambda _: True)
            store.refresh()
            self.assertEqual(store.snapshot()['claude']['state'], 'idle')

    def test_live_claude_without_a_known_status_or_transcript_is_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / 'sessions').mkdir()
            (home / 'sessions' / '123.json').write_text(json.dumps(
                {'sessionId': 'abc', 'pid': 123}), encoding='utf-8')
            store = ActivityStore(codex_home=home / 'codex', claude_home=home, alive=lambda _: True)
            store.refresh()
            self.assertEqual(store.snapshot()['claude']['state'], 'unknown')

    def test_http_serves_cached_activity_without_polling_accounts_or_transcripts(self):
        fetch = Mock()
        store = UsageStore([], fetch=fetch)
        activity = Mock()
        value = {'claude': {'state': 'waiting'}, 'codex': {'state': 'working'}}
        activity.snapshot.return_value = value
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler(store, activity=activity))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            root = f'http://127.0.0.1:{server.server_port}'
            with urlopen(root + '/activity') as response:
                self.assertEqual(json.load(response), value)
            with urlopen(root + '/snapshot') as response:
                self.assertEqual(json.load(response)['activity'], value)
            fetch.assert_not_called()
            activity.refresh.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
