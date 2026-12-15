"""切段 / 抽帧流水线。

以前是「全部段切完 → 再逐段抽帧」的两段式，总耗时是两者相加。改成流水线后，
第一段切完就该开始抽帧，不必等最后一段。这里锁死三件事：

1. 抽帧确实在切段还没全部结束时就开始（真重叠，不是假的）；
2. 段按段号顺序抽帧 —— 图片序号是「读目录现有最大号 +1」，乱序会撞号；
3. 看门狗判定的卡死（-3 / -4）会重试一次，第二次还不行才判失败。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt                                     # noqa: E402
from PyQt6.QtWidgets import QApplication                       # noqa: E402

from src.config import Settings                                 # noqa: E402
from src.manifest import SegmentRow                             # noqa: E402
from src.probe import MediaInfo
from src.planner import PlanStats, Segment                      # noqa: E402
from src.phase_policy import detect_phase_profile                # noqa: E402
from src.proc_guard import GATE, encode_threads, limit, set_limit      # noqa: E402
from src.worker import EncodeAhead, JobWorker, OsdUnreadableError             # noqa: E402

_app = QApplication.instance() or QApplication([])

LEFT = r"E:\哨兵\008左.mp4"


def _seg(idx: int) -> Segment:
    return Segment(idx=idx, start=float(idx), end=float(idx) + 1.0,
                   target_start=float(idx), frames=30, ts_offset=64990.0 + idx)


def _row(idx: int, job_dir: str) -> SegmentRow:
    return SegmentRow(plan_id="p", source_file="008左.mp4", seg_index=idx,
                      duration=1.0, frames=30, rel_path=f"seg{idx:04d}.mp4")


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pipe_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # 其他测试可能改过全局并发策略，这里先恢复，避免相互影响。
        self.addCleanup(GATE.set_policy_limit, None)
        self.addCleanup(GATE.set_foreground_reserve, False)
        GATE.set_policy_limit(None)
        GATE.set_foreground_reserve(False)
        self.settings = Settings()
        self.settings.concurrency = 4
        self.settings.verify_after = False
        self.source = os.path.join(self.tmp, "008左.mp4")
        with open(self.source, "wb") as f:
            f.write(b"video")
        self.w = JobWorker([self.source], self.settings, self.tmp,
                           task="both", batch_dir=self.tmp)
        self.w._phase_profile = detect_phase_profile(
            encoder="cpu", io_bound=False, source_paths=[self.source],
            output_paths=[self.tmp])
        self.w._task_name = "靠近"
        self.w._cam_name = "靠近_左"
        self.logs: list[str] = []
        # 直连：测试里没有事件循环，排队投递的信号收不到
        self.w.log_signal.connect(lambda lv, m: self.logs.append(f"[{lv}] {m}"),
                                  Qt.ConnectionType.DirectConnection)

    def _ahead_fixture(self):
        os.makedirs(os.path.join(self.tmp, "_记录"), exist_ok=True)
        self.settings.hardware_encoder = "h264_nvenc"
        info = SimpleNamespace(path=self.source, fps=Fraction(30), fps_float=30.0, has_audio=False)
        job = {"master": self.source, "ranges": "00:00:01-00:00:02"}
        ahead = EncodeAhead(self.tmp, [self.source], job)
        self.addCleanup(ahead.cancel)
        return ahead, info, job

    def test_next_plan_checks_four_views_and_reserves_capacity(self):
        ahead, info, job = self._ahead_fixture()
        w = self.w
        w.files = [self.source, "右.mp4", "前.mp4", "后.mp4"]
        w.ahead_out = EncodeAhead(self.tmp, w.files, job)
        self.addCleanup(w.ahead_out.cancel)
        w.settings.precision_mode = "encode"
        w.settings.extract_frames = False
        w._runtime_concurrency = 4
        w._master = {"tag": "当前"}
        def media(path):
            return MediaInfo(path, 60.0, 0.0, Fraction(30), 1920, 1536, "h264", "",
                             "yuv420p", Fraction(1, 90000), 1800, 0, False, "mp4", 1000), [], {}, {}
        with mock.patch.object(w, "_source_media", side_effect=media), mock.patch.object(
                w, "_resolve_clock", return_value=(mock.Mock(ok=True), "encode")), mock.patch(
                "src.worker.clock_ranges_to_pts", return_value=([(1, 2)], [], 0, [(1, 2)])), mock.patch.object(
                w, "_land_ranges", return_value=([(1, 2)], 0, [(1, 2)])), mock.patch.object(
                w, "_follow_master", return_value=([_seg(1)],)) as follow, mock.patch(
                "src.worker.read_join_gaps", return_value=[]), mock.patch("src.worker.free_gb", return_value=99), mock.patch(
                "src.worker.GATE", heavy_capacity=4, gpu_sessions=4):
            w._prepare_next_encode(job)
        self.assertEqual(follow.call_count, 3)
        self.assertEqual(w._master, {"tag": "当前"})
        self.assertEqual(len(w.ahead_out.plans), 2)
        self.assertFalse(w.ahead_out.entries)

    def test_cancel_inflight_ahead_cleans_private_file(self):
        ahead, info, job = self._ahead_fixture()
        started = threading.Event()
        def early(args, cancel, **kwargs):
            with open(args[-1], "wb") as f:
                f.write(b"partial")
            started.set()
            cancel.wait(2)
            return -2, ""
        with mock.patch("src.worker.run_ffmpeg", early):
            ahead.offer(finished=0)
            ahead.offer(plans=[(info, _seg(1), "mp4", self.settings)])
            future, path, _ = next(iter(ahead.entries.values()))
            self.assertTrue(started.wait(2))
            ahead.cancel()
            self.assertFalse(future.result(timeout=3))
            for _ in range(100):
                if not os.path.exists(path):
                    break
                time.sleep(0.01)
            self.assertFalse(os.path.exists(path))

    def test_ahead_waits_for_encode_then_overlaps_extraction(self):
        ahead, info, job = self._ahead_fixture()
        seg = _seg(1)
        self.w.ahead_out = ahead
        ahead.offer(plans=[(info, seg, "mp4", self.settings)])
        self.assertFalse(ahead.entries)
        started, release = threading.Event(), threading.Event()
        def early(args, **kwargs):
            started.set()
            release.wait(3)
            with open(args[-1], "wb") as f:
                f.write(b"next")
            return 0, ""
        def encode(info, seg, path, *args, **kwargs):
            with open(path, "wb") as f:
                f.write(b"current")
            return 0, ""
        def extract(*args, **kwargs):
            self.assertTrue(started.wait(2))
            release.set()
        out = os.path.join(self.tmp, "current.mp4")
        row = _row(1, self.tmp)
        with mock.patch("src.worker.run_ffmpeg", early), mock.patch(
                "src.worker.run_segment", encode), mock.patch.object(self.w, "_extract_one", extract):
            self.w._run_pipeline(0, info, [row], [(seg, out, "current.mp4", row)],
                                 {1: seg}, self.tmp, "encode", self.tmp,
                                 os.path.join(self.tmp, "img"), self.tmp, self.tmp, True)
        self.assertTrue(release.is_set())
        self.assertTrue(ahead.matches(self.tmp, [self.source], job))
        self.assertFalse(ahead.matches(self.tmp, [self.source], dict(job, ranges="other")))
        self.w.ahead_in, self.w.ahead_out = ahead, None
        target = os.path.join(self.tmp, "next.mp4")
        row = _row(1, self.tmp)
        with mock.patch("src.worker.run_segment") as again:
            self.w._run_pipeline(0, info, [row], [(seg, target, "next.mp4", row)],
                                 {1: seg}, self.tmp, "encode", self.tmp,
                                 os.path.join(self.tmp, "img"), self.tmp, self.tmp, False)
            again.assert_not_called()
        self.assertEqual(row.status, "done")
        with open(target, "rb") as f:
            self.assertEqual(f.read(), b"next")
        self.assertEqual(os.listdir(os.path.join(self.tmp, "_记录")), [])

    def test_ahead_rejects_changed_settings_source_and_cancel(self):
        ahead, info, job = self._ahead_fixture()
        seg = _seg(1)
        def early(args, **kwargs):
            with open(args[-1], "wb") as f:
                f.write(b"next")
            return 0, ""
        with mock.patch("src.worker.run_ffmpeg", early):
            ahead.offer(finished=0)
            ahead.offer(plans=[(info, seg, "mp4", self.settings)])
            future, path, _ = next(iter(ahead.entries.values()))
            self.assertTrue(future.result(timeout=3))
        target = os.path.join(self.tmp, "test.mp4")
        self.settings.encoder_profiles["h264_nvenc"]["preset"] = "p5"
        self.assertFalse(ahead.claim(info, seg, "mp4", self.settings, target, mock.Mock()))
        self.settings.encoder_profiles["h264_nvenc"]["preset"] = "p6"
        with open(self.source, "ab") as f:
            f.write(b"changed")
        self.assertFalse(ahead.claim(info, seg, "mp4", self.settings, target, mock.Mock()))
        ahead.cancel()
        self.assertFalse(os.path.exists(path))
        self.assertFalse(os.path.exists(target))
        self.assertFalse(ahead.matches(self.tmp, [self.source], job))

    def test_priority_waits_for_all_started_segments_and_blocks_refill(self):
        w = self.w
        running = threading.Barrier(5)
        release = [threading.Event() for _ in range(4)]
        fifth = threading.Event()

        def run(index):
            with w._output_participant() as allowed:
                if allowed and index < 4:
                    running.wait(5)
                    release[index].wait(5)
                elif allowed:
                    fifth.set()

        with ThreadPoolExecutor(max_workers=4) as pool:
            tasks = [pool.submit(run, i) for i in range(5)]
            try:
                running.wait(5)
                w.scan_priority_hold.set()
                for i in range(3):
                    release[i].set()
                    tasks[i].result(2)
                self.assertFalse(w.scan_priority_waiting.is_set())
                release[3].set()
                self.assertTrue(w.scan_priority_waiting.wait(2))
                self.assertFalse(fifth.is_set())
            finally:
                w.scan_priority_hold.clear()
                for event in release:
                    event.set()
            tasks[4].result(2)
            self.assertTrue(fifth.is_set())
            self.assertFalse(w.scan_priority_waiting.is_set())

    def test_priority_resumes_inside_one_file_without_repeating_a_cut(self):
        segs = [_seg(i) for i in range(1, 5)]
        rows = [_row(i, self.tmp) for i in range(1, 5)]
        pending = [(s, os.path.join(self.tmp, r.rel_path), r.rel_path, r)
                   for s, r in zip(segs, rows)]
        calls = []
        w = self.w
        w._runtime_concurrency = 1
        def cut(info, seg, path, *args, **kwargs):
            calls.append(seg.idx)
            if seg.idx == 1:
                w.scan_priority_hold.set()
            with open(path, "wb") as out:
                out.write(b"x")
            return 0, ""

        def run():
            with w._output_participant():
                w._run_pipeline(0, SimpleNamespace(fps_float=30.0), rows, pending,
                                {s.idx: s for s in segs}, self.tmp, "copy", self.tmp,
                                self.tmp, self.tmp, self.tmp, False)

        with mock.patch("src.worker.run_segment", cut), ThreadPoolExecutor(1) as pool:
            task = pool.submit(run)
            try:
                self.assertTrue(w.scan_priority_waiting.wait(3))
                self.assertEqual(calls, [1])
            finally:
                w.scan_priority_hold.clear()
            task.result(5)
            self.assertEqual(calls, [1, 2, 3, 4])

    def test_frames_start_before_last_segment_finishes(self):
        """第 1 段的抽帧必须早于最后一段切完 —— 这就是「分流」的意义。"""
        n = 6
        segs = [_seg(i) for i in range(1, n + 1)]
        rows = [_row(i, self.tmp) for i in range(1, n + 1)]
        pending = [(s, os.path.join(self.tmp, f"seg{s.idx:04d}.mp4"),
                    f"seg{s.idx:04d}.mp4", r)
                   for s, r in zip(segs, rows)]
        events: list[tuple[str, int, float]] = []
        lock = threading.Lock()

        def _fake_seg(info, seg, out_path, ext, settings, **kw):
            with lock:
                events.append(("cut_start", seg.idx, time.monotonic()))
            time.sleep(0.05)                       # 模拟搬运耗时
            with open(out_path, "wb") as f:        # 让文件真的存在
                f.write(b"x")
            with lock:
                events.append(("cut_end", seg.idx, time.monotonic()))
            return 0, ""

        def _fake_extract(row, info, seg, r, *a, **kw):
            with lock:
                events.append(("frames", seg.idx, time.monotonic()))
            r.frames_extracted = 30

        with mock.patch("src.worker.run_segment", _fake_seg), \
                mock.patch.object(self.w, "_extract_one", _fake_extract):
            self.w._run_pipeline(0, SimpleNamespace(fps_float=30.0), rows, pending,
                                 {s.idx: s for s in segs}, self.tmp, "copy",
                                 self.tmp, os.path.join(self.tmp, "img"),
                                 self.tmp, self.tmp, True)

        cut_ends = [t for kind, _, t in events if kind == "cut_end"]
        frame_starts = [(idx, t) for kind, idx, t in events if kind == "frames"]
        self.assertEqual(len(cut_ends), n, "每一段都该切一次")
        self.assertEqual(len(frame_starts), n, "每一段都该抽一次")
        self.assertLess(min(t for _, t in frame_starts), max(cut_ends),
                        "抽帧没有和切段重叠，还是两段式")

    def test_segment_progress_emits_phase_heartbeat(self):
        """长段编码期间必须持续发心跳，不能等整段完成才通知界面。"""
        seg, row = _seg(1), _row(1, self.tmp)
        out = os.path.join(self.tmp, "seg0001.mp4")
        heartbeats: list[float] = []
        fractions = []
        self.w.camera_progress.connect(
            lambda job, camera, encoded, frames: fractions.append(encoded),
            Qt.ConnectionType.DirectConnection)
        self.w.segment_activity.connect(
            lambda: heartbeats.append(time.monotonic()),
            Qt.ConnectionType.DirectConnection)

        def _fake_seg(info, sg, out_path, ext, settings, **kwargs):
            progress = kwargs.get("on_progress")
            self.assertIsNotNone(progress)
            progress(0.5)
            with open(out_path, "wb") as f:
                f.write(b"x")
            return 0, ""

        with mock.patch("src.worker.run_segment", _fake_seg):
            self.w._run_pipeline(
                0, SimpleNamespace(fps_float=30.0), [row],
                [(seg, out, "seg0001.mp4", row)], {1: seg},
                self.tmp, "copy", self.tmp, os.path.join(self.tmp, "img"),
                self.tmp, self.tmp, False)

        self.assertEqual(len(heartbeats), 1)
        self.assertEqual(fractions, [0.0, 0.5, 1.0])
        self.assertEqual(row.status, "done")

    def test_detail_settings_take_effect_at_next_task_boundary(self):
        self.w.queue_detail_settings({"hardware_encoder": "h264_nvenc", "keep_pts": True})
        self.assertFalse(self.w.settings.keep_pts)
        self.assertTrue(self.w._take_detail_settings())
        self.assertTrue(self.w.settings.keep_pts)
        self.assertEqual(self.w.settings.hardware_encoder, "h264_nvenc")
        self.assertFalse(self.w._take_detail_settings())

    def test_dense_extraction_prefers_verified_segment_source(self):
        seg, row = _seg(1), _row(1, self.tmp)
        row.status = "done"
        seg_path = os.path.join(self.tmp, row.rel_path)
        with open(seg_path, "wb") as f:
            f.write(b"segment")
        frames_dir = os.path.join(self.tmp, "images")
        os.makedirs(frames_dir)
        image = os.path.join(frames_dir, "frame_0001.jpg")
        with open(image, "wb") as f:
            f.write(b"image")
        calls = []

        class Result:
            timings = {"密集解码": 1.0}
            failures = []
            rescued = []
            strategy = "dense"
            items = [(image, 0.0)]

            def __len__(self):
                return 1

        def fake_extract(*_args, **kwargs):
            calls.append(kwargs["segment_source"])
            return Result()

        self.settings.dense_frames_from_segment = True
        info = SimpleNamespace(path=self.source, width=1920, height=1080,
                               fps_float=30.0)
        with mock.patch("src.worker.extract_segment", fake_extract):
            self.w._extract_one(
                0, info, seg, row, frames_dir, self.tmp, self.tmp,
                self.tmp, force=True)
        self.assertEqual(calls, [seg_path])
        self.assertTrue(any("抽帧来源：分段视频优先" in m for m in self.logs))

    def test_single_frame_source_switch_keeps_original_timing_and_filename(self):
        seg, row = _seg(2), _row(2, self.tmp)
        row.status = "done"
        seg_path = os.path.join(self.tmp, row.rel_path)
        with open(seg_path, "wb") as f:
            f.write(b"segment")
        frames_dir = os.path.join(self.tmp, "images")
        info = SimpleNamespace(path=self.source, width=1920, height=1080,
                               fps_float=30.0)
        calls = []

        def grab(source, seconds, filename, *_args, **_kwargs):
            calls.append((source, seconds))
            if source == seg_path:
                return False, "模拟分段抽帧失败"
            with open(filename, "wb") as f:
                f.write(b"image")
            return True, ""

        with mock.patch("src.extractor.grab_frame", grab):
            self.settings.combined_frames_from_segment = False
            self.settings.dense_frames_from_segment = True
            self.w._extract_one(0, info, seg, row, frames_dir, self.tmp)
            self.assertEqual(calls, [(self.source, seg.start)])
            names = os.listdir(frames_dir)
            self.assertEqual(len(names), 1)
            calls.clear()
            self.w.task = "frames"
            self.w._extract_one(0, info, seg, row, frames_dir, self.tmp)
            self.assertEqual(calls, [(seg_path, 0.0), (self.source, seg.start)])
            self.assertEqual(os.listdir(frames_dir), names)

    def test_following_cameras_run_in_parallel_after_master(self):
        """主镜头先处理，其余三路对应镜头随后并行，峰值不超过总额度。"""
        paths = [os.path.join(self.tmp, name) for name in (
            "096前.mp4", "096左.mp4", "096右.mp4", "096后.mp4")]
        order = list(enumerate(paths))
        lock = threading.Lock()
        active = 0
        peak = 0
        hints: list[int] = []
        events: list[tuple[str, str]] = []

        def fake_process(_row, path, **_kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                hints.append(self.w._thread_budget_hint)
                events.append(("start", path))
            time.sleep(0.12)
            with lock:
                events.append(("end", path))
                active -= 1
            return True

        with mock.patch.object(self.w, "_apply_dynamic_load"), \
                mock.patch.object(self.w, "_process_file", side_effect=fake_process):
            result = self.w._process_camera_files(
                order, job_dir=self.tmp, ranges_text="", master=paths[0],
                lens_master=paths[0], cpu=12, base_limit=4, total=4,
                done_start=0,
                on_followers_started=lambda: events.append(("prefetch", "")))

        self.assertEqual(result["ok"], 4)
        self.assertEqual(result["fail"], 0)
        self.assertEqual(result["done"], 4)
        self.assertEqual(peak, 3)
        profile = self.w._phase_profile
        self.assertEqual(
            hints,
            [profile.follower_encoder_threads] * 4)
        master_end = events.index(("end", paths[0]))
        follower_starts = [events.index(("start", path)) for path in paths[1:]]
        self.assertTrue(all(index > master_end for index in follower_starts))
        prefetch_index = events.index(("prefetch", ""))
        self.assertGreater(prefetch_index, master_end)
        self.assertLess(prefetch_index, min(follower_starts))

    def test_followers_start_after_master_planning_before_master_finishes(self):
        paths = [os.path.join(self.tmp, name) for name in (
            "096前.mp4", "096左.mp4", "096右.mp4", "096后.mp4")]
        events = []
        lock = threading.Lock()

        def fake_process(_row, path, **_kwargs):
            is_master = path == paths[0]
            with lock:
                events.append(("start", os.path.basename(path)))
            if is_master:
                self.w._master = {"fps": Fraction(30), "ranges": [(0.0, 1.0)],
                                  "frames": [30], "pairs": [(0.0, 1.0)],
                                  "sample_spans": [1.0], "day0": 0.0}
                self.w._master_plan_ready.set()
                time.sleep(0.25)
            else:
                time.sleep(0.05)
            with lock:
                events.append(("end", os.path.basename(path)))
            return True

        with mock.patch.object(self.w, "_apply_dynamic_load"), \
                mock.patch.object(self.w, "_process_file", side_effect=fake_process):
            self.w._process_camera_files(
                list(enumerate(paths)), job_dir=self.tmp, ranges_text="",
                master=paths[0], lens_master=paths[0],
                cpu=12, base_limit=4, total=4, done_start=0)

        master_end = events.index(("end", "096前.mp4"))
        follower_starts = [
            events.index(("start", os.path.basename(path)))
            for path in paths[1:]]
        self.assertTrue(all(index < master_end for index in follower_starts))

    def test_worker_announces_each_task_row(self):
        """任务分别报告失败、完成和停止，后续未启动的任务不发结果。"""
        self.w.jobs = [
            {"ranges": "00:00:00-00:00:10", "master": "", "no": 1},
            {"ranges": "00:00:20-00:00:30", "master": "", "no": 2},
            {"ranges": "00:00:30-00:00:40", "master": "", "no": 3},
            {"ranges": "00:00:40-00:00:50", "master": "", "no": 4},
        ]
        events: list[tuple[int, int]] = []
        results: list[tuple[int, str]] = []
        self.w.task_started.connect(
            lambda row, total: events.append((row, total)),
            Qt.ConnectionType.DirectConnection)
        self.w.task_finished.connect(
            lambda row, result: results.append((row, result)),
            Qt.ConnectionType.DirectConnection)
        def process_file(*_args, **_kwargs):
            if len(events) == 3:
                self.w._cancel.set()
            return len(events) == 2

        with mock.patch.object(self.w, "_process_file", side_effect=process_file), \
                mock.patch.object(self.w, "_write_mapping"), \
                mock.patch("src.worker.probe_media",
                           return_value=SimpleNamespace(
                               duration=60.0, fps_float=30.0)), \
                mock.patch("src.worker.load_cached_clock", return_value=None):
            self.w.run()
        self.assertEqual(events, [(0, 4), (1, 4), (2, 4)])
        self.assertEqual(results, [(0, "failed"), (1, "completed"), (2, "stopped")])

    def test_mapping_is_written_once_after_batch(self):
        self.w.jobs = [
            {"ranges": "00:00:00-00:00:10", "master": "", "no": 1},
            {"ranges": "00:00:20-00:00:30", "master": "", "no": 2},
        ]
        with mock.patch.object(self.w, "_process_file", return_value=True), \
                mock.patch.object(self.w, "_write_mapping") as mapping, \
                mock.patch("src.worker.probe_media",
                           return_value=SimpleNamespace(
                               duration=60.0, fps_float=30.0)), \
                mock.patch("src.worker.load_cached_clock", return_value=None):
            self.w.run()
        mapping.assert_called_once_with(self.tmp)

    def test_frames_follow_segment_order(self):
        """已有旧图、没有预留表时，乱序切完也要按段号续排。"""
        os.makedirs(os.path.join(self.tmp, "img"))
        with open(os.path.join(self.tmp, "img", "existing.jpg"), "wb") as image:
            image.write(b"old")
        n = 5
        segs = [_seg(i) for i in range(1, n + 1)]
        rows = [_row(i, self.tmp) for i in range(1, n + 1)]
        # 故意让后面的段先切完，验证消费者仍然按段号取
        pending = [(s, os.path.join(self.tmp, f"seg{s.idx:04d}.mp4"),
                    f"seg{s.idx:04d}.mp4", r)
                   for s, r in zip(segs, rows)]
        order: list[int] = []
        lock = threading.Lock()

        def _fake_seg(info, seg, out_path, ext, settings, **kw):
            time.sleep(0.01 * (n - seg.idx))       # 段号越大切得越快
            with open(out_path, "wb") as f:
                f.write(b"x")
            return 0, ""

        def _fake_extract(row, info, seg, r, *a, **kw):
            with lock:
                order.append(seg.idx)
            r.frames_extracted = 30

        with mock.patch("src.worker.run_segment", _fake_seg), \
                mock.patch.object(self.w, "_extract_one", _fake_extract):
            self.w._run_pipeline(0, SimpleNamespace(fps_float=30.0), rows, pending,
                                 {s.idx: s for s in segs}, self.tmp, "copy",
                                 self.tmp, os.path.join(self.tmp, "img"),
                                 self.tmp, self.tmp, True)

        self.assertEqual(order, list(range(1, n + 1)))

    def test_short_segment_extracts_before_long_with_reserved_numbers(self):
        segs = [_seg(1), _seg(2)]
        rows = [_row(i, self.tmp) for i in (1, 2)]
        pending = [(s, os.path.join(self.tmp, r.rel_path), r.rel_path, r)
                   for s, r in zip(segs, rows)]
        done = threading.Event()
        extracted = []
        def cut(info, seg, path, *args, **kwargs):
            if seg.idx == 1:
                done.wait(3)
            with open(path, "wb") as f:
                f.write(b"x")
            return 0, ""
        def extract(row, info, seg, r, *args):
            extracted.append((seg.idx, self.w._file_state.reserved_start))
            r.frames_extracted = 1
            done.set()
        self.settings.skip_first_frame = False
        self.settings.frame_interval = 1.0
        with mock.patch("src.worker.run_segment", cut), \
                mock.patch.object(self.w, "_extract_one", extract):
            self.w._run_pipeline(0, SimpleNamespace(fps_float=30.0), rows, pending,
                                 {s.idx:s for s in segs}, self.tmp, "copy", self.tmp,
                                 self.tmp, self.tmp, self.tmp, True)
        self.assertEqual(extracted, [(2, 1), (1, 0)])
        self.assertEqual([r.seg_index for r in rows], [1, 2])

    def test_more_segments_than_window(self):
        """段数多于在途窗口时不能死等：提交窗口必须边消费边补。

        真踩过的坑：inflight 只增不减，凑满窗口后再也不提交，第 9 段永远
        等不到，主线程就卡死在那一段上。
        """
        n = 20
        segs = [_seg(i) for i in range(1, n + 1)]
        rows = [_row(i, self.tmp) for i in range(1, n + 1)]
        pending = [(s, os.path.join(self.tmp, f"seg{s.idx:04d}.mp4"),
                    f"seg{s.idx:04d}.mp4", r)
                   for s, r in zip(segs, rows)]
        done: list[int] = []
        lock = threading.Lock()

        def _fake_seg(info, seg, out_path, ext, settings, **kw):
            with open(out_path, "wb") as f:
                f.write(b"x")
            return 0, ""

        def _fake_extract(row, info, seg, r, *a, **kw):
            with lock:
                done.append(seg.idx)
            r.frames_extracted = 30

        with mock.patch("src.worker.run_segment", _fake_seg), \
                mock.patch.object(self.w, "_extract_one", _fake_extract):
            self.w._run_pipeline(0, SimpleNamespace(fps_float=30.0), rows, pending,
                                 {s.idx: s for s in segs}, self.tmp, "copy",
                                 self.tmp, os.path.join(self.tmp, "img"),
                                 self.tmp, self.tmp, True)

        self.assertEqual(sorted(done), list(range(1, n + 1)), "流水线没能把所有段跑完")

    def test_encoded_pipeline_uses_phase_workers_without_disk_recheck(self):
        self.w._low_spec = False
        self.w._cpu_count = 12
        self.w._base_limit = 4
        self.addCleanup(set_limit, limit())
        expected_workers = self.w._phase_profile.segment_workers
        for expected_workers in (expected_workers,):
            with self.subTest(expected_workers=expected_workers):
                set_limit(4)
                segs = [_seg(i) for i in range(1, 9)]
                rows = [_row(s.idx, self.tmp) for s in segs]
                pending = [(s, os.path.join(self.tmp, r.rel_path), r.rel_path, r)
                           for s, r in zip(segs, rows)]
                consumed = []
                budgets = []
                pool = ThreadPoolExecutor(max_workers=expected_workers)

                def fake_cut(_info, _seg, out_path, *_args, **_kwargs):
                    budgets.append((GATE.heavy_capacity, encode_threads(8)))
                    with open(out_path, "wb") as f:
                        f.write(b"segment")
                    return 0, ""

                def fake_extract(_row, _info, seg, r, *_args, **_kwargs):
                    self.assertLessEqual(submit.call_count - len(consumed), expected_workers + 1)
                    consumed.append(seg.idx)
                    r.frames_extracted = 30

                with mock.patch("src.worker._available_memory_gb", return_value=8.0), \
                        mock.patch("src.worker.ThreadPoolExecutor", return_value=pool) as executor, \
                        mock.patch.object(pool, "submit", wraps=pool.submit) as submit, \
                        mock.patch("src.worker.run_segment", side_effect=fake_cut), \
                        mock.patch.object(self.w, "_extract_one", side_effect=fake_extract):
                    self.w._run_pipeline(
                        0, SimpleNamespace(path=self.source, fps_float=30.0),
                        rows, list(reversed(pending)), {s.idx: s for s in segs},
                        self.tmp, "encode", self.tmp, self.tmp, self.tmp, self.tmp, True)
                executor.assert_called_once_with(max_workers=4)
                self.assertEqual(sorted(consumed), list(range(1, 9)))
                self.assertEqual(
                    set(budgets),
                    {(self.w._phase_profile.segment_workers,
                      self.w._phase_profile.follower_encoder_threads)})

    def test_unrecorded_segment_target_is_overwritten_on_reshoot(self):
        """登记里没有的同名旧输出按重拍覆盖：不再中止，旧照片和旧索引一并清除。"""
        self.settings.segment_mode = "ranges"
        self.settings.time_base = "pts"
        info = SimpleNamespace(duration=10.0, width=320, height=180, fps=Fraction(30),
                               fps_float=30.0)
        ctx = self.w._camera_dirs(self.source, self.tmp)
        target = os.path.join(ctx["video"], "靠近_段0002.mp4")
        os.makedirs(ctx["video"], exist_ok=True)
        os.makedirs(ctx["image"], exist_ok=True)
        with open(target, "wb") as f:
            f.write(b"existing video")
        stale = [os.path.join(ctx["image"], n) for n in ("靠近_段0002_0001.jpg", "_index.csv")]
        for path in stale:
            with open(path, "wb") as f:
                f.write(b"stale")
        with mock.patch.object(self.w, "_source_media", return_value=(info, [], {}, {})), \
                mock.patch.object(self.w, "_ensure_space"), \
                mock.patch("src.worker.plan_ranges",
                           return_value=([_seg(1), _seg(2)], PlanStats())), \
                mock.patch.object(self.w, "_run_pipeline") as pipeline:
            self.w._process_file(0, self.source, ranges_text="1-2;2-3")
        pipeline.assert_called_once()
        self.assertTrue(all(not os.path.exists(path) for path in stale),
                        "重拍时应当清除本任务的旧照片和旧索引")

    def test_stalled_segment_retried_once(self):
        """看门狗判卡死（-3）后应当自动重跑一次，而不是直接判这段失败。"""
        seg, row = _seg(1), _row(1, self.tmp)
        out = os.path.join(self.tmp, "seg0001.mp4")
        calls = []

        def _flaky(info, sg, out_path, ext, settings, **kw):
            calls.append(1)
            kw["on_process"](len(calls))
            if len(calls) == 1:
                return -3, "[看门狗] 45s 无进度输出"
            with open(out_path, "wb") as f:
                f.write(b"x")
            return 0, ""

        launched = mock.Mock()
        with mock.patch("src.worker.run_segment", _flaky), \
                mock.patch.object(self.w, "_extract_one", lambda *a, **k: None):
            self.w._run_pipeline(0, SimpleNamespace(fps_float=30.0), [row],
                                 [(seg, out, "seg0001.mp4", row)], {1: seg},
                                 self.tmp, "copy", self.tmp,
                                 os.path.join(self.tmp, "img"), self.tmp,
                                 self.tmp, False, on_first_launch=launched)

        self.assertEqual(len(calls), 2, "卡死后应当重试一次")
        launched.assert_called_once()
        requested_at, launched_at = launched.call_args.args
        self.assertGreaterEqual(launched_at, requested_at)
        self.assertEqual(row.status, "done")
        self.assertTrue(any("看门狗" in m for m in self.logs))

    def test_double_stall_marks_failed(self):
        """连续两次卡死才判失败，并给出人话提示。"""
        seg, row = _seg(1), _row(1, self.tmp)
        out = os.path.join(self.tmp, "seg0001.mp4")

        with mock.patch("src.worker.run_segment",
                        lambda *a, **k: (-3, "卡住")), \
                mock.patch.object(self.w, "_extract_one", lambda *a, **k: None):
            self.w._run_pipeline(0, SimpleNamespace(fps_float=30.0), [row],
                                 [(seg, out, "seg0001.mp4", row)], {1: seg},
                                 self.tmp, "copy", self.tmp,
                                 os.path.join(self.tmp, "img"), self.tmp,
                                 self.tmp, False)

        self.assertEqual(row.status, "failed")
        self.assertIn("看门狗", row.error)

    def test_frame_count_mismatch_marks_segment_failed(self):
        """抽帧张数必须按主镜头段帧数；少一张也不能按成功交付。"""
        seg, row = _seg(1), _row(1, self.tmp)
        out = os.path.join(self.tmp, "seg0001.mp4")

        def _fake_seg(info, sg, out_path, ext, settings, **kw):
            with open(out_path, "wb") as f:
                f.write(b"x")
            return 0, ""

        def _fake_extract(_row, info, sg, r, *a, **k):
            r.frames_extracted = 0

        with mock.patch("src.worker.run_segment", _fake_seg), \
                mock.patch.object(self.w, "_extract_one", _fake_extract):
            self.w._run_pipeline(
                0, SimpleNamespace(fps_float=30.0), [row],
                [(seg, out, "seg0001.mp4", row)], {1: seg},
                self.tmp, "copy", self.tmp, os.path.join(self.tmp, "img"),
                self.tmp, self.tmp, True)

        self.assertEqual(row.status, "failed")
        self.assertIn("应为", row.error)
        self.assertTrue(any("[error]" in m and "应为" in m for m in self.logs),
                        self.logs)

    def test_osd_unreadable_file_does_not_stop_batch(self):
        """曝光过重只失败当前文件，后续文件继续，且不输出无意义 traceback。"""
        over = os.path.join(self.tmp, "over.mp4")
        normal = os.path.join(self.tmp, "normal.mp4")
        for path in (over, normal):
            with open(path, "wb") as f:
                f.write(b"video")
        self.w.files = [over, normal]
        self.w.jobs = [{
            "ranges": "00:00:00-00:00:10", "master": "",
            "label": "00:00:00 → 00:00:10", "no": 1,
        }]
        self.w.output_root = self.tmp
        self.w.batch_dir = self.tmp
        calls = []
        finished = []

        def _fake_process(_row, path, **_kwargs):
            calls.append(path)
            if path == over:
                raise OsdUnreadableError("OSD_UNREADABLE｜曝光过重")
            return True

        self.w.finished_all.connect(
            lambda ok, msg: finished.append((ok, msg)),
            Qt.ConnectionType.DirectConnection)
        with mock.patch.object(self.w, "_process_file", _fake_process), \
                mock.patch("src.worker.probe_media",
                           return_value=SimpleNamespace(
                               duration=60.0, fps_float=30.0)), \
                mock.patch("src.worker.load_cached_clock", return_value=None):
            self.w.run()

        self.assertEqual(calls, [over, normal])
        self.assertTrue(any("OSD_UNREADABLE" in m for m in self.logs), self.logs)
        self.assertFalse(any("Traceback" in m for m in self.logs), self.logs)
        self.assertEqual(finished[-1][0], False)
        self.assertIn("完成 1 个文件", finished[-1][1])
        self.assertIn("失败 1 个", finished[-1][1])


if __name__ == "__main__":
    unittest.main()
