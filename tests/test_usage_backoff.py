import unittest
import time
from urllib.error import HTTPError
from unittest.mock import patch

from token_tv.sources import fetch_account
from token_tv.state import UsageStore


class UsageBackoffTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.wall = time.time()
        self.calls = []
        self.claude = {'key': 'a', 'alias': 'A', 'provider': 'claude'}
        self.codex = {'key': 'b', 'alias': 'B', 'provider': 'codex'}
        self.status = 'ok'
        self.retry = 0

    def fetch(self, account):
        self.calls.append(account['key'])
        status = self.status if account['provider'] == 'claude' else 'ok'
        return dict(account, status=status, fetched_at=self.wall + self.now,
                    windows=[{'label': '5H', 'used_percent': 4}] if status == 'ok' else [],
                    error_code='http_429' if status == 'rate_limited' else None,
                    retry_after_seconds=self.retry)

    def store(self, accounts=None):
        return UsageStore(accounts or [self.claude], fetch=self.fetch, clock=lambda: self.now)

    def test_limit_preserves_old_value_and_other_provider_keeps_refreshing(self):
        store = self.store([self.claude, self.codex])
        store.refresh()
        self.status = 'rate_limited'
        store.refresh()
        self.now = 10
        store.refresh()
        self.assertEqual(self.calls.count('a'), 2)
        self.assertEqual(self.calls.count('b'), 3)
        row = store.snapshot()['accounts']['a']
        self.assertEqual(row['status'], 'stale')
        self.assertEqual(row['windows'][0]['used_percent'], 4)
        self.assertEqual(row['last_success_at'], self.wall)

    def test_retry_after_and_repeated_limits_extend_wait(self):
        self.status, self.retry = 'rate_limited', 180
        store = self.store()
        store.refresh()
        self.now = 179
        store.refresh()
        self.assertEqual(len(self.calls), 1)
        self.now, self.retry = 180, 0
        store.refresh()
        self.assertEqual(store.next_fetch['a'], 300)

    def test_claude_success_after_limit_keeps_one_minute_spacing(self):
        self.status = 'rate_limited'
        store = self.store()
        store.refresh()
        self.now, self.status = 60, 'ok'
        store.refresh()
        self.assertEqual(store.snapshot()['accounts']['a']['status'], 'ok')
        self.now = 70
        store.refresh()
        self.assertEqual(len(self.calls), 2)
        self.now = 120
        store.refresh()
        self.assertEqual(len(self.calls), 3)

    def test_retry_after_header_is_preserved_without_error_body(self):
        error = HTTPError('https://unused', 429, 'private', {'Retry-After': '120'}, None)
        with patch('token_tv.sources.claude_payload', side_effect=error):
            row = fetch_account(self.claude)
        self.assertEqual(row['retry_after_seconds'], 120)
        self.assertEqual(row['error_code'], 'http_429')
        self.assertNotIn('private', str(row))


if __name__ == '__main__':
    unittest.main()
