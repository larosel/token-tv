"""Polling owns provider requests; HTTP readers only see cached state."""
import copy
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from token_tv.sources import fetch_account


class UsageStore:
    def __init__(self, accounts, fetch=fetch_account, clock=time.monotonic):
        self.accounts = accounts
        self.fetch = fetch
        self.clock = clock
        self.next_fetch = {}
        self.rate_failures = {}
        self.limited = set()
        self.lock = threading.Lock()
        self.updated_at = 0
        self.rows = {a["key"]: {"key": a["key"], "alias": a["alias"], "provider": a["provider"],
                               "status": "loading", "windows": [], "fetched_at": 0,
                               "identity_verified": False, "source": "mini"}
                     for a in accounts}

    def _fetch_due(self, account):
        key = account['key']
        if self.clock() < self.next_fetch.get(key, 0):
            return None
        row = self.fetch(account)
        if row.get('error_code') == 'http_429' or row['status'] == 'rate_limited':
            failures = self.rate_failures.get(key, 0) + 1
            self.rate_failures[key] = failures
            self.limited.add(key)
            delay = max(min(300, 60 * 2 ** min(failures - 1, 3)), row.get('retry_after_seconds', 0))
        else:
            self.rate_failures.pop(key, None)
            # 제한을 경험한 Claude는 성공 직후 다시 10초 호출로 돌아가 반복 제한을 유발하지 않습니다.
            delay = 60 if key in self.limited and account['provider'] == 'claude' else 0
        self.next_fetch[key] = self.clock() + delay
        return row

    def refresh(self):
        with ThreadPoolExecutor(max_workers=min(4, len(self.accounts))) as executor:
            rows = list(executor.map(self._fetch_due, self.accounts))
        with self.lock:
            for row in rows:
                if row is None:
                    continue
                previous = self.rows[row["key"]]
                if row["status"] in ("ok", "quota_unavailable"):
                    row["last_success_at"] = row["fetched_at"]
                elif row["status"] != "identity_mismatch" and previous.get("windows") and previous.get("last_success_at"):
                    row["error_code"] = row.get("error_code", row["status"])
                    row["status"] = "stale"
                    row["windows"] = previous["windows"]
                    row["last_success_at"] = previous["last_success_at"]
                    row["identity_verified"] = previous.get("identity_verified", False)
                self.rows[row["key"]] = row
            self.updated_at = int(time.time())

    def snapshot(self):
        with self.lock:
            rows = copy.deepcopy(self.rows)
            updated = self.updated_at
        now = time.time()
        for row in rows.values():
            if row["status"] == "ok" and now - row.get("last_success_at", row["fetched_at"]) > 900:
                row["status"] = "stale"
                row.setdefault("error_code", "snapshot_old")
            by_label = {w["label"]: w for w in row["windows"]}
            for prefix, label in (("session", "5H"), ("weekly", "WEEK")):
                value = by_label.get(label, {})
                row[prefix + "_percent"] = value.get("used_percent")
                reset = value.get("resets_at")
                row[prefix + "_reset_minutes"] = max(0, int((reset - now + 59) // 60)) if reset else None
        return {"schema": 1, "updated_at": updated, "accounts": rows}
