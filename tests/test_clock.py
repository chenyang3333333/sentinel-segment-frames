"""画面时间校准与「四镜头帧数一致」的单测（不依赖 OCR / ffmpeg）。

运行： python -m unittest discover -s tests -v
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.clock import (ClockAnchor, clock_ranges_to_pts,  # noqa: E402
                       find_pts_for_epoch, parse_osd_text, scan_clock_jumps)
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

    def test_last_second_uses_last_frame_not_duration_boundary(self):
        def probe(pts):
            if pts >= 6.0:                    # 与 ffmpeg -ss 6 在 6 秒片尾一致
                return None
            return float(int(DAY0 + 10.0 + pts))

        got = find_pts_for_epoch("", DAY0 + 15.0, 5.0, 6.0, FPS, probe=probe)
        self.assertAlmostEqual(got, 5.0, delta=0.5 / FPS)

    def test_returns_real_frame_pts(self):
        """VFR 素材：返回抽到的那一帧的真实 pts，而不是估算值。"""
        def probe(pts):
            real = round(pts * FPS + 1) / FPS        # 模拟抽帧落在下一帧
            return real, float(int(DAY0 + real))

        got = find_pts_for_epoch("", DAY0 + 10.0, 10.0, 60.0, FPS, probe=probe)
        self.assertIsNotNone(got)
        self.assertGreaterEqual(got + 1e-6, 10.0)
        self.assertLess(got, 10.0 + 2.0 / FPS)

    def test_frame_probe_retries_neighbor_after_low_confidence(self):
        """目标帧曝光过重时复查邻帧，并返回邻帧真实 PTS。"""
        from unittest import mock
        from src.clock import _frame_probe

        class Reader:
            def read_scored(self, png):
                pts = float(png.decode())
                if abs(pts - 10.0) < 1e-6:
                    return dt.datetime.fromtimestamp(DAY0 + 10), 0.2
                return dt.datetime.fromtimestamp(int(DAY0 + pts)), 0.9

            def read(self, png):
                return self.read_scored(png)[0]

        def grab(_path, pts, timeout=60.0):
            real = round(pts * FPS) / FPS
            return real, f"{real:.6f}".encode()

        with mock.patch("src.clock.grab_frame_at", grab):
            got, epoch = _frame_probe("", Reader(), 1.0 / FPS, 60.0)(10.0)
        self.assertAlmostEqual(got, 10.0 - 1.0 / FPS, places=5)
        self.assertEqual(epoch, DAY0 + 9)

    def test_frame_probe_tries_next_frame_when_previous_unreadable(self):
        from unittest import mock
        from src.clock import _frame_probe

        class Reader:
            def read(self, png):
                pts = float(png.decode())
                return (dt.datetime.fromtimestamp(int(DAY0 + pts))
                        if pts >= 10.0 else None)

            def read_scored(self, png):
                pts = float(png.decode())
                if abs(pts - 10.0) < 1e-6:
                    return None, None
                return self.read(png), 0.9

        def grab(_path, pts, timeout=60.0):
            real = round(pts * FPS) / FPS
            return real, f"{real:.6f}".encode()

        with mock.patch("src.clock.grab_frame_at", grab):
            got, epoch = _frame_probe("", Reader(), 1.0 / FPS, 60.0)(10.0)
        self.assertAlmostEqual(got, 10.0 + 1.0 / FPS, places=5)
        self.assertEqual(epoch, DAY0 + 10)

    def test_frame_probe_returns_none_when_neighbors_also_fail(self):
        from unittest import mock
        from src.clock import _frame_probe

        class Reader:
            @staticmethod
            def read(_png):
                return None

        with mock.patch("src.clock.grab_frame_at",
                        lambda _path, pts, timeout=60.0: (pts, b"png")):
            got, epoch = _frame_probe("", Reader(), 1.0 / FPS, 60.0)(10.0)
        self.assertEqual(got, 10.0)
        self.assertIsNone(epoch)

    def test_frame_probe_reuses_neighbor_frame_cache(self):
        from unittest import mock
        from src.clock import _frame_probe

        class Reader:
            def read_scored(self, png):
                pts = float(png.decode())
                confidence = 0.2 if abs(pts - 10.0) < 1e-6 else 0.9
                return dt.datetime.fromtimestamp(int(DAY0 + pts)), confidence

        calls = []

        def grab(_path, pts, timeout=60.0):
            real = round(pts * FPS) / FPS
            calls.append(real)
            return real, f"{real:.6f}".encode()

        with mock.patch("src.clock.grab_frame_at", grab):
            probe = _frame_probe("", Reader(), 1.0 / FPS, 60.0)
            first = probe(10.0)
            second = probe(10.0 - 1.0 / FPS)
        self.assertEqual(first, second)
        self.assertEqual(len(calls), len(set(calls)))
        self.assertEqual(len(calls), 2)

    def test_frame_probe_decodes_one_window_for_neighbor_queries(self):
        """真实视频路径下，相邻查询共用一次连续解码。"""
        from unittest import mock
        from src.clock import _frame_probe

        class Reader:
            @staticmethod
            def read_scored(png):
                pts = float(png.decode())
                return dt.datetime.fromtimestamp(int(DAY0 + pts)), 0.9

        pts = [9.5 + i / FPS for i in range(int(1.0 * FPS) + 1)]
        pngs = [f"{item:.6f}".encode() for item in pts]
        with mock.patch("src.clock.grab_frames_window",
                        return_value=(pts, pngs)) as window, \
                mock.patch("src.clock.grab_frame_at") as direct:
            probe = _frame_probe("source.mp4", Reader(), 1.0 / FPS, 60.0)
            first = probe(10.0)
            second = probe(10.0 + 1.0 / FPS)
            previous = probe(10.0 - 1.0 / FPS)

        window.assert_called_once()
        direct.assert_not_called()
        self.assertAlmostEqual(first[0], 10.0, places=5)
        self.assertAlmostEqual(second[0], 10.0 + 1.0 / FPS, places=5)
        self.assertAlmostEqual(previous[0], 10.0 - 1.0 / FPS, places=5)
        self.assertEqual(first[1], DAY0 + 10)

    def test_frame_probe_neighbor_retry_uses_decoded_window(self):
        """窗口内目标帧低置信度时直接复查邻帧，不再启动单帧 ffmpeg。"""
        from unittest import mock
        from src.clock import _frame_probe

        class Reader:
            @staticmethod
            def read_scored(png):
                pts = float(png.decode())
                confidence = 0.2 if abs(pts - 10.0) < 1e-6 else 0.9
                return dt.datetime.fromtimestamp(int(DAY0 + pts)), confidence

        pts = [9.5 + i / FPS for i in range(int(1.0 * FPS) + 1)]
        pngs = [f"{item:.6f}".encode() for item in pts]
        with mock.patch("src.clock.grab_frames_window",
                        return_value=(pts, pngs)) as window, \
                mock.patch("src.clock.grab_frame_at") as direct:
            got, epoch = _frame_probe(
                "source.mp4", Reader(), 1.0 / FPS, 60.0)(10.0)

        window.assert_called_once()
        direct.assert_not_called()
        self.assertAlmostEqual(got, 10.0 - 1.0 / FPS, places=5)
        self.assertEqual(epoch, DAY0 + 9)

    def test_frame_probe_falls_back_to_direct_frame_outside_window(self):
        """窗口没有覆盖目标时保留原单帧抽取回退。"""
        from unittest import mock
        from src.clock import _frame_probe

        class Reader:
            @staticmethod
            def read_scored(png):
                pts = float(png.decode())
                return dt.datetime.fromtimestamp(int(DAY0 + pts)), 0.9

        with mock.patch("src.clock.grab_frames_window",
                        return_value=([9.9], [b"9.900000"])), \
                mock.patch("src.clock.grab_frame_at",
                           return_value=(11.0, b"11.000000")) as direct:
            got, epoch = _frame_probe(
                "source.mp4", Reader(), 1.0 / FPS, 60.0)(11.0)

        direct.assert_called_once_with("source.mp4", 11.0)
        self.assertAlmostEqual(got, 11.0, places=5)
        self.assertEqual(epoch, DAY0 + 11)

    def test_frame_window_timeout_returns_empty_without_hanging(self):
        import subprocess
        from unittest import mock
        from src.clock import _run_frame_pipe

        with mock.patch("src.clock.run_media",
                        side_effect=subprocess.TimeoutExpired("ffmpeg", 1)):
            self.assertEqual(_run_frame_pipe(["ffmpeg"], 1.0), ([], []))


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

    def test_slow_drift_is_interpolated_between_samples(self):
        base = DAY0 + 1000.0
        a = ClockAnchor(
            ok=True, offset=base, scanned=True,
            jumps=[[100.0, base + 1.0, 0],
                   [200.0, base + 3.0, 0]])
        self.assertAlmostEqual(a.offset_at(150.0) - DAY0, 1002.0, places=3)
        self.assertAlmostEqual(a.offset_at(175.0) - DAY0, 1002.5, places=3)

    def test_jump_stays_hard_switch(self):
        base = DAY0 + 1000.0
        a = ClockAnchor(
            ok=True, offset=base, scanned=True,
            jumps=[[100.0, base + 84.0, 1, base + 0.5]])
        self.assertAlmostEqual(a.offset_at(99.0) - DAY0, 1000.495, places=3)
        self.assertAlmostEqual(a.offset_at(100.0) - DAY0, 1084.0, places=3)

    def test_relative_drift_marks_first_alignment_crossing(self):
        base = DAY0 + 1000.0
        master = ClockAnchor(
            ok=True, offset=base, scanned=True,
            samples=[[100.0, "", "", 1], [200.0, "", "", 1]])
        follower = ClockAnchor(
            ok=True, offset=base + 10.0, scanned=True,
            samples=[[100.0, "", "", 1], [200.0, "", "", 1]],
            jumps=[[100.0, base + 10.9, 0], [200.0, base + 12.0, 0]])
        events = follower.relative_drift_events(master, threshold=0.8)
        self.assertEqual(len(events), 1)
        self.assertAlmostEqual(events[0]["pts"], 100.0, places=3)
        self.assertAlmostEqual(events[0]["delta"], 0.9, places=3)

    def test_slow_drift_marks_own_track_without_master_comparison(self):
        base = DAY0 + 1000.0
        anchor = ClockAnchor(
            ok=True, offset=base, scanned=True,
            samples=[[100.0, "", "", 1], [200.0, "", "", 1]],
            jumps=[[100.0, base + 1.0, 0], [200.0, base + 1.4, 0]])
        events = anchor.slow_drift_events(threshold=0.8)
        self.assertEqual(len(events), 1)
        self.assertAlmostEqual(events[0]["pts"], 100.0, places=3)
        self.assertAlmostEqual(events[0]["delta"], 1.0, places=3)

    def test_slow_drift_baseline_resets_after_hard_jump(self):
        base = DAY0 + 1000.0
        anchor = ClockAnchor(
            ok=True, offset=base, scanned=True,
            samples=[[100.0, "", "", 1], [200.0, "", "", 1]],
            jumps=[[100.0, base + 100.0, 1, base],
                   [200.0, base + 100.5, 0, base + 100.0]])
        self.assertEqual(anchor.slow_drift_events(threshold=0.8), [])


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

    def test_fine_scan_finds_opposite_steps_inside_one_fast_interval(self):
        anchor = ClockAnchor(ok=True, offset=DAY0)
        reader = self._Reader([(55.0, 1.0), (70.0, -1.0)])
        with mock.patch("src.clock.grab_frame_at", self._grab):
            fast, _ = scan_clock_jumps("", 600.0, anchor, reader=reader)
            fine, _ = scan_clock_jumps("", 600.0, anchor, reader=reader, fine=True)
        self.assertFalse(ClockAnchor(ok=True, offset=DAY0, jumps=fast).jump_events())
        events = ClockAnchor(ok=True, offset=DAY0, jumps=fine).jump_events()
        self.assertEqual([event["delta"] for event in events], [1.0, -1.0])

    def test_small_jump_before_large_jump_in_same_sample_interval(self):
        jumps, _ = self._scan(180.0, [(45.0, 6), (80.0, 62)], 2)
        positions = [item[0] for item in jumps if item[2]]
        self.assertEqual(len(positions), 2, jumps)
        self.assertAlmostEqual(positions[0], 45.0, delta=0.2)
        self.assertAlmostEqual(positions[1], 80.0, delta=0.2)

    def test_long_scan_reuses_sequential_keyframe_batch(self):
        """长片采样一次顺序读取关键帧，不再为每个采样点随机 seek。"""
        base = ClockAnchor(ok=True, offset=DAY0)
        pts = [100.0, 200.0, 300.0, 400.0, 500.0, 600.0]
        pngs = [f"{p:.6f}".encode() for p in pts]
        reader = self._Reader([])
        with mock.patch(
                "src.clock.grab_clock_samples",
                return_value=(pts, pngs)) as batch, \
                mock.patch("src.clock.grab_frame_at") as direct:
            jumps, samples = scan_clock_jumps(
                "source.mp4", 600.0, base, reader=reader, steps=6)
        batch.assert_called_once()
        direct.assert_not_called()
        self.assertEqual(len(samples), 6)
        self.assertFalse([j for j in jumps if j[2]], jumps)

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

    def test_only_a_skipped_osd_second_is_a_visible_gap(self):
        for at, delta, expected in ((240.0, 1, 1), (240.0, 2, 2),
                                    (240.9, 1, 0), (240.0, -2, 0)):
            with self.subTest(at=at, delta=delta):
                jumps, _ = self._scan(600.0, [(at, delta)], 6)
                anchor = ClockAnchor(ok=True, offset=DAY0, scanned=True, jumps=jumps)
                self.assertTrue(anchor.jump_events(), jumps)
                self.assertEqual(sum(e["delta"] for e in anchor.missing_time_events()), expected)
                self.assertAlmostEqual(anchor.osd_epoch_at(300.0), DAY0 + 300.0 + delta,
                                       delta=0.2)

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

    def test_osd_subsecond_quantization_does_not_shift_clock(self):
        """短片采样落在秒中间时，不能被当成缓慢漂移。"""
        jumps, _samples = self._scan(6.0, [], 6)
        self.assertTrue(all(abs(float(j[1]) - DAY0) < 0.05 for j in jumps),
                        jumps)

    def test_two_jumps_like_field_sample(self):
        jumps, _s = self._scan(1000.0, [(300.0, 84.0), (700.0, 277.0)], 10)
        big = [j for j in jumps if j[2]]
        self.assertEqual(len(big), 2)
        self.assertAlmostEqual(big[0][0], 300.0, delta=2.0 / FPS)
        self.assertAlmostEqual(big[0][1] - DAY0, 84.0, delta=1.1)
        self.assertAlmostEqual(big[1][0], 700.0, delta=2.0 / FPS)
        self.assertAlmostEqual(big[1][1] - DAY0, 361.0, delta=1.1)

    def test_partial_keyframe_batch_falls_back_for_missing_tail(self):
        """顺序抽样未覆盖片尾时，尾部点应回退单帧抽取而不复用过远的关键帧。"""
        base = ClockAnchor(ok=True, offset=DAY0)
        pts = [100.0, 200.0, 300.0, 400.0]
        pngs = [f"{p:.6f}".encode() for p in pts]
        reader = self._Reader([(520.0, 60.0)])
        fallback_calls = []

        def fake_grab(path, t, timeout=60.0):
            p = round(t * FPS) / FPS
            fallback_calls.append(p)
            return p, f"{p:.6f}".encode()

        with mock.patch("src.clock.grab_clock_samples", return_value=(pts, pngs)), \
                mock.patch("src.clock.grab_frame_at", fake_grab):
            jumps, _samples = scan_clock_jumps(
                "source.mp4", 600.0, base, reader=reader, steps=6)
        big = [j for j in jumps if j[2]]
        self.assertTrue(any(c >= 480.0 for c in fallback_calls), fallback_calls)
        self.assertEqual(len(big), 1, jumps)
        self.assertAlmostEqual(big[0][0], 520.0, delta=0.2)

    def test_constant_subsecond_phase_bias_does_not_repeat_bisect(self):
        """整秒边界量化误差在首点排除后不应每个采样点重复二分，后续真 +1s 跳变仍能检出。"""
        base = ClockAnchor(ok=True, offset=DAY0 - 0.8)

        class _BiasedReader:
            def read(self, png):
                p = float(png.decode())
                extra = 1.0 if p >= 350.0 else 0.0
                return dt.datetime.fromtimestamp(int(DAY0 + p + extra))

        calls = []

        def tracked_confirm(path, reader, read_at, guess, duration):
            calls.append(guess)
            return None

        with mock.patch("src.clock.grab_frame_at", self._grab), \
                mock.patch("src.clock._confirm_small_step", side_effect=tracked_confirm):
            scan_clock_jumps("", 600.0, base, reader=_BiasedReader(), steps=10)
        # 前半段恒定 +0.8s 偏差最多触发一次确认，到 350s 真跳 +1s 后才再次触发
        self.assertEqual(len(calls), 2, calls)

    def test_progress_pipe_keeps_decoded_frames_on_timeout(self):
        """顺序解码超时时保留已解出的完整帧，避免全盘重来。"""
        import subprocess
        from src.clock import _PNG_SIG, _run_frame_pipe_progress

        class _FakeProc:
            def __init__(self):
                self.returncode = -1
                self.stdout = _FakeStream([
                    _PNG_SIG + b"a", _PNG_SIG + b"b", b""])
                self.stderr = _FakeStream([
                    b"[Parsed_showinfo_0] n:0 pts_time:10.0\n",
                    b"out_time_us=10000000\n",
                    b"[Parsed_showinfo_0] n:1 pts_time:100.0\n",
                    b"out_time_us=100000000\n",
                    b"",
                ])

            def wait(self, timeout=None):
                if timeout is not None:
                    raise subprocess.TimeoutExpired("ffmpeg", timeout)
                return self.returncode

            def kill(self):
                self.returncode = -9

        class _FakeStream:
            def __init__(self, chunks):
                self._chunks = list(chunks)

            def read(self, _n):
                return self._chunks.pop(0) if self._chunks else b""

            def readline(self):
                return self._chunks.pop(0) if self._chunks else b""

            def close(self):
                pass

        from contextlib import nullcontext

        seen = []
        with mock.patch("src.clock.media_process", return_value=nullcontext(_FakeProc())):
            pts, frames = _run_frame_pipe_progress(
                ["ffmpeg"], 1.0, 200.0, on_progress=seen.append)
        self.assertEqual(pts, [10.0, 100.0])
        self.assertEqual(len(frames), 2)
        self.assertTrue(any(abs(v - 0.5) < 0.01 for v in seen), seen)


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
            out, fixed, _pairs = _W()._land_ranges(
                "x.mp4", info, anchor, DAY0,
                [(90.0, 190.0)], [(1090.0, 1190.0)], "")
        self.assertEqual(len(out), 1)
        self.assertAlmostEqual(out[0][0], 90.0, places=3)
        self.assertAlmostEqual(out[0][1], 106.0, places=3)
        self.assertEqual(fixed, 1)      # 慢漂移和跳变都由主镜头两个端点决定

    def test_both_endpoints_land_with_slow_drift(self):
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
        anchor = ClockAnchor(ok=True, offset=base, jump_pts=0.0, scanned=True)
        info = type("I", (), {"fps_float": FPS, "duration": 600.0})()

        def fake_find(path, target, guess, duration, fps, *a, **k):
            if abs(target - (DAY0 + 1120.0)) < 0.5:
                return 122.0       # 终点时钟比码流走得快，实际晚 2 秒才到目标秒
            return 10.0

        with mock.patch("src.worker.find_pts_for_epoch", fake_find):
            out, fixed, _pairs = _W()._land_ranges(
                "x.mp4", info, anchor, DAY0,
                [(10.0, 110.0)], [(1010.0, 1120.0)], "")
        self.assertEqual(out, [(10.0, 122.0)])
        self.assertEqual(int(round((out[0][1] - out[0][0]) * FPS)), 3360)
        self.assertEqual(fixed, 1)

    def test_unreadable_segment_is_skipped_without_dropping_other_segments(self):
        from unittest import mock
        from src.worker import JobWorker

        class _Sig:
            def __init__(self):
                self.messages = []

            def emit(self, _level, text):
                self.messages.append(text)

        class _W:
            def __init__(self):
                self.log_signal = _Sig()
                self._clock_errors = []

            _land_ranges = JobWorker._land_ranges

        anchor = ClockAnchor(ok=True, offset=DAY0 + 1000.0,
                             jump_pts=0.0, scanned=True)
        info = type("I", (), {"fps_float": FPS, "duration": 600.0})()

        def fake_find(path, target, guess, duration, fps, *a, **k):
            if abs(target - (DAY0 + 1020.0)) < 0.5:
                return None                       # 第二段终点曝光过重
            return guess

        worker = _W()
        with mock.patch("src.worker.find_pts_for_epoch", fake_find):
            out, _fixed, pairs = worker._land_ranges(
                "x.mp4", info, anchor, DAY0,
                [(10.0, 20.0), (30.0, 40.0)],
                [(1010.0, 1020.0), (1030.0, 1040.0)], "F")
        self.assertEqual(out, [(30.0, 40.0)])
        self.assertEqual(pairs, [(1030.0, 1040.0)])
        self.assertEqual(len(worker._clock_errors), 1)
        self.assertIn("OSD_UNREADABLE", worker._clock_errors[0]["reason"])

    def test_segment_ending_at_video_tail_is_not_marked_unreadable(self):
        from unittest import mock
        from src.worker import JobWorker

        class _Sig:
            @staticmethod
            def emit(*_a, **_k):
                pass

        class _W:
            log_signal = _Sig()
            _clock_errors = []
            _land_ranges = JobWorker._land_ranges

        anchor = ClockAnchor(ok=True, offset=DAY0 + 1000.0,
                             jump_pts=0.0, scanned=True)
        info = type("I", (), {"fps_float": FPS, "duration": 60.0})()
        calls = []

        def fake_find(path, target, guess, duration, fps, *a, **k):
            calls.append(target)
            return guess

        worker = _W()
        with mock.patch("src.worker.find_pts_for_epoch", fake_find):
            out, _fixed, pairs = worker._land_ranges(
                "x.mp4", info, anchor, DAY0,
                [(10.0, 60.0)], [(1010.0, 1060.0)], "F")
        self.assertEqual(out, [(10.0, 60.0)])
        self.assertEqual(pairs, [(1010.0, 1060.0)])
        self.assertEqual(len(calls), 1)       # 片尾不再做 OCR
        self.assertEqual(worker._clock_errors, [])


class TestParseClockValue(unittest.TestCase):
    def test_fraction_seconds(self):
        """18:03:29.6 是 29.6 秒，不是 29 秒零 6 毫秒。"""
        self.assertAlmostEqual(parse_clock_value("18:03:29.6")[0],
                               _hms(18, 3, 29.6), places=3)
        self.assertAlmostEqual(parse_clock_value("18:03:30.05")[0],
                               _hms(18, 3, 30.05), places=3)
        self.assertAlmostEqual(parse_clock_value("18:03:30.500")[0],
                               _hms(18, 3, 30.5), places=3)


class TestParseOsdText(unittest.TestCase):
    def test_normal_text(self):
        value = parse_osd_text("2026-12-13 13:51:21")
        self.assertEqual(value, dt.datetime(2026, 12, 13, 13, 51, 21))

    def test_semicolon_before_seconds_is_colon(self):
        """小尺寸窗口帧里秒前的冒号常被识别成分号，不能因此丢掉秒。"""
        value = parse_osd_text(" 2026-12-13 13:51;20")
        self.assertEqual(value, dt.datetime(2026, 12, 13, 13, 51, 20))

    def test_missing_seconds_is_rejected(self):
        """缺秒不能按 :00 解析，否则会凭空早几十秒并把落点搜索带偏。"""
        self.assertIsNone(parse_osd_text("2026-12-13 13:51"))
        self.assertIsNone(parse_osd_text("2026-12-13 13:51 20"))

    def test_unreadable_text_is_rejected(self):
        self.assertIsNone(parse_osd_text(""))
        self.assertIsNone(parse_osd_text("2026-12-13 25:61:00"))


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
