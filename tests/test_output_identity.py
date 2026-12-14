"""同名任务的输出身份：不同任务不得复用旧视频或旧图片。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config import Settings, params_fingerprint    # noqa: E402
from src.manifest import RunState                      # noqa: E402
from src.paths import source_set_dir                   # noqa: E402
from src.worker import JobWorker                       # noqa: E402


class OutputIdentityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="output_identity_")
        self.front = os.path.join(self.tmp, "前_merged.mp4")
        self.back = os.path.join(self.tmp, "后_merged.mp4")
        for path in (self.front, self.back):
            with open(path, "wb") as f:
                f.write(b"video")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _worker(self) -> JobWorker:
        worker = JobWorker(
            [self.front, self.back], Settings(), self.tmp,
            batch_dir=self.tmp)
        self.addCleanup(worker.deleteLater)
        return worker

    def test_source_sets_get_separate_output_directories(self) -> None:
        output = os.path.join(self.tmp, "输出")
        label = os.path.basename(self.tmp)
        first = source_set_dir(output, [self.front, self.back], create=True)
        self.assertEqual(os.path.basename(first), label)
        self.assertEqual(source_set_dir(output, [self.back, self.front]), first)
        other = os.path.join(self.tmp, "第二组_前.mp4")
        shutil.copyfile(self.front, other)
        second = source_set_dir(output, [other, self.back], create=True)
        self.assertEqual(os.path.basename(second), f"{label}_2")
        self.assertEqual(source_set_dir(output, [self.front, self.back], create=True), first)

    def test_numbered_output_folder_is_merged_by_name(self) -> None:
        """输出根里已有 062 时，选中输出根或 062 本身都并进 062，不再套一层。"""
        source_dir = os.path.join(self.tmp, "062")
        os.makedirs(source_dir)
        source = os.path.join(source_dir, "后_merged.mp4")
        with open(source, "wb") as f:
            f.write(b"video")
        output = os.path.join(self.tmp, "舱外输出")
        os.makedirs(os.path.join(output, "062"))
        self.assertEqual(
            source_set_dir(output, [source], create=True),
            os.path.join(output, "062"))
        self.assertEqual(
            source_set_dir(os.path.join(output, "062"), [source], create=True),
            os.path.join(output, "062"))

    def test_numbered_prefix_merges_into_existing_number_folder(self) -> None:
        """062_2_4路 这种带后缀的编号，也要并入已有的 062，不再新建 062_2。"""
        source_dir = os.path.join(self.tmp, "062_2_4路")
        os.makedirs(source_dir)
        source = os.path.join(source_dir, "后_merged.mp4")
        with open(source, "wb") as f:
            f.write(b"video")
        output = os.path.join(self.tmp, "舱外输出")
        os.makedirs(os.path.join(output, "062"))
        self.assertEqual(
            source_set_dir(output, [source], create=True),
            os.path.join(output, "062"))
        self.assertEqual(
            source_set_dir(output, [source], create=True),
            os.path.join(output, "062"))
        self.assertFalse(os.path.isdir(os.path.join(output, "062_2")))

    def test_legacy_numbered_directory_is_reused(self) -> None:
        old = os.path.join(self.tmp, "第一套")
        os.mkdir(old)
        info = os.stat(self.front)
        signature = [(os.path.normcase(os.path.realpath(self.front)),
                      info.st_size, info.st_mtime_ns)]
        with open(os.path.join(old, ".source-set"), "w", encoding="ascii") as marker:
            marker.write(hashlib.sha256(json.dumps(signature).encode("ascii")).hexdigest())
        self.assertEqual(source_set_dir(self.tmp, [self.front], create=True), old)

    def test_same_task_reuses_storage_name_after_restart(self) -> None:
        worker = self._worker()
        identity = worker._task_identity(
            1, "同名任务", "00:00:00-00:00:10", self.front)
        self.assertEqual(
            worker._claim_task_storage_name(self.tmp, "同名任务", identity),
            "同名任务")

        meta = os.path.join(
            self.tmp, "_记录", "前置主镜头", "同名任务")
        state = RunState(meta)
        state.reset_if_changed(
            "plan-a", "params-a", self.front, 5, 1.0,
            job_identity=identity)

        restarted = self._worker()
        self.assertEqual(
            restarted._claim_task_storage_name(self.tmp, "同名任务", identity),
            "同名任务")

    def test_different_task_with_same_name_does_not_get_number_suffix(self) -> None:
        worker = self._worker()
        first = worker._task_identity(
            1, "同名任务", "00:00:00-00:00:10", self.front)
        second = worker._task_identity(
            2, "同名任务", "00:00:20-00:00:30", self.front)
        self.assertEqual(
            worker._claim_task_storage_name(self.tmp, "同名任务", first),
            "同名任务")

        meta = os.path.join(
            self.tmp, "_记录", "前置主镜头", "同名任务")
        state = RunState(meta)
        state.reset_if_changed(
            "plan-a", "params-a", self.front, 5, 1.0,
            job_identity=first)

        restarted = self._worker()
        self.assertEqual(
            restarted._claim_task_storage_name(self.tmp, "同名任务", second),
            "同名任务")

    def test_run_state_rejects_different_task_even_with_same_source(self) -> None:
        meta = os.path.join(self.tmp, "_记录", "前置主镜头", "任务")
        output = os.path.join(self.tmp, "前", "前置主镜头", "任务.mp4")
        os.makedirs(os.path.dirname(output), exist_ok=True)
        with open(output, "wb") as f:
            f.write(b"old-video")

        state = RunState(meta)
        state.reset_if_changed(
            "plan-a", "params-a", self.front, 5, 1.0,
            job_identity="task-a")
        state.mark_seg(1, status="done", size=os.path.getsize(output))

        self.assertTrue(state.is_seg_done(
            1, output, expected_plan_id="plan-a", job_identity="task-a"))
        self.assertFalse(state.is_seg_done(
            1, output, expected_plan_id="plan-a", job_identity="task-b"))
        self.assertFalse(state.is_seg_done(
            1, output, expected_plan_id="plan-b", job_identity="task-a"))

        changed = state.reset_if_changed(
            "plan-b", "params-a", self.front, 5, 1.0,
            job_identity="task-b")
        self.assertTrue(changed)
        self.assertFalse(state.is_seg_done(
            1, output, expected_plan_id="plan-b", job_identity="task-b"))

    def test_keep_pts_change_invalidates_plan_fingerprint(self) -> None:
        enabled = Settings(keep_pts=True)
        disabled = Settings(keep_pts=False)
        self.assertNotEqual(params_fingerprint(enabled),
                            params_fingerprint(disabled))

    def test_changed_task_images_are_cleared(self) -> None:
        frames = os.path.join(self.tmp, "前", "前置主镜头", "任务")
        os.makedirs(frames)
        for name in ("任务_前_0001.jpg", "_index_seg0001.csv",
                     "_failures_seg0001.csv"):
            with open(os.path.join(frames, name), "wb") as f:
                f.write(b"old")
        keep = os.path.join(frames, "说明.txt")
        with open(keep, "wb") as f:
            f.write(b"keep")

        JobWorker._purge_task_frames(frames, ".jpg")

        self.assertFalse(os.path.exists(
            os.path.join(frames, "任务_前_0001.jpg")))
        self.assertFalse(os.path.exists(
            os.path.join(frames, "_index_seg0001.csv")))
        self.assertFalse(os.path.exists(
            os.path.join(frames, "_failures_seg0001.csv")))
        self.assertTrue(os.path.exists(keep))

    def test_storage_name_is_used_as_is_for_video_and_image_folders(self) -> None:
        worker = self._worker()
        worker._task_name = "同名任务"
        worker._storage_name = "同名任务"
        worker._rec_name = "同名任务"

        ctx = worker._camera_dirs(self.front, self.tmp, lens_master=self.front)

        self.assertEqual(
            os.path.basename(ctx["image"]), "同名任务")
        self.assertEqual(
            os.path.basename(ctx["meta"]), "同名任务")
        self.assertEqual(ctx["name"], "同名任务_前")

    def test_run_numbers_same_named_jobs_on_same_track(self) -> None:
        worker = JobWorker(
            [self.front], Settings(), self.tmp, batch_dir=self.tmp,
            jobs=[
                {"no": 1, "name": "同名任务",
                 "ranges": "00:00:00-00:00:10",
                 "master": self.front, "label": ""},
                {"no": 2, "name": "同名任务",
                 "ranges": "00:00:20-00:00:30",
                 "master": self.front, "label": ""},
            ])
        self.addCleanup(worker.deleteLater)
        captured = []
        logs = []
        worker.log_signal.connect(lambda _level, message: logs.append(message))

        def fake_process(*_args, **_kwargs):
            captured.append(worker._storage_name)
            meta = os.path.join(
                self.tmp, "_记录", "前置主镜头", worker._storage_name)
            state = RunState(meta)
            state.reset_if_changed(
                "plan", "params", self.front, 5, 1.0,
                job_identity=worker._job_identity)
            return True

        with mock.patch.object(worker, "_process_file", fake_process), \
                mock.patch("src.worker.probe_media",
                           return_value=SimpleNamespace(
                               duration=60.0, fps_float=30.0)), \
                mock.patch("src.worker.load_cached_clock", return_value=None):
            worker.run()

        self.assertEqual(captured, ["同名任务-1", "同名任务-2"])
        self.assertTrue(any("文件耗时" in line for line in logs))
        self.assertTrue(any("任务耗时" in line for line in logs))

    def test_preflight_rejects_missing_source_and_invalid_range(self) -> None:
        worker = self._worker()
        worker.files = [os.path.join(self.tmp, "missing.mp4")]
        with mock.patch("src.worker.probe_media",
                        return_value=SimpleNamespace(
                            duration=60.0, fps_float=30.0)), \
                mock.patch("src.worker.load_cached_clock", return_value=None):
            ok = worker._preflight_batch([{
                "no": 1, "name": "任务",
                "ranges": "00:00:20-00:00:10", "master": "",
            }])
        self.assertFalse(ok)

    def test_preflight_keeps_user_defined_duplicate_names(self) -> None:
        worker = self._worker()
        jobs = [
            {"no": 1, "name": "同名任务",
             "ranges": "00:00:00-00:00:10", "master": self.front},
            {"no": 2, "name": "同名任务",
             "ranges": "00:00:20-00:00:30", "master": self.back},
        ]
        with mock.patch("src.worker.probe_media",
                        return_value=SimpleNamespace(
                            duration=60.0, fps_float=30.0)), \
                mock.patch("src.worker.load_cached_clock", return_value=None):
            self.assertTrue(worker._preflight_batch(jobs))
        planned = [worker._planned_tasks[id(job)][1] for job in jobs]
        self.assertEqual(planned, ["同名任务", "同名任务"])


if __name__ == "__main__":
    unittest.main()
