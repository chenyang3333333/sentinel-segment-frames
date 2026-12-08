"""抽帧兜底：三层 seek 都失败时，要能用邻近帧或段文件把这一张补上。

为什么要测：一段抽完少一张，四路张数就对不上，而用户是按张数核对的。
这里锁死三件事——正常点不误报兜底、贴片尾的点能用邻近帧补上、
源视频读不了时能退回段文件，且都要在 _index.csv 的备注列里留痕。
"""
from __future__ import annotations

import csv
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.extractor import extract_segment, grab_frame, _rescue_frame  # noqa: E402
from src.ffmpeg_bin import ffmpeg_path                                # noqa: E402
from src.planner import Segment                                       # noqa: E402

FPS = 30.0
DUR = 2.0


def _make_sample(path: str) -> bool:
    """2s / 30fps 的合成样片；没有 ffmpeg 就跳过整个用例。"""
    try:
        exe = ffmpeg_path()
    except Exception:                       # noqa: BLE001
        return False
    cmd = [exe, "-hide_banner", "-nostdin", "-y", "-f", "lavfi",
           "-i", f"testsrc=size=320x240:rate={FPS:g}:duration={DUR:g}",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "15", path]
    cp = subprocess.run(cmd, capture_output=True, creationflags=0x08000000)
    return cp.returncode == 0 and os.path.getsize(path) > 0


class FrameRescueTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="rescue_")
        cls.video = os.path.join(cls.tmp, "sample.mp4")
        cls.ok = _make_sample(cls.video)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        if not self.ok:
            self.skipTest("没有可用的 ffmpeg，跳过抽帧兜底测试")
        self.out = tempfile.mkdtemp(prefix="frames_", dir=self.tmp)

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def _seg(self, start: float, end: float) -> Segment:
        return Segment(idx=1, start=start, end=end, target_start=start,
                       frames=int(round((end - start) * FPS)), ext=".mp4")

    def test_normal_points_need_no_rescue(self):
        seg = self._seg(0.0, 1.5)
        res = extract_segment(self.video, seg, self.out, 0.5, mode="time",
                              fps=FPS, ext=".jpg", retries=0)
        self.assertEqual(len(res), 3)
        self.assertEqual(res.rescued, [])
        self.assertEqual(res.failures, [])

    def test_tail_point_rescued_by_neighbour_frame(self):
        # 样片 2.0s，末帧在 1.967s；段取到 2.1s，最后一个点 2.0s 已经取不到，
        # 应退回前一帧把张数补齐（而不是少一张）
        seg = self._seg(1.9, 2.1)
        res = extract_segment(self.video, seg, self.out, 0.1, mode="time",
                              fps=FPS, ext=".jpg", retries=0)
        self.assertEqual(len(res), 2, "兜底之后张数不能少")
        self.assertEqual(res.failures, [])
        self.assertEqual(len(res.rescued), 1)
        self.assertIn("邻近帧替代", res.rescued[0]["note"])
        with open(os.path.join(self.out, "_index.csv"), encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        notes = [r["备注"] for r in rows if r["备注"]]
        self.assertEqual(len(notes), 1)
        self.assertIn("邻近帧替代", notes[0])

    def test_source_unreadable_falls_back_to_segment_file(self):
        missing = os.path.join(self.tmp, "no_such_video.mp4")
        seg = self._seg(0.0, 1.0)
        res = extract_segment(missing, seg, self.out, 0.5, mode="time",
                              fps=FPS, ext=".jpg", retries=0,
                              alt_source=self.video)
        self.assertEqual(len(res), 2, "源视频读不了时应从段文件补上")
        self.assertEqual(res.failures, [])
        self.assertEqual(len(res.rescued), 2)
        self.assertTrue(all("段文件替代" in r["note"] for r in res.rescued))

    def test_grab_frame_reports_failure_outside_duration(self):
        out = os.path.join(self.out, "probe.jpg")
        ok, err = grab_frame(self.video, DUR + 5.0, out, retries=0)
        self.assertFalse(ok)
        self.assertTrue(err)

    def test_rescue_returns_false_when_nothing_works(self):
        missing = os.path.join(self.tmp, "no_such_video.mp4")
        seg = self._seg(0.0, 1.0)
        out = os.path.join(self.out, "x.jpg")
        ok, note = _rescue_frame(missing, 0.5, out, seg, 4, None, None, FPS, "")
        self.assertFalse(ok)
        self.assertEqual(note, "")

    def test_grab_frame_cancel_skips_spawning(self):
        """已取消时连 ffmpeg 都不该启动。"""
        cancel = threading.Event()
        cancel.set()
        out = os.path.join(self.out, "cancel.jpg")
        with mock.patch("src.extractor.run_ffmpeg") as run:
            ok, err = grab_frame(self.video, 0.5, out, retries=2, cancel=cancel)
        self.assertFalse(ok)
        self.assertEqual(err, "已取消")
        run.assert_not_called()

    def test_grab_frame_cancel_midway_stops_retry_variants(self):
        """运行中被取消：不换 seek 口径、不重试。"""
        cancel = threading.Event()
        calls = []

        def fake(*_args, **_kwargs):
            calls.append(1)
            cancel.set()
            return -2, ""

        out = os.path.join(self.out, "cancel2.jpg")
        with mock.patch("src.extractor.run_ffmpeg", side_effect=fake):
            ok, err = grab_frame(self.video, 0.5, out, retries=3, cancel=cancel)
        self.assertFalse(ok)
        self.assertEqual(err, "已取消")
        self.assertEqual(len(calls), 1)

    def test_rescue_frame_cancel_does_not_probe_neighbours(self):
        cancel = threading.Event()
        cancel.set()
        out = os.path.join(self.out, "cancel3.jpg")
        with mock.patch("src.extractor.grab_frame") as grab:
            ok, note = _rescue_frame(self.video, 0.5, out, self._seg(0.0, 1.0),
                                     4, None, None, FPS, "", cancel=cancel)
        self.assertFalse(ok)
        self.assertEqual(note, "")
        grab.assert_not_called()


if __name__ == "__main__":
    unittest.main()
