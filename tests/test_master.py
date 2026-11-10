"""主镜头跟随：内置时间照抄主镜头，切点按本镜头自己的画面时间换算。"""
import datetime as _dt
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.worker import JobWorker  # noqa: E402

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


def _worker() -> _WorkerStub:
    return _WorkerStub()


class FollowMasterTest(unittest.TestCase):
    def setUp(self):
        self.mst = {
            "path": "F.mp4", "tag": "F", "day0": DAY0,
            "ranges": [(16.5, 26.5), (31.5, 41.5)],
            "frames": [300, 300],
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

    def test_clip_when_beyond_duration(self):
        # 本镜头比主镜头短：第二段超出，收拢到结尾并降帧数
        segs, stats, _d0, _p, _pr = _worker()._segs_following(
            self.mst, _Info(35.0), None, "L", False)
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[1].frames, int((35.0 - 31.5) * 30))
        self.assertTrue(any("收拢" in w for w in stats.warnings), stats.warnings)

    def test_drop_segments_entirely_out(self):
        segs, stats, _d0, _p, _pr = _worker()._segs_following(
            self.mst, _Info(20.0), None, "B", False)
        self.assertEqual(len(segs), 1)
        self.assertEqual(stats.collapsed, 1)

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

        def fake(path, target, guess, duration, fps):
            calls.append((path, target, guess, duration, fps))
            return guess + 0.5

        from unittest import mock
        with mock.patch("src.worker.find_pts_for_epoch", fake):
            segs, _stats, _d0, _p, _pr = _LandWorker()._segs_following(
                self.mst, _Info(44.8), _Anchor(MASTER_OFF), "L", True, path="L.mp4")
        self.assertEqual(calls[0][0], "L.mp4")                 # 用本镜头文件搜索
        self.assertAlmostEqual(calls[0][1], DAY0 + 65010.0, 3)  # 目标=主镜头内置时间
        self.assertEqual(round(segs[0].start, 3), 17.0)        # 采用落点结果
        self.assertEqual(segs[0].frames, 300)                  # 帧数仍跟主镜头一致

    def test_missing_path_degrades_silently(self):
        # 没给 path（旧调用方式）时不落点、不抛异常，退回估算切点
        segs, _stats, _d0, _p, _pr = _LandWorker()._segs_following(
            self.mst, _Info(44.8), _Anchor(MASTER_OFF), "L", True)
        self.assertEqual(round(segs[0].start, 3), 16.5)
        self.assertEqual(segs[0].frames, 300)


if __name__ == "__main__":
    unittest.main()
