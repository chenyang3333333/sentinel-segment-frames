"""整组合并完成后自动创建独立分段套并扫描。"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from src.config import Settings
from src.session_backup import load_session_snapshot
from src.ui.main_window import MainWindow, _SetScan


class MergeAutoScanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from tests._isolate_session import isolate
        isolate(self)
        self.load_patch = mock.patch(
            "src.ui.main_window.load_settings", return_value=Settings())
        self.save_patch = mock.patch("src.ui.main_window.save_settings")
        self.load_patch.start()
        self.save_patch.start()
        self.tmp = tempfile.mkdtemp(prefix="merge_auto_scan_")
        self.source_root = os.path.join(self.tmp, "114")
        os.makedirs(self.source_root)
        self.w = MainWindow()
        self.w.files = []
        self.w.ed_out.setText(os.path.join(self.tmp, "输出"))
        self.tasks = []
        for direction in ("前", "左", "右", "后"):
            path = os.path.join(self.source_root, f"{direction}_merged.mp4")
            with open(path, "wb") as stream:
                stream.write(direction.encode("utf-8"))
            self.tasks.append({
                "folder": os.path.join(self.source_root, direction),
                "source_root": self.source_root,
                "status": "完成",
                "output": path,
                "auto_scan": True,
            })
        self.w._merge_tasks = self.tasks

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()
        self.save_patch.stop()
        self.load_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_complete_group_is_queued_once_as_separate_set(self):
        self.w._maybe_queue_auto_scan(self.tasks[-1])
        scans = [work for work in self.w._set_work if isinstance(work, _SetScan)]
        self.assertEqual(len(scans), 1)
        scan = scans[0]
        self.assertEqual(os.path.basename(scan.folder), "114")
        self.assertEqual(set(scan.files), {
            os.path.abspath(task["output"]) for task in self.tasks})
        self.assertIsNone(load_session_snapshot(batch_dir=scan.folder))
        self.assertTrue(self.w.save_current_tasks())
        snapshot = load_session_snapshot(batch_dir=scan.folder)
        self.assertEqual(set(snapshot["files"]), set(scan.files))
        self.w._maybe_queue_auto_scan(self.tasks[-1])
        self.assertEqual(
            len([work for work in self.w._set_work
                 if isinstance(work, _SetScan)]), 1)

    def test_incomplete_group_is_not_queued(self):
        self.tasks[2]["status"] = "失败"
        self.w._maybe_queue_auto_scan(self.tasks[-1])
        self.assertFalse(any(isinstance(work, _SetScan)
                             for work in self.w._set_work))


if __name__ == "__main__":
    unittest.main()
