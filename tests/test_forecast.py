"""Synthetic traces replayed in virtual time. These are counterexamples, not field statistics."""
import unittest
from dataclasses import replace
from types import SimpleNamespace

from trialstream.forecast import DownloadHistory
from trialstream.source import Snapshot

MB = 1_000_000
FILE = SimpleNamespace(size=2400 * MB, piece_size=MB)


def snapshot(seconds, count, speed=2, *, active=None, eta=None, availability=1.2, gap=None):
    pieces = bytearray([2] * count + [0] * (2400 - count))
    if gap is not None:
        pieces[gap], pieces[count] = 1, 2
    return Snapshot(bytes(pieces), (), seconds, True, True, True, int(speed * MB), active, eta, availability)


def steady(speed, end, duration=2400, **kwargs):
    history = DownloadHistory()
    for t in range(0, 31, 3):
        result = history.assess(snapshot(t, end - round(speed * (30 - t)), speed, **kwargs), FILE, duration)
    return result


class ForecastTests(unittest.TestCase):
    def test_40_minute_episode_would_stall_at_83_percent(self):
        # 600 MB + 0.7 MB/s * 2000 s = 2000 MB. Ten minutes of headroom are insufficient.
        prediction = steady(0.7, 600)
        self.assertFalse(prediction.ready)
        self.assertGreater(prediction.minimum_duration_s, 2400)
        self.assertTrue(steady(0.7, 1500).ready)

    def test_same_bytes_different_durations_and_rates(self):
        self.assertTrue(steady(2, 120).ready)
        self.assertFalse(steady(2, 120, duration=600).ready)
        self.assertFalse(steady(0.4, 120).ready)
        self.assertFalse(steady(2, 120, active=300).ready)
        self.assertFalse(steady(2, 120, eta=3000).ready)

    def test_fewer_than_30_seconds_can_suffice(self):
        history = DownloadHistory()
        for t in range(0, 13, 3):
            result = history.assess(snapshot(t, 2*t, 2), FILE, 2400)
        self.assertTrue(result.ready)

    def test_early_hole_and_midfile_deadlines(self):
        self.assertFalse(steady(2, 2200, gap=2).ready)
        # Most of the tail is ready and the total ETA is short. But the first
        # missing run is too expensive to finish by its own playback deadline.
        history = DownloadHistory()
        for t in range(0, 16, 3):
            snap = snapshot(t, 2200, 0.5)
            data = bytearray([2]*2400)
            data[100+t//2:400] = bytes(300-t//2)
            result = history.assess(replace(snap, states=bytes(data)), FILE, 2400)
        self.assertFalse(result.ready)
        self.assertEqual(result.reason, "buffering")

    def test_no_prediction_from_initial_burst_stalls_or_unavailable_pieces(self):
        history = DownloadHistory()
        self.assertFalse(history.assess(snapshot(0, 900, speed=100), FILE, 2400).ready)
        for t in range(3, 34, 3):
            result = history.assess(snapshot(t, 990, speed=100), FILE, 2400)
            self.assertFalse(result.ready)
        self.assertFalse(steady(4, 160, availability=0.99).ready)
        self.assertFalse(steady(4, 160, duration=None).ready)
        self.assertFalse(steady(4, 160, duration=float('nan')).ready)
        self.assertFalse(history.assess(snapshot(36, 1020, speed=0), FILE, 2400).ready)

    def test_slowdown_with_optimistic_speed_display_delays_new_start(self):
        history = DownloadHistory()
        for t in range(0, 91, 3):
            count = 400 + min(t, 60) * 4 + max(0, t-60) // 3
            result = history.assess(snapshot(t, count, 4), FILE, 2400)
            if t == 60:
                self.assertTrue(result.ready)
        self.assertFalse(result.ready)

    def test_download_past_a_stuck_piece_does_not_hide_it(self):
        history = DownloadHistory()
        for t in range(0, 25, 3):
            result = history.assess(snapshot(t, 900 + t*3, 3, gap=300), FILE, 2400)
            self.assertFalse(result.ready, t)
        self.assertEqual(result.reason, "blocked")
        self.assertTrue(history.assess(snapshot(27, 981, 3), FILE, 2400).ready)

    def test_only_later_pieces_advance_during_initial_sampling(self):
        history = DownloadHistory()
        for t in range(0, 25, 3):
            snap = snapshot(t, 900 + t*3, 3, active=300+t, eta=600)
            states = bytearray(snap.states)
            states[150:250] = bytes(100)
            result = history.assess(replace(snap, states=bytes(states)), FILE, 2400)
            self.assertFalse(result.ready, t)

    def test_checked_startup_gap_does_not_relax_other_download_deadlines(self):
        def run(*, speed=3, duration=2400, valid=True, width=1, second=None, offset=0):
            history = DownloadHistory()
            probes = []
            meta = SimpleNamespace(size=2400 * MB - offset, piece_size=MB, piece_offset=offset)

            def check(start, begin, end):
                probes.append((start, begin, end))
                return valid

            for t in range(0, 25, 3):
                snap = snapshot(t, 100 + t * speed, speed)
                states = bytearray(snap.states)
                states[2:2 + width] = bytes(width)
                if second is not None:
                    states[second] = 1
                result = history.assess(replace(snap, states=bytes(states)), meta, duration, can_skip=check)
                if t < 12:
                    self.assertFalse(result.ready)
            return result, probes

        ready, probes = run(offset=400_000)
        self.assertTrue(ready.ready)
        self.assertEqual(probes[-1], (1_600_000, 2_600_000, 171_600_000))
        self.assertGreater(ready.minimum_duration_s, 0)
        self.assertFalse(run(valid=False)[0].ready)
        for options in (dict(speed=1), dict(duration=400), dict(width=9), dict(second=8)):
            with self.subTest(options=options):
                result, checks = run(**options)
                self.assertFalse(result.ready)
                self.assertFalse(checks, "unsafe layouts and slow download rates need no demux probe")

    def test_only_one_small_verified_gap_can_bypass_sampling(self):
        for start, width in ((0, 1), (1, 4), (300, 10), (2399, 1)):
            with self.subTest(start=start, width=width):
                data = bytearray([2] * 2400)
                data[start:start+width] = bytes(width)
                snap = replace(snapshot(0, 2400, speed=0), states=bytes(data))
                history = DownloadHistory()
                self.assertFalse(history.assess(snap, FILE, 2400).ready)
                result = history.assess(snap, FILE, 2400, can_skip=lambda *_: True)
                self.assertEqual(result.ready, start == 1)
                self.assertEqual(history.samples[0][1], (2400 - width) * MB)

    def test_short_final_piece_does_not_mask_deadline_of_last_full_piece(self):
        history = DownloadHistory()
        meta = SimpleNamespace(size=120*MB + 1, piece_size=MB)
        for t in range(0, 13, 3):
            snap = snapshot(t, 38 + t, 1)
            result = history.assess(replace(snap, states=snap.states[:121]), meta, 104)
        self.assertEqual(result.minimum_duration_s, 105)
        self.assertFalse(result.ready)

    def test_fragmentation_cannot_monopolize_the_control_lock(self):
        history = DownloadHistory()
        meta = SimpleNamespace(size=20000 * MB, piece_size=MB)
        for t in range(0, 13, 3):
            states = bytes([2]* (100+t*4) + [2,0]*(9950-t*2))
            result = history.assess(replace(snapshot(t,100),states=states), meta, 2400)
        self.assertEqual(result.reason, "fragmented")

    def test_regression_and_stale_card_require_new_evidence(self):
        for t, count in [(80, 1100), (15, 100)]:
            history = DownloadHistory()
            for seconds in range(0, 13, 3):
                result = history.assess(snapshot(seconds, 900 + 2*seconds), FILE, 2400)
            self.assertTrue(result.ready)
            self.assertFalse(history.assess(snapshot(t, count), FILE, 2400).ready)

    def test_finished_file_partial_last_piece_needs_no_history(self):
        meta = SimpleNamespace(size=2399*MB + 1, piece_size=MB)
        result = DownloadHistory().assess(snapshot(0, 2400, speed=0), meta, None)
        self.assertTrue(result.ready)
        self.assertEqual(result.minimum_duration_s, 0)
