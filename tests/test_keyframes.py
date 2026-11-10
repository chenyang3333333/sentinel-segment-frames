"""关键帧索引测试：stss + stts 算出的时间必须与 ffprobe 的 flags=K 一致。

背景：原来关键帧表靠 `ffprobe -show_packets` 通读全片，6.9GB / 41 分钟的现场素材
要 145 秒，四路并读直接把磁盘顶满，界面报「关键帧探测失败：ffprobe 超时」。
改成读 MP4 的 stss 索引后是 0.7 毫秒，这里锁死两边结果一致。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.ffmpeg_bin import ffmpeg_path, run_ffprobe          # noqa: E402
from src.mp4index import list_keyframe_times, read_track_index  # noqa: E402
from src.paths import long_path                              # noqa: E402
from src.probe import list_keyframes                         # noqa: E402


def _make_gop(folder: str, gop: int = 30) -> str | None:
    """造一段 6 秒 / 30fps、每秒一个关键帧的样本（-g 30）。"""
    exe = ffmpeg_path()
    path = os.path.join(folder, "gop.mp4")
    cmd = [exe, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", "testsrc=size=160x120:rate=30", "-t", "6",
           "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
           "-c:v", "libx264", "-bf", "0", "-pix_fmt", "yuv420p", path]
    try:
        if subprocess.run(cmd, capture_output=True).returncode != 0:
            return None
    except Exception:  # noqa: BLE001
        return None
    return path if os.path.exists(path) else None


def _ffprobe_keys(path: str) -> list[float]:
    rc, out, err = run_ffprobe(["-v", "error", "-select_streams", "v:0",
                                "-show_packets",
                                "-show_entries", "packet=pts_time,flags",
                                "-of", "compact=p=0:nk=0", long_path(path)],
                               timeout=120.0)
    if rc != 0:
        raise AssertionError(f"ffprobe 失败：{err}")
    keys = []
    for line in out.splitlines():
        fields = dict(p.split("=", 1) for p in line.strip().split("|") if "=" in p)
        if "K" in fields.get("flags", "") and fields.get("pts_time") not in (None, "N/A"):
            keys.append(float(fields["pts_time"]))
    return sorted(keys)


class KeyframeIndexTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="sentinel_kf_")
        cls.sample = _make_gop(cls.tmp)
        if cls.sample is None:
            raise unittest.SkipTest("本机 ffmpeg 不支持生成测试素材")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_stss_present(self):
        idx = read_track_index(self.sample)
        self.assertIsNotNone(idx)
        self.assertIsNotNone(idx.sync_samples)
        self.assertGreaterEqual(len(idx.sync_samples), 5)
        self.assertEqual(idx.sync_samples[0], 1)          # 1 基，第一帧一定是关键帧

    def test_times_match_gop(self):
        times = list_keyframe_times(self.sample)
        self.assertTrue(times)
        # 每秒一个关键帧：0,1,2,3,4,5
        for i, t in enumerate(times):
            self.assertAlmostEqual(t, float(i), delta=0.02)

    def test_matches_ffprobe(self):
        fast = list_keyframe_times(self.sample) or []
        keys = _ffprobe_keys(self.sample)
        self.assertEqual(len(fast), len(keys))
        for a, b in zip(keys, fast):
            self.assertAlmostEqual(a, b, delta=1e-3)

    def test_list_keyframes_uses_index(self):
        """接口是对外的：应该走索引，快到毫秒级（ffprobe 通读同一文件要上百毫秒）。"""
        t = time.perf_counter()
        keys = list_keyframes(self.sample, 30.0)
        elapsed = time.perf_counter() - t
        self.assertEqual(len(keys), len(_ffprobe_keys(self.sample)))
        self.assertLess(elapsed, 0.5)

    def test_offset_shifts_times(self):
        times = list_keyframe_times(self.sample, offset=10.0)
        self.assertAlmostEqual(times[0], 10.0, delta=0.02)

    def test_not_mp4(self):
        other = os.path.join(self.tmp, "note.txt")
        with open(other, "w", encoding="utf-8") as f:
            f.write("not a container")
        self.assertIsNone(list_keyframe_times(other))

    def test_missing_file(self):
        self.assertIsNone(list_keyframe_times(os.path.join(self.tmp, "nope.mp4")))


if __name__ == "__main__":
    unittest.main()
