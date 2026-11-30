"""Live account dashboard and stock-firmware image publisher."""
import argparse
import hashlib
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from token_tv.device import FILES, PhotoDisplay
from token_tv.catalog import payload as theme_payload
from token_tv.display import STYLES, render_page
from token_tv.web_assets import HTML, ASSETS, asset
from token_tv.sources import load_config
from token_tv.state import UsageStore
from token_tv.hook_activity import HookActivityStore
from token_tv.hook_client import EVENTS


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    os.chmod(temporary, 0o600)
    temporary.replace(path)


class UsageSchedule:
    """작업 상태와 한도 리셋 시각에 따라 사용량 조회를 예약합니다."""

    def __init__(self, clock=time.time, monotonic=time.monotonic):
        self.clock = clock
        self.monotonic = monotonic
        self.last_refresh = None
        self.handled_resets = set()

    @staticmethod
    def interval(activity):
        return 60

    @staticmethod
    def resets(snapshot):
        return {(key, window['label'], window['resets_at'])
                for key, row in snapshot['accounts'].items() for window in row['windows']
                if isinstance(window.get('resets_at'), (int, float)) and window['resets_at'] > 0}

    def reason(self, snapshot, activity):
        if self.last_refresh is None:
            return 'startup'
        if any(reset[2] <= self.clock() for reset in self.resets(snapshot) - self.handled_resets):
            return 'quota_reset'
        if self.monotonic() >= self.last_refresh + self.interval(activity):
            return 'periodic'
        return None

    def completed(self, snapshot, activity, started_at):
        self.last_refresh = self.monotonic()
        # 응답이 같은 만료 시각을 유지하더라도 다음 정기 조회까지 기다립니다.
        self.handled_resets = {reset for reset in self.resets(snapshot) if reset[2] <= started_at}

    def delay(self, snapshot, activity):
        if self.reason(snapshot, activity):
            return 0
        periodic = max(0, self.last_refresh + self.interval(activity) - self.monotonic())
        resets = [max(0, reset[2] - self.clock()) for reset in self.resets(snapshot) - self.handled_resets]
        return min([periodic, *resets])


class ActivitySchedule:
    """사용량 조회와 독립적으로 로컬 세션 생존·상태 확인만 예약합니다."""

    def __init__(self, monotonic=time.monotonic):
        self.monotonic = monotonic
        self.last_refresh = None

    @staticmethod
    def interval(activity):
        return 10 if any(value.get('state') == 'working' or value.get('counts', {}).get('working', 0) > 0
                         for value in activity.values()) else 60

    def delay(self, activity):
        if self.last_refresh is None:
            return 0
        return max(0, self.last_refresh + self.interval(activity) - self.monotonic())

    def completed(self):
        self.last_refresh = self.monotonic()


class DisplayPreferences:
    def __init__(self, config_path, config):
        self.path = Path(config_path)
        self.config = dict(config)
        self.style = config.get('display_style', 'pixel')
        self.applied_style = None
        self.status = 'queued' if config.get('device_url') else 'preview_only'
        self.lock = threading.Lock()
        self.changed = threading.Event()
        self.activity_changed = threading.Event()

    def snapshot(self):
        with self.lock:
            return {'style': self.style, 'applied_style': self.applied_style,
                    'status': self.status, 'styles': list(STYLES)}

    def set_style(self, style):
        if style not in STYLES:
            raise ValueError('Unknown display style')
        with self.lock:
            updated = dict(load_config(self.path), display_style=style)
            write_json(self.path, updated)
            self.config = updated
            self.style = style
            self.status = 'queued' if self.config.get('device_url') else 'preview_only'
        self.changed.set()

    def delivered(self, style, success):
        with self.lock:
            if success:
                self.applied_style = style
            self.status = ('queued' if style != self.style else 'ok' if success else 'error')


