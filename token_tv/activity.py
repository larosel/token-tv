"""로컬 세션의 작업 상태만 읽어 서비스별로 집계합니다."""
import ctypes
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path


PRIORITY = {'idle': 0, 'working': 1, 'waiting': 2}
CLAUDE_REGISTRY_STATES = {'busy': 'working', 'waiting': 'waiting', 'idle': 'idle', 'shell': 'idle'}
QUESTION_TOOLS = {'request_user_input', 'request_user_input_async', 'AskUserQuestion', 'ExitPlanMode'}
CODEX_END = {'task_complete', 'task_failed', 'turn_aborted', 'session_end'}
APPROVAL_EVENTS = {'exec_approval_request', 'apply_patch_approval_request', 'patch_approval_request',
                   'mcp_elicitation_request'}
RESOLVED_EVENTS = {'exec_approval_response', 'patch_approval_response', 'apply_patch_approval_response',
                   'exec_command_begin', 'patch_apply_begin', 'mcp_tool_call_begin', 'server_request_resolved'}


def aggregate(states):
    return max(states, key=lambda state: PRIORITY.get(state, -1), default='idle')


def pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name != 'nt':
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    # Windows에서는 os.kill(pid, 0)을 사용하지 않고 읽기 전용 핸들로 확인합니다.
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259)
    finally:
        kernel.CloseHandle(handle)


def timestamp(value):
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except ValueError:
            pass
    return 0


def message_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(item.get('text', '') for item in content if isinstance(item, dict))
    return ''


class SessionState:
    def __init__(self, provider):
        self.provider = provider
        self.active = False
        self.started_at = 0
        self.last_event_at = 0
        self.turn_id = None
        self.terminal = None
        self.questions = {}
        self.approvals = set()

    @property
    def status(self):
        if self.questions or self.approvals:
            return 'waiting'
        return 'working' if self.active else 'idle'

    def consume(self, record):
        self.last_event_at = max(self.last_event_at, timestamp(record.get('timestamp')))
        if self.provider == 'codex':
            self._codex(record)
        else:
            self._claude(record)

    def _question(self, payload):
        name = str(payload.get('name', '')).rsplit('.', 1)[-1]
        if name not in QUESTION_TOOLS:
            return
        call_id = payload.get('call_id') or payload.get('id')
        if not call_id:
            return
        arguments = payload.get('arguments', payload.get('input', {}))
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = {}
        count = len(arguments.get('questions', [])) if isinstance(arguments, dict) else 0
        self.questions[call_id] = {'async': name == 'request_user_input_async', 'remaining': set(range(max(1, count)))}

    def _answers(self, text):
        for match in re.finditer(r'<send_user_message_question_reply>\s*(.*?)\s*</send_user_message_question_reply>', text, re.S):
            try:
                answers = json.loads(match.group(1))
            except ValueError:
                continue
            for answer in answers if isinstance(answers, list) else []:
                try:
                    key = json.loads(answer['questionItemId'])
                    pending = self.questions.get(key[1])
                    if pending:
                        pending['remaining'].discard(key[2])
                        if not pending['remaining']:
                            self.questions.pop(key[1], None)
                except (ValueError, KeyError, IndexError, TypeError):
                    continue

    def _codex(self, record):
        payload = record.get('payload') or {}
        if not isinstance(payload, dict):
            return
        kind = payload.get('type')
        if record.get('type') == 'event_msg':
            if kind == 'task_started':
                self.active = True
                self.terminal = None
                self.turn_id = payload.get('turn_id')
                self.started_at = timestamp(payload.get('started_at')) or self.last_event_at
                self.approvals.clear()
            elif kind in CODEX_END:
                # 다른 턴의 종료로 현재 실행 중인 턴을 종료하지 않습니다.
                if not self.turn_id or not payload.get('turn_id') or payload['turn_id'] == self.turn_id:
                    self.active = False
                    self.terminal = (payload['turn_id'], kind) if payload.get('turn_id') else None
                    self.approvals.clear()
                    self.questions = {key: value for key, value in self.questions.items() if value['async']}
                    if kind in ('turn_aborted', 'session_end'):
                        self.questions.clear()
            elif kind in APPROVAL_EVENTS:
                self.approvals.add(payload.get('call_id') or payload.get('id') or 'approval')
            elif kind in RESOLVED_EVENTS:
                self.approvals.discard(payload.get('call_id') or payload.get('id') or 'approval')
            return
        if record.get('type') != 'response_item':
            return
        if kind in ('function_call', 'custom_tool_call'):
            self._question(payload)
        elif kind in ('function_call_output', 'custom_tool_call_output'):
            call_id = payload.get('call_id')
            self.approvals.discard(call_id)
            pending = self.questions.get(call_id)
            output = payload.get('output', '')
            if pending and (not pending['async'] or '"accepted":false' in str(output).replace(' ', '')
                            or '"isError":true' in str(output).replace(' ', '')):
                self.questions.pop(call_id, None)
        elif kind == 'message' and payload.get('role') == 'user':
            self._answers(message_text(payload.get('content')))

    def _claude(self, record):
        kind = record.get('type')
        message = record.get('message') or {}
        if not isinstance(message, dict):
            return
        content = message.get('content', [])
        blocks = content if isinstance(content, list) else []
        if kind == 'user':
            results = [block for block in blocks if isinstance(block, dict) and block.get('type') == 'tool_result']
            if results:
                for result in results:
                    self.questions.pop(result.get('tool_use_id'), None)
            else:
                self.active = True
                self.questions.clear()
                self.started_at = self.last_event_at
        elif kind == 'assistant':
            self.active = True
            for block in blocks:
                if isinstance(block, dict) and block.get('type') == 'tool_use':
                    self._question(block)
            if message.get('stop_reason') == 'end_turn':
                self.active = False
                self.questions.clear()
        elif kind == 'system' and record.get('subtype') in ('turn_duration', 'stop'):
            self.active = False
            self.questions.clear()


