"""媒体处理加速路径：批量抽帧、索引校验和端点快速命中。"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.clock import find_pts_for_epoch  # noqa: E402
from src.config import Settings  # noqa: E402
from src.extractor import _dense_filter, _gate_dense, extract_segment  # noqa: E402
from src.planner import Segment  # noqa: E402
import src.probe as probe_module  # noqa: E402
from src.probe import (count_packets, list_keyframes, probe_media,
                       verify_segment)  # noqa: E402
from src.worker import JobWorker  # noqa: E402

FPS = 30.0
DAY0 = dt.datetime(2026, 11, 9).timestamp()


class DenseExtractionTest(unittest.TestCase):
    def test_dense_filter_keeps_requested_second_axis(self):
        value = _dense_filter(1.0, None, 29.97)
        self.assertIn("setpts=N*1/TB", value)
        self.assertNotIn("FRAME_RATE", value)

    def test_time_sampling_uses_one_batch_decode_for_short_segment(self):
        seg = Segment(
            idx=1, start=10.0, end=50.0, target_start=10.0,
            target_end=50.0, frames=1200, ts_offset=1000.0, ts_end=1040.0)
        calls = []

        def dense(*_args, **_kwargs):
            calls.append("dense")
            return {"ok": False, "files": [], "pts": [], "error": "test fallback"}

        with tempfile.TemporaryDirectory() as folder, \
                mock.patch("src.extractor.extract_segment_dense", side_effect=dense), \
                mock.patch("src.extractor.grab_frame", return_value=(True, "")):
            result = extract_segment(
                "source.mp4", seg, folder, 1.0, fps=FPS, mode="time",
                dense_threshold=240, workers=1)

        self.assertEqual(calls, ["dense"])
        self.assertEqual(len(result), 40)
        self.assertIn("密集解码", result.timings)
        self.assertIn("密集校验", result.timings)
        self.assertIn("稀疏抽帧", result.timings)

    def test_only_last_dense_frame_is_replaced_when_gate_differs(self):
        seg = Segment(idx=1, start=10.0, end=14.0, target_start=10.0,
                      target_end=14.0, frames=120, ts_offset=0.0)
        with tempfile.TemporaryDirectory() as folder:
            files = []
            for i in range(4):
                path = os.path.join(folder, f"_dense_{i + 1:05d}.jpg")
                with open(path, "wb") as f:
                    f.write(b"dense")
                files.append(path)

            def make_ref(_source, _sec, path, *_args, **_kwargs):
                with open(path, "wb") as f:
                    f.write(b"ref")
                return True, ""

            diffs = iter([0.0, 0.0, 4.0])
            with mock.patch("src.extractor.grab_frame", side_effect=make_ref), \
                    mock.patch("src.extractor._pixel_diff",
                               side_effect=lambda *_a: next(diffs)):
                items, note = _gate_dense(
                    {"ok": True, "files": files, "pts": [0.0, 1.0, 2.0, 3.0]},
                    [1, 2, 3, 4], [0.0, 1.0, 2.0, 3.0], "source.mp4", seg,
                    folder, "frame", ".jpg", 4, None, 30.0, None)
        self.assertIsNotNone(items)
        self.assertIn("末帧", note)


class ProbeFastPathTest(unittest.TestCase):
    def test_media_cache_survives_process_cache_reset(self):
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, "source.mp4")
            with open(source, "wb") as f:
                f.write(b"video")
            payload = {
                "streams": [{
                    "codec_type": "video", "r_frame_rate": "30/1",
                    "avg_frame_rate": "30/1", "width": 1920,
                    "height": 1080, "codec_name": "h264",
                    "pix_fmt": "yuv420p", "time_base": "1/1000",
                    "nb_frames": "300", "duration": "10.0",
                }],
                "format": {"duration": "10.0", "size": "5",
                           "format_name": "mp4", "start_time": "0"},
            }
            with mock.patch.object(probe_module, "config_dir",
                                   return_value=folder), \
                    mock.patch.object(probe_module, "run_ffprobe",
                                      return_value=(0, json.dumps(payload), "")) as ffprobe, \
                    mock.patch.object(probe_module, "list_keyframe_times",
                                      return_value=[0.0, 2.0]) as key_probe:
                first = probe_media(source)
                probe_module._MEDIA_CACHE.clear()
                probe_module._DISK_CACHE = None
                second = probe_media(source)
                first_keys = list_keyframes(source, 30.0)
                probe_module._DISK_CACHE = None
                second_keys = list_keyframes(source, 30.0)
            self.assertEqual(first.duration, second.duration)
            self.assertEqual(first_keys, second_keys)
            ffprobe.assert_called_once()
            key_probe.assert_called_once()

    def test_count_packets_uses_mp4_stts_without_full_ffprobe(self):
        with mock.patch("src.probe.read_track_index",
                        return_value=SimpleNamespace(samples=1234)), \
                mock.patch("src.probe.run_ffprobe") as ffprobe:
            self.assertEqual(count_packets("video.mp4"), 1234)
        ffprobe.assert_not_called()

    def test_relative_pts_check_skips_packet_scan(self):
        info = SimpleNamespace(duration=10.0, start_time=0.0)
        with mock.patch("src.probe.probe_media", return_value=info), \
                mock.patch("src.probe.count_packets", return_value=300), \
                mock.patch("src.probe.first_last_pts") as first_last:
            result = verify_segment("segment.mp4", 0.0, 10.0, FPS,
                                    absolute_ts=False)
        first_last.assert_not_called()
        self.assertTrue(result["ok"])
        self.assertEqual(result["packets"], 300)

    def test_absolute_pts_uses_probe_start_time_without_packet_scan(self):
        info = SimpleNamespace(duration=10.0, start_time=100.0)
        with mock.patch("src.probe.probe_media", return_value=info), \
                mock.patch("src.probe.count_packets", return_value=300), \
                mock.patch("src.probe.first_last_pts",
                           return_value=(100.0, 109.9)) as first_last:
            result = verify_segment("segment.mp4", 100.0, 10.0, FPS,
                                    absolute_ts=True)
        first_last.assert_not_called()
        self.assertTrue(result["ok"])
        self.assertEqual(result["first_pts"], 100.0)


class EndpointFastPathTest(unittest.TestCase):
    def test_quick_range_check_rejects_range_outside_all_sources(self):
        worker = JobWorker(["source.mp4"], Settings(), r"C:\out")
        info = SimpleNamespace(duration=600.0, fps_float=25.0)
        anchor = SimpleNamespace(
            ok=True, osd_text_at=lambda _seconds: "2026-11-10 00:00:00")
        with mock.patch("src.worker.probe_media", return_value=info), \
                mock.patch("src.worker.read_clock", return_value=anchor), \
                mock.patch("src.worker.clock_ranges_to_pts",
                           return_value=([], [], 0.0, [])):
            self.assertFalse(worker._quick_range_check(
                [{"ranges": "00:00:00-00:00:10", "no": 1}]))

    def test_endpoint_cache_reuses_same_source_and_target(self):
        worker = JobWorker([], Settings(), r"C:\out")
        with mock.patch("src.worker.find_pts_for_epoch",
                        return_value=123.25) as probe:
            first = worker._find_cached_endpoint(
                r"C:\source.mp4", 100.0, 99.0, 600.0, 25.0)
            second = worker._find_cached_endpoint(
                r"C:\source.mp4", 100.0, 99.5, 600.0, 25.0)
        self.assertEqual(first, 123.25)
        self.assertEqual(second, 123.25)
        probe.assert_called_once()

    def test_slow_endpoint_does_not_block_other_keys_and_shares_same_request(self):
        worker = JobWorker([], Settings(), r"C:\out")
        entered = threading.Event()
        release = threading.Event()

        def find(_path, target, *_args, **_kwargs):
            if target == 100.0:
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("测试未放行端点")
            return target + 0.25

        def locate(target):
            return worker._find_cached_endpoint(
                r"C:\source.mp4", target, 90.0, 600.0, 25.0)

        with mock.patch("src.worker.find_pts_for_epoch", side_effect=find) as probe, \
                ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(locate, 100.0)
            try:
                self.assertTrue(entered.wait(1))
                same = pool.submit(locate, 100.0)
                other = pool.submit(locate, 200.0)
                self.assertEqual(other.result(timeout=1), 200.25)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=1), 100.25)
            self.assertEqual(same.result(timeout=1), 100.25)
        self.assertEqual(probe.call_count, 2)

    def test_batch_endpoint_warmup_prepares_only_first_master(self):
        worker = JobWorker(["master.mp4", "left.mp4"], Settings(), r"C:\out")
        info = SimpleNamespace(duration=600.0, fps_float=25.0)
        anchor = SimpleNamespace(ok=True)
        worker._source_media = mock.Mock(return_value=(info, [], {}, {}))
        worker._clock_for = mock.Mock(return_value=(anchor, False))
        worker._probe_for = mock.Mock(return_value=object())
        worker._find_cached_endpoint = mock.Mock(return_value=10.0)
        with mock.patch(
                "src.worker.clock_ranges_to_pts",
                return_value=([(10.0, 20.0)], [], 1_700_000_000.0,
                              [(100.0, 110.0)])):
            worker._warm_batch_endpoints([
                {"ranges": "00:01:40-00:01:50", "master": "master.mp4"},
                {"ranges": "00:01:40-00:01:50", "master": "left.mp4"},
            ])
            worker._join_endpoint_warm()
        self.assertEqual(worker._find_cached_endpoint.call_count, 2)
        self.assertEqual(
            [call.args[0] for call in worker._source_media.call_args_list],
            ["master.mp4"])

    def test_next_master_is_prefetched_while_followers_run(self):
        worker = JobWorker(["master.mp4"], Settings(), r"C:\out")
        info = SimpleNamespace(duration=600.0, fps_float=25.0)
        anchor = SimpleNamespace(ok=True)
        worker._source_media = mock.Mock(return_value=(info, [], {}, {}))
        worker._clock_for = mock.Mock(return_value=(anchor, False))
        worker._probe_for = mock.Mock(return_value=object())
        worker._find_cached_endpoint = mock.Mock(return_value=10.0)
        jobs = [
            {"ranges": "00:01:40-00:01:50", "master": "master.mp4"},
            {"ranges": "00:02:00-00:02:10", "master": "master.mp4"},
        ]

        def mapped(pairs, *_args, **_kwargs):
            begin, end = pairs[0]
            return [(begin, end)], [], 1_700_000_000.0, [(begin, end)]

        with mock.patch("src.worker.clock_ranges_to_pts", side_effect=mapped):
            worker._warm_batch_endpoints(jobs)
            self.assertEqual(worker._find_cached_endpoint.call_count, 2)
            worker._start_next_master_prefetch(jobs[1])
            worker._join_endpoint_warm()
        self.assertEqual(worker._find_cached_endpoint.call_count, 4)
        self.assertIs(worker._warm_next_job, jobs[1])

    def test_guess_on_first_frame_of_target_second_returns_after_two_probes(self):
        calls = []
        frame = 1.0 / FPS

        def probe(pts):
            real = round(pts / frame) * frame
            calls.append(real)
            return real, float(int(DAY0 + real))

        got = find_pts_for_epoch(
            "", DAY0 + 10.0, 10.0, 60.0, FPS, probe=probe)

        self.assertAlmostEqual(got, 10.0, places=6)
        self.assertEqual(len(calls), 2)

    def test_guess_one_frame_early_returns_next_frame(self):
        calls = []
        frame = 1.0 / FPS

        def probe(pts):
            real = round(pts / frame) * frame
            calls.append(real)
            return real, float(int(DAY0 + real))

        got = find_pts_for_epoch(
            "", DAY0 + 10.0, 10.0 - frame, 60.0, FPS, probe=probe)

        self.assertAlmostEqual(got, 10.0, places=6)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
