"""主镜头跟随：内置时间照抄主镜头，切点按本镜头自己的画面时间换算。"""
import datetime as _dt
import os
import sys
import threading
import unittest
from fractions import Fraction
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.clock import ClockAnchor  # noqa: E402
from src.config import Settings  # noqa: E402
from src.worker import (FollowerShortageError, JobWorker,  # noqa: E402
                        OsdUnreadableError)

DAY0 = _dt.datetime(2026, 11, 8).timestamp()      # 当天零点（本地）
MASTER_OFF = DAY0 + 65010.0 - 16.5                # 主镜头：pts 16.5 处画面 18:03:30


class _Info:
    def __init__(self, duration: float, fps: float = 30.0):
        self.duration = duration
        self.fps_float = fps


class _Anchor:
    """假锚点：epoch = offset + pts，用来模拟各镜头自己的画面时钟。"""

    def __init__(self, offset: float):
        self.ok = True
        self.offset = offset
        self.jumps = []          # 假锚点不模拟时钟跳变，等价于「全片连续」

    def osd_epoch_at(self, pts: float) -> float:
        return self.offset + pts

    def osd_text_at(self, pts: float, with_date: bool = False) -> str:
        return "00:00:00"

    def frame_of_epoch(self, epoch: float, fps: float) -> int:
        return int(round((epoch - self.offset) * fps))


class _Sig:
    def emit(self, *args, **kwargs):
        pass


class _Settings:
    land_frames = True


class _WorkerStub:
    """只带一个空 log_signal，直接借用真实方法（QThread 未初始化，不能用实例）。"""

    log_signal = _Sig()
    _segs_following = JobWorker._segs_following


class _LandWorker(_WorkerStub):
    """打开逐帧落点后的 worker 替身。"""

    settings = _Settings()


class _FollowWorker(_WorkerStub):
    _follow_master = JobWorker._follow_master

    def __init__(self, anchor):
        self.anchor = anchor

    def _clock_for(self, _path, _info, _settings):
        return self.anchor, False


def _worker() -> _WorkerStub:
    return _WorkerStub()


class FollowMasterTest(unittest.TestCase):
    def setUp(self):
        self.mst = {
            "path": "F.mp4", "tag": "F", "day0": DAY0,
            "ranges": [(16.5, 26.5), (31.5, 41.5)],
            "frames": [300, 300],
            "fps": Fraction(30, 1),
            "pairs": [(65010.0, 65020.0), (65025.0, 65035.0)],
        }

    def test_follow_by_own_clock(self):
        # 本镜头时钟慢 1 秒：要等到更晚的 pts 才显示同一内置时间，帧数不变
        segs, stats, _d0, pairs, precision = _worker()._segs_following(
            self.mst, _Info(44.8), _Anchor(MASTER_OFF - 1.0), "L", True)
        self.assertEqual([round(s.start, 3) for s in segs], [17.5, 32.5])
        self.assertEqual([s.frames for s in segs], [300, 300])
        self.assertEqual([round(s.dur, 3) for s in segs], [10.0, 10.0])
        self.assertEqual(pairs, [(65010.0, 65020.0), (65025.0, 65035.0)])
        self.assertEqual(precision, "encode")
        self.assertEqual(stats.mode, "encode")

    def test_own_clock_faster(self):
        # 本镜头时钟快 2 秒：切点提前 2 秒
        segs, _stats, _d0, _p, _pr = _worker()._segs_following(
            self.mst, _Info(44.8), _Anchor(MASTER_OFF + 2.0), "R", True)
        self.assertEqual([round(s.start, 3) for s in segs], [14.5, 29.5])
        self.assertEqual([s.frames for s in segs], [300, 300])

    def test_fallback_copy_pts_without_clock(self):
        # 读不到本镜头画面时间：退回照抄主镜头 PTS
        segs, _stats, _d0, _p, _pr = _worker()._segs_following(
            self.mst, _Info(44.8), None, "B", True)
        self.assertEqual([round(s.start, 3) for s in segs], [16.5, 31.5])
        self.assertEqual([s.frames for s in segs], [300, 300])

    def test_short_follower_fails_instead_of_trimming(self):
        # 主镜头是唯一基准，跟随镜头不够帧时必须明确失败，不能少帧交付
        with self.assertRaisesRegex(RuntimeError, "仅能提供"):
            _worker()._segs_following(
                self.mst, _Info(35.0), None, "L", False)

    def test_follower_without_enough_segments_fails(self):
        with self.assertRaises(RuntimeError):
            _worker()._segs_following(
                self.mst, _Info(20.0), None, "B", False)

    def test_clock_target_miss_falls_back_to_master_pts(self):
        too_late = _Anchor(MASTER_OFF + 10000.0)
        segs, stats, _d0, _pairs, _pr = _worker()._segs_following(
            self.mst, _Info(44.8), too_late, "B", True)
        self.assertEqual([round(s.start, 3) for s in segs], [16.5, 31.5])
        self.assertEqual([s.frames for s in segs], [300, 300])
        self.assertTrue(any("回退到主镜头 PTS" in w for w in stats.warnings),
                        stats.warnings)

    def test_runtime_follower_without_clock_goes_pending(self):
        anchor = ClockAnchor(ok=False, message="曝光过重")
        worker = _FollowWorker(anchor)
        with self.assertRaisesRegex(FollowerShortageError, "隔离"):
            worker._follow_master(
                self.mst, _Info(44.8), "L.mp4",
                type("_S", (), {"time_base": "clock"})())

    def test_empty_raises(self):
        with self.assertRaises(RuntimeError):
            _worker()._segs_following(self.mst, _Info(5.0), None, "R", False)


