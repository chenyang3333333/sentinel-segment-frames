"""任务表逐行进度与右下角总任务进度。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt                                # noqa: E402
from PyQt6.QtTest import QTest                             # noqa: E402
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton, QTableWidget, QTextEdit  # noqa: E402

from src.config import Settings, load_settings            # noqa: E402
from src.planner import Segment                            # noqa: E402
from src.ui.main_window import MainWindow, _JoinTask, _SetMerge, _SetOutput, _SetScan  # noqa: E402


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

    def test_each_page_keeps_its_own_frame_source(self):
        w = self.w
        w.ck_combined_frames_segment.setChecked(False)
        self.assertFalse(hasattr(w, "ck_dense_segment"))
        self.assertTrue(w.cmb_master.isHidden())
        self.assertEqual(w.btn_scan.size(), w.btn_start_unstarted.size())
        saved = w._session_context()["settings"]
        w.ck_combined_frames_segment.setChecked(True)
        saved["dense_frames_from_segment"] = False
        w._apply_set_settings(saved)
        self.assertFalse(w.ck_combined_frames_segment.isChecked())
        w.ck_extract.setChecked(False)
        self.assertFalse(w.ck_combined_frames_segment.isEnabled())
        settings = w.collect_settings()
        self.assertFalse(settings.frames_from_segment(standalone=False))
        self.assertTrue(settings.frames_from_segment(standalone=True))
        w._apply_set_settings({"dense_frames_from_segment": True})
        self.assertTrue(w.ck_combined_frames_segment.isChecked())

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

    def test_toolbar_add_does_not_switch_current_tab(self):
        """顶部添加素材不能打断用户当前所在页面。"""
        w = self.w
        w.tabs.setCurrentIndex(2)
        with mock.patch("src.ui.main_window.QFileDialog.getExistingDirectory",
                        return_value=self.tmp), \
                mock.patch.object(w, "add_paths") as add:
            w.add_folder()
        add.assert_called_once()
        self.assertEqual(w.tabs.currentIndex(), 2)

        source = os.path.join(self.tmp, "前.mp4")
        with mock.patch("src.ui.main_window.QFileDialog.getOpenFileNames",
                        return_value=([source], "")), \
                mock.patch.object(w, "add_paths") as add:
            w.add_files()
        add.assert_called_once_with([source])
        self.assertEqual(w.tabs.currentIndex(), 2)

    def test_add_paths_restores_original_auto_probe(self):
        """分段页保留原来的添加后自动探测并选中第一路。"""
        w = self.w
        source = os.path.join(self.tmp, "a.mp4")
        with mock.patch.object(w, "_start_probe") as probe, \
                mock.patch.object(w, "_refresh_source_set_header"), \
                mock.patch.object(w, "_refresh_master_combo"), \
                mock.patch.object(w, "_refresh_scan_cells"):
            w.add_paths([source])
        probe.assert_any_call(os.path.abspath(source))
        self.assertEqual(w.table.currentRow(), 0)

    def test_new_job_waits_for_explicit_start(self):
        """分段页新增任务不再因为之前点过开始而自动启动。"""
        w = self.w
        w._jobs = []
        with mock.patch.object(w, "_sync_jobs"), \
                mock.patch.object(w, "_select_job"), \
                mock.patch.object(w, "start_job_one") as start:
            self.assertTrue(w._push_job(
                "00:00:01-00:00:02", snapshot=False))
        start.assert_not_called()

    def test_task_center_button_is_shared_and_clickable(self):
        w = self.w
        self.assertEqual(w.btn_task_center.text(), "运行 0 · 排队 0")
        self.assertFalse(w.btn_task_center.isEnabled())
        w.worker = object()
        w._refresh_source_set_header()
        self.assertIn("运行 1", w.btn_task_center.text())
        self.assertTrue(w.btn_task_center.isEnabled())
        w.worker = None

    def test_scan_button_order_and_settings(self):
        from PyQt6.QtWidgets import QCheckBox, QComboBox
        w = self.w
        w.tabs.setCurrentIndex(1)
        w.show()
        QApplication.processEvents()
        buttons = [w.btn_scan, w.btn_visual, w.btn_scan_pause, w.btn_review]
        self.assertTrue(all(b.isVisible() for b in buttons))
        self.assertEqual(len({b.y() for b in buttons}), 1)
        self.assertTrue(all(a.x()+a.width() <= b.x() for a,b in zip(buttons, buttons[1:])))
        def choose(dialog):
            mode = dialog.findChildren(QComboBox)[0]
            mode.setCurrentIndex(mode.findData("deep"))
            next(b for b in dialog.findChildren(QCheckBox) if "精扫" in b.text()).setChecked(True)
            return QDialog.DialogCode.Accepted
        with mock.patch.object(QDialog, "exec", new=choose), mock.patch(
                "src.ui.scan_review.save_settings") as save:
            w.btn_visual.click()
            save.assert_called_with(w.settings)
        self.assertEqual(w.btn_visual.text(), "深度扫描 ⚙")
        self.assertTrue(w.settings.fine_clock_before_start)

    def test_scan_priority_modes_are_explicit(self):
        w = self.w
        self.assertIn("扫描优先", w.ck_parallel_scan.text())
        w.ck_parallel_scan.setChecked(True)
        w.ck_merge_priority.click()
        self.assertTrue(w.settings.merge_priority)
        self.assertFalse(w.settings.parallel_scan)
        w.ck_output_priority.click()
        self.assertIn("分段抽帧优先", w.status_label.text())
        self.assertFalse(w.settings.merge_priority)
        self.assertFalse(hasattr(w, "btn_manual_clock"))
        self.assertFalse(w.settings.fine_clock_before_start)
        self.assertFalse(hasattr(w, "ck_deep_scan"))
        self.assertFalse(hasattr(w, "ck_fine_clock"))
        w.ck_parallel_scan.setChecked(True)
        self.assertIn("扫描优先", w.status_label.text())
        self.assertTrue(w.settings.parallel_scan)

    def test_runtime_adaptive_limits_raise_scan_pool_when_output_is_idle(self):
        from src.adaptive_load import AdaptiveConcurrency
        from src.proc_guard import GATE
        self.addCleanup(GATE.set_adaptive_limits, None, None)
        w = self.w
        w.worker = None
        w._task_progress_active = False
        w._batch_run_active = False
        w._active_phase = "scan"
        w._rescan_inflight["test.mp4"] = "clock"
        self.addCleanup(w._rescan_inflight.clear)
        w._phase_profile = replace(w._phase_profile, segment_workers=3, scan_workers=4)
        w.settings.scan_concurrency = 4
        w._adaptive_limits = AdaptiveConcurrency(1, 1)
        w._system_cpu_sampler = mock.Mock()
        w._system_cpu_sampler.sample.return_value = 40.0
        with mock.patch("src.ui.main_window.available_memory_gb", return_value=12.0), \
                mock.patch.object(w, "_pump_rescan"), \
                mock.patch.object(w, "_refresh_scan_cells"), \
                mock.patch.object(w, "_refresh_scan_buttons"), \
                mock.patch.object(w, "_sync_resource_budget"):
            w._refresh_adaptive_limits()
        self.assertEqual(w._scan_pool.maxThreadCount(), 4)
        self.assertEqual(w._adaptive_limits.scan, 4)

    def test_output_batch_keeps_scan_limit_low_between_jobs(self):
        """一批输出尚未结束时，即使当前进程交接的空档也不能恢复扫描 3 路。"""
        w = self.w
        w.worker = None
        w._batch_run_active = True
        self.assertTrue(w._segmentation_output_busy())
        w._batch_run_active = False
        self.assertFalse(w._segmentation_output_busy())

    def test_scan_queue_keeps_its_own_worker_snapshot(self):
        """自定义扫描任务按入队时的扫描路数启动。"""
        w = self.w
        w.settings.performance_mode = "custom"
        work = _SetScan(
            (str(Path(self.tmp, "a.mp4")),), self.tmp, {},
            force=False, scan_workers=1)
        with mock.patch.object(w, "_activate_phase"), \
                mock.patch.object(w, "_start_batch") as start, \
                mock.patch.object(w, "_refresh_scan_cells"), \
                mock.patch.object(w, "_refresh_source_set_header"):
            w._begin_set_scan(work)
        self.assertEqual(w._rescan_limit, 1)
        start.assert_called_once_with(
            list(work.files), "both", force=False, limit=1)

    def test_worker_is_waited_and_deleted_before_next_unit(self):
        w = self.w
        old = mock.Mock()
        old.isRunning.return_value = True
        w.worker = old
        w._retire_worker()
        old.wait.assert_called_once_with(5000)
        old.deleteLater.assert_called_once()
        self.assertIsNone(w.worker)

    def test_next_merge_is_scheduled_after_runner_returns(self):
        w = self.w
        with mock.patch("src.ui.main_window.QTimer.singleShot") as later:
            w._schedule_next_merge()
        later.assert_called_once_with(80, w._run_next_merge)

    def test_phase_start_reuses_disk_and_resets_adaptive_limits(self):
        w = self.w
        w.worker = None
        w._merge_active.clear()
        w._join_task = None
        w._active_set_scan = None
        w._rescan_inflight.clear()
        w._rescan_queue.clear()
        profile = w._phase_profile
        with mock.patch("src.ui.main_window.clear_volume_throughput_cache") as clear, \
                mock.patch.object(w, "_refresh_phase_profile", return_value=profile), \
                mock.patch("src.ui.main_window.QTimer.singleShot"):
            w._activate_phase("scan", log=False)
        clear.assert_not_called()
        self.assertEqual(
            w._adaptive_limits.heavy, max(1, profile.segment_workers))
        self.assertEqual(
            w._adaptive_limits.scan,
            max(1, min(4, profile.scan_workers)))

    def test_phase_watchdog_releases_empty_stale_phase(self):
        w = self.w
        w._active_phase = "merge"
        w._merge_active.clear()
        w._merge_queue.clear()
        w._set_work.clear()
        w._phase_watchdog_empty_since = time.monotonic() - 3.0
        with mock.patch.object(w, "_activate_phase") as activate, \
                mock.patch.object(w, "_refresh_scan_buttons"), \
                mock.patch.object(w, "_refresh_merge_start_button"), \
                mock.patch.object(w, "_sync_job_buttons"), \
                mock.patch("src.ui.main_window.QTimer.singleShot") as later:
            w._phase_watchdog()
        activate.assert_called_once_with("idle", log=False)
        later.assert_called_once_with(40, w._continue_work_queue)

    def test_phase_watchdog_keeps_segment_while_ffmpeg_alive(self):
        """扫描/预检类 ffmpeg 不产生 UI 进度信号时，不应误杀整批任务。"""
        w = self.w
        worker = mock.Mock()
        w.worker = worker
        w._active_phase = "segment"
        w._phase_progress_at["segment"] = time.monotonic() - 31.0
        with mock.patch("src.proc_guard.live_pids", return_value=[(123, "probe", 1.0)]), \
                mock.patch.object(w, "log") as log:
            w._phase_watchdog()
        worker.cancel.assert_not_called()
        log.assert_not_called()
        self.assertGreater(w._phase_progress_at["segment"], time.monotonic() - 1.0)
        w.worker = None

    def test_phase_watchdog_only_warns_without_ffmpeg_at_60s(self):
        w = self.w
        worker = mock.Mock()
        w.worker = worker
        w._active_phase = "segment"
        w._phase_progress_at["segment"] = time.monotonic() - 61.0
        with mock.patch("src.proc_guard.live_pids", return_value=[]), \
                mock.patch.object(w, "log") as log:
            w._phase_watchdog()
        worker.cancel.assert_not_called()
        log.assert_called_once()
        w.worker = None

    def test_phase_watchdog_cancels_segment_after_180s_idle_without_ffmpeg(self):
        w = self.w
        worker = mock.Mock()
        w.worker = worker
        w._active_phase = "segment"
        w._phase_progress_at["segment"] = time.monotonic() - 181.0
        with mock.patch("src.proc_guard.live_pids", return_value=[]), \
                mock.patch.object(w, "log"):
            w._phase_watchdog()
        worker.cancel.assert_called_once_with()
        w.worker = None

    def test_segment_activity_refreshes_phase_watchdog(self):
        w = self.w
        w._active_phase = "segment"
        w._phase_progress_at["segment"] = time.monotonic() - 31.0
        w._phase_watchdog_empty_since = time.monotonic() - 3.0
        w._on_segment_activity()
        self.assertGreater(w._phase_progress_at["segment"], time.monotonic() - 1.0)
        self.assertEqual(w._phase_watchdog_empty_since, 0.0)

    def test_cancelled_file_is_not_recorded_as_failure_issue(self):
        w = self.w
        w.worker = mock.Mock(cancelled=True)
        w._problems = []
        w._task_issues.clear()
        w._current_task_index = -1
        w._on_task_started(0, 1)
        w._on_file_done(0, False, "已停止")
        self.assertFalse(w._task_issues.get(0))
        self.assertFalse(any(kind == "失败" for kind, _ in w._problems))
        w.worker = None

    def test_completion_notification_uses_tray_when_window_in_background(self):
        w = self.w
        tray = mock.Mock()
        w._tray_icon = tray
        with mock.patch.object(w, "isVisible", return_value=False), \
                mock.patch("src.ui.main_window.QApplication.alert"), \
                mock.patch("src.ui.main_window.QSystemTrayIcon.isSystemTrayAvailable",
                           return_value=True):
            w._notify_completion("扫描完成", "4 个视频")
        tray.show.assert_called_once()
        tray.showMessage.assert_called_once()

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

    def test_merge_runtime_limit_pauses_and_resumes_immediately(self):
        class Runner:
            def __init__(self):
                self.paused = False

            def pause(self):
                self.paused = True

            def resume(self):
                self.paused = False

        w = self.w
        runners = {f"out{i}": Runner() for i in range(4)}
        w._merge_active = runners

        w._balance_merge_runtime(2)
        self.assertEqual(
            [runner.paused for runner in runners.values()],
            [False, False, True, True])

        w._balance_merge_runtime(4)
        self.assertEqual(
            [runner.paused for runner in runners.values()],
            [False, False, False, False])
        w._merge_active.clear()

    def test_custom_merge_change_updates_all_queued_set_snapshots(self):
        w = self.w
        w.settings.performance_mode = "custom"
        w.settings.merge_concurrency = 4
        w.settings.merge_scan_concurrency = 4
        w.sp_merge_conc.setValue(2)
        w.sp_merge_scan.setValue(3)
        w._merge_run_settings = replace(
            w.collect_settings(), merge_concurrency=4,
            merge_scan_concurrency=4)
        w.settings.merge_concurrency = 4
        w.settings.merge_scan_concurrency = 4
        w._merge_active = {"active": SimpleNamespace(paused=False)}
        queued = [
            _SetMerge((), f"set{i}", [], [], replace(w.settings),
                      self.tmp, w.cmb_merge_mode.currentData() or "",
                      w.cmb_merge_encoder.currentData() or "")
            for i in range(2)
        ]
        w._set_work = list(queued)
        with mock.patch.object(w, "_run_next_merge") as run:
            w._on_runtime_concurrency_changed()
        self.assertTrue(all(
            work.settings.merge_concurrency == 2
            and work.settings.merge_scan_concurrency == 3
            for work in queued))
        self.assertEqual(w._merge_run_settings.merge_concurrency, 2)
        self.assertEqual(w._merge_dispatch_cap, 2)
        run.assert_called_once_with()
        w._merge_active.clear()
        w._set_work.clear()
        w._merge_run_settings = None

    def test_single_merge_task_can_pause_late_process_without_restart(self):
        task = _JoinTask([], os.path.join(self.tmp, "out.mp4"))
        with mock.patch("src.ui.main_window.suspend_pid") as suspend, \
                mock.patch("src.ui.main_window.resume_pid") as resume:
            task.pause()
            task._on_process(1234)
            suspend.assert_called_once_with(1234)
            task.resume()
            resume.assert_called_once_with(1234)
            self.assertFalse(task.paused)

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
            {"folder": r"F:\素材\113\前", "source_root": r"F:\素材\113",
             "status": "完成", "progress": "100%"},
            {"folder": r"F:\素材\114\右", "source_root": r"F:\素材\114",
             "status": "处理中", "progress": "50%"},
        ]
        with mock.patch.object(w, "_videos_in_folder", return_value=["x.mp4", "y.mp4"]):
            w.refresh_merge_tasks()
        self.assertEqual(w.tbl_merge_tasks.columnCount(), 5)
        self.assertEqual(w.tbl_merge_tasks.horizontalHeaderItem(0).text(),
                         "素材套 / 任务文件夹")
        self.assertEqual(w.tbl_merge_tasks.item(0, 0).text(), "113｜前")
        self.assertEqual(w.tbl_merge_tasks.item(1, 0).text(), "114｜右")
        self.assertEqual(w.tbl_merge_tasks.horizontalHeaderItem(4).text(), "总进度")
        self.assertEqual(w.tbl_merge_tasks.item(0, 4).text(), "100%")
        self.assertEqual(w.tbl_merge_tasks.item(1, 4).text(), "75%")

    def test_merge_queue_uses_detected_worker_slots(self):
        w = self.w
        w.settings.merge_concurrency = 3
        w._phase_profile = replace(w._phase_profile, merge_workers=3)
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

    def test_merge_concurrency_uses_detected_profile(self):
        w = self.w
        w.settings.merge_concurrency = 0
        profile = SimpleNamespace(physical_cores=6, logical_cores=12,
                                  io_cap=1, main_encoder_threads=8)
        with mock.patch.object(w, "_resolved_encoder_key", return_value="cpu"), \
                mock.patch.object(w, "_performance_disk_paths",
                                  return_value=[self.tmp]), \
                mock.patch("src.ui.main_window.disk_kind", return_value="ssd"), \
                mock.patch("src.ui.main_window.available_memory_gb",
                           return_value=20.0):
            self.assertEqual(w._merge_worker_target(profile), 2)
            self.assertEqual(w._merge_threads_per_task(2, profile), 6)

        w.settings.merge_concurrency = 3
        self.assertEqual(w._merge_worker_target(profile), 2)
        self.assertEqual(
            w._merge_worker_target(SimpleNamespace(merge_workers=1)), 1)

    def test_merge_preflight_scales_from_four_with_safe_floor(self):
        w = self.w
        normal = replace(w._phase_profile, merge_probe_workers=6)
        small = replace(w._phase_profile, merge_probe_workers=2)
        low = replace(w._phase_profile, merge_probe_workers=1)
        w._phase_profile = normal
        self.assertEqual(w._merge_preflight_workers(4), 4)
        w._phase_profile = small
        self.assertEqual(w._merge_preflight_workers(4), 2)
        w._phase_profile = low
        self.assertEqual(w._merge_preflight_workers(4), 1)

    def test_merge_task_reports_percent_after_duration_is_known(self):
        task = _JoinTask([], "out.mp4", project_fps=30)
        messages = []
        task.signals.progress.connect(
            lambda _path, text: messages.append(text))

        def fake_join(*_args, **kwargs):
            self.assertEqual(kwargs["project_fps"], 30)
            kwargs["on_progress"]("预计 100.0s｜开始统一帧率重编码")
            kwargs["on_ffmpeg_progress"](25.0)
            return {"output": "out.mp4", "mode": "encode", "encoder": "cpu"}

        with mock.patch("src.ui.main_window.run_join", side_effect=fake_join):
            task.run()
        self.assertIn("拼接 25%", messages)

    def test_merge_order_progress_is_not_displayed_as_generic_detecting(self):
        w = self.w
        output = str(Path(self.tmp, "out.mp4"))
        task = {"status": "处理中", "progress": "检测中"}
        w._merge_task_by_output[os.path.normcase(os.path.abspath(output))] = task
        with mock.patch.object(w, "_schedule_merge_refresh"), \
                mock.patch.object(w, "log"):
            w._on_merge_progress(
                output, "排序读取首尾内置时间 5/63")
        self.assertEqual(task["progress"], "排序 5/63")
        self.assertEqual(
            task["progress_detail"], "排序读取首尾内置时间 5/63")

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

    def test_pending_result_opens_while_other_set_runs(self):
        w = self.w
        w._task_results[0] = "pending"
        w._background_session = SimpleNamespace(
            files=[os.path.join(self.tmp, "后台.mp4")], jobs=[{"no": 1}],
            settings=Settings(), marks={}, context={})
        with mock.patch.object(w, "_show_job_result") as show:
            w._preview_job_row(0, 5)
        show.assert_called_once_with(0)
        w._background_session = None

    def test_parallel_camera_progress_keeps_all_rows_until_finalization(self):
        w = self.w
        w._on_task_started(0, 2)
        for row in range(4):
            w._on_camera_progress(0, row, 0.6, 0.0)
        self.assertEqual(w._task_progress_values[0], 50)
        w._on_seg_progress(1, 0, 1)
        w._on_camera_progress(0, 1, 0.2, 0.0)
        self.assertEqual(w._task_progress_values[0], 50)
        w._on_camera_progress(0, 1, 1.0, 1.0)
        self.assertEqual(w._task_progress_values[0], 61)
        for row in range(4):
            w._on_file_done(row, True, "")
        self.assertEqual(w._task_progress_values[0], 99)
        self.assertEqual(w.lbl_seg_pct.text(), "99%")
        w._on_task_finished(0, "completed")
        self.assertEqual(w._task_progress_values[0], 100)
        w._on_task_started(1, 2)
        w._on_camera_progress(0, 1, 1.0, 1.0)
        self.assertEqual(w._task_progress_values[1], 0)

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
        self.assertEqual(self.w.tbl_jobs.item(1, 5).text(), "99%")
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
        self.assertTrue(w.cmb_encoder.isEnabled())
        self.assertTrue(w.sp_crf.isEnabled())
        self.assertTrue(w.cmb_preset.isEnabled())
        self.assertFalse(w.sp_conc.isEnabled())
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
        self.assertTrue(w.cmb_encoder.isEnabled())
        # 自动档不再改预览画质，自定义时选的 720p 保持不变。
        self.assertEqual(w.vplayer.quality_height(), 720)

    def test_performance_switch_during_batch(self):
        w = self.w
        work = _SetOutput(("a.mp4",), "a", [], [], replace(w.settings, extract_frames=False))
        worker = mock.Mock()
        worker.performance_pending.return_value = True
        with mock.patch.object(w, "_batch_run_active", True), mock.patch.object(
                w, "worker", worker), mock.patch.object(w, "_save_set_queue"):
            w._set_work.append(work)
            for index, mode in ((1, "custom"), (0, "auto")):
                w.perf_menu.actions()[index].trigger()
                self.assertEqual(w.settings.performance_mode, mode)
                self.assertTrue(w.perf_menu.actions()[index].isChecked())
                self.assertIn("下条生效", w.btn_perf.text())
                self.assertEqual(work.settings.performance_mode, mode)
                self.assertFalse(work.settings.extract_frames)
                self.assertEqual(worker.queue_detail_settings.call_args.args[0]["performance_mode"], mode)
                worker.set_runtime_concurrency.assert_called()
            w._set_work.clear()

    def test_performance_redetect_background(self):
        w = self.w
        with mock.patch("src.ui.main_window.benchmark_auto_encoder", return_value="cpu"), mock.patch.object(
                w, "_batch_run_active", True):
            for cancel in (True, False):
                w._set_performance_mode("custom")
                w._set_performance_mode("redetect")
                self.assertIn("检测中", w.btn_perf.text())
                if cancel:
                    w._set_performance_mode("custom")
                for _ in range(50):
                    QTest.qWait(20)
                    if not w._performance_detecting:
                        break
                self.assertFalse(w._performance_detecting)
                self.assertEqual(w.settings.performance_mode, "custom" if cancel else "auto")

    def test_auto_budget_preserves_selected_encoder(self):
        w = self.w
        w.settings.performance_mode = "custom"
        w.settings.hardware_encoder = "h264_nvenc"
        w.settings.auto_encoder_choice = "h264_qsv"
        w._set_performance_mode("auto")
        self.assertEqual(w.settings.hardware_encoder, "h264_nvenc")
        self.assertEqual(w.settings.auto_encoder_choice, "h264_qsv")
        w._set_performance_mode("custom")
        self.assertEqual(w.settings.hardware_encoder, "h264_nvenc")

    def test_task_center_uses_queued_content_and_stops_after_unknown_work(self):
        w = self.w
        settings = replace(w.settings)
        job = {"no": 1, "ranges": "00:00:00-00:02:00"}
        output = _SetOutput(("left.mp4",), "a", [job], [(job, False)], settings)
        unknown = _SetScan(("right.mp4",), "b", {})
        # 没有合并任务时，合并优先保留其余队列的相对顺序。
        w.settings.merge_priority = True
        w._set_work.extend([output, unknown, replace(output, folder="c")])
        with mock.patch.object(w, "_active_eta_seconds", return_value=60), \
                mock.patch.object(w, "_task_eta_rate", return_value=2):
            estimates = [row["eta"] for row in w._task_center_rows()]
        self.assertEqual(estimates, ["约 1分后", "约 5分后", "排第 3 位 · 待估"])

    def test_page_concurrency_controls_are_independent(self):
        w = self.w
        w.settings.performance_mode = "custom"
        w.sp_conc.setValue(3)
        w.sp_scan_conc.setValue(1)
        w.sp_merge_scan.setValue(4)
        w.sp_merge_conc.setValue(2)
        s = w.collect_settings()
        self.assertEqual(
            (s.concurrency, s.scan_concurrency,
             s.merge_scan_concurrency, s.merge_concurrency),
            (3, 1, 4, 2))
        self.assertEqual(w._configured_scan_workers(), 1)
        w._merge_run_settings = s
        self.assertEqual(w._merge_preflight_workers(4), 4)
        self.assertEqual(w._merge_worker_target(), 2)

    def test_custom_segment_uses_requested_budget_instead_of_auto_profile(self):
        w = self.w
        w.settings.performance_mode = "custom"
        w._active_phase = "segment"
        w._phase_profile = replace(w._phase_profile, segment_workers=3)
        with mock.patch("src.ui.main_window.available_memory_gb", return_value=18), \
                mock.patch("src.ui.main_window.set_resource_policy") as policy:
            w.sp_conc.setValue(4)
            w._sync_resource_budget()
        self.assertEqual(policy.call_args.kwargs["slots"], 4)

    def test_memory_safety_caps_custom_concurrency(self):
        w = self.w
        with mock.patch("src.ui.main_window.available_memory_gb",
                        return_value=1.5):
            self.assertEqual(w._memory_limited_workers(4), 1)
        with mock.patch("src.ui.main_window.available_memory_gb",
                        return_value=3.0):
            self.assertEqual(w._memory_limited_workers(4), 2)
        with mock.patch("src.ui.main_window.available_memory_gb",
                        return_value=20.0):
            self.assertEqual(w._memory_limited_workers(4), 4)

    def test_running_custom_merge_concurrency_applies_immediately(self):
        w = self.w
        w.settings.performance_mode = "custom"
        w.settings.merge_concurrency = 2
        w._merge_run_settings = replace(
            w.settings, merge_concurrency=2, merge_scan_concurrency=2)
        w._merge_active["active"] = object()
        w._merge_dispatch_cap = 2
        w.sp_merge_conc.setValue(2)
        with mock.patch.object(w, "_run_next_merge") as run:
            w.sp_merge_conc.setValue(4)
        self.assertEqual(w._merge_dispatch_cap, 4)
        self.assertEqual(w.settings.merge_concurrency, 4)
        run.assert_called_once_with()
        w._merge_active.clear()

    def test_auto_profile_aggressively_fills_page_concurrency(self):
        w = self.w
        phase = replace(
            w._phase_profile, physical_cores=6, memory_gb=32, segment_workers=3, scan_workers=1,
            merge_probe_workers=6, merge_workers=2, io_cap=4)
        profile = {
            "slots": 3, "phase": phase, "encoder": "cpu", "gpu": 0,
            "cores": 12, "memory": 32.0, "disks": ["ssd"],
        }
        w.settings.hardware_encoder = "cpu"
        w._apply_auto_profile(profile, log=False)
        self.assertEqual(w.settings.concurrency, 4)
        self.assertEqual(w.settings.scan_concurrency, 4)
        self.assertEqual(w.settings.merge_scan_concurrency, 4)
        self.assertEqual(w.settings.merge_concurrency, 2)
        self.assertEqual(
            (w.sp_conc.value(), w.sp_scan_conc.value(),
             w.sp_merge_scan.value(), w.sp_merge_conc.value()),
            (4, 4, 4, 2))
        self.assertFalse(w.sp_scan_conc.isEnabled())
        self.assertFalse(w.sp_merge_scan.isEnabled())
        self.assertFalse(w.sp_merge_conc.isEnabled())

    def test_old_low_mode_migrates_to_custom(self):
        path = os.path.join(self.tmp, "settings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"performance_mode": "low"}, f)
        with mock.patch("src.config.config_path", return_value=path):
            loaded = load_settings()
        self.assertEqual(loaded.performance_mode, "custom")
        self.assertEqual(loaded.concurrency, 4)

    def test_merge_project_fps_defaults_to_auto_and_invalid_value_falls_back(self):
        self.assertEqual(Settings().merge_project_fps, 0.0)
        path = os.path.join(self.tmp, "settings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"merge_project_fps": -1}, f)
        with mock.patch("src.config.config_path", return_value=path):
            loaded = load_settings()
        self.assertEqual(loaded.merge_project_fps, 0.0)

    def test_switch_and_queue_while_merge_probes_fps(self):
        from threading import Event
        w = self.w
        w.ed_merge_root.setText(self.tmp)
        w.cmb_merge_mode.setCurrentIndex(0)
        self.app.processEvents()
        w.settings.merge_project_fps = 0
        w._task_progress_active = False
        w.sp_gpu.setValue(4)
        roots = [Path(self.tmp, "素材", name) for name in ("甲", "乙")]
        for root in roots:
            folder = root / "前"
            folder.mkdir(parents=True)
            (folder / "clip.mp4").touch()
            w._merge_tasks.append(dict(folder=str(folder), source_root=str(root),
                                       status="待处理", progress="0%"))
        w._show_merge_set(str(roots[0]))
        release = Event()
        def probe(path):
            release.wait(5)
            return SimpleNamespace(fps_float=25)
        with (mock.patch("src.ui.main_window.probe_media", side_effect=probe),
              mock.patch.object(w, "_pick_merge_set_folder", return_value=str(roots[1])),
              mock.patch.object(w, "_refresh_performance_mode")):
            try:
                w.start_merge_all()
                from src.proc_guard import GATE
                self.assertEqual(GATE.gpu_sessions, 4)
                self.assertIsNotNone(w._merge_probe_pool)
                w.switch_merge_set()
                self.assertTrue(w.btn_join.isEnabled())
                w.btn_join.click()
                self.app.processEvents()
                self.assertEqual(w._merge_queue, [str(roots[0] / "前")])
                self.assertEqual([work.folder for work in w._set_work], [str(roots[1])])
                self.assertFalse(w.btn_join.isEnabled())
            finally:
                release.set()
            with mock.patch.object(w, "_run_next_merge") as resume:
                deadline = time.monotonic() + 3
                while w._merge_probe_pool and time.monotonic() < deadline:
                    QTest.qWait(20)
                resume.assert_called_once()
            self.assertEqual(w._merge_tasks[0]["project_fps"], 25)
            self.assertNotIn("project_fps", w._merge_tasks[1])

    def test_merge_project_fps_uses_direction_majority_and_higher_tie(self):
        w = self.w
        base = Path(self.tmp, "123")
        tasks = []
        rates = {"前": 30.0, "右": 30.0, "后": 29.97, "左": 29.97}
        for direction, rate in rates.items():
            folder = base / direction
            folder.mkdir(parents=True)
            video = folder / "clip.mp4"
            video.touch()
            tasks.append({"folder": str(folder), "source_root": str(base),
                          "files": [str(video)]})
        w._merge_tasks = tasks
        w.cache = {}
        reports = []
        with mock.patch("src.ui.main_window.probe_media",
                        side_effect=lambda path: SimpleNamespace(
                            fps_float=rates[Path(path).parent.name])):
            self.assertEqual(
                w._merge_set_project_fps(
                    str(base),
                    on_progress=lambda done, total: reports.append((done, total))),
                30.0)
        self.assertEqual(reports[0], (0, 4))
        self.assertEqual(reports[-1], (4, 4))

        rates["右"] = 29.97
        w._merge_preflight_cache.clear()
        w.cache = {}
        with mock.patch("src.ui.main_window.probe_media",
                        side_effect=lambda path: SimpleNamespace(
                            fps_float=rates[Path(path).parent.name])):
            self.assertEqual(w._merge_set_project_fps(str(base)), 29.97)

        rates["后"] = 30.0
        rates["左"] = 30.0
        w._merge_preflight_cache.clear()
        w.cache = {}
        with mock.patch("src.ui.main_window.probe_media",
                        side_effect=lambda path: SimpleNamespace(
                            fps_float=rates[Path(path).parent.name])):
            self.assertEqual(w._merge_set_project_fps(str(base)), 30.0)

    def test_legacy_crf_and_preset_migrate_to_cpu_profile(self):
        path = os.path.join(self.tmp, "settings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"crf": 17, "preset": "fast"}, f)
        with mock.patch("src.config.config_path", return_value=path):
            loaded = load_settings()
        self.assertEqual(loaded.encoder_profiles["cpu"]["quality"], 17)
        self.assertEqual(loaded.encoder_profiles["cpu"]["preset"], "fast")

    def test_merge_switch_set_before_first_start_only_switches_view(self):
        """首次点开始前，切套只载入并显示该套，不自动启动。"""
        w = self.w
        w.cmb_merge_mode.setCurrentIndex(0)
        w.ed_merge_root.setText(self.tmp)
        source = Path(self.tmp, "113")
        for direction in ("前", "后"):
            (source / direction).mkdir(parents=True)
        with mock.patch.object(w, "_videos_in_folder", return_value=["x.mp4"]), \
                mock.patch.object(w, "_pick_merge_set_folder",
                                  return_value=str(source)) as pick, \
                mock.patch.object(w, "_run_next_merge") as run:
            w.switch_merge_set()
        pick.assert_called_once()
        self.assertEqual(len(w._merge_tasks), 2)
        self.assertEqual(w._merge_queue, [])
        self.assertEqual(len(w._set_work), 0)
        self.assertEqual(w.tbl_merge_tasks.rowCount(), 2)
        self.assertEqual(w.tbl_merge_tasks.item(0, 0).text(), "113｜前")
        run.assert_not_called()

    def test_merge_set_view_and_start_are_isolated_per_set(self):
        """切到哪套只显示哪套，开始处理也只提交当前显示套。"""
        w = self.w
        base = Path(self.tmp, "素材")
        tasks = []
        for set_name in ("113", "114"):
            for direction in ("前", "右"):
                folder = base / set_name / direction
                folder.mkdir(parents=True)
                tasks.append({
                    "folder": str(folder), "source_root": str(base / set_name),
                    "status": "待处理", "progress": "0%",
                })
        w._merge_tasks = tasks
        w.ed_merge_root.setText(self.tmp)
        w.cmb_merge_mode.setCurrentIndex(0)
        with mock.patch.object(w, "_videos_in_folder", return_value=["x.mp4"]):
            w._show_merge_set(str(base / "113"))
            self.assertEqual(w.tbl_merge_tasks.rowCount(), 2)
            self.assertTrue(all(
                w.tbl_merge_tasks.item(row, 0).text().startswith("113｜")
                for row in range(2)))
            w._show_merge_set(str(base / "114"))
            self.assertEqual(w.tbl_merge_tasks.rowCount(), 2)
            self.assertTrue(all(
                w.tbl_merge_tasks.item(row, 0).text().startswith("114｜")
                for row in range(2)))
            with mock.patch.object(w, "_run_next_merge") as run:
                w.start_merge_all()
        run.assert_called_once()
        self.assertEqual(len(w._merge_queue), 2)
        self.assertTrue(all(
            os.path.basename(os.path.dirname(path)) == "114"
            for path in w._merge_queue))

    def test_merge_switch_to_other_set_releases_start_button(self):
        """后台 113 合并时切到 114，114 的开始处理按钮仍应可用。"""
        w = self.w
        base = Path(self.tmp, "素材")
        tasks = []
        for set_name in ("113", "114"):
            folder = base / set_name / "前"
            folder.mkdir(parents=True)
            tasks.append({
                "folder": str(folder), "source_root": str(base / set_name),
                "status": "待处理", "progress": "0%",
            })
        w._merge_tasks = tasks
        w._merge_queue = [tasks[0]["folder"]]
        w._show_merge_set(str(base / "114"))
        self.assertEqual(w.btn_join.text(), "开始处理")
        self.assertTrue(w.btn_join.isEnabled())

    def test_merge_new_set_never_preloads_before_explicit_start(self):
        """切套只更新输入列表，下一套必须再次点开始才预检测。"""
        w = self.w
        base = Path(self.tmp, "素材")
        first = base / "113"
        second = base / "114"
        for source in (first, second):
            for direction in ("前", "后"):
                (source / direction).mkdir(parents=True)
        w.cmb_merge_mode.setCurrentIndex(0)
        w.ed_merge_root.setText(self.tmp)
        with mock.patch.object(w, "_videos_in_folder", return_value=["x.mp4"]), \
                mock.patch.object(w, "_pick_merge_set_folder",
                                  return_value=str(first)), \
                mock.patch.object(w, "_run_next_merge"):
            w.switch_merge_set()
            w.start_merge_all()
        self.assertEqual(len(w._merge_queue), 2)

        with mock.patch.object(w, "_videos_in_folder", return_value=["x.mp4"]), \
                mock.patch.object(w, "_pick_merge_set_folder",
                                  return_value=str(second)), \
                mock.patch.object(w, "_save_set_queue"), \
                mock.patch.object(w, "_refresh_source_set_header"), \
                mock.patch.object(w, "_run_next_merge") as run:
            w.switch_merge_set()
        self.assertEqual(len(w._merge_queue), 2)
        self.assertEqual(len(w._set_work), 0)
        run.assert_not_called()
        self.assertEqual(w.tbl_merge_tasks.rowCount(), 2)
        self.assertTrue(all(w.tbl_merge_tasks.item(row, 2).text() == "待处理"
                            for row in range(2)))

    def test_merge_armed_set_queues_files_added_later(self):
        """同一套点过一次开始后，再添加的文件才自动进入本套队列。"""
        w = self.w
        source = Path(self.tmp, "素材", "113")
        front = source / "前"
        right = source / "右"
        front.mkdir(parents=True)
        right.mkdir()
        (front / "a.mp4").touch()
        (right / "b.mp4").touch()
        w._merge_tasks = [
            {"folder": str(front), "source_root": str(source),
             "files": [str(front / "a.mp4")], "status": "待处理"},
            {"folder": str(right), "source_root": str(source),
             "files": [str(right / "b.mp4")], "status": "待处理"},
        ]
        w._merge_view_set = str(source)
        w.ed_merge_root.setText(self.tmp)
        w.cmb_merge_mode.setCurrentIndex(0)
        with mock.patch.object(w, "_run_next_merge"):
            w.start_merge_all()
        self.assertTrue(w._merge_set_is_armed(str(source)))

        added = source / "后"
        added.mkdir()
        (added / "c.mp4").touch()
        w._merge_tasks.append({
            "folder": str(added), "source_root": str(source),
            "files": [str(added / "c.mp4")], "status": "待处理",
        })
        with mock.patch.object(w, "_save_set_queue"), \
                mock.patch.object(w, "_refresh_source_set_header"):
            w._follow_merge_set_after_add([str(added)], str(source))
        self.assertIn(str(added), w._merge_queue)

    def test_merge_add_files_to_new_set_waits_for_start(self):
        """添加文件形成新套时只切到该套页面，不启动预检测。"""
        w = self.w
        source = Path(self.tmp, "素材", "114")
        front = source / "前"
        front.mkdir(parents=True)
        video = front / "a.mp4"
        video.touch()
        with mock.patch("src.ui.main_window.QFileDialog.getOpenFileNames",
                        return_value=([str(video)], "")), \
                mock.patch.object(w, "_start_merge_folder") as start, \
                mock.patch.object(w, "_enqueue_merge_work") as enqueue:
            w.add_merge_files()
        self.assertEqual(os.path.normcase(w._merge_view_set),
                         os.path.normcase(str(source)))
        self.assertFalse(w._merge_set_is_armed(str(source)))
        start.assert_not_called()
        enqueue.assert_not_called()

    def test_background_merge_set_does_not_replace_visible_set(self):
        """后台启动114时保留113记录，当前页面仍只显示113。"""
        w = self.w
        base = Path(self.tmp, "素材")
        tasks = []
        for set_name in ("113", "114"):
            for direction in ("前", "后"):
                folder = base / set_name / direction
                folder.mkdir(parents=True)
                tasks.append({
                    "folder": str(folder), "source_root": str(base / set_name),
                    "status": "待处理", "progress": "0%",
                })
        w._merge_tasks = [dict(task) for task in tasks]
        w._merge_view_set = str(base / "113")
        incoming = [
            dict(task, status="已排队", progress="等待")
            for task in tasks if task["source_root"] == str(base / "114")
        ]
        work = _SetMerge(
            (), str(base / "114"), incoming, [], replace(w.collect_settings()),
            self.tmp, w.cmb_merge_mode.currentData() or "",
            w.cmb_merge_encoder.currentData() or "")
        w._set_work.append(work)
        with mock.patch.object(w, "_videos_in_folder", return_value=["x.mp4"]), \
                mock.patch.object(w, "_save_set_queue"), \
                mock.patch.object(w, "_run_next_merge"):
            self.assertTrue(w._start_next_set_work())
        self.assertEqual(len(w._merge_tasks), 4)
        self.assertEqual(w.tbl_merge_tasks.rowCount(), 2)
        self.assertTrue(all(
            w.tbl_merge_tasks.item(row, 0).text().startswith("113｜")
            for row in range(2)))
        self.assertTrue(all(
            os.path.basename(os.path.dirname(path)) == "114"
            for path in w._merge_queue))

    def test_merge_existing_results_follow_current_set_view(self):
        """已有合并结果也只显示当前套，不混入其他编号。"""
        w = self.w
        root = Path(self.tmp, "输出")
        for set_name in ("113", "114"):
            folder = root / set_name
            folder.mkdir(parents=True)
            (folder / "前_merged.mp4").touch()
        w.ed_merge_root.setText(str(root))
        w._merge_view_set = str(Path(self.tmp, "素材", "113"))
        w.refresh_merge_results()
        self.assertEqual(w.tbl_merge_results.rowCount(), 1)
        self.assertIn("113", w.tbl_merge_results.item(0, 1).text())

    def test_merge_set_candidates_list_numbered_sets_newest_first(self):
        """合并切套弹窗应识别编号套，并按编号从新到旧排列。"""
        w = self.w
        for set_name in ("113", "114", "120"):
            for direction in ("前", "后"):
                folder = os.path.join(self.tmp, set_name, direction)
                os.makedirs(folder)
                with open(os.path.join(folder, "clip.mp4"), "wb") as f:
                    f.write(b"fixture")
        candidates = w._merge_set_candidates(self.tmp)
        self.assertEqual(
            [os.path.basename(folder) for folder, _count in candidates],
            ["120", "114", "113"])
        self.assertEqual([count for _folder, count in candidates], [2, 2, 2])

        w.settings.last_input_dir = os.path.join(self.tmp, "120")
        self.assertEqual(os.path.normcase(w._merge_set_root()), os.path.normcase(self.tmp))
        w.settings.last_input_dir = self.tmp
        self.assertEqual(os.path.normcase(w._merge_set_root()), os.path.normcase(self.tmp))

    def test_forget_merge_selected_set(self):
        w = self.w
        a, b = [Path(self.tmp, name) for name in ("车20", "车21")]
        for folder in (a, b):
            for direction in "前后左右":
                camera = folder / direction
                camera.mkdir(parents=True)
                (camera / "a.mp4").touch()
                w._merge_tasks.append(dict(folder=str(camera), source_root=str(folder)))
        w._merge_view_set = str(b)
        w.settings.last_input_dir = str(b / "前")
        self.assertEqual(Path(w._merge_set_root()), a.parent)
        self.assertEqual(w._merge_set_candidates(self.tmp), [(str(b), 4), (str(a), 4)])
        w._armed_merge_sets.add(w._merge_set_key(str(b)))
        w._merge_auto_scanned.add(w._merge_set_key(str(b)))
        w._set_work.append(_SetMerge((), str(b), list(reversed(w._merge_tasks)),
                                     [], Settings(), self.tmp, "copy", "auto"))
        w._merge_queue = [str(b / "左")]
        self.assertTrue(w._forget_set_record(str(b), merge=True))
        w._merge_queue.clear()
        self.assertEqual(w._forget_set_record(str(b), merge=True), "")
        self.assertFalse(w._merge_set_is_armed(str(b)))
        self.assertFalse(w._merge_auto_scanned)
        self.assertEqual(w._set_work[0].folder, str(a))
        self.assertEqual(w._set_work[0].tasks, list(reversed(w._merge_tasks)))
        self.assertEqual(w.tbl_merge_tasks.rowCount(), 0)
        self.assertEqual(len(w._merge_tasks), 4)
        self.assertEqual(w._merge_set_queue_state(str(a)), ("已加入队列", False))
        self.assertTrue((b / "左" / "a.mp4").exists())
        self.assertEqual(Path(w._merge_set_root()), a.parent)

    def test_forget_segment_selected_set(self):
        from src.session_backup import save_session_snapshot, has_batch_snapshot, load_session_snapshot
        w = self.w
        w._task_progress_active = False
        a, b = [str(Path(self.tmp, name)) for name in ("车20", "车21")]
        w._visible_set_folder = w._last_batch = b
        w.settings.source_set_history = [a, b]
        w.files = [str(Path(self.tmp, "test.mp4"))]
        w._history.append([])
        for folder in (a, b):
            for _ in range(2):
                self.assertTrue(save_session_snapshot(w._jobs, {}, w.files, batch_dir=folder)[0])
        save_session_snapshot(w._jobs, {}, w.files, context={"session_folder": b})
        w._save_set_tasks(b, w._jobs)
        w._set_work.append(_SetScan(tuple(w.files), b, {}))
        w._scan_waiting = True
        self.assertEqual(w._forget_set_record(a, merge=False), "")
        self.assertTrue(w._scan_waiting)
        self.assertFalse(has_batch_snapshot(a))
        self.assertTrue(has_batch_snapshot(b))
        self.assertTrue(load_session_snapshot())
        self.assertTrue(w._jobs)
        w._active_set_scan = w._set_work[0]
        self.assertTrue(w._forget_set_record(b, merge=False))
        self.assertTrue(has_batch_snapshot(b))
        w._active_set_scan = None
        self.assertEqual(w._forget_set_record(b, merge=False), "")
        self.assertFalse(w._scan_waiting or w._set_work)
        self.assertFalse(w.files or w._jobs or w._history or w._visible_set_folder)
        self.assertIsNone(w._read_set(batch_dir=b))
        self.assertIsNone(load_session_snapshot())
        w._save_before_exit()
        self.assertFalse(has_batch_snapshot(b))
        self.assertFalse(w.settings.source_set_history)

    def test_merge_targets_ignore_join_temp_artifacts(self):
        """失败合并留下的隐藏临时目录不能冒充镜头任务。"""
        w = self.w
        source = Path(self.tmp, "114")
        front = source / "前"
        front.mkdir(parents=True)
        (front / "HIG_20261209_161328_F.mp4").touch()
        temp = source / "114"
        temp.mkdir()
        (temp / ".join_video_5oe2ude9.part.mp4").touch()
        (temp / ".join_6_kv54d9.ffconcat").touch()
        self.assertEqual(
            [os.path.basename(path) for path in w._merge_targets(str(source))],
            ["前"])

    def test_merge_start_uses_saved_output_root_without_folder_dialog(self):
        """合并输出根为空时使用当前输出根，点开始不再弹目录选择窗口。"""
        w = self.w
        output = Path(self.tmp, "合并输出")
        w.ed_out.setText(str(output))
        w.ed_merge_root.clear()
        w._merge_tasks = [{
            "folder": str(Path(self.tmp, "114", "前")),
            "source_root": str(Path(self.tmp, "114")),
        }]
        w._merge_view_set = str(Path(self.tmp, "114"))
        with mock.patch("src.ui.main_window.QFileDialog.getExistingDirectory") as pick, \
                mock.patch.object(w, "_run_next_merge"):
            w.start_merge_all()
        pick.assert_not_called()
        self.assertEqual(os.path.normcase(w.ed_merge_root.text()),
                         os.path.normcase(str(output)))
        self.assertTrue(output.is_dir())

    def test_merge_output_cannot_overlap_source_set(self):
        """合并输出目录不能落在原素材套内部，避免生成物被再次识别为镜头。"""
        w = self.w
        source = Path(self.tmp, "114")
        self.assertTrue(w._paths_overlap(source / "114", source))
        self.assertFalse(w._paths_overlap(Path(self.tmp, "输出", "114"), source))

    def test_merge_set_dialog_state_distinguishes_queue_and_existing_output(self):
        w = self.w
        root = Path(self.tmp, "素材")
        queued = root / "113"
        complete = root / "114"
        available = root / "120"
        for folder in (queued, complete, available):
            folder.mkdir(parents=True)
        w.ed_merge_root.setText(self.tmp)
        w._merge_tasks = [{"folder": str(queued / "前"), "source_root": str(queued),
                           "status": "已排队"}]
        self.assertEqual(w._merge_set_queue_state(str(queued)),
                         ("已加入队列", False))
        direction_queued = root / "121"
        (direction_queued / "前").mkdir(parents=True)
        w._merge_tasks = []
        w._merge_queue = [str(direction_queued / "前")]
        self.assertEqual(w._merge_set_queue_state(str(direction_queued)),
                         ("已加入队列", False))
        w._merge_queue = []

        output = Path(self.tmp, "114")
        output.mkdir()
        for direction in ("前", "右", "后", "左"):
            (output / f"{direction}_merged.mp4").touch()
        self.assertEqual(w._merge_set_queue_state(str(complete)),
                         ("已有四路成品", False))
        self.assertEqual(w._merge_set_queue_state(str(available)),
                         ("未加入", True))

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

    def test_original_preview_on_restart_and_task_change(self):
        path = os.path.join(self.tmp, "settings.json")
        data = {"settings_rev": 6, "preview_quality": 540,
                "custom_performance_profile": {"preview_quality": 720}}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        with mock.patch("src.config.config_path", return_value=path):
            loaded = load_settings()
        self.assertEqual(loaded.preview_quality, 0)
        self.assertNotIn("preview_quality", loaded.custom_performance_profile)
        w = self.w
        self.assertEqual(w._settings_from_queue(data).preview_quality, 0)
        w._apply_set_settings(data)
        self.assertEqual(w.vplayer.quality_height(), 0)
        w.vplayer.set_quality(540)
        w._on_preview_quality(540)
        w._reset_preview_quality(reopen=True)
        self.assertEqual(w.settings.preview_quality, 0)
        self.assertEqual(w.vplayer.quality_height(), 0)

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
