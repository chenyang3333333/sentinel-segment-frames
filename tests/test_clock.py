"""画面时间校准与「四镜头帧数一致」的单测（不依赖 OCR / ffmpeg）。

运行： python -m unittest discover -s tests -v
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.clock import (ClockAnchor, clock_ranges_to_pts,  # noqa: E402
                       find_pts_for_epoch, scan_clock_jumps)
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


class TestJumpTable(unittest.TestCase):
    """全片跳变表：换算按跳变分段，跨跳变的段按真实内容收短。

    现场素材 003左 实测：45% 处画面从 10:29:02 直接跳到 10:30:27（+84 秒），
    85% 处再跳到 10:54:51（+277 秒）。跳变之后的单一直线换算会整体偏掉。
    """

    def anchor(self) -> ClockAnchor:
        base = DAY0 + 1000.0            # pts=0 时画面时间是当天第 1000 秒
        return ClockAnchor(ok=True, offset=base, jump_pts=0.0, scanned=True,
                           jumps=[[100.0, base + 84.0, 1]])

    def test_offset_switches_at_jump(self):
        a = self.anchor()
        self.assertAlmostEqual(a.offset_at(50.0) - DAY0, 1000.0, places=3)
        self.assertAlmostEqual(a.offset_at(150.0) - DAY0, 1084.0, places=3)

    def test_osd_epoch_uses_segment(self):
        a = self.anchor()
        self.assertAlmostEqual(a.osd_epoch_at(50.0) - DAY0, 1050.0, places=3)
        self.assertAlmostEqual(a.osd_epoch_at(150.0) - DAY0, 1234.0, places=3)

    def test_pts_of_epoch_across_jump(self):
        a = self.anchor()
        self.assertAlmostEqual(a.pts_of_epoch(DAY0 + 1090.0), 90.0, places=3)
        # 跳变后的画面时间 1190 秒 → pts 106，而不是线性外推的 190
        self.assertAlmostEqual(a.pts_of_epoch(DAY0 + 1190.0), 106.0, places=3)

    def test_jump_crossing(self):
        a = self.anchor()
        self.assertTrue(a.jump_crossing(90.0, 190.0))
        self.assertFalse(a.jump_crossing(10.0, 90.0))
        self.assertFalse(a.jump_crossing(150.0, 200.0))

    def test_range_across_jump_shrinks(self):
        a = self.anchor()
        ranges, _notes, _day0, _pairs = clock_ranges_to_pts(
            [(1090.0, 1190.0)], a, 600.0, FPS)
        self.assertEqual(len(ranges), 1)
        p0, p1 = ranges[0]
        self.assertAlmostEqual(p0, 90.0, places=3)
        # 标称 100 秒，实际只有 16 秒内容（中间 84 秒被时钟跳过去了）
        self.assertAlmostEqual(p1, 106.0, places=3)
        self.assertEqual(int(round((p1 - p0) * FPS)), 480)

    def test_range_without_jump_unchanged(self):
        a = self.anchor()
        ranges, _n, _d, _p = clock_ranges_to_pts([(1010.0, 1030.0)], a, 600.0, FPS)
        p0, p1 = ranges[0]
        self.assertAlmostEqual(p0, 10.0, places=3)
        self.assertAlmostEqual(p1, 30.0, places=3)


class TestScanJumps(unittest.TestCase):
    """全片扫描：用假的抽帧 + 假 OCR 验证能找出跳变位置和跳变量。"""

    @staticmethod
    def _grab(path, t, timeout=60.0):
        p = round(t * FPS) / FPS
        return p, f"{p:.6f}".encode()

    class _Reader:
        """png 里编码了帧 pts，按它算出画面显示时间（截断到秒，模拟 OSD 精度）。"""

        def __init__(self, jumps):
            self.jumps = jumps          # [(pts, delta), ...]

        def read(self, png):
            p = float(png.decode())
            delta = 0.0
            for at, d in self.jumps:
                if p >= at - 1e-9:
                    delta += d
            return dt.datetime.fromtimestamp(int(DAY0 + p + delta))

    def _scan(self, duration, jumps, steps):
        from unittest import mock
        base = ClockAnchor(ok=True, offset=DAY0)
        with mock.patch("src.clock.grab_frame_at", self._grab):
            return scan_clock_jumps("", duration, base,
                                    reader=self._Reader(jumps), steps=steps)

    def test_continuous_video_has_no_jump(self):
        jumps, samples = self._scan(600.0, [], 6)
        self.assertFalse([j for j in jumps if j[2]], jumps)   # 无突变
        self.assertTrue(all(s[3] for s in samples), samples)

    def test_single_jump(self):
        jumps, _s = self._scan(600.0, [(240.0, 84.0)], 6)
        big = [j for j in jumps if j[2]]
        self.assertEqual(len(big), 1)
        self.assertAlmostEqual(big[0][0], 240.0, delta=2.0 / FPS)
        self.assertAlmostEqual(big[0][1] - DAY0, 84.0, delta=1.1)
        # 第 4 位记着「跳变前」的偏移量，界面靠它算跳了多少秒
        self.assertEqual(len(big[0]), 4)

    def test_small_jump_detected(self):
        """2.5~5s 的小对时不再漏掉：中点确认突变在中点之前，照样二分定位。"""
        jumps, _s = self._scan(600.0, [(240.0, 3.0)], 6)
        big = [j for j in jumps if j[2]]
        self.assertEqual(len(big), 1)
        self.assertAlmostEqual(big[0][0], 240.0, delta=2.0 / FPS)
        self.assertAlmostEqual(big[0][1] - DAY0, 3.0, delta=1.1)

    def test_small_jump_after_midpoint(self):
        """小跳变落在采样区间后半段：中点还没跳 → 从中点起二分，同样找到。"""
        jumps, _s = self._scan(600.0, [(270.0, 3.0)], 6)
        big = [j for j in jumps if j[2]]
        self.assertEqual(len(big), 1)
        self.assertAlmostEqual(big[0][0], 270.0, delta=2.0 / FPS)

    def test_drift_not_flagged_as_jump(self):
        """缓慢漂移（每秒 6ms，600s 漂 3.6s）不误判成跳变：差异是渐变的。"""
        from unittest import mock

        base = ClockAnchor(ok=True, offset=DAY0)

        class _RateReader:
            def __init__(self, rate):
                self.rate = rate

            def read(self, png):
                p = float(png.decode())
                return dt.datetime.fromtimestamp(DAY0 + p * (1.0 + self.rate))

        with mock.patch("src.clock.grab_frame_at", self._grab):
            jumps, samples = scan_clock_jumps(
                "", 600.0, base, reader=_RateReader(0.006), steps=6)
        self.assertFalse([j for j in jumps if j[2]], jumps)   # 没有任何突变
        # 偏移逐点跟进后，每个采样点的残余只剩区间内的漂移增量（<tol），
        # 全部标记为吻合——漂移既不误判成跳变，也不让画面时间偏掉
        self.assertTrue(all(s[3] for s in samples), samples)

    def test_two_jumps_like_field_sample(self):
        jumps, _s = self._scan(1000.0, [(300.0, 84.0), (700.0, 277.0)], 10)
        big = [j for j in jumps if j[2]]
        self.assertEqual(len(big), 2)
        self.assertAlmostEqual(big[0][0], 300.0, delta=2.0 / FPS)
        self.assertAlmostEqual(big[0][1] - DAY0, 84.0, delta=1.1)
        self.assertAlmostEqual(big[1][0], 700.0, delta=2.0 / FPS)
        self.assertAlmostEqual(big[1][1] - DAY0, 361.0, delta=1.1)


class TestJumpEvents(unittest.TestCase):
    """界面标记用的事件表：只留突变，带跳变前后的画面时间与跳变量。"""

    BASE = DAY0 + 1000.0            # pts=0 时画面时间是当天第 1000 秒（00:16:40）

    def test_forward_jump(self):
        a = ClockAnchor(ok=True, offset=self.BASE, scanned=True,
                        jumps=[[100.0, self.BASE + 84.0, 1, self.BASE],
                               [200.0, self.BASE + 84.4, 0, self.BASE + 84.0]])
        ev = a.jump_events()
        self.assertEqual(len(ev), 1)
        self.assertAlmostEqual(ev[0]["pts"], 100.0)
        self.assertAlmostEqual(ev[0]["delta"], 84.0, places=3)
        self.assertTrue(ev[0]["forward"])
        self.assertEqual(ev[0]["before"][-8:], "00:18:20")
        self.assertEqual(ev[0]["after"][-8:], "00:19:44")

    def test_backward_jump(self):
        a = ClockAnchor(ok=True, offset=self.BASE, scanned=True,
                        jumps=[[100.0, self.BASE - 31.0, 1, self.BASE]])
        ev = a.jump_events()
        self.assertEqual(len(ev), 1)
        self.assertAlmostEqual(ev[0]["delta"], -31.0, places=3)
        self.assertFalse(ev[0]["forward"])
        self.assertEqual(ev[0]["before"][-8:], "00:18:20")
        self.assertEqual(ev[0]["after"][-8:], "00:17:49")

    def test_drift_only_yields_no_event(self):
        a = ClockAnchor(ok=True, offset=self.BASE, scanned=True,
                        jumps=[[100.0, self.BASE + 0.4, 0, self.BASE],
                               [200.0, self.BASE + 0.9, 0, self.BASE + 0.4]])
        self.assertEqual(a.jump_events(), [])

    def test_old_three_field_table_still_works(self):
        """老缓存里 jumps 只有 3 位，缺「跳变前偏移」时退回上一采样点。"""
        a = ClockAnchor(ok=True, offset=self.BASE, scanned=True,
                        jumps=[[100.0, self.BASE + 84.0, 1]])
        ev = a.jump_events()
        self.assertEqual(len(ev), 1)
        self.assertAlmostEqual(ev[0]["delta"], 84.0, places=3)


class TestLandRangeTail(unittest.TestCase):
    """跨跳变的段：终点也按画面时间落点，末帧真的停在请求的结束秒。"""

    def test_tail_landed_when_crossing_jump(self):
        from unittest import mock
        from src.worker import JobWorker

        class _Sig:
            @staticmethod
            def emit(*_a, **_k):
                pass

        class _W:
            log_signal = _Sig()
            _land_ranges = JobWorker._land_ranges

        base = DAY0 + 1000.0
        anchor = ClockAnchor(ok=True, offset=base, jump_pts=0.0, scanned=True,
                             jumps=[[100.0, base + 84.0, 1]])
        info = type("I", (), {"fps_float": FPS, "duration": 600.0})()

        def fake_find(path, target, guess, duration, fps, *a, **k):
            if abs(target - (DAY0 + 1190.0)) < 0.5:
                return 106.0
            return 90.0

        with mock.patch("src.worker.find_pts_for_epoch", fake_find):
            out, fixed = _W()._land_ranges(
                "x.mp4", info, anchor, DAY0,
                [(90.0, 190.0)], [(1090.0, 1190.0)], "")
        self.assertEqual(len(out), 1)
        self.assertAlmostEqual(out[0][0], 90.0, places=3)
        self.assertAlmostEqual(out[0][1], 106.0, places=3)
        self.assertEqual(fixed, 0)      # 起点本来就准，只是段尾被收短了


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
