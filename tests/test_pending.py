"""验证待调整目录、复验与归档。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src.config import Settings                                  # noqa: E402
from src.manifest import DIR_PENDING, SegmentRow                 # noqa: E402
from src.pending import (archive_pending, find_descriptors, mark_frame_fixed, pending_counts,
                         repair_pending)  # noqa: E402
from src.planner import Segment                                  # noqa: E402
from src.verify import manifest_dirs
from src.worker import FollowerShortageError, JobWorker           # noqa: E402


class PendingShortTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pending_short_")
        self.source = os.path.join(self.tmp, "008左.mp4")
        with open(self.source, "wb") as f:
            f.write(b"source")
        self.worker = JobWorker(
            [], Settings(), self.tmp, task="both", batch_dir=self.tmp)
        self.worker._task_name = "靠近"
        self.worker._job_meta = {"no": 3, "name": "靠近", "master": "F"}
        self.worker._master = {"path": "008前.mp4"}
        self.ctx = {
            "task": self.tmp, "tag": "前置左对应",
            "video": os.path.join(self.tmp, "前", "前置左对应"),
            "meta": os.path.join(
                self.tmp, "_记录", "前置左对应", "靠近"),
        }
        os.makedirs(self.ctx["video"], exist_ok=True)

    def tearDown(self):
        self.worker.deleteLater()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_short_clip_is_isolated_with_descriptor(self):
        from src.planner import Segment
        seg = Segment(idx=1, start=10.0, end=19.0, target_start=10.0,
                      target_end=20.0, frames=270, ts_offset=65010.0)
        exc = FollowerShortageError(
            seg, required=300, available=270,
            pair=(65010.0, 65020.0), reason="需要 300 帧，仅能提供 270 帧")
        from fractions import Fraction
        info = SimpleNamespace(
            duration=100.0, fps_float=30.0, fps=Fraction(30, 1),
            to_dict=lambda: {"path": self.source, "duration": 100.0})

        def fake_segment(_info, _seg, out_path, *_a, **_k):
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            with open(out_path, "wb") as f:
                f.write(b"short")
            return 0, ""

        def fake_extract(_row, _info, _seg, pending_row, frames_dir, *_a, **_k):
            os.makedirs(frames_dir, exist_ok=True)
            with open(os.path.join(frames_dir, "靠近_前置左对应_0001.jpg"),
                      "wb") as f:
                f.write(b"image")
            with open(os.path.join(frames_dir, "_index.csv"),
                      "w", encoding="utf-8") as f:
                f.write("文件名\n靠近_前置左对应_0001.jpg\n")
            pending_row.frames_extracted = 1
            pending_row.frames_dir = "图片"

        issues = []
        self.worker.segment_issue.connect(lambda *issue: issues.append(issue))
        with mock.patch("src.worker.run_segment", fake_segment), \
                mock.patch.object(self.worker, "_extract_one", fake_extract):
            folder = self.worker._write_pending_short(
                0, self.source, info, self.ctx, exc, self.worker.settings)

        self.assertEqual(folder, os.path.join(
            self.tmp, "_记录_待调整", "前置左对应_待调整", "靠近_待调整"))
        self.assertEqual(issues, [(self.source, exc.segment_index, exc.reason,
                                   folder, True, exc.segment.start)])
        self.assertEqual(find_descriptors(self.tmp), [folder])
        self.assertIn(folder, manifest_dirs(self.tmp))
        with open(os.path.join(folder, "待调整.json"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["required_frames"], 300)
        self.assertEqual(data["available_frames"], 270)
        self.assertEqual(data["missing_frames"], 30)
        video = os.path.normpath(os.path.join(folder, data["pending_file"]))
        self.assertEqual(video, os.path.join(
            self.tmp, "前_待调整", "前置左对应_待调整", "靠近_待调整.mp4"))
        self.assertTrue(os.path.isfile(video))
        self.assertTrue(os.path.isdir(os.path.join(folder, data["pending_images"])))
        self.assertEqual(
            os.path.normpath(os.path.join(folder, data["pending_images"])),
            os.path.join(self.tmp, "前_待调整", "前置左对应_待调整", "靠近_待调整"))
        self.assertTrue(os.path.isfile(
            os.path.join(folder, data["pending_manifest"])))
        self.assertTrue(os.path.isfile(
            os.path.join(folder, "清单", "_index_seg0001.csv")) or
            os.path.isfile(os.path.join(folder, data["pending_images"], "_index.csv")))
        self.assertFalse(os.path.isfile(data["formal_file"]))

    def test_repaired_file_is_verified_and_promoted(self):
        folder = os.path.join(self.tmp, DIR_PENDING, "靠近", "03_前置左对应")
        os.makedirs(folder)
        pending = os.path.join(folder, "靠近.mp4")
        formal_meta = os.path.join(
            self.tmp, "_记录", "前置左对应", "靠近")
        formal = os.path.join(self.ctx["video"], "靠近.mp4")
        with open(pending, "wb") as f:
            f.write(b"repaired")
        data = {
            "version": 1, "status": "needs_adjustment",
            "root": self.tmp, "source": self.source, "master": "008前.mp4",
            "task_no": 3, "task_name": "靠近", "camera": "前置左对应",
            "segment": 1, "source_fps": "30/1", "source_duration": 100.0,
            "start_pts": 10.0, "start_seconds": 65010.0, "end_seconds": 65020.0,
            "clock_start": "2026-11-08 18:03:30",
            "clock_end": "2026-11-08 18:03:40",
            "master_clock_start": "18:03:30",
            "master_clock_end": "18:03:40",
            "expected_last_clock": "18:03:39",
            "required_frames": 300, "available_frames": 270,
            "missing_frames": 30, "pending_file": "靠近.mp4",
            "formal_meta": formal_meta, "formal_file": formal,
            "plan_id": "p", "params": {"precision_mode": "encode"},
            "media": {"path": self.source, "duration": 100.0},
            "reason": "test", "cut_ok": True, "cut_error": "",
        }
        with open(os.path.join(folder, "待调整.json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

        class _Info:
            duration = 10.0
            fps_float = 30.0
            from fractions import Fraction
            fps = Fraction(30, 1)

            def to_dict(self):
                return {"path": self.source_path, "duration": 100.0}

        class _Anchor:
            ok = True
            message = "ok"

            @staticmethod
            def osd_text_at(seconds, with_date=True):
                return "18:03:30" if seconds < 1 else "18:03:39"

        with mock.patch("src.pending.probe_media", return_value=_Info()), \
                mock.patch("src.pending.count_packets", return_value=300), \
                mock.patch("src.pending.first_last_pts", return_value=(65010.0, 65019.0)), \
                mock.patch("src.pending.read_clock", return_value=_Anchor()), \
                mock.patch("src.pending.write_job_report"):
            result = repair_pending(folder)

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["repaired"], 1)
        self.assertTrue(os.path.isfile(formal))
        self.assertFalse(os.path.isfile(pending))
        self.assertTrue(os.path.isfile(os.path.join(formal_meta, "manifest.json")))

    def test_frame_failure_is_recorded_and_cleared_after_rerun(self):
        seg = Segment(idx=2, start=20.0, end=30.0, target_start=20.0,
                      target_end=30.0, frames=300)
        row = SegmentRow(
            source_file=os.path.basename(self.source), seg_index=2,
            frames=300, frames_extracted=287, rel_path="前/前置左对应/靠近.mp4",
            status="failed", error="抽帧 287 张，应为 300 张")
        self.worker._cam_tag = "前置左对应"
        formal_video = os.path.join(self.tmp, row.rel_path)
        os.makedirs(os.path.dirname(formal_video), exist_ok=True)
        with open(formal_video, "wb") as f:
            f.write(b"segment")
        frames = os.path.join(self.ctx["video"], "靠近")
        os.makedirs(frames, exist_ok=True)
        os.makedirs(self.ctx["meta"], exist_ok=True)
        with open(os.path.join(frames, "靠近_前置左对应_0001.jpg"), "wb") as f:
            f.write(b"image")
        with open(os.path.join(self.ctx["meta"], "_index_seg0002.csv"),
                  "w", encoding="utf-8") as f:
            f.write("文件名\n靠近_前置左对应_0001.jpg\n")
        folder = self.worker._write_frame_pending(
            self.source, row, seg, 300, self.ctx["meta"],
            frames, self.tmp)
        with open(os.path.join(folder, "待调整.json"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["kind"], "frame_extract")
        self.assertEqual(data["expected_images"], 300)
        self.assertEqual(data["actual_images"], 287)
        self.assertEqual(data["task_no"], 3)
        self.assertEqual(data["task_name"], "靠近")
        self.assertEqual(data["camera"], "前置左对应")
        self.assertEqual(data["status"], "needs_adjustment")
        video = os.path.normpath(os.path.join(folder, data["pending_file"]))
        self.assertEqual(video, os.path.join(
            self.tmp, "前_待调整", "前置左对应_待调整", "靠近_待调整.mp4"))
        self.assertTrue(os.path.isfile(video))
        self.assertEqual(
            os.path.normpath(os.path.join(folder, data["pending_images"])),
            os.path.join(self.tmp, "前_待调整", "前置左对应_待调整", "靠近_待调整"))
        self.assertFalse(os.path.isfile(formal_video))
        self.assertTrue(os.path.isfile(os.path.join(
            folder, data["pending_images"], "靠近_前置左对应_0001.jpg")))
        self.assertTrue(os.path.isfile(os.path.join(
            folder, data["pending_manifest"])))

        self.assertEqual(mark_frame_fixed(self.tmp, self.ctx["meta"], [2]), 1)
        with open(os.path.join(folder, "待调整.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["status"], "resolved")

        legacy = os.path.join(self.tmp, DIR_PENDING, "旧版")
        os.makedirs(legacy)
        result = archive_pending(self.tmp)
        self.assertEqual(result["moved"], 4)
        self.assertTrue(os.path.isfile(os.path.join(
            result["archive"], "前_待调整", "前置左对应_待调整", "靠近_待调整.mp4")))
        self.assertTrue(os.path.isdir(os.path.join(result["archive"], DIR_PENDING, "旧版")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "前_待调整")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "_记录_待调整")))
        self.assertTrue(os.path.isdir(self.ctx["video"]))

    def test_pending_counts_match_only_the_requested_manifest(self):
        wanted = os.path.join(self.tmp, "_记录", "镜头A", "任务")
        other = os.path.join(self.tmp, "_记录", "镜头B", "任务")
        for name, meta, status, segment in (
                ("one", wanted, "needs_adjustment", 1),
                ("two", wanted, "resolved", 2),
                ("other", other, "needs_adjustment", 1)):
            folder = os.path.join(self.tmp, DIR_PENDING, name)
            os.makedirs(folder)
            with open(os.path.join(folder, "待调整.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"formal_meta": meta, "segment": segment,
                           "status": status}, f, ensure_ascii=False)

        counts = pending_counts(self.tmp, wanted)
        self.assertEqual(counts, {"active": 1, "resolved": 1})
        self.assertEqual(pending_counts(self.tmp, wanted, [2]),
                         {"active": 0, "resolved": 1})

    def test_same_name_tasks_are_resolved_by_formal_manifest(self):
        meta_a = os.path.join(self.tmp, "_记录", "镜头A", "同名任务")
        meta_b = os.path.join(self.tmp, "_记录", "镜头B", "同名任务")
        for folder_name, meta in (("A", meta_a), ("B", meta_b)):
            folder = os.path.join(self.tmp, DIR_PENDING, "同名任务", folder_name)
            os.makedirs(folder)
            with open(os.path.join(folder, "待调整.json"), "w",
                      encoding="utf-8") as f:
                json.dump({
                    "kind": "frame_extract", "status": "needs_adjustment",
                    "task_no": 1, "task_name": "同名任务",
                    "camera": folder_name, "segment": 1,
                    "formal_meta": meta,
                }, f, ensure_ascii=False)

        self.assertEqual(mark_frame_fixed(self.tmp, meta_a, [1]), 1)
        with open(os.path.join(self.tmp, DIR_PENDING, "同名任务", "A",
                               "待调整.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["status"], "resolved")
        with open(os.path.join(self.tmp, DIR_PENDING, "同名任务", "B",
                               "待调整.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["status"], "needs_adjustment")

    def test_repair_issue_uses_task_number_and_name(self):
        folder = os.path.join(self.tmp, DIR_PENDING, "x")
        os.makedirs(folder)
        with open(os.path.join(folder, "待调整.json"), "w",
                  encoding="utf-8") as f:
            json.dump({
                "kind": "frame_extract", "status": "needs_adjustment",
                "task_no": 4, "task_name": "贴条_地上停车场_晴天",
                "camera": "前置后对应", "segment": 2,
            }, f, ensure_ascii=False)
        result = repair_pending(folder)
        self.assertFalse(result["ok"])
        self.assertIn("任务 04「贴条_地上停车场_晴天」", result["issues"][0])
        self.assertIn("段 0002", result["issues"][0])

    def test_archive_moves_pending_to_sibling_folder(self):
        pending = os.path.join(self.tmp, DIR_PENDING)
        item = os.path.join(pending, "01_靠近_左")
        os.makedirs(item)
        with open(os.path.join(item, "靠近.mp4"), "wb") as f:
            f.write(b"fixed")
        result = archive_pending(self.tmp)
        self.assertTrue(result["ok"], result)
        self.assertFalse(os.path.exists(item))
        self.assertTrue(os.path.isdir(os.path.join(
            self.tmp, "_待调整归档")))
        archived = result["archive"]
        self.assertTrue(os.path.isfile(os.path.join(
            archived, "01_靠近_左", "靠近.mp4")))
        self.assertTrue(os.path.isdir(pending))
        self.assertEqual(os.listdir(pending), [])

    def test_archive_moves_new_style_sibling_pending(self):
        folder = os.path.join(
            self.tmp, "右", "右置前对应", "靠近_地上停车场_待调整")
        os.makedirs(folder)
        with open(os.path.join(folder, "待调整.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"status": "needs_adjustment"}, f)
        with open(os.path.join(folder, "靠近.mp4"), "wb") as f:
            f.write(b"fixed")
        result = archive_pending(self.tmp)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["moved"], 1)
        self.assertTrue(os.path.isfile(os.path.join(
            result["archive"], "右", "右置前对应",
            "靠近_地上停车场_待调整", "靠近.mp4")))


if __name__ == "__main__":
    unittest.main()
