"""hook 이벤트를 세션별로 집계하고 정기 동기화로 종료된 작업을 정리합니다."""
import copy
import threading
import time

from token_tv.activity import ActivityStore, SessionState, PRIORITY, aggregate, pid_alive


class HookActivityStore:
    def __init__(self, source=None, alive=pid_alive):
        self.source = source or ActivityStore()
        self.alive = alive
        self.closed = set()
        self.lock = threading.RLock()
        self.sessions = {}
        self.available = {'claude': False, 'codex': False}
        self.events = {'claude': 0, 'codex': 0}

    def snapshot(self):
        with self.lock:
            result = {}
            for provider in self.available:
                states = [value['state'].status if not value.get('unknown') else 'unknown'
                          for (service, _), value in self.sessions.items() if service == provider]
                available = self.available[provider]
                result[provider] = {'state': aggregate(states) if available else 'unknown',
                                    'counts': {state: states.count(state) for state in PRIORITY},
                                    'available': available, 'mode': 'hooks', 'hook_events': self.events[provider]}
            return result

    def diagnostics(self):
        """대화 내용 없이 세션별 상태와 마지막 hook 종류만 확인합니다."""
        with self.lock:
            return [dict(provider=key[0], session_id=key[1], parent=value['parent'],
                         state=value['state'].status, turn_id=value['state'].turn_id,
                         last_event=value.get('last_event'), pid=value.get('pid'),
                         hook_seen=bool(value.get('hook_seen')))
                    for key, value in self.sessions.items()]

    def refresh(self):
        started = time.monotonic()
        before = self.snapshot()
        with self.lock:
            tracked = tuple(sid for (provider, sid), value in self.sessions.items()
                            if provider == 'codex' and value['state'].active)
        self.source.refresh(tracked)
        metadata = self.source.snapshot()
        with self.lock:
            reconciled = {}
            for key, value in self.sessions.items():
                if value.get('pid') and not self.alive(value['pid']):
                    self.closed.add(key)
                if key[0] == 'codex' and value['updated'] < started:
                    terminal = self.source.codex_terminals.get(key[1])
                    if terminal and terminal[0] and terminal[0] == value['state'].turn_id:
                        value['state'].consume({'type': 'event_msg', 'payload': {
                            'type': terminal[1], 'turn_id': terminal[0]}})
            for key, value in self.source.sessions.items():
                current = self.sessions.get(key)
                previous = value.get('state')
                if key in self.closed:
                    continue
                if current and (current['updated'] >= started or current.get('hook_seen')):
                    reconciled[key] = current
                    continue
                state = SessionState('codex')
                status = value['status']
                state.active = status == 'working'
                if status == 'waiting':
                    state.approvals.add('bootstrap')
                if previous and status == previous.status:
                    state.active = previous.active
                    state.questions = copy.deepcopy(previous.questions)
                    state.approvals = set(previous.approvals)
                    state.turn_id = previous.turn_id
                reconciled[key] = {'state': state, 'parent': value.get('parent', key[1]),
                                   'updated': started, 'unknown': status == 'unknown'}
            for key, value in self.sessions.items():
                live_child = (key[0], value['parent']) in self.source.sessions and key[1] != value['parent'] \
                             and value['state'].status != 'idle'
                # CLI·원격 세션은 로컬 DB에 없을 수 있으므로 살아 있는 hook 소유자를 유지합니다.
                live_owner = value.get('hook_seen') and value.get('pid') and self.alive(value['pid'])
                if key not in self.closed and (value['updated'] >= started or live_child or live_owner):
                    reconciled[key] = value
            self.sessions = reconciled
            self.available = {key: value['available'] for key, value in metadata.items()}
        return any(before[p]['state'] != self.snapshot()[p]['state'] for p in before)

    def apply(self, data):
        provider, sid, event = data['provider'], data['session_id'], data['event']
        before = self.snapshot()
        agent = data.get('agent_id')
        key = (provider, agent or sid)
        with self.lock:
            self.available[provider] = True
            self.events[provider] += 1
            if event == 'SessionEnd':
                self.sessions = {k: v for k, v in self.sessions.items()
                                 if k[0] != provider or (k[1] != sid and v['parent'] != sid)}
            else:
                value = self.sessions.setdefault(key, {'state': SessionState('codex'), 'parent': sid,
                                                       'updated': 0, 'unknown': False})
                state = value['state']
                value.update(updated=time.monotonic(), received_at=time.time(), unknown=False,
                             hook_seen=True, last_event=event)
                if data.get('pid'):
                    value['pid'] = data['pid']
                    self.closed.discard(key)
                turn_id = data.get('turn_id')
                if event in ('UserPromptSubmit', 'SubagentStart'):
                    # 새 입력은 이전 질문 대기를 대체합니다. 명시적인 부분 답변은 남은 질문을 유지합니다.
                    if event == 'UserPromptSubmit' and not data.get('answered_items'):
                        state.questions.clear()
                    state.consume({'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': turn_id}})
                    state.approvals.clear()
                    for answer in data.get('answered_items', []):
                        pending = state.questions.get(answer['call_id'])
                        if pending:
                            pending['remaining'].discard(answer['index'])
                            if not pending['remaining']:
                                state.questions.pop(answer['call_id'], None)
                elif event == 'PreToolUse':
                    state.active = True
                    state.turn_id = turn_id or state.turn_id
                    state.approvals.discard('bootstrap')
                    state.consume({'type': 'response_item', 'payload': {'type': 'function_call',
                        'name': data.get('tool_name', ''), 'call_id': data.get('call_id', 'question'),
                        'arguments': {'questions': [{}] * data.get('question_count', 1)}}})
                elif event in ('PermissionRequest', 'Notification'):
                    if event != 'Notification' or data.get('notification_type') == 'permission_prompt':
                        state.approvals.add('permission:' + data.get('tool_name', ''))
                elif event in ('PostToolUse', 'PostToolUseFailure', 'PermissionDenied'):
                    state.approvals.discard('bootstrap')
                    state.approvals.discard('permission:' + data.get('tool_name', ''))
                    state.approvals.discard('permission:')
                    state.consume({'type': 'response_item', 'payload': {'type': 'function_call_output',
                        'call_id': data.get('call_id', 'question'),
                        'output': '{"accepted":true}' if data.get('question_pending') else '{"accepted":false}'}})
                elif event in ('Stop', 'StopFailure', 'SubagentStop', 'Interrupt'):
                    kind = 'turn_aborted' if event in ('Interrupt', 'StopFailure') else 'task_complete'
                    state.consume({'type': 'event_msg', 'payload': {'type': kind, 'turn_id': turn_id}})
        after = self.snapshot()
        return any(before[p]['state'] != after[p]['state'] for p in before)
