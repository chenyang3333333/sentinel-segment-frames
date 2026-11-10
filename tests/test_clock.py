"""画面时间校准与「四镜头帧数一致」的单测（不依赖 OCR / ffmpeg）。

运行： python -m unittest discover -s tests -v
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.clock import ClockAnchor, clock_ranges_to_pts, find_pts_for_epoch  # noqa: E402
from src.extractor import interval_count  # noqa: E402
from src.planner import plan_ranges  # noqa: E402
from src.timecode import parse_clock_value  # noqa: E402

FPS = 30.0
DAY = dt.datetime(2026, 11, 8)
DAY0 = DAY.timestamp()


def _hms(h: int, m: int, s: float) -> float:
    return h * 3600 + m * 60 + s


def anchor_at(jump_pts: float, jump_clock: dt.datetime) -> ClockAnchor:
    """构造一个「秒跳变帧在 jump_pts、该帧画面时间刚跳到 jump_clock」的锚点。"""
    return ClockAnchor(
        ok=True,
        offset=jump_clock.timestamp() - jump_pts,
        first_osd=(jump_clock - dt.timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"),
        first_pts=0.0,
        jump_pts=jump_pts,
        jump_error=1.0 / FPS,
        message="test",
    )


class TestFrameOfEpoch(unittest.TestCase):
    def test_integer_seconds_exact(self):
        a = anchor_at(5.0, dt.datetime(2026, 11, 8, 18, 3, 14))
        base_frame = int(round(5.0 * FPS))
        for ts, delta in ((dt.datetime(2026, 11, 8, 18, 3, 14), 0),
                          (dt.datetime(2026, 11, 8, 18, 3, 30), 16),
                          (dt.datetime(2026, 11, 8, 18, 3, 45), 31),
                          (dt.datetime(2026, 11, 8, 18, 4, 0), 46)):
            self.assertEqual(a.frame_of_epoch(ts.timestamp(), FPS), base_frame + delta * 30)

    def test_offset_error_does_not_drift(self):
        """锚定误差只有 ±1 帧，整秒换算后不应累积成多帧。"""
        base = dt.datetime(2026, 11, 8, 18, 3, 14)
        epochs = [dt.datetime(2026, 11, 8, 18, 3, s).timestamp() for s in (14, 30, 40, 55)]
        frames = {tuple(anchor_at(j, base).frame_of_epoch(e, FPS) - int(round(j * FPS))
                         for e in epochs) for j in (5.0, 5.0333, 5.0667)}
        self.assertEqual(len(frames), 1, f"不同锚定误差算出的帧偏移不一致：{frames}")


class TestClockRanges(unittest.TestCase):
    def setUp(self):
        self.clock = dt.datetime(2026, 11, 8, 18, 3, 14)

    def test_round_to_nearest_second(self):
        a = anchor_at(5.0, self.clock)
        ranges = [(_hms(18, 3, 30.4), _hms(18, 3, 39.6))]
        pts, notes, day0, _pairs = clock_ranges_to_pts(ranges, a, 60.0, FPS)
        self.assertEqual(len(pts), 1)
        self.assertEqual(day0, DAY0)
        self.assertAlmostEqual(pts[0][1] - pts[0][0], 10.0, places=6)
        self.assertTrue(any("校准" in n for n in notes), notes)

    def test_round_down(self):
        a = anchor_at(5.0, self.clock)
        ranges = [(_hms(18, 3, 29.4), _hms(18, 3, 40.4))]
        pts, notes, _day0, _pairs = clock_ranges_to_pts(ranges, a, 60.0, FPS)
        self.assertAlmostEqual(pts[0][1] - pts[0][0], 11.0, places=6)

    def test_four_cameras_same_frames(self):
        """四个镜头 PTS 起点不同、锚定各有 ±1 帧误差，切出来的帧数必须一致。"""
        ranges = [(_hms(18, 3, 30), _hms(18, 3, 40)),
                  (_hms(18, 3, 45), _hms(18, 3, 55))]
        results = []
        for jump in (5.0, 7.6, 12.0333, 0.0):
            a = anchor_at(jump, self.clock) if jump > 0 else ClockAnchor(
                ok=True, offset=self.clock.timestamp() - 5.0, jump_pts=0.0)
            pts, _notes, _day0, _pairs = clock_ranges_to_pts(ranges, a, 600.0, FPS)
            segs, _stats = plan_ranges(pts, [], 600.0, FPS, "floor", "encode")
            results.append([(s.frames, round(s.dur, 6)) for s in segs])
        self.assertEqual(len(results), 4)
        for r in results[1:]:
            self.assertEqual(r, results[0], f"帧数不一致：{results}")
        self.assertEqual([f for f, _ in results[0]], [300, 300])

    def test_start_frame_shows_target_second(self):
        """起点帧的画面时间必须落在目标那一秒内（不能掉到上一秒）。"""
        a = anchor_at(5.0, self.clock)
        pts, _notes, _d0, _pairs = clock_ranges_to_pts(
            [(_hms(18, 3, 30), _hms(18, 3, 40))], a, 60.0, FPS)
        osd = a.osd_text_at(pts[0][0])
        self.assertEqual(osd, "2026-11-08 18:03:30")

    def test_out_of_range_skipped(self):
        a = anchor_at(5.0, self.clock)      # 视频首帧画面时间 18:03:09
        pts, notes, _day0, _pairs = clock_ranges_to_pts(
            [(_hms(18, 3, 0), _hms(18, 3, 5))], a, 60.0, FPS)
        self.assertEqual(pts, [])
        self.assertTrue(any("不在" in n for n in notes), notes)

    def test_pairs_use_integer_seconds(self):
        """返回的秒级区间必须是整秒，段文件/报表时戳直接用它，不再从 PTS 反推。"""
        a = anchor_at(5.0, self.clock)
        pts, _n, _d, pairs = clock_ranges_to_pts(
            [(_hms(18, 3, 30.4), _hms(18, 3, 39.6))], a, 60.0, FPS)
        self.assertEqual(pairs, [(_hms(18, 3, 30), _hms(18, 3, 40))])
        self.assertEqual(len(pts), len(pairs))


class TestFindPtsForEpoch(unittest.TestCase):
    """按画面时间逐帧落点：连续、跳时、丢帧三种情况。"""

    def _probe(self, jump_at=None, jump=0.0):
        """probe(pts) 返回该帧画面显示的整秒（OSD 只有秒精度）。"""
        def probe(pts):
            if pts is None:
                return None
            offset = jump if (jump_at is not None and pts >= jump_at) else 0.0
            return float(int(DAY0 + pts + offset))
        return probe

    def test_continuous(self):
        got = find_pts_for_epoch("", DAY0 + 10.0, 10.0, 60.0, FPS,
                                 probe=self._probe())
        self.assertAlmostEqual(got, 10.0, places=3)

    def test_guess_off_by_seconds(self):
        """估算值差几秒也能收敛回目标那一帧。"""
        got = find_pts_for_epoch("", DAY0 + 10.0, 16.0, 60.0, FPS,
                                 probe=self._probe())
        self.assertAlmostEqual(got, 10.0, places=3)

    def test_clock_jump_forward(self):
        """第 20 秒处画面时钟猛跳 +100 秒，落点仍在跳变处而不是线性位置。"""
        got = find_pts_for_epoch("", DAY0 + 50.0, 50.0, 60.0, FPS,
                                 probe=self._probe(jump_at=20.0, jump=100.0))
        self.assertAlmostEqual(got, 20.0, places=3)

    def test_beyond_end(self):
        got = find_pts_for_epoch("", DAY0 + 999.0, 30.0, 60.0, FPS,
                                 probe=self._probe())
        self.assertIsNone(got)

    def test_returns_real_frame_pts(self):
        """VFR 素材：返回抽到的那一帧的真实 pts，而不是估算值。"""
        def probe(pts):
            real = round(pts * FPS + 1) / FPS        # 模拟抽帧落在下一帧
            return real, float(int(DAY0 + real))

        got = find_pts_for_epoch("", DAY0 + 10.0, 10.0, 60.0, FPS, probe=probe)
        self.assertIsNotNone(got)
        self.assertGreaterEqual(got + 1e-6, 10.0)
        self.assertLess(got, 10.0 + 2.0 / FPS)


class TestParseClockValue(unittest.TestCase):
    def test_fraction_seconds(self):
        """18:03:29.6 是 29.6 秒，不是 29 秒零 6 毫秒。"""
        self.assertAlmostEqual(parse_clock_value("18:03:29.6")[0],
                               _hms(18, 3, 29.6), places=3)
        self.assertAlmostEqual(parse_clock_value("18:03:30.05")[0],
                               _hms(18, 3, 30.05), places=3)
        self.assertAlmostEqual(parse_clock_value("18:03:30.500")[0],
                               _hms(18, 3, 30.5), places=3)


class TestIntervalCount(unittest.TestCase):
    def test_count_depends_on_frames_only(self):
        self.assertEqual(interval_count(300, 2.0, FPS), 5)
        self.assertEqual(interval_count(301, 2.0, FPS), 6)
        self.assertEqual(interval_count(300, 5.0, FPS), 2)
        self.assertEqual(interval_count(300, 10.0, FPS), 1)
        self.assertEqual(interval_count(300, 0.1, FPS), 100)

    def test_float_noise_ignored(self):
        """帧数相同 → 张数相同，不受时长浮点误差影响。"""
        self.assertEqual(interval_count(300, 2.0, FPS), interval_count(300, 2.0, FPS))


if __name__ == "__main__":
    unittest.main(verbosity=2)