class Transcript:
    """처음에는 마지막 턴만, 이후에는 추가된 행만 읽습니다."""
    def __init__(self, path, provider):
        self.path = Path(path)
        self.provider = provider
        self.offset = None
        self.signature = None
        self.state = SessionState(provider)

    def _start(self, stream, size):
        if self.provider == 'claude':
            # 실행 중인 Claude 세션만 대상이므로 처음에는 전체 기록을 확인합니다.
            return 0
        start = size
        data = b''
        while start > 0:
            position = max(0, start - 65536)
            stream.seek(position)
            data = stream.read(start - position) + data
            start = position
            lines = data.splitlines(keepends=True)
            relative = len(data)
            for line in reversed(lines):
                relative -= len(line)
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict) or not isinstance(record.get('payload'), dict):
                    continue
                if record.get('type') == 'event_msg' and record['payload'].get('type') == 'task_started':
                    return start + relative
                # 마지막 턴에 남은 비동기 질문도 확인합니다.
                if record.get('type') == 'event_msg' and (record.get('payload') or {}).get('type') in CODEX_END:
                    # 비동기 질문은 턴 종료 후에도 남을 수 있어 시작까지 거슬러 올라갑니다.
                    continue
        return 0

    def refresh(self):
        stat = self.path.stat()
        signature = (stat.st_size, stat.st_mtime_ns)
        if signature == self.signature:
            return self.state
        reset = self.offset is None or stat.st_size < self.offset or (self.signature and stat.st_size == self.signature[0])
        with self.path.open('rb') as stream:
            if reset:
                self.state = SessionState(self.provider)
                self.offset = self._start(stream, stat.st_size)
            stream.seek(self.offset)
            while True:
                position = stream.tell()
                line = stream.readline()
                if not line or not line.endswith(b'\n'):
                    self.offset = position
                    break
                try:
                    record = json.loads(line)
                    if isinstance(record, dict):
                        self.state.consume(record)
                except (ValueError, TypeError, AttributeError):
                    pass
                self.offset = stream.tell()
        self.signature = signature
        return self.state


