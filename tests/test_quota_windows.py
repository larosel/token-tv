import copy
import io
import time
import unittest

from PIL import Image, ImageDraw

from token_tv.display import render_page
from token_tv.sample import D, H, snapshot
from token_tv.themes import quota_rows, quota_cards, render_quota_windows


class QuotaWindowsTests(unittest.TestCase):
    def setUp(self):
        self.data = snapshot(time.time(), [
            ('claude_a', 'CLAUDE A', 'claude', [('5H', 12, H), ('WEEK', 87, D)]),
            ('codex_a', 'CODEX A', 'codex', [('5H', 99, H), ('WEEK', 3, D)]),
        ])

    def test_selects_each_requested_window_without_changing_snapshot(self):
        before = copy.deepcopy(self.data)
        rows = quota_rows(self.data)
        self.assertEqual([row['alias'] for row in rows], ['CLAUDE 5H', 'CLAUDE WEEK', 'CODEX WEEK'])
        self.assertEqual([row['windows'][0]['used_percent'] for row in rows], [12, 87, 3])
        self.assertEqual(self.data, before)

    def test_missing_week_does_not_substitute_five_hour_usage(self):
        self.data['accounts']['codex_a']['windows'].pop()
        row = quota_rows(self.data)[2]
        self.assertEqual(row['windows'], [])
        self.assertEqual(row['status'], 'quota_unavailable')

    def test_claude_windows_share_one_card_without_merging_their_values(self):
        before = copy.deepcopy(self.data)
        cards = quota_cards(self.data)
        self.assertEqual([card['provider'] for card in cards], ['claude', 'codex'])
        self.assertEqual([(label, value['used_percent']) for label, value in cards[0]['quota_windows']],
                         [('5H', 12), ('WEEK', 87)])
        self.assertEqual([(label, value['used_percent']) for label, value in cards[1]['quota_windows']], [('WEEK', 3)])
        self.assertEqual(self.data, before)
        self.data['accounts']['claude_a']['windows'].pop()
        self.assertEqual(quota_cards(self.data)[0]['quota_windows'][1], ('WEEK', None))

    def test_both_claude_windows_keep_the_same_account_and_stale_status(self):
        self.data['accounts']['claude_a']['status'] = 'stale'
        self.data['accounts']['claude_b'] = dict(self.data['accounts']['claude_a'], alias='CLAUDE B')
        rows = quota_rows(self.data)
        self.assertEqual([row['status'] for row in rows[:2]], ['stale', 'stale'])
        self.assertIs(rows[0]['windows'][0], self.data['accounts']['claude_a']['windows'][0])
        self.assertIs(rows[1]['windows'][0], self.data['accounts']['claude_a']['windows'][1])

    def test_activity_is_per_provider_and_badges_preserve_quota_and_dimensions(self):
        self.data['activity'] = {'claude': {'state': 'waiting'}, 'codex': {'state': 'working'}}
        self.assertEqual([row['activity'] for row in quota_rows(self.data)], ['waiting', None, 'working'])
        badges = []
        for state in ('waiting', 'working', 'idle', 'unknown'):
            self.data['activity']['claude']['state'] = state
            frame = render_page(self.data, style='quota-windows')
            image = Image.open(io.BytesIO(frame))
            self.assertEqual(image.size, (240, 240))
            self.assertLess(len(frame), 400000 if image.format == 'GIF' else 60000)
            badges.append(image.crop((205, 13, 230, 38)).tobytes())
        self.assertEqual(len(set(badges)), 4)
        self.assertEqual([row['windows'][0]['used_percent'] for row in quota_rows(self.data)], [12, 87, 3])
        self.data['activity']['claude']['state'] = 'idle'
        idle = render_quota_windows(self.data).crop((205, 13, 230, 38)).tobytes()
        self.data['activity'].pop('claude')
        absent = render_quota_windows(self.data).crop((205, 13, 230, 38)).tobytes()
        self.assertEqual(idle, absent)

    def test_loading_gif_animates_only_working_status_and_loops_on_the_clock(self):
        for claude, codex, centers in (('idle', 'working', [(217, 167)]),
                                       ('working', 'waiting', [(217, 25)]),
                                       ('working', 'working', [(217, 25), (217, 167)])):
            with self.subTest(claude=claude, codex=codex):
                self.data['activity'] = {'claude': {'state': claude}, 'codex': {'state': codex}}
                payload = render_page(self.data, style='quota-windows')
                image = Image.open(io.BytesIO(payload))
                self.assertEqual(image.format, 'GIF')
                self.assertEqual(image.n_frames, 12)
                self.assertEqual(image.info['loop'], 0)
                self.assertLess(len(payload), 400000)
                backgrounds = []
                rings = []
                for index in range(image.n_frames):
                    image.seek(index)
                    self.assertEqual(image.size, (240, 240))
                    self.assertEqual(image.info['duration'], 80)
                    frame = image.convert('RGB')
                    x, y = centers[0]
                    rings.append(frame.crop((x - 11, y - 11, x + 12, y + 12)).tobytes())
                    draw = ImageDraw.Draw(frame)
                    for x, y in centers:
                        draw.rectangle((x - 11, y - 11, x + 11, y + 11), fill='black')
                    backgrounds.append(frame.tobytes())
                self.assertEqual(len(set(rings)), 12)
                self.assertEqual(len(set(backgrounds)), 1)

    def test_without_working_jobs_the_clock_returns_to_static_jpeg(self):
        for state in ('idle', 'waiting', 'unknown'):
            self.data['activity'] = {'claude': {'state': state}, 'codex': {'state': state}}
            image = Image.open(io.BytesIO(render_page(self.data, style='quota-windows')))
            self.assertEqual(image.format, 'JPEG')

    def test_normal_missing_and_old_frames_fit_the_clock(self):
        for status in ('ok', 'stale', 'auth_required'):
            with self.subTest(status=status):
                for account in self.data['accounts'].values():
                    account['status'] = status
                    if status == 'auth_required':
                        account['windows'] = []
                frame = render_page(self.data, style='quota-windows')
                self.assertEqual(Image.open(io.BytesIO(frame)).size, (240, 240))
                self.assertLess(len(frame), 60000)


if __name__ == '__main__':
    unittest.main()
