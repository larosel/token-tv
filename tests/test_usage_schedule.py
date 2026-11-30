import threading
import unittest

from token_tv.live import UsageSchedule, ActivitySchedule, publish_changes
from token_tv.state import UsageStore


def activity(state='idle', working=0):
    return {'claude': {'state': 'idle', 'counts': {'working': 0}},
            'codex': {'state': state, 'counts': {'working': working}}}


def usage(reset=None):
    return {'accounts': {'a': {'windows': [{'label': 'WEEK', 'resets_at': reset}]}}}


class UsageScheduleTests(unittest.TestCase):
    def setUp(self):
        self.wall = 1000
        self.elapsed = 0
        self.schedule = UsageSchedule(clock=lambda: self.wall, monotonic=lambda: self.elapsed)

    def advance(self, seconds):
        self.wall += seconds
        self.elapsed += seconds

    def test_idle_queries_at_start_and_every_minute(self):
        self.assertEqual(self.schedule.reason(usage(), activity()), 'startup')
        self.schedule.completed(usage(), activity(), self.wall)
        self.assertEqual(self.schedule.delay(usage(), activity()), 60)
        self.advance(59)
        self.assertIsNone(self.schedule.reason(usage(), activity()))
        self.advance(1)
        self.assertEqual(self.schedule.reason(usage(), activity()), 'periodic')

    def test_working_usage_queries_every_minute(self):
        current = activity('working', 2)
        self.schedule.completed(usage(), current, self.wall)
        self.assertEqual(self.schedule.delay(usage(), current), 60)
        self.advance(59)
        self.assertIsNone(self.schedule.reason(usage(), current))
        self.advance(1)
        self.assertEqual(self.schedule.reason(usage(), current), 'periodic')

    def test_hook_state_changes_do_not_force_usage_before_its_deadline(self):
        self.schedule.completed(usage(), activity(), self.wall)
        for state in ('working', 'waiting', 'idle'):
            self.advance(2)
            current = activity(state)
            self.assertIsNone(self.schedule.reason(usage(), current))
        self.advance(54)
        self.assertEqual(self.schedule.reason(usage(), current), 'periodic')

    def test_waiting_does_not_hide_the_short_period_for_other_working_jobs(self):
        waiting = activity('waiting')
        mixed = activity('waiting', 1)
        self.schedule.completed(usage(), waiting, self.wall)
        self.advance(9)
        self.assertEqual(self.schedule.delay(usage(), waiting), 51)
        self.assertEqual(self.schedule.delay(usage(), mixed), 51)
        self.advance(1)
        self.assertIsNone(self.schedule.reason(usage(), mixed))
        self.assertIsNone(self.schedule.reason(usage(), waiting))
        self.advance(50)
        self.assertEqual(self.schedule.reason(usage(), waiting), 'periodic')

    def test_starting_and_stopping_work_does_not_change_usage_deadline(self):
        self.schedule.completed(usage(), activity(), self.wall)
        self.advance(15)
        self.assertIsNone(self.schedule.reason(usage(), activity('working')))
        self.schedule.completed(usage(), activity('working'), self.wall)
        self.assertEqual(self.schedule.delay(usage(), activity('working')), 60)
        self.assertEqual(self.schedule.delay(usage(), activity()), 60)

    def test_quota_reset_interrupts_idle_and_unchanged_expired_response_does_not_spin(self):
        data = usage(self.wall + 20)
        self.schedule.completed(data, activity(), self.wall)
        self.assertEqual(self.schedule.delay(data, activity()), 20)
        self.advance(20)
        self.assertEqual(self.schedule.reason(data, activity()), 'quota_reset')
        self.schedule.completed(data, activity(), self.wall)
        self.assertIsNone(self.schedule.reason(data, activity()))
        self.assertEqual(self.schedule.delay(data, activity()), 60)
        data = usage(self.wall + 50)
        self.schedule.completed(data, activity(), self.wall)
        self.advance(50)
        self.assertEqual(self.schedule.reason(data, activity()), 'quota_reset')

    def test_reset_crossed_during_a_query_still_gets_a_query_after_reset(self):
        data = usage(self.wall + 2)
        started = self.wall
        self.advance(4)
        self.schedule.completed(data, activity(), started)
        self.assertEqual(self.schedule.reason(data, activity()), 'quota_reset')

    def test_earliest_account_window_reset_is_used(self):
        data = usage(self.wall + 400)
        data['accounts']['b'] = {'windows': [{'label': '5H', 'resets_at': self.wall + 15}]}
        self.schedule.completed(data, activity(), self.wall)
        self.assertEqual(self.schedule.delay(data, activity()), 15)

    def test_style_only_wakeup_does_not_query_usage_again(self):
        self.schedule.completed(usage(), activity(), self.wall)
        self.advance(5)
        self.assertIsNone(self.schedule.reason(usage(), activity()))
        self.assertEqual(self.schedule.delay(usage(), activity()), 55)

    def test_unknown_activity_keeps_one_minute_polling_and_missing_reset_is_ignored(self):
        current = activity('unknown')
        self.schedule.completed(usage(), current, self.wall)
        self.assertEqual(self.schedule.delay(usage(), current), 60)