class LandFramesTest(unittest.TestCase):
    """回归：跟随镜头开逐帧落点时，必须用「本镜头自己的文件」去搜索帧。

    曾经漏传 path 导致 NameError，四路跟随镜头全部失败（主镜头正常，测不出来）。
    """

    def setUp(self):
        self.mst = {
            "path": "F.mp4", "tag": "F", "day0": DAY0,
            "ranges": [(16.5, 26.5)],
            "frames": [300],
            "pairs": [(65010.0, 65020.0)],
        }

    def test_uses_own_path_and_landed_pts(self):
        calls = []

        def fake(path, target, guess, duration, fps, probe=None):
            calls.append((path, target, guess, duration, fps))
            if abs(target - (DAY0 + 65010.0)) < 1e-6:
                return 17.0
            if abs(target - (DAY0 + 65020.0)) < 1e-6:
                return 27.0
            return guess

        from unittest import mock
        with mock.patch("src.worker.find_pts_for_epoch", fake):
            segs, _stats, _d0, _p, _pr = _LandWorker()._segs_following(
                self.mst, _Info(44.8), _Anchor(MASTER_OFF), "L", True, path="L.mp4")
        self.assertEqual(calls[0][0], "L.mp4")                 # 用本镜头文件搜索
        self.assertAlmostEqual(calls[0][1], DAY0 + 65010.0, 3)  # 目标=主镜头内置时间
        self.assertEqual(round(segs[0].start, 3), 17.0)        # 采用落点结果
        self.assertAlmostEqual(calls[1][1], DAY0 + 65020.0, 3)
        self.assertEqual(segs[0].frames, 300)                  # 两路时钟一致时帧数相同

    def test_follower_keeps_master_frames_when_osd_end_drifts(self):
        def fake(path, target, guess, duration, fps, probe=None):
            if abs(target - (DAY0 + 65010.0)) < 1e-6:
                return 17.0
            if abs(target - (DAY0 + 65020.0)) < 1e-6:
                return 27.3
            return guess

        with mock.patch("src.worker.find_pts_for_epoch", fake):
            segs, _stats, _d0, _pairs, _pr = _LandWorker()._segs_following(
                self.mst, _Info(50.0, 30.0), _Anchor(MASTER_OFF), "L",
                True, path="L.mp4")
        self.assertEqual(segs[0].frames, 300)
        self.assertAlmostEqual(segs[0].end, 27.0, places=3)

    def test_follower_uses_master_duration_at_different_source_fps(self):
        segs, _stats, _d0, _pairs, _pr = _worker()._segs_following(
            self.mst, _Info(44.8, 29.9), _Anchor(MASTER_OFF), "L", True)
        self.assertEqual([seg.frames for seg in segs], [300])
        self.assertAlmostEqual(segs[0].dur, 10.0, places=6)
        self.assertAlmostEqual(segs[0].end, segs[0].start + 10.0, places=6)

    def test_follower_pending_when_content_does_not_cover_master_span(self):
        with self.assertRaisesRegex(RuntimeError, "主镜头需要 300 帧"):
            _worker()._segs_following(
                self.mst, _Info(26.4, 30.0), _Anchor(MASTER_OFF), "L", True)

    def test_missing_path_degrades_silently(self):
        # 没给 path（旧调用方式）时不落点、不抛异常，退回估算切点
        segs, _stats, _d0, _p, _pr = _LandWorker()._segs_following(
            self.mst, _Info(44.8), _Anchor(MASTER_OFF), "L", True)
        self.assertEqual(round(segs[0].start, 3), 16.5)
        self.assertEqual(segs[0].frames, 300)

    def test_unlocatable_follower_endpoint_goes_pending(self):
        with mock.patch("src.worker.find_pts_for_epoch", return_value=None):
            with self.assertRaisesRegex(FollowerShortageError, "待调整"):
                _LandWorker()._segs_following(
                    self.mst, _Info(44.8), _Anchor(MASTER_OFF), "L",
                    True, path="L.mp4")


class OsdUnreadableTest(unittest.TestCase):
    def test_master_osd_failure_is_marked_once(self):
        class _W:
            log_signal = _Sig()
            _clock_cache = {}
            _warm_lock = threading.Lock()
            _warm_inflight = {}
            _source_cache_limit = 16
            _warm_cached = JobWorker._warm_cached
            _cache_put = staticmethod(JobWorker._cache_put)
            _clock_for = JobWorker._clock_for
            _resolve_clock = JobWorker._resolve_clock

        info = _Info(44.8)
        with mock.patch(
                "src.worker.read_clock",
                return_value=ClockAnchor(ok=False, message="曝光过重，未识别到时间")):
            with self.assertRaisesRegex(OsdUnreadableError, "OSD_UNREADABLE"):
                _W()._resolve_clock("overexposed.mp4", info, Settings())


if __name__ == "__main__":
    unittest.main()
