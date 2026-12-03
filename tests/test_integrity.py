"""素材完整性检测：索引解析、丢帧判定、事件截断。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.ffmpeg_bin import ffmpeg_path                     # noqa: E402
from src.integrity import (GAP_RATIO, Defect, IntegrityReport,  # noqa: E402
                           analyze_index, describe_defect, scan_integrity)
from src.mp4index import TrackIndex, read_track_index      # noqa: E402


def _idx(entries, timescale=30) -> TrackIndex:
    return TrackIndex(timescale=timescale, entries=list(entries))


class AnalyzeIndexTest(unittest.TestCase):
    def test_clean_stream(self):
        r = analyze_index(_idx([(300, 1)]), 30.0)
        self.assertTrue(r.ok)
        self.assertEqual(r.frames, 300)
        self.assertEqual(r.missing, 0)
        self.assertEqual(r.defects, [])
        self.assertAlmostEqual(r.fps, 30.0, places=6)
        self.assertIn("码流完整", r.message)

    def test_single_gap(self):
        # 第 101 帧处 delta 变成 2：中间少了一帧
        r = analyze_index(_idx([(100, 1), (1, 2), (99, 1)]), 30.0)
        self.assertFalse(r.ok)
        self.assertEqual(len(r.defects), 1)
        d = r.defects[0]
        self.assertEqual((d.kind, d.missing), ("drop", 1))
        self.assertAlmostEqual(d.pts, 100 / 30, places=3)
        self.assertAlmostEqual(d.span, 1 / 30, places=3)
        self.assertEqual(r.missing, 1)

    def test_long_gap_span_matches_missing(self):
        # 3 帧的时间只有 1 帧画面：缺 2 帧，缺口 2 帧长
        r = analyze_index(_idx([(30, 1), (1, 3), (30, 1)]), 30.0)
        d = r.defects[0]
        self.assertEqual(d.missing, 2)
        self.assertAlmostEqual(d.span, 2 / 30, places=3)
        self.assertAlmostEqual(d.pts, 1.0, places=3)

    def test_sparse_stretch(self):
        # 连续 50 帧都是 2 倍帧长：整段帧率减半
        r = analyze_index(_idx([(60, 1), (50, 2), (60, 1)]), 30.0)
        self.assertEqual(len(r.defects), 1)
        d = r.defects[0]
        self.assertEqual(d.kind, "sparse")
        self.assertEqual(d.missing, 50)
        self.assertAlmostEqual(d.span, 100 / 30, places=3)
        self.assertAlmostEqual(d.pts, 2.0, places=3)

    def test_duplicate_timestamp(self):
        r = analyze_index(_idx([(10, 1), (1, 0), (10, 1)]), 30.0)
        self.assertEqual(len(r.defects), 1)
        self.assertEqual(r.defects[0].kind, "dup")
        self.assertEqual(r.defects[0].missing, 0)

    def test_gap_threshold_not_triggered_by_jitter(self):
        # 1.5 帧以内（不足 GAP_RATIO）不算丢帧，避免 VFR 抖动误报
        self.assertGreater(GAP_RATIO, 1.4)
        r = analyze_index(_idx([(100, 1), (1, 1), (100, 1)]), 30.0)
        self.assertTrue(r.ok)

    def test_fps_hint_mismatch_noted(self):
        r = analyze_index(_idx([(300, 1)]), 25.0)
        self.assertIn("25.00fps", r.message)

    def test_zero_delta_everywhere(self):
        r = analyze_index(_idx([(5, 0)]), 30.0)
        self.assertFalse(r.ok)
        self.assertIn("无法判断", r.message)

    def test_trim_keeps_worst(self):
        # 正常 6000 帧 + 4500 处 6 倍帧长的缺口：只留最严重的 4000 处
        entries = [(1, 1)] * 6000 + [(1, 6)] * 4500
        r = analyze_index(_idx(entries), 30.0)
        self.assertTrue(r.truncated)
        self.assertEqual(len(r.defects), 4000)
        self.assertEqual(min(d.missing for d in r.defects), 5)


class DescribeTest(unittest.TestCase):
    def test_drop_text(self):
        text = describe_defect(Defect(65.5, 41, 41 / 30), 30.0)
        self.assertIn("丢帧 41 帧", text)
        self.assertIn("00:01:05", text)

    def test_sparse_text(self):
        text = describe_defect(Defect(10.0, 50, 3.3, "sparse"), 30.0)
        self.assertIn("帧率不足", text)
        self.assertIn("50", text)

    def test_dup_text(self):
        text = describe_defect(Defect(10.0, 0, 0.0, "dup"), 30.0)
        self.assertIn("时间戳重复", text)


def _make_samples(folder: str) -> tuple[str, str] | None:
    """用 ffmpeg 造一对「完整 / 丢帧」样本；环境不支持就返回 None。"""
    exe = ffmpeg_path()
    src = os.path.join(folder, "src.mp4")
    drop = os.path.join(folder, "drop.mp4")
    base = [exe, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=size=160x120:rate=30", "-t", "6",
            "-c:v", "libx264", "-bf", "0", "-pix_fmt", "yuv420p"]
    try:
        if subprocess.run(base + [src], capture_output=True).returncode != 0:
            return None
        rc = subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-y",
                             "-i", src, "-vf", "select='not(between(n,60,90))'",
                             "-fps_mode", "vfr", "-c:v", "libx264", "-bf", "0",
                             "-pix_fmt", "yuv420p", drop],
                            capture_output=True).returncode
        return (src, drop) if rc == 0 else None
    except Exception:  # noqa: BLE001
        return None


class Mp4FileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="sentinel_int_")
        cls.cache = os.path.join(cls.tmp, "defect_cache.json")
        cls.pair = _make_samples(cls.tmp)
        if cls.pair is None:
            raise unittest.SkipTest("本机 ffmpeg 不支持生成测试素材")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_read_index(self):
        idx = read_track_index(self.pair[0])
        self.assertIsNotNone(idx)
        # timescale 由编码器决定（x264 用 15360），只核每帧时长与总帧数
        self.assertGreater(idx.timescale, 0)
        self.assertEqual(idx.samples, 180)
        self.assertAlmostEqual(idx.frame_seconds, 1 / 30, places=6)
        self.assertAlmostEqual(idx.duration, 6.0, places=2)

    def test_clean_file(self):
        r = scan_integrity(self.pair[0], 6.0, 30.0, self.cache)
        self.assertEqual(r.source, "index")
        self.assertTrue(r.ok)
        self.assertEqual(r.defects, [])
        self.assertLess(r.elapsed, 5.0)

    def test_dropped_frames_found(self):
        """第 60~90 帧（2.0~3.0 秒）被抽掉，应恰好报这一处。"""
        r = scan_integrity(self.pair[1], 6.0, 30.0, self.cache)
        self.assertEqual(r.source, "index")
        self.assertFalse(r.ok)
        self.assertEqual(len(r.defects), 1)
        d = r.defects[0]
        self.assertEqual(d.kind, "drop")
        self.assertEqual(d.missing, 31)
        self.assertAlmostEqual(d.pts, 2.0, delta=0.05)
        self.assertEqual(r.frames, 149)

    def test_not_mp4_returns_none(self):
        other = os.path.join(self.tmp, "note.txt")
        with open(other, "w", encoding="utf-8") as f:
            f.write("not a container")
        self.assertIsNone(read_track_index(other))

    def test_missing_file_is_report_not_raise(self):
        r = scan_integrity(os.path.join(self.tmp, "nope.mp4"), 10.0, 30.0,
                           self.cache)
        self.assertFalse(r.ok)
        self.assertTrue(r.message)


class IntegrityCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sentinel_cache_")
        self.video = os.path.join(self.tmp, "sample.mp4")
        self.cache = os.path.join(self.tmp, "defect_cache.json")
        with open(self.video, "wb") as stream:
            stream.write(b"not a real video")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _report() -> IntegrityReport:
        return IntegrityReport(
            ok=False, message="有丢帧", source="index", duration=10.0,
            fps=30.0, frames=299, expect=300, missing=1, max_gap=0.1,
            defects=[Defect(2.0, 1, 0.1)])

    def test_second_scan_uses_persistent_cache(self):
        from unittest import mock

        with mock.patch("src.integrity._scan_index",
                        return_value=self._report()) as indexed, \
                mock.patch("src.integrity._scan_packets") as packets:
            first = scan_integrity(self.video, 10.0, 30.0, self.cache)
            second = scan_integrity(self.video, 10.0, 30.0, self.cache)
        self.assertEqual(indexed.call_count, 1)
        packets.assert_not_called()
        self.assertEqual(first.to_dict()["defects"], second.to_dict()["defects"])
        self.assertEqual(second.frames, 299)

    def test_file_change_invalidates_cache(self):
        from unittest import mock

        with mock.patch("src.integrity._scan_index",
                        return_value=self._report()) as indexed:
            scan_integrity(self.video, 10.0, 30.0, self.cache)
            with open(self.video, "ab") as stream:
                stream.write(b"changed")
            scan_integrity(self.video, 10.0, 30.0, self.cache)
        self.assertEqual(indexed.call_count, 2)

    def test_parameters_invalidate_cache(self):
        from unittest import mock

        with mock.patch("src.integrity._scan_index",
                        return_value=self._report()) as indexed:
            scan_integrity(self.video, 10.0, 30.0, self.cache)
            scan_integrity(self.video, 11.0, 30.0, self.cache)
            scan_integrity(self.video, 10.0, 25.0, self.cache)
        self.assertEqual(indexed.call_count, 3)

    def test_corrupt_cache_falls_back_and_is_replaced(self):
        from unittest import mock

        with open(self.cache, "w", encoding="utf-8") as stream:
            stream.write("{broken")
        with mock.patch("src.integrity._scan_index",
                        return_value=self._report()) as indexed:
            report = scan_integrity(self.video, 10.0, 30.0, self.cache)
        self.assertEqual(indexed.call_count, 1)
        self.assertEqual(report.frames, 299)
        import json
        with open(self.cache, "r", encoding="utf-8") as stream:
            data = json.load(stream)
        keys = list(data["entries"])
        self.assertEqual(len(keys), 1)
        self.assertIn(os.path.normcase(os.path.abspath(self.video)), keys[0])
        self.assertIn(str(os.path.getsize(self.video)), keys[0])
        self.assertIn("10.000000", keys[0])
        self.assertIn("30.000000", keys[0])


if __name__ == "__main__":
    unittest.main()
