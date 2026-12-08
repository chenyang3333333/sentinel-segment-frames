"""任务快照的保存/恢复测试：原子写、.bak 兜底、坏数据安全降级。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import session_backup as sb


FILES = [os.path.abspath(os.path.join("x", "左_merged.mp4"))]
JOBS = [{"no": 1, "name": "靠近", "ranges": "18:03:18-18:03:28",
         "master": FILES[0], "label": "18:03:18 → 18:03:28", "count": 1}]
MARKS = {"in": 66.2, "out": None}


class SessionBackupTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = patch.object(sb, "config_dir", lambda: self._tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_round_trip(self):
        ok, msg = sb.save_session_snapshot(JOBS, MARKS, FILES)
        self.assertTrue(ok, msg)
        data = sb.load_session_snapshot()
        self.assertIsNotNone(data)
        self.assertEqual(data["jobs"], JOBS)
        self.assertEqual(data["marks"], MARKS)
        self.assertEqual(data["files"], FILES)
        self.assertEqual(data["timeline_axis"], sb.TIMELINE_AXIS)
        self.assertTrue(sb.marks_are_compatible(data))

    def test_legacy_snapshot_marks_are_not_mixed_with_new_axis(self):
        self.assertFalse(sb.marks_are_compatible(
            {"version": 1, "jobs": JOBS, "marks": MARKS}))

    def test_delete_snapshot_removes_batch_record(self):
        batch = os.path.join(self._tmp.name, "第1套")
        os.makedirs(os.path.join(batch, "_记录"))
        ok, msg = sb.save_session_snapshot(JOBS, MARKS, FILES, batch_dir=batch)
        self.assertTrue(ok, msg)
        self.assertTrue(sb.has_batch_snapshot(batch))
        removed, err = sb.delete_session_snapshot(batch_dir=batch)
        self.assertTrue(removed, err)
        self.assertFalse(sb.has_batch_snapshot(batch))
        self.assertIsNone(sb.load_session_snapshot(batch_dir=batch))

    def test_snapshot_paths_follow_moved_directory_layout(self):
        from src.verify import expected_batch_outputs

        root = Path(self._tmp.name)
        old, new = root / "原项目", root / "复制项目"
        media = old / "素材" / "左_merged.mp4"
        output = old / "输出" / "素材"
        job = {**JOBS[0], "master": str(media),
               "master_selection": {"source": str(media)},
               "output_refs": [[str(output), "靠近", "a" * 16]]}
        context = {"active_file": str(media), "clock_errors": {str(media): []}}
        ok, msg = sb.save_session_snapshot([job], MARKS, [str(media)],
                                           context=context, batch_dir=str(output))
        self.assertTrue(ok, msg)
        path = Path(sb._path(batch_dir=str(output)))
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn("原项目", raw)
        self.assertFalse(os.path.isabs(json.loads(raw)["files"][0]))
        copied = new / path.relative_to(old)
        copied.parent.mkdir(parents=True)
        copied.write_text(raw, encoding="utf-8")
        moved_output = str(copied.parent.parent)
        moved_source = str(new / media.relative_to(old))
        data = sb.load_session_snapshot(batch_dir=moved_output)
        self.assertEqual(data["files"], [moved_source])
        self.assertEqual(data["active_file"], moved_source)
        self.assertEqual(data["clock_errors"], {moved_source: []})
        self.assertEqual(data["jobs"][0]["master"], moved_source)
        self.assertEqual(data["jobs"][0]["master_selection"]["source"], moved_source)
        self.assertEqual(data["jobs"][0]["output_refs"][0][0], moved_output)
        self.assertEqual(expected_batch_outputs(moved_output, copied)[0]["master"], moved_source)

    def test_legacy_snapshot_keeps_absolute_paths(self):
        with open(sb._path(), "w", encoding="utf-8") as f:
            json.dump({"version": 1, "jobs": JOBS, "files": FILES}, f)
        self.assertEqual(sb.load_session_snapshot()["files"], FILES)

    def test_clean_flag_round_trip(self):
        """clean 标记要落盘：编辑中=False，正常退出=True；恢复方据此决定是否还原。"""
        sb.save_session_snapshot(JOBS, MARKS, FILES, clean=False)
        self.assertIs(sb.load_session_snapshot()["clean"], False)
        sb.save_session_snapshot(JOBS, MARKS, FILES, clean=True)
        self.assertIs(sb.load_session_snapshot()["clean"], True)

    def test_manual_save_survives_clean_close_flag(self):
        """Ctrl+S 手动保存即使随后正常关闭，也必须带 manual 标记供下次恢复。"""
        sb.save_session_snapshot(JOBS, MARKS, FILES, clean=True, manual=True)
        data = sb.load_session_snapshot()
        self.assertIs(data["clean"], True)
        self.assertIs(data["manual"], True)

    def test_session_context_round_trip(self):
        context = {
            "active_file": FILES[0],
            "active_tab": 1,
            "selected_job_no": 1,
            "selected_segment": 0,
            "scan_records": {FILES[0]: {"jumps": [{"pts": 10.0}], "done": True}},
        }
        sb.save_session_snapshot(
            JOBS, MARKS, FILES, manual=True, context=context)
        data = sb.load_session_snapshot()
        for key, value in context.items():
            self.assertEqual(data[key], value)

    def test_bak_used_when_main_corrupt(self):
        sb.save_session_snapshot(JOBS, MARKS, FILES)
        # 主文件写坏（模拟写盘中途崩溃留下的半个文件）
        with open(sb._path(), "w", encoding="utf-8") as f:
            f.write('{"version": 1, "jobs": [{"ran')
        data = sb.load_session_snapshot()
        self.assertIsNotNone(data)
        self.assertEqual(data["jobs"], JOBS)

    def test_both_corrupt_returns_none(self):
        sb.save_session_snapshot(JOBS, MARKS, FILES)
        for p in (sb._path(), sb._path(bak=True)):
            with open(p, "w", encoding="utf-8") as f:
                f.write("not json at all")
        self.assertIsNone(sb.load_session_snapshot())

    def test_version_mismatch_ignored(self):
        with open(sb._path(), "w", encoding="utf-8") as f:
            json.dump({"version": 999, "jobs": []}, f)
        self.assertIsNone(sb.load_session_snapshot())

    def test_failed_write_keeps_old_snapshot(self):
        sb.save_session_snapshot(JOBS, MARKS, FILES)
        # os.replace 抛错（如磁盘满/盘掉了）：旧快照必须原封不动
        import builtins
        real_replace = os.replace

        def broken_replace(src, dst):
            raise OSError("disk full")

        with patch.object(sb.os, "replace", broken_replace):
            ok, msg = sb.save_session_snapshot(JOBS, MARKS, FILES)
        self.assertFalse(ok)
        self.assertIn("disk full", msg)
        data = sb.load_session_snapshot()
        self.assertIsNotNone(data)
        self.assertEqual(data["jobs"], JOBS)

    def test_tmp_leftover_removed_on_failure(self):
        def broken_replace(src, dst):
            raise OSError("denied")

        with patch.object(sb.os, "replace", broken_replace):
            sb.save_session_snapshot(JOBS, MARKS, FILES)
        self.assertFalse(os.path.exists(sb._path() + ".tmp"))


if __name__ == "__main__":
    unittest.main()
