from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.verify import (  # noqa: E402
    audit_batch_output,
    audit_report_markdown,
    expected_batch_outputs,
)


class BatchAuditTest(unittest.TestCase):
    def test_saved_snapshot_detects_all_expected_and_base_collisions(self) -> None:
        fixture = Path(__file__).parent / "fixtures" / "tasks_snapshot_20261113_202123.json"
        with tempfile.TemporaryDirectory() as temp:
            rows = expected_batch_outputs(temp, fixture)
        self.assertEqual(len(rows), 224)
        self.assertEqual(len({row["video"] for row in rows}), 224)
        self.assertEqual(len({row["base_video"] for row in rows}), 136)

        with tempfile.TemporaryDirectory() as empty:
            result = audit_batch_output(empty, fixture, verify_osd=False)
        self.assertEqual(result["summary"]["expected_outputs"], 224)
        self.assertEqual(result["summary"]["base_unique_paths"], 136)
        self.assertEqual(result["summary"]["missing_jobs"], 56)
        self.assertGreaterEqual(result["summary"]["base_collision_groups"], 1)

    def test_audit_detects_missing_job_and_image_mismatch(self) -> None:
        snapshot = {
            "files": [
                r"E:\素材\前_merged.mp4",
                r"E:\素材\后_merged.mp4",
                r"E:\素材\右_merged.mp4",
                r"E:\素材\左_merged.mp4",
            ],
            "jobs": [
                {
                    "no": 1, "name": "同名动作",
                    "ranges": "17:00:00-17:00:10",
                    "master": r"E:\素材\前_merged.mp4",
                    "count": 1,
                },
                {
                    "no": 2, "name": "同名动作",
                    "ranges": "17:00:20-17:00:30",
                    "master": r"E:\素材\前_merged.mp4",
                    "count": 1,
                },
                {
                    "no": 3, "name": "完全缺失",
                    "ranges": "17:00:40-17:00:50",
                    "master": r"E:\素材\后_merged.mp4",
                    "count": 1,
                },
            ],
        }
        with tempfile.TemporaryDirectory() as temp:
            expected = expected_batch_outputs(temp, snapshot)
            self.assertEqual(len(expected), 12)
            self.assertEqual(len({row["video"] for row in expected}), 12)

            for row in expected[:4]:
                self._write_manifest(temp, row, images=2, declared=2)
            self._write_manifest(temp, expected[4], images=1, declared=2)

            result = audit_batch_output(temp, snapshot, verify_osd=False)

        self.assertFalse(result["ok"])
        self.assertEqual(
            [item["job_no"] for item in result["missing_jobs"]], [3])
        self.assertEqual(len(result["image_problems"]), 1)
        self.assertIn("缺失任务", audit_report_markdown(result))

    def test_same_name_different_master_uses_one_global_storage_variant(self) -> None:
        snapshot = {
            "files": [
                r"E:\素材\前_merged.mp4",
                r"E:\素材\后_merged.mp4",
                r"E:\素材\右_merged.mp4",
                r"E:\素材\左_merged.mp4",
            ],
            "jobs": [
                {
                    "no": 1, "name": "同名动作",
                    "ranges": "17:00:00-17:00:10",
                    "master": r"E:\素材\前_merged.mp4",
                },
                {
                    "no": 2, "name": "同名动作",
                    "ranges": "17:00:20-17:00:30",
                    "master": r"E:\素材\后_merged.mp4",
                },
            ],
        }
        with tempfile.TemporaryDirectory() as temp:
            rows = expected_batch_outputs(temp, snapshot)

        first = [row for row in rows if row["job_no"] == 1]
        second = [row for row in rows if row["job_no"] == 2]
        self.assertTrue(all(os.path.basename(row["video"]) == "同名动作.mp4"
                            for row in first))
        self.assertTrue(all(os.path.basename(row["video"]) == "同名动作_2.mp4"
                            for row in second))
        self.assertEqual(len({row["video"] for row in rows}), 8)
        self.assertTrue(all(
            os.path.relpath(row["video"], temp).split(os.sep)[0] == "后"
            for row in second))
        self.assertEqual(
            {row["group"] for row in first},
            {"前置主镜头", "前置后对应", "前置右对应", "前置左对应"})
        self.assertEqual(
            {row["group"] for row in second},
            {"后置主镜头", "后置前对应", "后置右对应", "后置左对应"})

    @staticmethod
    def _write_manifest(root: str, row: dict, images: int, declared: int) -> None:
        video = Path(row["video"])
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"fake")
        frames = video.with_suffix("")
        frames.mkdir(parents=True, exist_ok=True)
        for i in range(images):
            (frames / f"{frames.name}_{i + 1:04d}.jpg").write_bytes(b"jpg")
        manifest = Path(row["manifest"])
        manifest.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "root": root,
            "segments": [{
                "rel_path": os.path.relpath(video, root),
                "frames_dir": os.path.relpath(frames, root),
                "clock_start": f"2026-11-09 {row['start']}",
                "clock_end": f"2026-11-09 {row['end']}",
                "frames_extracted": declared,
                "status": "done",
                "verify_ok": 1,
            }],
        }
        manifest.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
