"""分段、抽帧、合并和待调整复验同一时间只允许运行一个。"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication                    # noqa: E402

from src.config import Settings                            # noqa: E402
from src.ui.main_window import MainWindow                   # noqa: E402


class TaskGuardTest(unittest.TestCase):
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
        self.tmp = tempfile.mkdtemp(prefix="task_guard_")
        self.w = MainWindow()

    def tearDown(self):
        self.w.worker = None
        self.w._join_task = None
        self.w._repair_task = None
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()
        self.save_patch.stop()
        self.load_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_segment_does_not_start_while_merge_is_running(self):
        self.w._join_task = object()
        self.w.files = [os.path.join(self.tmp, "前.mp4")]
        self.w._start_task("both")
        self.assertIsNone(self.w.worker)

    def test_frames_do_not_start_while_segment_is_running(self):
        current = object()
        self.w.worker = current
        self.w._start_frame_dirs([self.tmp])
        self.assertIs(self.w.worker, current)

    def test_merge_does_not_start_while_repair_is_running(self):
        self.w._repair_task = object()
        self.w._merge_tasks = [{"folder": self.tmp}]
        self.w.start_merge_all()
        self.assertEqual(self.w._merge_queue, [])

    def test_merge_pause_requires_current_task_then_resumes_queue(self):
        self.w._merge_queue = ["a", "b"]
        self.w._join_task = mock.Mock()
        self.w.toggle_merge_pause()
        self.assertTrue(self.w._merge_paused)
        self.assertEqual(self.w.btn_merge_pause.text(), "继续")
        self.w.toggle_merge_pause()
        self.assertFalse(self.w._merge_paused)
        self.assertEqual(self.w.btn_merge_pause.text(), "暂停")

    def test_merge_stop_cancels_current_and_clears_queue(self):
        current = mock.Mock()
        self.w._join_task = current
        self.w._merge_queue = ["next"]
        self.w.stop_merge_job()
        current.cancel.assert_called_once_with()
        self.assertTrue(self.w._merge_stopped)
        self.assertEqual(self.w._merge_queue, [])


if __name__ == "__main__":
    unittest.main()
