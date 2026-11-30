"""질문·대화 내용을 제외한 hook 상태 이벤트만 로컬 TokenTV로 전송합니다."""
import json
import ctypes
import os
import re
import sys
from pathlib import Path, PurePosixPath
from urllib.request import Request, urlopen


EVENTS = {'SessionStart', 'SessionEnd', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'PostToolUseFailure',
          'PermissionRequest', 'PermissionDenied', 'Notification', 'Stop', 'StopFailure', 'SubagentStart',
          'SubagentStop', 'Interrupt'}


def owner_pid(parents, current):
    """hook을 실행한 실제 Claude·Codex 프로세스를 조상 목록에서 찾습니다."""
    for _ in range(24):
        parent, name = parents.get(current, (0, ''))
        if name.casefold() in ('claude.exe', 'codex.exe', 'claude', 'codex'):
            return current
        if not parent or parent == current:
            break
        current = parent
    return 0


def process_pid():
    if os.name != 'nt':
        return 0
    from ctypes import wintypes
    class Entry(ctypes.Structure):
        _fields_ = [('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD), ('pid', wintypes.DWORD),
                    ('heap', ctypes.c_size_t), ('module', wintypes.DWORD), ('threads', wintypes.DWORD),
                    ('parent', wintypes.DWORD), ('priority', wintypes.LONG), ('flags', wintypes.DWORD),
                    ('name', wintypes.WCHAR * 260)]
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateToolhelp32Snapshot(2, 0)
    if handle in (None, ctypes.c_void_p(-1).value):
        return 0
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        parents = {}
        found = kernel.Process32FirstW(handle, ctypes.byref(entry))
        while found:
            parents[entry.pid] = (entry.parent, entry.name)
            found = kernel.Process32NextW(handle, ctypes.byref(entry))
        return owner_pid(parents, os.getpid())
    finally:
        kernel.CloseHandle(handle)


def normalize(provider, payload):
    sid = payload.get('session_id')
    event = payload.get('hook_event_name')
    if provider not in ('claude', 'codex') or not isinstance(sid, str) or event not in EVENTS:
        raise ValueError('Invalid hook event')
    result = {'provider': provider, 'session_id': sid, 'event': event}
    for key in ('agent_id', 'turn_id', 'tool_name', 'notification_type'):
        if isinstance(payload.get(key), str):
            result[key] = payload[key]
    transcript = payload.get('transcript_path')
    if 'agent_id' not in result and isinstance(transcript, str):
        path = transcript.replace('\\', '/')
        if '/subagents/' in path:
            result['agent_id'] = PurePosixPath(path).stem.removeprefix('agent-')
        elif provider == 'codex':
            match = re.search(r'([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl$', path, re.I)
            if match and match.group(1) != sid.removeprefix('thr_'):
                result['agent_id'] = match.group(1)
    if provider == 'claude' and 'agent_id' in result:
        result['agent_id'] = result['agent_id'].removeprefix('agent-')
    tool = str(payload.get('tool_name', '')).rsplit('.', 1)[-1]
    if tool:
        result['tool_name'] = tool
    call_id = payload.get('tool_use_id') or payload.get('call_id')
    if call_id:
        result['call_id'] = str(call_id)
    inputs = payload.get('tool_input') or {}
    if isinstance(inputs, dict):
        result['question_count'] = min(16, max(1, len(inputs.get('questions', []))))
    response = payload.get('tool_response')
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except ValueError:
            response = None
    if tool == 'request_user_input_async':
        result['question_pending'] = not isinstance(response, dict) or response.get('accepted') is not False
    calls = []
    prompt = payload.get('prompt', '')
    if isinstance(prompt, str):
        for match in re.finditer(r'<send_user_message_question_reply>\s*(.*?)\s*</send_user_message_question_reply>', prompt, re.S):
            try:
                for answer in json.loads(match.group(1)):
                    key = json.loads(answer['questionItemId'])
                    calls.append({'call_id': key[1], 'index': key[2]})
            except (ValueError, TypeError, KeyError, IndexError):
                continue
    if calls:
        result['answered_items'] = calls
    return result


def record_delivery(event, error=None):
    """전송 결과와 허용된 상태 메타데이터만 남기며 대화 내용은 기록하지 않습니다."""
    try:
        path = Path.home() / '.config/token-tv/state/hook-delivery.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 262144:
            path.unlink()
        with path.open('a', encoding='utf-8') as output:
            output.write(json.dumps(dict(event, delivery='error' if error else 'ok',
                                         error_type=type(error).__name__ if error else None)) + '\n')
    except Exception:
        pass


def main():
    event = {}
    try:
        payload = json.load(sys.stdin)
        # 정규화 실패 시에도 prompt와 도구 내용은 기록하지 않습니다.
        event = {key: payload[key] for key in ('session_id', 'hook_event_name', 'turn_id', 'agent_id')
                 if isinstance(payload.get(key), str)}
        event = normalize(sys.argv[1], payload)
        pid = process_pid()
        if pid:
            event['pid'] = pid
        request = Request('http://127.0.0.1:8787/activity/event', data=json.dumps(event).encode(),
                          headers={'Content-Type': 'application/json'})
        with urlopen(request, timeout=1) as response:
            response.read()
        record_delivery(event)
    except Exception as error:
        # 화면 서버가 꺼져 있어도 Claude·Codex 작업이나 권한 판단에 영향을 주지 않습니다.
        record_delivery(event, error)


if __name__ == '__main__':
    main()