class ActivityStore:
    def __init__(self, codex_home=None, claude_home=None, process_probe=None, alive=pid_alive):
        home = Path.home()
        self.codex_home = Path(codex_home or os.environ.get('CODEX_HOME', home / '.codex'))
        self.claude_home = Path(claude_home or os.environ.get('CLAUDE_CONFIG_DIR', home / '.claude'))
        self.process_probe = process_probe or self._codex_process_floor
        self.alive = alive
        self.readers = {}
        self.sessions = {}
        self.codex_terminals = {}
        self.lock = threading.Lock()
        self.data = {provider: {'state': 'unknown', 'counts': {}, 'available': False}
                     for provider in ('claude', 'codex')}
        self.process_checked = 0
        self.process_floor = None

    @staticmethod
    def _codex_process_floor():
        if os.name != 'nt':
            return 0
        command = ('Get-CimInstance Win32_Process -Filter "Name = \'codex.exe\'" | '
                   'Where-Object { $_.CommandLine -match \'app-server\' } | '
                   'ForEach-Object { ([DateTimeOffset]$_.CreationDate).ToUnixTimeSeconds() }')
        result = subprocess.run(['powershell.exe', '-NoProfile', '-Command', command], capture_output=True,
                                timeout=6, creationflags=subprocess.CREATE_NO_WINDOW, check=True)
        values = [int(line) for line in result.stdout.decode('utf-8', 'replace').splitlines() if line.strip().isdigit()]
        return min(values) if values else None

    def _read(self, path, provider):
        key = (provider, str(path))
        if key not in self.readers:
            self.readers[key] = Transcript(path, provider)
        return self.readers[key].refresh()

    def _codex(self):
        database = self.codex_home / 'state_5.sqlite'
        if not database.is_file():
            return [], False, set()
        if time.monotonic() - self.process_checked >= 10 or not self.process_checked:
            self.process_floor = self.process_probe()
            self.process_checked = time.monotonic()
        if self.process_floor is None:
            return [], True, set()
        # 현재 실행 중인 프로세스보다 오래된 이력은 작업 중일 수 없습니다.
        with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=.2)) as connection:
            paths = [Path(row[0]) for row in connection.execute(
                'SELECT rollout_path FROM threads WHERE archived=0 AND updated_at >= ?', (self.process_floor,))]
        states, keys = [], set()
        for path in paths:
            if path.suffix != '.jsonl' or not path.is_file():
                continue
            # 보관된 기록과 인증 파일을 읽지 않도록 세션 영역에 한정합니다.
            if not path.resolve().is_relative_to((self.codex_home / 'sessions').resolve()):
                continue
            keys.add(('codex', str(path)))
            state = self._read(path, 'codex')
            # 프로세스 재시작 전에 종료 기록을 남기지 못한 작업은 실행 중으로 세지 않습니다.
            live = self.process_floor is not None and max(state.started_at, state.last_event_at) >= self.process_floor
            states.append(state.status if live else 'idle')
            sid = path.stem[-36:]
            self.sessions[('codex', sid)] = {'state': state, 'status': state.status if live else 'idle'}
        return states, True, keys

    def _claude(self):
        registry = self.claude_home / 'sessions'
        if not registry.is_dir():
            return [], False, set()
        states, keys = [], set()
        for path in registry.glob('*.json'):
            try:
                session = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(session, dict):
                continue
            sid = session.get('sessionId')
            if not isinstance(sid, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', sid) or not self.alive(session.get('pid')):
                continue
            # 최신 Claude는 대화 로그 없이도 실행·입력 대기 상태를 직접 기록합니다.
            native_state = CLAUDE_REGISTRY_STATES.get(session.get('status'))
            if native_state is not None:
                states.append(native_state)
                self.sessions[('claude', sid)] = {'status': native_state, 'pid': session['pid']}
                continue
            found = False
            for transcript in (self.claude_home / 'projects').glob(f'*/{sid}.jsonl'):
                found = True
                children = (transcript.parent / sid / 'subagents').glob('*.jsonl')
                for current in (transcript, *children):
                    keys.add(('claude', str(current)))
                    states.append(self._read(current, 'claude').status)
                    current_id = sid if current == transcript else current.stem.removeprefix('agent-')
                    self.sessions[('claude', current_id)] = {'status': self._read(current, 'claude').status,
                                                           'pid': session['pid'], 'parent': sid}
            if not found:
                # 생존 세션의 기록을 찾지 못한 상태를 idle로 숨기지 않습니다.
                states.append('unknown')
                self.sessions[('claude', sid)] = {'status': 'unknown', 'pid': session['pid']}
        return states, True, keys

    def refresh(self, tracked_codex=()):
        self.sessions = {}
        self.codex_terminals = {}
        result, keep = {}, set()
        for provider, collect in (('claude', self._claude), ('codex', self._codex)):
            try:
                states, available, keys = collect()
                keep.update(keys)
                result[provider] = {'state': aggregate(states) if available else 'unknown',
                                    'counts': {state: states.count(state) for state in PRIORITY}, 'available': available}
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
                # 감지 실패를 idle로 표시하지 않습니다. 기록 내용도 내보내지 않습니다.
                result[provider] = {'state': 'unknown', 'counts': {}, 'available': False}
        for sid in tracked_codex:
            state = self.sessions.get(('codex', sid), {}).get('state')
            if state is None and re.fullmatch(r'[a-fA-F0-9-]{36}', sid):
                # 보관된 대화도 종료 이벤트가 명시적으로 존재할 때만 반영합니다.
                archive = self.codex_home / 'archived_sessions'
                for path in archive.glob(f'rollout-*-{sid}.jsonl'):
                    if not path.resolve().is_relative_to(archive.resolve()):
                        continue
                    try:
                        state = self._read(path, 'codex')
                    except OSError:
                        continue
                    keep.add(('codex', str(path)))
                    if state.terminal:
                        break
            if state and state.terminal and not state.active:
                self.codex_terminals[sid] = state.terminal
        self.readers = {key: value for key, value in self.readers.items() if key in keep}
        with self.lock:
            changed = any(result[provider]['state'] != self.data[provider]['state'] for provider in result)
            self.data = result
        return changed

    def snapshot(self):
        with self.lock:
            return {provider: dict(value, counts=dict(value['counts'])) for provider, value in self.data.items()}
