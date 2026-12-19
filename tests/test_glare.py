"""强光辅助校时与分段边界回归。"""
import datetime as dt
import unittest
from unittest.mock import patch, Mock

from src import clock, glare


class GlareTests(unittest.TestCase):
    base = dt.datetime(2026, 12, 19, 9, 42, 1)

    def transition(self, digits):
        frames = ["2026-12-19 09" + d for d in digits]
        return glare._transition([i / 30 for i in range(len(frames))],
                                 frames, Mock(text=lambda x: x), self.base)

    def test_local_boundary(self):
        a = self.transition("1"*27+"2"*12)
        self.assertAlmostEqual(a.jump_pts, .9)
        self.assertTrue(a.assisted)
        self.assertEqual(a.osd_text_at(0, False), "09:42:01")
        self.assertTrue(clock.ClockAnchor.from_dict(a.to_dict()).assisted)

    def test_unconfirmed(self):
        for digits in ("1112111222", "111X222", "111111", "1122"):
            self.assertIsNone(self.transition(digits))
        for text in ("2026-12-18 091", "2026-12-19 09", "2026-12-19 09:43:01"):
            self.assertFalse(glare._partial(text, self.base))

    def test_single_peer_or_disagreement(self):
        with patch.object(clock, "grab_head_frames", return_value=([0], [b"x"])), \
                patch.object(clock, "_Ocr") as engine:
            reader = engine.return_value
            reader.read_scored.side_effect = [(self.base, .99), (self.base, .99),
                                              (self.base + dt.timedelta(seconds=1), .99)]
            self.assertIsNone(glare._references("a", ["a", "b", "b"]))
            self.assertIsNone(glare._references("a", ["b", "c"]))

    def test_forward_requires_consistency(self):
        with patch.object(clock, "grab_frame_at", side_effect=lambda path, t: (t, b"x")), \
                patch.object(clock, "_Ocr") as engine:
            engine.return_value.read_scored.side_effect = [
                (self.base + dt.timedelta(seconds=i), .99) for i in (2, 9, 5, 6)]
            a, _ = glare._forward("a", 100, lambda _: None)
            self.assertEqual(a.scan_blind_ranges, [[0., 5.]])
            self.assertEqual(a.osd_text_at(0, False), "09:42:01")

    def test_reject_false_five_minute_rollback(self):
        local = glare._LocalReader.__new__(glare._LocalReader)
        start = self.base.timestamp()
        local.refs = [(name, None, clock.ClockAnchor(
            ok=True, offset=start, scanned=True, scan_version=clock._SCAN_VERSION,
            jumps=[[358.4, start + 7, 1, start]])) for name in ("前", "后")]
        self.assertFalse(local.confirm(222.4, start + 222.4 - 299))
        self.assertTrue(local.confirm(359, start + 359 + 7))

    def test_middle_blind_does_not_block_cut(self):
        a = self.transition("111222")
        a.scan_blind_ranges = [[10, 20]]
        start = 9*3600 + 42*60 + 5
        ranges, notes, _, _ = clock.clock_ranges_to_pts([(start, start+22)], a, 60, 30)
        self.assertEqual(len(ranges), 1)
        self.assertTrue(any("盲区" in n for n in notes))