def handler(store, preferences=None, activity=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            url = urlparse(self.path)
            path = url.path
            snapshot = store.snapshot()
            if activity:
                snapshot['activity'] = activity.snapshot()
            display = preferences.snapshot() if preferences else {'style': 'pixel', 'status': 'preview_only', 'styles': list(STYLES)}
            snapshot['display'] = display
            content_type = "application/json; charset=utf-8"
            if path == "/":
                body = HTML.encode()
                content_type = "text/html; charset=utf-8"
            elif path in ASSETS:
                body, content_type = asset(path)
            elif path == "/snapshot":
                body = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode()
            elif path.startswith("/snapshot/") and path[10:] in snapshot["accounts"]:
                body = json.dumps(snapshot["accounts"][path[10:]], ensure_ascii=False, separators=(",", ":")).encode()
            elif path in ("/frame/0.jpg", "/frame/1.jpg"):
                style = parse_qs(url.query).get('style', [display['style']])[0]
                if style not in STYLES:
                    self.send_error(400, 'Unknown display style')
                    return
                body = render_page(snapshot, int(path[7]), style)
                content_type = "image/gif" if body[:4] == b"GIF8" else "image/jpeg"
            elif path == '/themes':
                body = json.dumps(theme_payload()).encode()
            elif path == '/display':
                body = json.dumps(dict(display, activity={provider: value['state']
                                  for provider, value in snapshot.get('activity', {}).items()})).encode()
            elif path == '/activity':
                body = json.dumps(snapshot.get('activity', {})).encode()
            elif path == '/activity/sessions' and activity:
                body = json.dumps(activity.diagnostics()).encode()
            elif path == "/health":
                body = json.dumps({"status": "ok", "updated_at": snapshot["updated_at"]}).encode()
            else:
                self.send_error(404)
                return
            self.reply(200, body, content_type)

        def reply(self, status, body, content_type='application/json; charset=utf-8'):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if urlparse(self.path).path == '/activity/event':
                if not activity or not hasattr(activity, 'apply') or self.headers.get('Origin'):
                    self.send_error(403)
                    return
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                    if not 0 < length <= 8192 or self.headers.get('Content-Type') != 'application/json':
                        raise ValueError('Invalid event')
                    data = json.loads(self.rfile.read(length))
                    allowed = {'provider', 'session_id', 'event', 'agent_id', 'turn_id', 'tool_name',
                               'notification_type', 'call_id', 'question_count', 'question_pending', 'answered_items', 'pid'}
                    if not isinstance(data, dict) or set(data) - allowed or data.get('provider') not in ('claude', 'codex'):
                        raise ValueError('Invalid event')
                    if data.get('event') not in EVENTS or not isinstance(data.get('session_id'), str):
                        raise ValueError('Invalid event')
                    for key in ('session_id', 'agent_id', 'turn_id', 'tool_name', 'notification_type', 'call_id'):
                        if key in data and (not isinstance(data[key], str) or not 0 < len(data[key]) <= 256):
                            raise ValueError('Invalid event')
                    if 'question_count' in data and (type(data['question_count']) is not int or not 1 <= data['question_count'] <= 16):
                        raise ValueError('Invalid event')
                    if 'pid' in data and (type(data['pid']) is not int or data['pid'] <= 0):
                        raise ValueError('Invalid event')
                    if 'answered_items' in data:
                        if not isinstance(data['answered_items'], list) or len(data['answered_items']) > 16:
                            raise ValueError('Invalid event')
                        for answer in data['answered_items']:
                            if not isinstance(answer, dict) or set(answer) != {'call_id', 'index'}:
                                raise ValueError('Invalid event')
                            if not isinstance(answer['call_id'], str) or type(answer['index']) is not int:
                                raise ValueError('Invalid event')
                    changed = activity.apply(data)
                    if changed and preferences:
                        preferences.changed.set()
                        preferences.activity_changed.set()
                except (ValueError, TypeError, KeyError):
                    self.send_error(400)
                    return
                self.reply(200, b'{}')
                return
            if urlparse(self.path).path != '/display/style':
                self.send_error(404)
                return
            if preferences is None:
                self.send_error(409, 'Display settings unavailable')
                return
            origin = self.headers.get('Origin')
            if origin and (urlparse(origin).scheme not in ('http', 'https') or urlparse(origin).netloc != self.headers.get('Host')):
                self.send_error(403, 'Origin mismatch')
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 1024 or self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                    raise ValueError('Invalid JSON request')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict) or set(data) != {'style'} or data['style'] not in STYLES:
                    raise ValueError('Unknown display style')
                preferences.set_style(data['style'])
            except (ValueError, UnicodeError):
                self.send_error(400, 'Choose a supported display style')
                return
            except OSError:
                self.send_error(500, 'Could not save display choice')
                return
            self.reply(200, json.dumps(preferences.snapshot()).encode())
    return Handler


def publish_changes(changed, stopping, publish):
    """훅·조회 완료 이벤트로만 화면을 전송하고 진행 중의 조회를 기다리지 않습니다."""
    while not stopping.is_set():
        changed.wait()
        changed.clear()
        if stopping.is_set():
            break
        try:
            publish()
        except Exception:
            print('TokenTV display failed; retained previous frame.', flush=True)


