"""기존 사용자 설정을 유지하면서 TokenTV의 로컬 상태 hook만 등록합니다."""
import json
import sys
from pathlib import Path


CLAUDE_EVENTS = ('SessionStart', 'SessionEnd', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse',
                 'PostToolUseFailure', 'PermissionRequest', 'PermissionDenied', 'Notification',
                 'Stop', 'StopFailure', 'SubagentStart', 'SubagentStop')
CODEX_EVENTS = ('SessionStart', 'SessionEnd', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse',
                'PermissionRequest', 'Stop', 'Interrupt', 'SubagentStart', 'SubagentStop')


def install(path, provider, python, backup_dir):
    path, backup_dir = Path(path), Path(backup_dir)
    value = json.loads(path.read_text(encoding='utf-8-sig')) if path.is_file() else {}
    hooks = value.setdefault('hooks', {})
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f'{provider}-hooks-original.json'
    if not backup.exists():
        backup.write_text(json.dumps({'hooks': hooks}, ensure_ascii=False, indent=2), encoding='utf-8')
    command = f'{Path(python).as_posix()} -m token_tv.hook_client {provider}'
    events = CLAUDE_EVENTS if provider == 'claude' else CODEX_EVENTS
    for event in events:
        groups = hooks.setdefault(event, [])
        for group in groups:
            group['hooks'] = [h for h in group.get('hooks', []) if 'token_tv.hook_client' not in str(h.get('command', ''))]
        groups[:] = [group for group in groups if group.get('hooks')]
        definition = {'type': 'command', 'command': command, 'timeout': 2}
        if provider == 'codex':
            definition['commandWindows'] = command
        group = {'hooks': [definition]}
        if event == 'Notification':
            group['matcher'] = 'permission_prompt'
        groups.append(group)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.json.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(path)
    return len(events)


def main():
    home = Path.home()
    backup = home / '.config' / 'token-tv' / 'hook-backups'
    for provider, path in [('claude', home / '.claude' / 'settings.json'), ('codex', home / '.codex' / 'hooks.json')]:
        count = install(path, provider, sys.executable, backup)
        print(f'{provider}: TokenTV hook {count}개 등록')


if __name__ == '__main__':
    main()
