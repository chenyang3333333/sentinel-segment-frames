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

from PyQt6.QtWidgets import QApplication, QMessageBox        # noqa: E402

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

    def test_remove_outputs_only_preserves_job(self):
        from pathlib import Path

        w = self.w
        w._jobs = [{"no": 1, "name": "测试"}]
        output = Path(self.tmp, "clip.mp4")
        output.touch()
        with mock.patch("src.ui.main_window.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.No), \
                mock.patch("src.ui.main_window.collect_task_outputs",
                           return_value=([output], [])), \
                mock.patch("src.ui.main_window.QFile.moveToTrash",
                           return_value=(True, "")) as trash, \
                mock.patch.object(w, "_sync_jobs"), mock.patch.object(w, "_select_job"):
            self.assertFalse(w._confirm_remove_jobs([0], "测试删除"))
        trash.assert_called_once_with(str(output))
        self.assertEqual(len(w._jobs), 1)

    def test_delete_selected_and_clear_confirm_output_removal(self):
        from pathlib import Path

        w = self.w
        output = Path(self.tmp, "clip.mp4")
        output.touch()
        buttons = QMessageBox.StandardButton
        for action, remaining in ((w.del_job, [2]), (w.clear_jobs, [])):
            for answer in (buttons.Yes, buttons.No, buttons.Cancel):
                with self.subTest(action=action.__name__, answer=answer):
                    w._jobs = [{"no": 1}, {"no": 2}]
                    with mock.patch.object(w.tbl_jobs, "selectedIndexes",
                                           return_value=[mock.Mock(row=mock.Mock(return_value=0))]), \
                            mock.patch.object(QMessageBox, "question", return_value=answer), \
                            mock.patch("src.ui.main_window.collect_task_outputs",
                                       return_value=([output], [])) as collect, \
                            mock.patch("src.ui.main_window.QFile.moveToTrash",
                                       return_value=(True, "")) as trash, \
                            mock.patch.object(w, "_remove_saved_job_rows") as remove_saved, \
                            mock.patch.object(w, "_snapshot"), mock.patch.object(w, "_sync_jobs"), \
                            mock.patch.object(w, "_select_job"), mock.patch.object(w, "_clear_track_selection"):
                        action()
                    if answer == buttons.Yes:
                        collect.assert_called_once()
                        trash.assert_called_once_with(str(output))
                    else:
                        collect.assert_not_called()
                        trash.assert_not_called()
                    if answer == buttons.Cancel:
                        remove_saved.assert_not_called()
                        self.assertEqual([job["no"] for job in w._jobs], [1, 2])
                    else:
                        remove_saved.assert_called_once_with([0] if remaining else [0, 1])
                        self.assertEqual([job["no"] for job in w._jobs], remaining)

    def test_frames_do_not_start_while_segment_is_running(self):
        current = object()
        self.w.worker = current
        self.w._start_frame_dirs([self.tmp])
        self.assertIs(self.w.worker, current)

    def test_save_and_restore_tasks_for_separate_source_sets(self):
        first = os.path.join(self.tmp, "素材甲", "前.mp4")
        second = os.path.join(self.tmp, "素材乙", "后.mp4")
        for path in (first, second):
            os.makedirs(os.path.dirname(path))
            with open(path, "wb") as f:
                f.write(b"fixture")
        output = os.path.join(self.tmp, "输出")
        self.w.ed_out.setText(output)
        for no, path, name in ((3, first, "靠近"), (7, second, "离开")):
            self.w.files = [path]
            self.w._jobs = [{"no": no, "name": name, "master": path,
                             "ranges": "00:00:01-00:00:02"}]
            self.assertTrue(self.w.save_current_tasks())

        self.w.files = [first]
        self.w.mark_in = 1.0
        with mock.patch.object(QMessageBox, "question",
                               return_value=QMessageBox.StandardButton.No):
            self.w.restore_set_tasks()
        self.assertEqual(self.w._jobs[0]["name"], "离开")
        with mock.patch.object(QMessageBox, "question",
                               return_value=QMessageBox.StandardButton.Yes):
            self.w.restore_set_tasks()
        job = self.w._jobs[0]
        self.assertEqual((job["no"], job["name"], job["master"], job["ranges"]),
                         (3, "靠近", first, "00:00:01-00:00:02"))
        self.assertIsNone(self.w.mark_in)
        for label in ("素材甲", "素材乙"):
            self.assertTrue(os.path.isfile(
                os.path.join(output, label, "_记录", "任务快照.json")))

    def test_merge_does_not_start_while_repair_is_running(self):
        self.w.cmb_merge_mode.setCurrentIndex(0)
        self.w._repair_task = object()
        self.w._merge_tasks = [{"folder": self.tmp}]
        self.w.start_merge_all()
        self.assertEqual(self.w._merge_queue, [])

    def test_merge_requires_explicit_mode_selection(self):
        w = self.w
        w._merge_tasks = [{"folder": self.tmp}]
        w.ed_merge_root.setText(self.tmp)
        self.assertEqual(w.cmb_merge_mode.count(), 2)
        self.assertEqual(w.cmb_merge_mode.currentIndex(), -1)
        self.assertFalse(w.btn_join.isEnabled())
        with mock.patch.object(w, "_run_next_merge") as run:
            w.start_merge_all()
            w.start_merge_one(self.tmp)
            run.assert_not_called()
        for index in range(2):
            w.cmb_merge_mode.setCurrentIndex(index)
            self.assertTrue(w.btn_join.isEnabled())
        w.cmb_merge_mode.setCurrentIndex(-1)
        self.assertFalse(w.btn_join.isEnabled())

    def test_switch_set_reloads_material_and_tasks_without_starting(self):
        source = os.path.join(self.tmp, "前.mp4")
        with open(source, "wb") as f:
            f.write(b"fixture")
        self.w.ed_out.setText(self.tmp)
        self.w.files = [source]
        self.w._jobs = [{"no": 1, "name": "靠近", "master": source,
                         "ranges": "00:00:01-00:00:02"}]
        self.assertTrue(self.w.save_current_tasks())
        self.w.clear_queue()
        self.w._jobs = []
        with mock.patch("src.ui.main_window.QFileDialog.getExistingDirectory",
                        return_value=os.path.join(self.tmp, "第一套")), \
                mock.patch.object(self.w, "_start_probe"), \
                mock.patch.object(self.w, "_prefetch_siblings"), \
                mock.patch.object(self.w, "_start_task") as start:
            self.w.choose_source_set()
        start.assert_not_called()
        self.assertEqual(self.w.files, [source])
        self.assertEqual(self.w._jobs[0]["name"], "靠近")
        self.assertIn("第一套", self.w.lbl_source_set.text())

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
