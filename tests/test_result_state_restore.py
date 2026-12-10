"""完成状态必须从落盘清单恢复，不能因切套或重启变回未开始。"""
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from src.config import Settings
from src.ui.main_window import MainWindow


class ResultStateRestoreTest(unittest.TestCase):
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
        self.tmp = tempfile.mkdtemp(prefix="result_restore_")
        self.w = MainWindow()
        self.w.files = [os.path.join(self.tmp, "前_merged.mp4")]
        self.w._jobs = [
            {"no": 1, "ranges": "00:00:01-00:00:02", "count": 1},
            {"no": 2, "ranges": "00:00:03-00:00:04", "count": 1},
        ]

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()
        self.save_patch.stop()
        self.load_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _completed():
        return SimpleNamespace(result="completed", locations=[], issues=[])

    def test_restart_reloads_completed_state_from_disk(self):
        w = self.w
        w._task_progress_active = False
        with mock.patch.object(
                w, "_read_saved_job_result",
                return_value=(self._completed(), [self.tmp, "任务", "a" * 16])), \
                mock.patch.object(w, "_current_segment_output", return_value=self.tmp):
            w._reload_job_results()
        self.assertEqual(w._task_results[0], "completed")
        self.assertEqual(w._task_results[1], "completed")
        self.assertEqual(w._task_progress_values[0], 100)

    def test_switch_back_to_background_set_reloads_finished_rows(self):
        w = self.w
        w._task_progress_active = True
        w._active_paths = list(w.files)
        w._jobs_running_in_other_set = list(w._jobs)
        w._current_task_index = 1
        w._task_results = {1: "running"}

        def saved(row, _root):
            if row == 1:
                raise AssertionError("正在写入的活动行不应读磁盘判状态")
            return self._completed(), [self.tmp, "任务", "a" * 16]

        with mock.patch.object(w, "_read_saved_job_result", side_effect=saved), \
                mock.patch.object(w, "_current_segment_output", return_value=self.tmp):
            w._reload_job_results(preserve_progress=True)
        self.assertEqual(w._task_results[0], "completed")
        self.assertNotIn(1, w._task_results)

    def test_switching_to_other_set_while_background_runs_reads_that_set(self):
        w = self.w
        w._task_progress_active = True
        w._active_paths = [os.path.join(self.tmp, "别的套.mp4")]
        w._jobs_running_in_other_set = [{"no": 1}]
        with mock.patch.object(
                w, "_read_saved_job_result",
                return_value=(self._completed(), [self.tmp, "任务", "a" * 16])), \
                mock.patch.object(w, "_current_segment_output", return_value=self.tmp):
            w._reload_job_results()
        self.assertEqual(w._task_results[0], "completed")
        self.assertEqual(w._task_results[1], "completed")

    def test_other_set_shows_its_finished_status_not_waiting_for_background(self):
        w = self.w
        w._active_paths = [os.path.join(self.tmp, "正在后台.mp4")]
        w._jobs_running_in_other_set = [{"no": 1}]
        w._task_results = {0: "completed"}
        self.assertEqual(w._task_progress_text(0), "100%")
        self.assertEqual(w._task_progress_text(1), "未开始")

    def test_background_set_shows_finished_rows_and_only_unknown_row_waits(self):
        w = self.w
        w._active_paths = list(w.files)
        w._jobs_running_in_other_set = list(w._jobs)
        w._task_results = {0: "completed"}
        w._current_task_index = -1
        self.assertEqual(w._task_progress_text(0), "100%")
        self.assertEqual(w._task_progress_text(1), "待核对")


if __name__ == "__main__":
    unittest.main()