class ActivityScheduleTests(unittest.TestCase):
    def test_local_checks_are_ten_seconds_for_working_and_sixty_otherwise(self):
        elapsed = 0
        checks = ActivitySchedule(monotonic=lambda: elapsed)
        self.assertEqual(checks.delay(activity()), 0)
        checks.completed()
        self.assertEqual(checks.delay(activity('working')), 10)
        self.assertEqual(checks.delay(activity('waiting', 1)), 10)
        self.assertEqual(checks.delay(activity('waiting')), 60)
        self.assertEqual(checks.delay(activity()), 60)
        elapsed = 15
        self.assertEqual(checks.delay(activity('working')), 0)
        self.assertEqual(checks.delay(activity()), 45)
        checks.completed()
        self.assertEqual(checks.delay(activity('working')), 10)


class PublishChangesTests(unittest.TestCase):
    def test_hook_frame_is_published_while_usage_request_is_blocked(self):
        entered, release, changed, stopping, delivered = [threading.Event() for _ in range(5)]
        account = {'key': 'a', 'alias': 'A', 'provider': 'claude'}

        def fetch(value):
            entered.set()
            release.wait(3)
            return dict(value, status='ok', windows=[], fetched_at=100)

        store = UsageStore([account], fetch=fetch)
        frames = []

        def publish():
            frames.append(store.snapshot()['accounts']['a']['status'])
            delivered.set()

        worker = threading.Thread(target=store.refresh)
        publisher = threading.Thread(target=publish_changes, args=(changed, stopping, publish))
        try:
            worker.start()
            publisher.start()
            self.assertTrue(entered.wait(1))
            changed.set()
            self.assertTrue(delivered.wait(1))
            self.assertFalse(release.is_set())
            self.assertEqual(frames, ['loading'])
        finally:
            release.set()
            stopping.set()
            changed.set()
            worker.join(3)
            publisher.join(3)

    def test_change_during_upload_publishes_again_without_waiting_a_minute(self):
        entered, release, changed, stopping, delivered = [threading.Event() for _ in range(5)]
        calls = []

        def publish():
            calls.append(len(calls))
            if len(calls) == 1:
                entered.set()
                release.wait(3)
            else:
                delivered.set()

        publisher = threading.Thread(target=publish_changes, args=(changed, stopping, publish))
        try:
            publisher.start()
            changed.set()
            self.assertTrue(entered.wait(1))
            changed.set()
            release.set()
            self.assertTrue(delivered.wait(1))
            self.assertEqual(len(calls), 2)
        finally:
            release.set()
            stopping.set()
            changed.set()
            publisher.join(3)


if __name__ == '__main__':
    unittest.main()
