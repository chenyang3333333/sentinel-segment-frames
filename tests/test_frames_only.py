"""单独抽帧：清单是唯一入口，不重新推算或重建切段目录。"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src.config import Settings                              # noqa: E402
from src.manifest import SegmentRow, write_manifest          # noqa: E402
from src.planner import PlanStats                            # noqa: E402
from src.worker import JobWorker                             # noqa: E402


class FramesOnlyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="frames_only_")
        self.source = os.path.join(self.tmp, "008左.mp4")
        with open(self.source, "wb") as f:
            f.write(b"source")
        self.meta = os.path.join(
            self.tmp, "_记录", "左置主镜头", "靠近")
        self.video = os.path.join(
            self.tmp, "左", "左置主镜头", "靠近.mp4")
        os.makedirs(os.path.dirname(self.video), exist_ok=True)
        with open(self.video, "wb") as f:
            f.write(b"segment")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_manifest(self, rows: list[SegmentRow], meta: str | None = None):
        meta = meta or self.meta
        stats = PlanStats(mode="encode", policy="frame", targets=len(rows))
        media = {
            "path": self.source, "duration": 20.0, "width": 640,
            "height": 360, "fps": "30/1", "has_audio": False,
        }
        write_manifest(meta, rows, {}, media, stats, {}, root=self.tmp)

    def _row(self, idx: int = 1) -> SegmentRow:
        return SegmentRow(
            plan_id="p", source_file=os.path.basename(self.source),
            source_duration=20.0, source_fps="30/1", seg_index=idx,
            target_start=0.0, actual_start=idx - 1.0,
            actual_end=idx, duration=1.0, frames=30,
            rel_path=os.path.relpath(self.video, self.tmp), status="done")

    def test_discovers_manifest_without_input_files(self):
        self._write_manifest([self._row()])
        worker = JobWorker([], Settings(), self.tmp, task="frames",
                           batch_dir=self.tmp, job_dirs=[self.tmp])
        jobs = worker._manifest_frame_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0][1], self.source)
        self.assertEqual(jobs[0][2], self.meta)

    def test_same_source_in_two_actions_is_not_deduplicated(self):
        self._write_manifest([self._row()])
        meta2 = os.path.join(self.tmp, "_记录", "左置主镜头", "徘徊")
        self._write_manifest([self._row()], meta2)
        worker = JobWorker([], Settings(), self.tmp, task="frames",
                           batch_dir=self.tmp, job_dirs=[self.tmp])
        self.assertEqual(len(worker._manifest_frame_jobs()), 2)

    def test_process_uses_manifest_paths_and_frames(self):
        self._write_manifest([self._row(1), self._row(2)])
        unrelated_output = os.path.join(self.tmp, "other_output")
        os.makedirs(unrelated_output, exist_ok=True)
        worker = JobWorker([], Settings(), unrelated_output, task="frames",
                           batch_dir=unrelated_output, job_dirs=[self.meta])
        payload = worker._manifest_frame_jobs()[0][3]
        seen = []

        def fake_extract(row, info, seg, r, frames_dir, task_dir, meta_dir,
                         log_dir, force=False):
            seen.append((seg.idx, seg.frames, frames_dir, meta_dir))
            r.frames_extracted = 1
            r.status = "done"

        info = SimpleNamespace(duration=20.0, fps_float=30.0)
        with mock.patch("src.worker.probe_media", return_value=info), \
                mock.patch.object(worker, "_extract_one", fake_extract), \
                mock.patch.object(worker, "_write_frames_index_all"), \
                mock.patch.object(worker, "_write_range_report"):
            ok = worker._process_manifest_frames(0, self.source, self.meta, payload)

        self.assertTrue(ok)
        self.assertEqual([x[:2] for x in seen], [(1, 30), (2, 30)])
        expected_frames = os.path.join(
            self.tmp, "左", "左置主镜头", "靠近")
        self.assertTrue(all(x[2] == expected_frames for x in seen))
        self.assertTrue(all(x[3] == self.meta for x in seen))
        self.assertFalse(expected_frames.startswith(unrelated_output))

    def test_custom_output_uses_legacy_layout_and_links_video(self):
        self._write_manifest([self._row(1), self._row(2)])
        output = os.path.join(self.tmp, "独立抽帧")
        worker = JobWorker([], Settings(), output, task="frames",
                           batch_dir=output, job_dirs=[self.meta],
                           frames_output_root=output)
        payload = worker._manifest_frame_jobs()[0][3]
        seen = []

        def fake_extract(row, info, seg, r, frames_dir, task_dir, meta_dir,
                         log_dir, force=False):
            seen.append((frames_dir, task_dir, meta_dir))
            r.frames_extracted = 1
            r.status = "done"

        info = SimpleNamespace(duration=20.0, fps_float=30.0)
        with mock.patch("src.worker.probe_media", return_value=info), \
                mock.patch.object(worker, "_extract_one", fake_extract), \
                mock.patch.object(worker, "_write_frames_index_all"), \
                mock.patch.object(worker, "_write_range_report"):
            ok = worker._process_manifest_frames(0, self.source, self.meta, payload)

        lens = os.path.join(output, "靠近", "靠近_左")
        expected_frames = os.path.join(lens, "图片")
        self.assertTrue(ok)
        self.assertTrue(all(x == (expected_frames, output, lens) for x in seen))
        self.assertTrue(os.path.isfile(os.path.join(lens, "视频", "靠近.mp4")))
        self.assertTrue(os.path.isfile(os.path.join(lens, "manifest.json")))

    def test_same_root_merges_into_source_layout(self):
        self._write_manifest([self._row(1), self._row(2)])
        worker = JobWorker([], Settings(), self.tmp, task="frames",
                           batch_dir=self.tmp, job_dirs=[self.meta],
                           frames_output_root=self.tmp)
        payload = worker._manifest_frame_jobs()[0][3]
        seen = []

        def fake_extract(row, info, seg, r, frames_dir, task_dir, meta_dir,
                         log_dir, force=False):
            seen.append((frames_dir, meta_dir))
            r.frames_extracted = 1
            r.status = "done"

        info = SimpleNamespace(duration=20.0, fps_float=30.0)
        with mock.patch("src.worker.probe_media", return_value=info), \
                mock.patch.object(worker, "_extract_one", fake_extract), \
                mock.patch.object(worker, "_write_frames_index_all"), \
                mock.patch.object(worker, "_write_range_report"):
            ok = worker._process_manifest_frames(0, self.source, self.meta, payload)

        expected_frames = os.path.join(
            self.tmp, "左", "左置主镜头", "靠近")
        self.assertTrue(ok)
        self.assertTrue(all(x == (expected_frames, self.meta) for x in seen))

    def test_failed_segment_is_retried_and_completed_progress_is_kept(self):
        first, second = self._row(1), self._row(2)
        first.frames_extracted = 1
        first.status = "done"
        second.frames_extracted = 0
        second.status = "failed"
        second.error = "抽帧 0 张，应为 1 张"
        self._write_manifest([first, second])
        worker = JobWorker([], Settings(), self.tmp, task="frames",
                           batch_dir=self.tmp, job_dirs=[self.meta],
                           frames_output_root=self.tmp)
        payload = worker._manifest_frame_jobs()[0][3]
        forced = {}

        def fake_extract(row, info, seg, r, frames_dir, task_dir, meta_dir,
                         log_dir, force=False):
            forced[seg.idx] = force
            r.frames_extracted = 1
            r.status = "done"
            r.error = ""

        info = SimpleNamespace(duration=20.0, fps_float=30.0)
        with mock.patch("src.worker.probe_media", return_value=info), \
                mock.patch.object(worker, "_extract_one", fake_extract), \
                mock.patch.object(worker, "_write_frames_index_all"), \
                mock.patch.object(worker, "_write_range_report"):
            ok = worker._process_manifest_frames(0, self.source, self.meta, payload)

        self.assertTrue(ok)
        self.assertEqual(forced, {1: False, 2: True})
        from src.manifest import load_payload
        updated = load_payload(self.meta)
        self.assertEqual([s["status"] for s in updated["segments"]],
                         ["done", "done"])
        self.assertEqual([s["frames_extracted"] for s in updated["segments"]],
                         [1, 1])


if __name__ == "__main__":
    unittest.main()