def main():
    parser = argparse.ArgumentParser(description="TokenTV live account display")
    parser.add_argument("--config", required=True, help="Credential-free account metadata")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--output", help="Write a normalized snapshot rather than stdout")
    parser.add_argument("--state-dir", default=".runtime")
    parser.add_argument("--restore-display", action="store_true")
    args = parser.parse_args()
    config = load_config(args.config)
    if config.get("font"):
        os.environ["TOKEN_TV_FONT"] = config["font"]
    state_dir = Path(args.state_dir)
    device = PhotoDisplay(config["device_url"]) if config.get("device_url") else None
    backup_path = state_dir / "display-original.json"
    if args.restore_display:
        if not device or not backup_path.is_file():
            parser.error("A display and its original state backup are required")
        device.restore(json.loads(backup_path.read_text()))
        print("Original display selection restored.")
        return
    store = UsageStore(config["accounts"])
    activity = HookActivityStore()
    preferences = DisplayPreferences(args.config, config)
    schedule = UsageSchedule()
    stopping = threading.Event()
    original = None
    active_file = None
    last_upload = None

    def cycle():
        nonlocal original, active_file, last_upload
        snapshot = store.snapshot()
        snapshot['activity'] = activity.snapshot()
        style = preferences.snapshot()['style']
        if not args.once and device:
            receipts = []
            phase = "backup"
            try:
                if original is None:
                    original = json.loads(backup_path.read_text()) if backup_path.is_file() else device.capture()
                    if not backup_path.is_file():
                        write_json(backup_path, original)
                phase = "upload"
                image = render_page(snapshot, 0, style)
                name = FILES[1] if image[:4] == b"GIF8" else FILES[0]
                digest = hashlib.sha256(image).hexdigest()
                if (name, digest) != last_upload:  # identical frames are not rewritten to flash
                    (state_dir / name).write_bytes(image)
                    receipts.append(dict(device.upload(name, image), sha256=digest))
                    last_upload = (name, digest)
                if active_file != name:
                    phase = "activate"
                    device.activate(original, name)
                    active_file = name
                write_json(state_dir / "display-receipt.json", {"at": int(time.time()), "style": style, "uploads": receipts})
                preferences.delivered(style, True)
            except (OSError, ValueError, KeyError) as error:
                write_json(state_dir / "display-receipt.json", {"at": int(time.time()), "style": style, "status": "error", "phase": phase,
                           "uploads": receipts, "http_status": getattr(error, "code", None)})
                preferences.delivered(style, False)
        snapshot['display'] = preferences.snapshot()
        write_json(state_dir / "snapshot.json", snapshot)
        if args.output:
            write_json(args.output, snapshot)

    if args.once:
        store.refresh()
        cycle()
        if not args.output:
            print(json.dumps(store.snapshot(), ensure_ascii=False, separators=(",", ":")))
        return

    def poll():
        while not stopping.is_set():
            preferences.activity_changed.clear()
            current_activity = activity.snapshot()
            reason = schedule.reason(store.snapshot(), current_activity)
            started_at = time.time()
            try:
                if reason:
                    store.refresh()
            except Exception:
                # Never serialize exception text, which may include auth material.
                print("TokenTV poll failed; retained previous snapshot.", flush=True)
            if reason:
                schedule.completed(store.snapshot(), current_activity, started_at)
                preferences.changed.set()
                print(f'TokenTV usage poll ({reason}); interval {schedule.interval(current_activity)}s.', flush=True)
            stopping.wait(schedule.delay(store.snapshot(), activity.snapshot()))

    def check_activity():
        checks = ActivitySchedule()
        while not stopping.is_set():
            preferences.activity_changed.clear()
            if checks.delay(activity.snapshot()) == 0:
                try:
                    if activity.refresh():
                        preferences.changed.set()
                except Exception:
                    print('TokenTV activity check failed; retained previous state.', flush=True)
                checks.completed()
                print(f'TokenTV activity check; interval {checks.interval(activity.snapshot())}s.', flush=True)
            preferences.activity_changed.wait(checks.delay(activity.snapshot()))

    thread = threading.Thread(target=poll, daemon=True)
    activity_thread = threading.Thread(target=check_activity, daemon=True)
    publisher = threading.Thread(target=publish_changes,
                                 args=(preferences.changed, stopping, cycle), daemon=True)
    publisher.start()
    activity_thread.start()
    thread.start()
    try:
        with ThreadingHTTPServer((args.host, args.port), handler(store, preferences, activity)) as server:
            print(f"TokenTV live listening at http://{args.host}:{args.port}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        preferences.changed.set()
        preferences.activity_changed.set()
        thread.join(timeout=2)
        activity_thread.join(timeout=2)
        publisher.join(timeout=2)


if __name__ == "__main__":
    main()
