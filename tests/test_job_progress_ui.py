"""任务表逐行进度与右下角总任务进度。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt                                # noqa: E402
from PyQt6.QtTest import QTest                             # noqa: E402
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton, QTableWidget, QTextEdit  # noqa: E402

from src.config import Settings, load_settings            # noqa: E402
from src.planner import Segment                            # noqa: E402
from src.ui.main_window import MainWindow, _JoinTask      # noqa: E402


class JobProgressUiTest(unittest.TestCase):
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
        self.tmp = tempfile.mkdtemp(prefix="job_progress_")
        self.w = MainWindow()
        self.w._jobs = [
            {"no": i, "name": f"任务{i}", "label": f"区间{i}",
             "master": "", "ranges": "00:00:00-00:00:10", "count": 1}
            for i in (1, 2)
        ]
        self.w._active_paths = [os.path.join(self.tmp, f"{i}.mp4") for i in range(4)]
        self.w._task_progress_active = True
        self.w._task_total = 2
        self.w._task_progress_values = {0: 0, 1: 0}
        self.w._task_files_total = 4
        self.w._queue_prepare([0, 1])
        self.w._queue_started_at = time.monotonic() - 10.0
        self.w._refresh_jobs()

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()
        self.save_patch.stop()
        self.load_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_task_table_has_progress_column(self):
        self.assertEqual(self.w.tbl_jobs.columnCount(), 7)
        self.assertEqual(
            self.w.tbl_jobs.horizontalHeaderItem(5).text(), "总进度")
        self.assertEqual(
            self.w.tbl_jobs.horizontalHeaderItem(6).text(), "操作")
        self.assertGreaterEqual(self.w.tbl_jobs.columnWidth(5), 80)
        self.assertGreaterEqual(self.w.tbl_jobs.columnWidth(6), 64)
        self.assertEqual(self.w.tbl_jobs.item(0, 5).text(), "排队")
        self.assertEqual(
            self.w.tbl_jobs.cellWidget(0, 6).text(), "开始")

    def test_input_queue_shows_exactly_four_video_rows(self):
        table = self.w.table
        row_height = table.verticalHeader().defaultSectionSize()
        self.assertGreaterEqual(table.viewport().height(), row_height * 4)
        self.assertLess(table.viewport().height(), row_height * 5)

    def test_entering_merge_tab_reenables_start_button(self):
        w = self.w
        w._merge_queue = []
        w._merge_active.clear()
        w.btn_join.setEnabled(False)
        w._on_tab_changed(0)
        self.assertTrue(w.btn_join.isEnabled())

    def test_switch_set_allowed_while_only_merge_runs(self):
        w = self.w
        w.worker = None
        w._task_progress_active = False
        merge_task = object()
        w._merge_active["合并中"] = merge_task
        w._join_task = merge_task
        w._merge_paused = True
        self.assertTrue(w._can_switch_source_set())
        w._merge_active.clear()
        w._join_task = None
        w._merge_paused = False

    def test_switch_set_allowed_while_background_scan_runs(self):
        w = self.w
        w.worker = object()
        w._task_progress_active = False
        w._active_set_scan = object()
        self.assertTrue(w._can_switch_source_set())
        w._active_set_scan = None
        w.worker = None

    def test_delete_job_and_outputs_allowed_while_only_merge_runs(self):
        w = self.w
        w.worker = None
        w._task_progress_active = False
        w._task_run_rows.clear()
        w._pending_job_rows.clear()
        merge_task = object()
        w._merge_active["合并中"] = merge_task
        w._join_task = merge_task
        w._merge_paused = True
        w.tbl_jobs.selectRow(1)
        with mock.patch.object(
                QMessageBox, "question",
                return_value=QMessageBox.StandardButton.Yes), \
                mock.patch("src.ui.main_window.collect_task_outputs",
                           return_value=([], [])), \
                mock.patch.object(w, "_remove_saved_job_rows"):
            w.del_job()
        self.assertEqual([job["no"] for job in w._jobs], [1])
        w._merge_active.clear()
        w._join_task = None
        w._merge_paused = False

    def test_failed_terminal_result_still_counts_queue_task_done(self):
        w = self.w
        w._task_progress_active = False
        w._queue_rows = [0, 1]
        w._task_run_rows = [0, 1]
        w._task_results = {0: "completed", 1: "failed"}
        w._task_progress_values = {0: 100, 1: 100}
        w._refresh_queue_progress()
        self.assertIn("任务 2/2", w.progress.format())

    def test_pending_adjustment_is_terminal_and_releases_current_task(self):
        w = self.w
        w._task_progress_active = True
        w._task_run_rows = [0, 1]
        w._queue_rows = [0, 1]
        w._current_task_index = 0
        w._task_issues = {
            0: {("前.mp4", 1): SimpleNamespace(pending=True)}
        }
        w._on_task_finished(0, "failed")
        self.assertEqual(w._task_results[0], "pending")
        self.assertEqual(w._task_progress_values[0], 100)
        self.assertEqual(w._current_task_index, -1)

    def test_merge_task_table_has_batch_total_progress(self):
        w = self.w
        w._merge_tasks = [
            {"folder": "a", "status": "完成", "progress": "100%"},
            {"folder": "b", "status": "处理中", "progress": "50%"},
        ]
        with mock.patch.object(w, "_videos_in_folder", return_value=["x.mp4", "y.mp4"]):
            w.refresh_merge_tasks()
        self.assertEqual(w.tbl_merge_tasks.columnCount(), 5)
        self.assertEqual(w.tbl_merge_tasks.horizontalHeaderItem(4).text(), "总进度")
        self.assertEqual(w.tbl_merge_tasks.item(0, 4).text(), "100%")
        self.assertEqual(w.tbl_merge_tasks.item(1, 4).text(), "75%")

    def test_merge_queue_fills_phase_profile_worker_slots(self):
        w = self.w
        w._phase_profile = mock.Mock(merge_workers=3)
        w._active_phase = "merge"
        w._merge_queue = ["前", "左", "右", "后"]
        started = []

        def start(folder):
            started.append(folder)
            w._merge_active[folder] = object()
            return True

        with mock.patch.object(w, "_start_merge_folder", side_effect=start):
            w._run_next_merge()
        self.assertEqual(started, ["前", "左", "右"])
        self.assertEqual(w._merge_queue, ["后"])

    def test_merge_task_reports_percent_after_duration_is_known(self):
        task = _JoinTask([], "out.mp4")
        messages = []
        task.signals.progress.connect(
            lambda _path, text: messages.append(text))

        def fake_join(*_args, **kwargs):
            kwargs["on_progress"]("预计 100.0s｜开始统一帧率重编码")
            kwargs["on_ffmpeg_progress"](25.0)
            return {"output": "out.mp4", "mode": "encode", "encoder": "cpu"}

        with mock.patch("src.ui.main_window.run_join", side_effect=fake_join):
            task.run()
        self.assertIn("拼接 25%", messages)

    def test_returning_to_background_set_reloads_completed_outputs(self):
        w = self.w
        w._task_progress_active = False
        w.files = ["cam1.mp4"]
        w._processing_files = list(w.files)
        w._jobs = [
            {"no": 1, "name": "已完成", "ranges": "00:00:00-00:00:10",
             "master": "cam1.mp4", "count": 1},
            {"no": 2, "name": "正在写", "ranges": "00:00:10-00:00:20",
             "master": "cam1.mp4", "count": 1},
        ]
        w._jobs_running_in_other_set = list(w._jobs)
        w._current_task_index = 1
        completed = mock.Mock()
        completed.result = "completed"
        completed.locations = [("root", "完成记录")]
        completed.issues = []
        calls = []

        def saved(row, _root):
            calls.append(row)
            return completed, ("root", "已完成", "0123456789abcdef")

        with mock.patch.object(w, "_read_saved_job_result", side_effect=saved), \
                mock.patch.object(w, "_current_segment_output", return_value="root"):
            w._reload_job_results(preserve_progress=True)

        # 本用例只借用占位对象触发“后台运行”分支；关闭窗口前必须恢复，
        # 否则 closeEvent 会把普通 object 当成 QThread 调用并导致进程退出。
        w.worker = None
        self.assertEqual(calls, [0])
        self.assertEqual(w._task_results[0], "completed")
        self.assertNotIn(1, w._task_results)

    def test_job_row_click_seeks_without_editing_marks_or_starting(self):
        w = self.w
        seg = Segment(idx=1, start=3.0, end=4.0, target_start=3.0, frames=30)
        with mock.patch.multiple(w, cur_path="前.mp4", cur_info=object(),
                                 cur_segments=[seg], _seg_owner=[1], mark_in=2.0), \
                mock.patch.object(w, "_display_from_local", return_value=3.5), \
                mock.patch.object(w, "seek_preview") as seek, \
                mock.patch.object(w, "start_job_one") as start:
            w.tbl_jobs.cellClicked.emit(1, 2)
            seek.assert_called_once_with(3.5, immediate=True)
            start.assert_not_called()
            self.assertEqual(w.mark_in, 2.0)

    def test_pending_result_summary_and_details(self):
        w = self.w
        w._last_batch = self.tmp
        source = w._active_paths[0]
        w._on_task_started(0, 2)
        w._on_segment_issue(source, 1, "对应镜头少两帧", self.tmp, True, 2.5)
        w._on_segment_issue(source, 1, "输出校验未通过", self.tmp, False, 3.0)
        w._on_file_done(0, False, "未通过")
        w._on_task_finished(0, "failed")
        w._on_task_started(1, 2)
        w._on_task_finished(1, "completed")
        w._refresh_task_summary()
        self.assertEqual(w.tbl_jobs.item(0, 5).text(), "待调整")
        self.assertIn("已完成 1 条 · 待调整 1 条 · 失败 0 条", w.lbl_task_summary.text())
        self.assertTrue(w.btn_summary_output.isEnabled())
        self.assertTrue(w.btn_summary_issues.isEnabled())

        w.rows[source] = 0
        dialogs = []

        def capture(dialog):
            dialogs.append(dialog)

        with mock.patch.object(QDialog, "exec", new=capture), \
                mock.patch("src.ui.main_window.pending_output_dir", return_value=self.tmp), \
                mock.patch.object(w, "_select_job"), \
                mock.patch.object(w, "_seek_task_issue_source") as seek:
            w._show_task_issues(0)
            dialog, = dialogs
            self.assertIn("对应镜头少两帧", dialog.findChild(QTextEdit).toPlainText())
            buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
            self.assertTrue(buttons["打开输出目录"].isEnabled())
            self.assertTrue(buttons["定位预览"].isEnabled())
            buttons["定位预览"].click()
        seek.assert_called_once_with(source, 2.5)

    def test_row_and_total_progress_follow_task_processing(self):
        self.w._on_task_started(0, 2)
        self.w._on_seg_progress(0, 2, 4)
        self.assertEqual(
            self.w.tbl_jobs.cellWidget(0, 6).text(), "进行")
        self.assertFalse(self.w.tbl_jobs.cellWidget(0, 6).isEnabled())
        self.assertEqual(self.w.tbl_jobs.item(0, 5).text(), "12%")
        self.assertEqual(self.w.tbl_jobs.item(1, 5).text(), "排队")
        self.assertEqual(self.w.progress.value(), 6)
        self.assertIn("总 6%", self.w.progress.format())
        self.assertIn("当前", self.w.progress.format())
        self.assertIn("1/2", self.w.progress.format())
        self.assertIn("段 2/4 50%", self.w.progress.format())

        self.w._on_file_done(0, False, "test")
        self.assertEqual(self.w.tbl_jobs.item(0, 5).text(), "25%")
        self.assertEqual(self.w.progress.value(), 12)

        self.w._on_task_started(1, 2)
        for row in range(4):
            self.w._on_file_done(row, False, "test")
        self.assertEqual(self.w.tbl_jobs.item(1, 5).text(), "100%")
        self.assertEqual(self.w.progress.value(), 62)
        self.assertIn("总 62%", self.w.progress.format())
        self.assertIn("当前", self.w.progress.format())
        self.assertIn("2/2", self.w.progress.format())

    def test_single_job_run_updates_its_own_row_only(self):
        w = self.w
        w._task_total = 1
        w._task_run_rows = [1]
        w._task_progress_values = {1: 0}
        w._queue_active = False
        w._queue_prepare([1])
        w._task_files_done = 0
        w._task_files_total = 4
        w._task_done_rows.clear()
        w._on_task_started(0, 1)
        w._on_seg_progress(0, 2, 4)
        self.assertEqual(w.tbl_jobs.item(0, 5).text(), "排队")
        self.assertEqual(w.tbl_jobs.item(1, 5).text(), "12%")
        self.assertEqual(w.status_label.text(), "任务 1/1 处理中｜排队 0")

    def test_batch_start_only_queues_unstarted_and_marks_the_first_running(self):
        w = self.w
        w._jobs.extend([{**w._jobs[1], "no": 3}, {**w._jobs[1], "no": 4}])
        w.files = [os.path.join(self.tmp, "前.mp4")]
        w._task_progress_active = False
        w._queue_active = False
        w._task_results = {1: "completed", 2: "failed"}
        w._refresh_jobs()

        def start(_task, only_row=None):
            w.worker = mock.Mock(cancelled=False)
            w._task_progress_active = True
            w._task_run_rows = [only_row]
            w._on_task_started(0, 1)

        with mock.patch.object(w, "_start_task", side_effect=start) as launch:
            w.btn_start_unstarted.click()
            launch.assert_called_once_with("both", only_row=0)
        self.assertEqual(list(w._pending_job_rows), [3])
        self.assertEqual(w.tbl_jobs.cellWidget(0, 6).text(), "暂停")
        self.assertEqual(w.tbl_jobs.cellWidget(1, 6).text(), "重试")
        self.assertEqual(w.tbl_jobs.cellWidget(2, 6).text(), "重试")
        self.assertEqual(w.tbl_jobs.cellWidget(3, 6).text(), "排队")
        self.assertEqual(w.tbl_jobs.item(3, 5).text(), "排队")
        w.worker = None

    def test_delete_other_rows_keeps_running_progress_and_retry_queue(self):
        w = self.w
        w._jobs.extend([
            {**w._jobs[0], "no": 3, "name": "待取消"},
            {**w._jobs[0], "no": 4, "name": "待重试"},
        ])
        w._task_run_rows = [1]
        w._current_task_index = 0
        w._task_progress_values = {0: 100, 1: 25, 2: 0, 3: 40}
        w._task_results = {0: "completed", 3: "failed"}
        w._task_output_locations = {3: [("批次", "记录")]}
        w._task_result_roots = {3: "批次"}
        w._task_profiles = {1: {"elapsed": 2, "span": 10}}
        w._queue_rows = [0, 1, 2, 3]
        w._queue_file_done = {(0, 0), (1, 0)}
        w._pending_job_rows.extend([2, 3])
        queued = w._jobs[3]
        w._pending_retry_jobs[3] = queued
        w._refresh_jobs()
        w.tbl_jobs.selectRow(0)
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No), \
                mock.patch.object(w, "_trash_job_outputs") as trash:
            w.btn_del_job.click()
            trash.assert_not_called()
        self.assertEqual([job["no"] for job in w._jobs], [2, 3, 4])
        self.assertEqual(w._task_run_rows, [0])
        self.assertEqual(list(w._pending_job_rows), [1, 2])
        self.assertEqual(w._pending_retry_jobs, {2: queued})
        self.assertEqual(w._queue_file_done, {(0, 0)})
        self.assertEqual(w._task_results, {2: "failed"})
        self.assertEqual(w._task_output_locations, {2: [("批次", "记录")]})
        self.assertEqual(w._task_result_roots, {2: "批次"})
        self.assertIn(0, w._task_profiles)
        w._set_task_progress(0, 50)
        self.assertEqual(w.tbl_jobs.item(0, 5).text(), "50%")
        self.assertEqual(w.tbl_jobs.cellWidget(0, 6).text(), "进行")

        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            w.btn_clear_jobs.click()
        self.assertEqual([job["no"] for job in w._jobs], [2])
        self.assertFalse(w._pending_job_rows)
        self.assertFalse(w._pending_retry_jobs)
        w._on_task_finished(0, "completed")
        self.assertEqual(w._task_results, {0: "completed"})

    def test_delete_confirmation_rechecks_row_that_started_during_dialog(self):
        w = self.w
        w.tbl_jobs.selectRow(1)

        def start_during_question(*args):
            w._task_run_rows = [1]
            return QMessageBox.StandardButton.Yes

        with mock.patch.object(QMessageBox, "question", side_effect=start_during_question), \
                mock.patch.object(QMessageBox, "information") as notice, \
                mock.patch.object(w, "_trash_job_outputs") as trash:
            w.del_job()
        self.assertEqual([job["no"] for job in w._jobs], [1, 2])
        notice.assert_called_once()
        trash.assert_not_called()

    def test_delete_recycles_only_outputs_with_no_active_name_conflict(self):
        w = self.w
        w.worker = mock.Mock()
        w._task_run_rows = [0]
        w._last_batch = self.tmp
        w._jobs[1]["output_refs"] = [[self.tmp, "任务1", "a" * 16]]
        w.tbl_jobs.selectRow(1)
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                mock.patch.object(QMessageBox, "information") as notice, \
                mock.patch("src.ui.main_window.collect_task_outputs", return_value=([], [])) as collect, \
                mock.patch.object(w, "_remove_saved_job_rows"):
            w.del_job()
            self.assertEqual([job["no"] for job in w._jobs], [1, 2])
            notice.assert_called_once()
            collect.assert_not_called()
            w._jobs[1]["output_refs"] = [[self.tmp, "任务2", "b" * 16]]
            w.del_job()
            self.assertEqual([job["no"] for job in w._jobs], [1])
            collect.assert_called_once()
        w.worker = None

    def test_edit_and_name_only_unsubmitted_rows_during_processing(self):
        w = self.w
        w._task_run_rows = [0]
        w._current_task_index = 0
        with mock.patch("src.ui.main_window.QToolTip.showText"):
            w.tbl_jobs.item(0, 1).setText("后台任务改名")
            w.tbl_jobs.item(1, 1).setText("其他任务改名")
        self.assertEqual([job["name"] for job in w._jobs], ["任务1", "其他任务改名"])
        self.assertEqual(w._apply_picked_names([0, 1], ["后台批量改名", "其他批量改名"], "测试"), 1)
        self.assertEqual([job["name"] for job in w._jobs], ["任务1", "其他批量改名"])
        w.set_jobs_master([0, 1], "右")
        self.assertEqual([job["master"] for job in w._jobs], ["", "右"])

    def test_row_button_starts_only_that_job(self):
        with mock.patch.object(self.w, "_select_job"), \
                mock.patch.object(self.w, "_start_task") as start:
            self.w.start_job_one(1)
        start.assert_called_once_with("both", only_row=1)

    def test_row_button_starts_on_first_press(self):
        w = self.w
        button = w.tbl_jobs.cellWidget(1, 6)
        with mock.patch.object(w, "_start_task") as start:
            QTest.mousePress(button, Qt.MouseButton.LeftButton)
            self.app.processEvents()
        start.assert_called_once_with("both", only_row=1)

    def test_row_start_shows_feedback_before_worker_exists(self):
        w = self.w
        button = w.tbl_jobs.cellWidget(1, 6)
        seen = {}

        def fake_start(_task, only_row=None):
            seen["button"] = button.text()
            seen["progress"] = w.tbl_jobs.item(1, 5).text()
            seen["status"] = w.status_label.text()
            w.worker = object()

        with mock.patch.object(w, "_start_task", side_effect=fake_start):
            w.start_job_one(1)
        self.assertEqual(seen["button"], "进行")
        self.assertEqual(seen["progress"], "启动中…")
        self.assertIn("正在启动任务 02", seen["status"])
        w.worker = None

    def test_operation_column_shows_retry_after_finish(self):
        w = self.w
        w._task_progress_active = True
        w._task_run_rows = [0, 1]
        w._current_task_index = 0
        w._task_progress_values = {0: 40, 1: 100}
        w._task_results[1] = "completed"

        w._sync_job_buttons()

        running = w.tbl_jobs.cellWidget(0, 6)
        completed = w.tbl_jobs.cellWidget(1, 6)
        self.assertEqual(running.text(), "进行")
        self.assertFalse(running.isEnabled())
        self.assertEqual(completed.text(), "重试")
        self.assertFalse(completed.isEnabled())
        self.assertEqual(completed.styleSheet(), "")

    def test_completed_row_opens_its_own_result_directory(self):
        w = self.w
        lens = os.path.join(self.tmp, "前置主镜头")
        os.mkdir(lens)
        movie = os.path.join(lens, "任务2.mp4")
        with open(movie, "wb") as f:
            f.write(b"fixture")
        meta = os.path.join(self.tmp, "_记录")
        os.mkdir(meta)
        source = os.path.join(self.tmp, "前_merged.mp4")
        w.files = [source, os.path.join(self.tmp, "右_merged.mp4")]
        w.rows[source] = 0
        with open(os.path.join(lens, "1.jpg"), "wb") as f:
            f.write(b"fixture")
        with open(os.path.join(meta, "_index_seg0001.csv"), "w", encoding="utf-8") as f:
            f.write("文件名\n1.jpg\n2.jpg\n")
        with open(os.path.join(meta, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"media": {"path": source}, "segments": [{
                "seg_index": 1, "rel_path": os.path.relpath(movie, self.tmp),
                "frames_dir": os.path.relpath(lens, self.tmp), "frames_expected": 2,
                "frames_extracted": 2, "actual_start": 12.0, "status": "done",
            }]}, f)
        w._task_results[1] = "completed"
        w._task_output_locations[1] = [(self.tmp, meta)]
        w._sync_job_buttons()
        button = w.tbl_jobs.cellWidget(1, 6)
        self.assertEqual(button.text(), "重试")
        dialogs = []

        def capture(dialog):
            dialogs.append(dialog)

        with mock.patch("src.ui.main_window.QDesktopServices.openUrl") as open_url, \
                mock.patch.object(QDialog, "exec", new=capture), \
                mock.patch.object(w, "_seek_task_issue_source") as seek:
            w._preview_job_row(1, 5)
            dialog, = dialogs
            table = dialog.findChild(QTableWidget)
            self.assertEqual(table.rowCount(), 2)
            self.assertEqual([table.item(0, col).text() for col in (0, 1, 2)], ["前", "2", "1"])
            self.assertEqual(table.item(1, 2).text(), "—")
            buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
            buttons["打开成品目录"].click()
            buttons["定位画面"].click()
            seek.assert_called_once_with(source, 12.0)
            self.assertEqual(open_url.call_args.args[0].toLocalFile(),
                             lens.replace("\\", "/"))

    def test_failed_task_can_retry_after_run(self):
        w = self.w
        w._on_task_started(0, 2)
        w._set_task_progress(0, 100)
        self.assertEqual(w.tbl_jobs.cellWidget(0, 6).text(), "进行")
        w._on_task_finished(0, "failed")
        w._on_task_started(1, 2)
        w._on_task_finished(1, "completed")
        with mock.patch.object(w, "refresh_frame_jobs"):
            w._on_finished(False, "完成 1 个文件 · 失败 1 个")
        button = w.tbl_jobs.cellWidget(0, 6)
        self.assertEqual(button.text(), "重试")
        self.assertTrue(button.isEnabled())
        self.assertEqual(w.tbl_jobs.item(0, 5).text(), "失败")
        self.assertEqual(w.tbl_jobs.cellWidget(1, 6).text(), "重试")

    def test_stopped_task_can_retry_and_unstarted_task_stays_available(self):
        w = self.w
        w._on_task_started(0, 2)
        w._set_task_progress(0, 25)
        w._on_task_finished(0, "stopped")
        w.worker = mock.Mock(cancelled=True)
        with mock.patch.object(w, "refresh_frame_jobs"):
            w._on_finished(False, "完成 0 个文件")
        self.assertEqual(w.status_label.text(), "已停止")
        self.assertEqual(w.tbl_jobs.item(0, 5).text(), "已停止")
        self.assertTrue(w.tbl_jobs.cellWidget(0, 6).isEnabled())
        self.assertEqual(w.tbl_jobs.cellWidget(1, 6).text(), "开始")

    def test_preflight_failure_logs_one_result_without_success(self):
        w = self.w
        for frames_only in (False, True):
            with self.subTest(frames_only=frames_only):
                w._frames_only_root = self.tmp if frames_only else ""
                w._task_progress_active = not frames_only
                with mock.patch.object(w, "refresh_frame_jobs"), mock.patch.object(w, "log") as log:
                    w._on_finished(False, "批次预检未通过")
                log.assert_called_once_with("error", "失败 · 批次预检未通过")
                self.assertEqual(w.status_label.text(), "失败")

    def test_row_start_failure_restores_begin_button(self):
        w = self.w
        button = w.tbl_jobs.cellWidget(1, 6)
        with mock.patch.object(w, "_start_task", return_value=None):
            w.start_job_one(1)
        self.assertEqual(button.text(), "开始")
        self.assertTrue(button.isEnabled())
        self.assertEqual(w.status_label.text(), "任务 02 启动失败")

    def test_row_button_queues_when_another_job_is_running(self):
        w = self.w
        w.worker = object()
        with mock.patch.object(w, "_select_job"), \
                mock.patch.object(w, "_start_task") as start:
            w.start_job_one(1)
        start.assert_not_called()
        self.assertEqual(list(w._pending_job_rows), [1])
        self.assertEqual(w.tbl_jobs.cellWidget(1, 6).text(), "排队")
        self.assertEqual(w.tbl_jobs.item(1, 5).text(), "排队")
        self.assertEqual(w.status_label.text(), "任务 02 已排队")
        w.worker = None

    def test_continue_queue_starts_next_job(self):
        w = self.w
        w._task_progress_active = False
        w._pending_job_rows.append(1)
        with mock.patch.object(w, "_start_task") as start:
            w._continue_work_queue()
        start.assert_called_once_with("both", only_row=1)

    def test_total_progress_includes_pending_jobs_and_shows_eta(self):
        w = self.w
        w._task_progress_active = False
        w._queue_active = False
        w._queue_prepare([0])
        w._task_progress_values[0] = 50
        w._pending_job_rows.append(1)
        w._enqueue_job_rows([1])
        self.assertEqual(w._queue_rows, [0, 1])
        self.assertEqual(w.progress.value(), 25)
        self.assertIn("任务 0/2", w.progress.format())
        self.assertIn("视频 0/8", w.progress.format())
        self.assertIn("剩余 ", w.progress.format())

    def test_eta_uses_smoothed_history_instead_of_jumping(self):
        w = self.w
        w._task_progress_values[0] = 50
        w._task_progress_values[1] = 50
        w._queue_eta_seconds = 100.0
        w._refresh_queue_progress()
        self.assertAlmostEqual(w._queue_eta_seconds, 77.5, delta=0.1)

        w._queue_started_at = time.monotonic() - 1000.0
        w._refresh_queue_progress()
        self.assertAlmostEqual(w._queue_eta_seconds, 308.125, delta=0.1)

    def test_eta_learns_measured_task_cost_per_content_second(self):
        w = self.w
        w._on_task_profile(0, {"elapsed": 100.0, "span": 50.0, "phases": {}})
        w._jobs[1]["ranges"] = "00:00:20-00:01:20"
        self.assertAlmostEqual(w._task_work_weight(1), 120.0, places=3)

    def test_segment_worker_reports_preplan_and_learns_completed_duration(self):
        w = self.w
        w.files = [w._active_paths[0]]
        with open(w.files[0], "wb") as media:
            media.write(b"mock source")
        w.ed_out.setText(self.tmp)
        with mock.patch("src.worker.LandingCache"), \
                mock.patch("src.ui.main_window.JobWorker.start"):
            w.start_job_one(0)
        worker = w.worker
        worker.preplan_progress.emit(2, 4, "快速范围预检")
        w._queue_eta_timer.timeout.emit()
        self.assertEqual(w.status_label.text(), "快速范围预检 2/4")
        self.assertEqual(w.progress.value(), 25)
        worker.task_started.emit(0, 1)
        worker.preplan_progress.emit(1, 1, "等待端点预取")
        worker.file_started.emit(0, w.files[0])
        self.assertIn("处理中", w.status_label.text())
        self.assertIn("总 0%", w.progress.format())
        worker.task_finished.emit(0, "completed")
        worker.task_profile.emit(0, {"elapsed": 30.0, "span": 10.0})
        self.assertEqual(w.settings.eta_seconds_per_span, 3.0)
        with mock.patch.object(w, "refresh_frame_jobs"):
            worker.finished_all.emit(True, "完成 1 个文件")

    def test_progress_refresh_touches_only_current_row_in_long_queue(self):
        w = self.w
        w._jobs = [dict(w._jobs[0], no=i + 1) for i in range(250)]
        w._task_run_rows = list(range(250))
        w._queue_prepare(w._task_run_rows)
        w._refresh_jobs()
        w._on_task_started(103, 250)
        with mock.patch.object(w.tbl_jobs, "item", wraps=w.tbl_jobs.item) as item:
            w._on_seg_progress(0, 1, 2)
            w._queue_eta_timer.timeout.emit()
        item.assert_called_once_with(103, 5)
        self.assertEqual(w.tbl_jobs.item(103, 5).text(), "12%")
        self.assertEqual(w.tbl_jobs.item(104, 5).text(), "排队")

    def test_keep_pts_is_unchecked_by_default(self):
        self.assertFalse(self.w.ck_keep_pts.isChecked())

    def test_preview_proxy_transcodes_are_serialized(self):
        self.assertEqual(self.w._proxy_pool.maxThreadCount(), 1)
        # 自动档只调整资源；用户固定的 CPU 编码模板保持不变。
        self.assertEqual(self.w.cmb_encoder.currentData(), "cpu")
        self.assertTrue(self.w.lbl_gpu.isHidden())

    def test_encoder_controls_follow_selected_encoder_and_profiles(self):
        w = self.w
        w._set_performance_mode("custom")

        self.assertEqual(w.lbl_encode_quality.text(), "CRF")
        self.assertEqual(w.sp_crf.value(), 18)
        self.assertEqual(w.cmb_preset.currentText(), "medium")
        self.assertTrue(w.lbl_gpu.isHidden())

        w.sp_crf.setValue(17)
        w.cmb_encoder.setCurrentIndex(w.cmb_encoder.findData("h264_nvenc"))
        self.assertEqual(w.lbl_encode_quality.text(), "CQ")
        self.assertEqual(w.sp_crf.value(), 20)
        self.assertEqual(w.cmb_preset.currentText(), "p6")
        self.assertFalse(w.lbl_gpu.isHidden())

        w.sp_crf.setValue(19)
        w.cmb_encoder.setCurrentIndex(w.cmb_encoder.findData("h264_qsv"))
        self.assertEqual(w.lbl_encode_quality.text(), "全局质量")
        self.assertEqual(w.sp_crf.value(), 20)
        self.assertEqual(w.cmb_preset.currentText(), "medium")

        w.cmb_encoder.setCurrentIndex(w.cmb_encoder.findData("h264_amf"))
        self.assertEqual(w.lbl_encode_quality.text(), "QVBR 质量")
        self.assertEqual(w.sp_crf.value(), 20)
        self.assertEqual(w.cmb_preset.currentText(), "high_quality")

        w.cmb_encoder.setCurrentIndex(w.cmb_encoder.findData("h264_mf"))
        self.assertEqual(w.lbl_encode_quality.text(), "驱动质量")
        self.assertEqual(w.sp_crf.value(), 78)
        self.assertTrue(w.lbl_preset.isHidden())
        self.assertFalse(w.lbl_gpu.isHidden())

        w.cmb_encoder.setCurrentIndex(w.cmb_encoder.findData("cpu"))
        self.assertEqual(w.sp_crf.value(), 17)
        self.assertEqual(w.cmb_preset.currentText(), "medium")
        self.assertTrue(w.lbl_gpu.isHidden())
        saved = w.collect_settings()
        self.assertEqual(saved.encoder_profiles["cpu"]["quality"], 17)
        self.assertEqual(saved.encoder_profiles["h264_nvenc"]["quality"], 19)

    def test_low_spec_pauses_sibling_prefetch_during_background_join(self):
        w = self.w
        w._low_spec = True
        w._join_task = object()
        with mock.patch.object(w._track_pool, "start") as start:
            w._prefetch_siblings()
        start.assert_not_called()
        w._join_task = None

    def test_auto_mode_keeps_original_preview_and_fixed_encode_template(self):
        w = self.w
        w.settings.performance_mode = "auto"
        w.settings.hardware_encoder = "cpu"
        w.settings.preset = "medium"
        w.settings.crf = 18
        w.settings.preview_quality = 0
        w._apply_settings()
        # 自动档不再强制转代理：默认保持原画。
        self.assertEqual(w.vplayer.quality_height(), 0)
        self.assertEqual(w.settings.preview_quality, 0)
        self.assertEqual(w.settings.hardware_encoder, "cpu")
        self.assertEqual(w.settings.preset, "medium")
        self.assertEqual(w.settings.crf, 18)
        self.assertEqual(w._preferred_encode_preset(), "medium")
        self.assertEqual(w.cmb_preset.currentText(), "medium")
        self.assertEqual(w.sp_crf.value(), 18)
        # 编码期间不再暂停预览：选段和播放保持可用。
        self.assertFalse(w.cmb_encoder.isEnabled())
        with mock.patch.object(w.vplayer, "is_playing", return_value=True), \
                mock.patch.object(w.vplayer, "toggle") as toggle:
            w._pause_preview_for_low_spec()
        toggle.assert_not_called()

    def test_fixed_encoder_auto_mode_skips_encoder_benchmark(self):
        w = self.w
        w.settings.hardware_encoder = "cpu"
        w.settings.preset = "medium"
        w.settings.crf = 18
        with mock.patch("src.ui.main_window.benchmark_auto_encoder") as benchmark:
            w._run_auto_detection(startup=True)
        benchmark.assert_not_called()
        self.assertEqual(w.settings.hardware_encoder, "cpu")
        self.assertEqual(w.settings.preset, "medium")
        self.assertEqual(w.settings.crf, 18)

    def test_performance_mode_switches_between_auto_and_custom(self):
        w = self.w
        w.settings.preview_quality = 720
        w._set_performance_mode("custom")
        self.assertEqual(w.settings.performance_mode, "custom")
        self.assertEqual(w.btn_perf.text(), "性能：自定义")
        self.assertEqual(w.settings.concurrency, 4)
        self.assertEqual(w.sp_conc.value(), 4)
        self.assertTrue(w.cmb_encoder.isEnabled())
        self.assertEqual(w.vplayer.quality_height(), 720)
        with mock.patch("src.ui.main_window.benchmark_auto_encoder",
                        return_value="cpu"):
            w._set_performance_mode("auto")
        self.assertEqual(w.settings.performance_mode, "auto")
        self.assertEqual(w.btn_perf.text(), "性能：自动")
        self.assertFalse(w.cmb_encoder.isEnabled())
        # 自动档不再改预览画质，自定义时选的 720p 保持不变。
        self.assertEqual(w.vplayer.quality_height(), 720)

    def test_old_low_mode_migrates_to_custom(self):
        path = os.path.join(self.tmp, "settings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"performance_mode": "low"}, f)
        with mock.patch("src.config.config_path", return_value=path):
            loaded = load_settings()
        self.assertEqual(loaded.performance_mode, "custom")
        self.assertEqual(loaded.concurrency, 4)

    def test_legacy_crf_and_preset_migrate_to_cpu_profile(self):
        path = os.path.join(self.tmp, "settings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"crf": 17, "preset": "fast"}, f)
        with mock.patch("src.config.config_path", return_value=path):
            loaded = load_settings()
        self.assertEqual(loaded.encoder_profiles["cpu"]["quality"], 17)
        self.assertEqual(loaded.encoder_profiles["cpu"]["preset"], "fast")

    def test_merge_switch_set_appends_tasks_to_queue(self):
        """合并页切套：新套的镜头文件夹加进列表并排到队列后面。"""
        w = self.w
        w.cmb_merge_mode.setCurrentIndex(0)
        w.ed_merge_root.setText(self.tmp)
        os.makedirs(os.path.join(self.tmp, "062_前"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp, "062_后"), exist_ok=True)
        with mock.patch.object(w, "_videos_in_folder", return_value=["x.mp4"]), \
                mock.patch("src.ui.main_window.QFileDialog.getExistingDirectory",
                           return_value=self.tmp), \
                mock.patch.object(w, "_run_next_merge") as run:
            w.switch_merge_set()
        self.assertEqual(len(w._merge_tasks), 2)
        self.assertEqual(len(w._merge_queue), 2)
        run.assert_called_once()

    def test_marks_starts_background_endpoint_warmup(self):
        w = self.w
        w._endpoint_warm_enabled = True
        w.cur_path = r"C:\source.mp4"
        w.cur_clock = mock.Mock()
        w.cur_clock.osd_epoch_at.side_effect = lambda value: value + 100.0
        w.mark_in, w.mark_out = 10.0, 20.0
        w._local_from_display = lambda _path, value: value
        w._sibling_tracks = lambda _path: [r"C:\source.mp4", r"C:\other.mp4"]
        with mock.patch.object(w, "_background_job_running",
                               return_value=False), \
                mock.patch("src.ui.main_window._EndpointWarmTask") as cls, \
                mock.patch.object(w._endpoint_warm_pool, "start") as start:
            task = mock.Mock()
            cls.return_value = task
            w._start_endpoint_warm()
        start.assert_called_once()
        args = cls.call_args.args
        self.assertEqual(args[1], [110.0, 120.0])
        self.assertEqual(len(args[0]), 2)
        w._endpoint_warm_task = None
        w.cur_clock = None
        w.cur_path = ""
        w.mark_in = w.mark_out = None

    def test_old_settings_migrate_to_keep_pts_disabled(self):
        path = os.path.join(self.tmp, "settings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"settings_rev": 4, "keep_pts": True,
                       "preview_quality": 540}, f)
        with mock.patch("src.config.config_path", return_value=path):
            loaded = load_settings()
        self.assertFalse(loaded.keep_pts)
        self.assertEqual(loaded.settings_rev, 6)
        self.assertEqual(loaded.preview_quality, 0)

    def test_preview_quality_change_cancels_previous_proxy(self):
        w = self.w
        with mock.patch.object(w, "_cancel_preview_proxy") as cancel:
            w._on_preview_quality(540)
        cancel.assert_called_once()
        self.assertEqual(w.settings.preview_quality, 540)

    def test_scan_click_cancels_preview_proxy(self):
        w = self.w
        w.files = []
        with mock.patch.object(w, "_cancel_preview_proxy") as cancel, \
                mock.patch("src.ui.main_window.QMessageBox.information"):
            w.scan_all_queue()
        cancel.assert_called_once()

    def test_invalid_performance_mode_falls_back_to_auto(self):
        path = os.path.join(self.tmp, "settings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"performance_mode": "turbo"}, f)
        with mock.patch("src.config.config_path", return_value=path):
            loaded = load_settings()
        self.assertEqual(loaded.performance_mode, "auto")

    def test_summary_receives_current_manifest_dir_not_output_root(self):
        w = self.w
        path = w._active_paths[0]
        w._task_progress_active = False
        w._run_meta_by_path[path] = os.path.join(
            self.tmp, "_记录", "前置主镜头", "任务1")
        with mock.patch.object(w, "_collect_summary") as collect:
            w._on_file_done(0, True, self.tmp)
        collect.assert_called_once_with(
            os.path.basename(path), w._run_meta_by_path[path])

    def test_summary_keeps_same_named_tasks_separate(self):
        w = self.w
        for no, storage in ((1, "同名任务"), (2, "同名任务_2")):
            meta = os.path.join(
                self.tmp, "_记录", "前置主镜头", storage)
            os.makedirs(meta, exist_ok=True)
            payload = {
                "params": {"task_no": no, "storage_name": storage},
                "segments": [{
                    "seg_index": 1, "clock_start": f"2026-11-09 17:00:0{no}",
                    "clock_end": f"2026-11-09 17:00:1{no}",
                    "frames": 300, "frames_extracted": 10,
                    "rel_path": f"前\\前置主镜头\\{storage}.mp4",
                }],
            }
            with open(os.path.join(meta, "manifest.json"), "w",
                      encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            w._collect_summary("前_merged.mp4", meta)
        groups = {key.split("/", 1)[0] for key in w._summary}
        self.assertEqual(groups, {"01:同名任务", "02:同名任务_2"})


if __name__ == "__main__":
    unittest.main()
