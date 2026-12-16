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
from src.session_backup import load_session_snapshot, save_session_snapshot
from src.ui.main_window import MainWindow, _TaskRunBinding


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

    def test_reload_uses_confirmed_set_directory_when_hash_path_drifts(self):
        """素材时间戳变化后，完成状态仍要从原套目录读取。"""
        w = self.w
        source = w.files[0]
        with open(source, "wb") as f:
            f.write(b"fixture")
        batch = os.path.join(self.tmp, "原套")
        os.makedirs(batch)
        self.assertTrue(save_session_snapshot(
            w._jobs, {}, w.files, batch_dir=batch)[0])
        w._visible_set_folder = batch
        w._last_batch = os.path.join(self.tmp, "后台另一套")
        w._task_progress_active = False
        calls = []

        def saved(row, root):
            calls.append(root)
            return self._completed(), [batch, "任务", "a" * 16]

        with mock.patch.object(
                w, "_current_segment_output",
                return_value=os.path.join(self.tmp, "错误新套")), \
                mock.patch.object(w, "_read_saved_job_result", side_effect=saved):
            w._reload_job_results()
        self.assertEqual(calls, [batch, batch])
        self.assertEqual(w._task_results[0], "completed")

    def test_start_context_uses_visible_set_instead_of_unrelated_background_set(self):
        w = self.w
        visible_jobs = [{"no": 7, "ranges": "00:00:07-00:00:08", "count": 1}]
        w.files = [os.path.join(self.tmp, "可见套.mp4")]
        w._jobs = visible_jobs
        w._background_session = SimpleNamespace(
            files=[os.path.join(self.tmp, "后台套.mp4")],
            jobs=[{"no": 99, "ranges": "00:01:00-00:01:01", "count": 1}],
            settings=Settings())
        with mock.patch.object(w, "_viewing_background_set", return_value=False):
            background, pending, jobs = w._start_task_context()
        self.assertIsNone(background)
        self.assertEqual(pending, w.files)
        self.assertEqual(jobs, visible_jobs)

    def test_snapshot_source_set_is_repaired_only_for_matching_numeric_set(self):
        w = self.w
        base = os.path.join(self.tmp, "sources")
        files_120 = []
        files_122 = []
        for set_name, target in (("120", files_120), ("122", files_122)):
            folder = os.path.join(base, set_name)
            os.makedirs(folder)
            for name in ("前_merged.mp4", "右_merged.mp4",
                         "后_merged.mp4", "左_merged.mp4"):
                path = os.path.join(folder, name)
                with open(path, "wb"):
                    pass
                target.append(path)
        jobs = [{"no": 1, "master": files_122[1]}]
        repaired = w._coherent_source_files(
            os.path.join(self.tmp, "122"), jobs, files_120)
        self.assertEqual(
            {os.path.normcase(path) for path in repaired},
            {os.path.normcase(path) for path in files_122})
        self.assertIsNone(w._coherent_source_files(
            os.path.join(self.tmp, "120"), jobs, files_120))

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

    def test_return_to_active_worker_set_reloads_finished_rows(self):
        """切回正在运行的前台套时，也要从磁盘恢复已完成行。"""
        w = self.w
        source = w.files[0]
        with open(source, "wb") as f:
            f.write(b"fixture")
        batch = os.path.join(self.tmp, "前台套")
        os.makedirs(batch)
        self.assertTrue(save_session_snapshot(
            w._jobs, {}, w.files, batch_dir=batch)[0])
        w._visible_set_folder = batch
        w._task_progress_active = True
        w._active_paths = list(w.files)
        w.worker = mock.Mock()
        w._jobs_running_in_other_set = None
        w._current_task_index = 1
        w._task_results = {0: "running"}
        w._task_result_roots = {0: os.path.join(self.tmp, "别的套")}

        def saved(row, _root):
            self.assertEqual(row, 0)
            return self._completed(), [batch, "任务", "a" * 16]

        with mock.patch.object(w, "_read_saved_job_result", side_effect=saved), \
                mock.patch.object(w, "_current_segment_output", return_value=batch):
            w._reload_job_results(preserve_progress=True)
        self.assertEqual(w._task_results[0], "completed")
        self.assertNotIn(1, w._task_results)
        w.worker = None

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

    def test_switch_reconcile_discards_results_from_the_previous_set(self):
        """切套核对时旧套的完成/失败缓存不能残留到目标套。"""
        w = self.w
        w._task_results = {0: "completed", 1: "failed"}
        w._task_progress_values = {0: 100, 1: 100}
        w._task_result_roots = {0: self.tmp, 1: self.tmp}
        with mock.patch.object(
                w, "_read_saved_job_result", return_value=None), \
                mock.patch.object(w, "_current_segment_output", return_value=self.tmp):
            w._reload_job_results(preserve_progress=True, reconcile=True)
        self.assertEqual(w._task_results, {})
        self.assertEqual(w._task_progress_values, {})

    def test_failed_task_state_survives_switch_without_output_artifacts(self):
        """早失败任务没有成品目录时，切套仍要从本套终态记录恢复失败。"""
        w = self.w
        source = w.files[0]
        with open(source, "wb") as f:
            f.write(b"fixture")
        batch = os.path.join(self.tmp, "失败套")
        os.makedirs(batch)
        job = w._jobs[0]
        key = w._set_job_key(job, w.files)
        self.assertTrue(save_session_snapshot(
            w._jobs, {}, w.files, batch_dir=batch,
            context={"task_states": {
                key: {"result": "failed", "updated_at": "2026-12-11 20:00:00"}}})[0])
        w._visible_set_folder = batch
        with mock.patch.object(w, "_read_saved_job_result", return_value=None):
            w._reload_job_results(reconcile=True)
        self.assertEqual(w._task_results[0], "failed")
        self.assertEqual(w._task_progress_values[0], 100)

    def test_saving_task_definitions_keeps_terminal_state_ledger(self):
        """普通保存任务表不能把已记录的失败/待调整终态丢掉。"""
        w = self.w
        source = w.files[0]
        with open(source, "wb") as f:
            f.write(b"fixture")
        batch = os.path.join(self.tmp, "保留终态")
        os.makedirs(batch)
        key = w._set_job_key(w._jobs[0], w.files)
        self.assertTrue(save_session_snapshot(
            w._jobs, {}, w.files, batch_dir=batch,
            context={"task_states": {
                key: {"result": "pending", "updated_at": "2026-12-11 20:00:00"}}})[0])
        with mock.patch.object(w, "_remember_source_set"), \
                mock.patch.object(w, "_refresh_source_set_header"):
            self.assertTrue(w._save_set_tasks(
                batch, w._jobs, w.files))
        data = load_session_snapshot(batch_dir=batch) or {}
        self.assertEqual(data["task_states"][key]["result"], "pending")

    def test_reselect_raw_folder_without_snapshot(self):
        w = self.w
        w.files = []
        w._jobs = []
        folder = os.path.join(self.tmp, "车29")
        out = os.path.join(self.tmp, "输出")
        os.makedirs(folder)
        os.makedirs(out)
        source = os.path.join(folder, "前_merged.mp4")
        with open(source, "wb") as f:
            f.write(b"fixture")
        w.ed_out.setText(out)
        with mock.patch.object(w, "_start_probe"), mock.patch.object(w, "_prefetch_siblings"):
            w._switch_source_set(folder, out)
        self.assertEqual(w.files, [source])
        self.assertEqual(w._visible_set_folder, os.path.join(out, "车29"))
        batch = w._visible_set_folder
        self.assertIsNone(load_session_snapshot(batch_dir=batch))
        w._jobs = [{"no": 1, "ranges": "00:00:01-00:00:02", "count": 1}]
        self.assertTrue(w.save_current_tasks())
        saved = load_session_snapshot(batch_dir=batch)
        self.assertTrue(saved["manual"])
        w._jobs[0]["no"] = 2
        w._save_set_tasks(batch, w._jobs)
        w._update_saved_task_states(batch, w.files, w._jobs, "failed")
        self.assertEqual(load_session_snapshot(batch_dir=batch), saved)
        self.assertEqual(w._read_set(batch_dir=batch)["jobs"][0]["no"], 2)
        self.assertTrue(w.save_current_tasks())
        self.assertEqual(load_session_snapshot(batch_dir=batch)["jobs"][0]["no"], 2)
        self.assertIsNone(load_session_snapshot())
        self.assertEqual(w._forget_set_record(batch, merge=False), "")
        self.assertIsNone(w._read_set(batch_dir=batch))
        self.assertIsNone(load_session_snapshot(batch_dir=batch))
        self.assertIsNone(load_session_snapshot(batch_dir=out))

    def test_delete_reselect_enqueue_and_switch(self):
        w = self.w
        w.files, w._jobs = [], []
        out = os.path.join(self.tmp, "输出")
        os.makedirs(out)
        w.ed_out.setText(out)
        folders = [os.path.join(self.tmp, name) for name in ("车29", "车30")]
        for folder in folders:
            os.makedirs(folder)
            with open(os.path.join(folder, "前_merged.mp4"), "wb") as f:
                f.write(b"fixture")
        with mock.patch.object(w, "_start_probe"), mock.patch.object(w, "_prefetch_siblings"), \
                mock.patch.object(w, "_continue_work_queue"), \
                mock.patch("src.ui.main_window.save_set_queue", return_value=(True, "")), \
                mock.patch("src.ui.main_window.QMessageBox.critical") as error:
            w._switch_source_set(folders[0], out)
            batch = os.path.join(out, "车29")
            w._jobs = [{"no": 24, "ranges": "00:00:01-00:00:02", "count": 1}]
            self.assertTrue(w.save_current_tasks())
            w._enqueue_set_output([0], batch=True)
            self.assertEqual(w._set_output_rows(), {0})
            self.assertEqual(w._forget_set_record(batch, merge=False), "")
            self.assertFalse(w._set_work)
            w._switch_source_set(folders[0], out)
            self.assertFalse(w._jobs)
            w._jobs = [{"no": 65, "ranges": "00:00:03-00:00:04", "count": 1}]
            w._enqueue_set_output([0], batch=True)
            w._switch_source_set(folders[1], out)
            w._switch_source_set(batch, out)
            error.assert_not_called()
            self.assertEqual([j["no"] for j in w._jobs], [65])
            self.assertEqual(w._task_progress_text(0), "排队")
            self.assertEqual(len(w._set_work), 1)
            self.assertEqual(w._set_work[0].folder, batch)
            self.assertIsNone(load_session_snapshot(batch_dir=batch))
            self.assertIsNone(load_session_snapshot(batch_dir=out))

    def test_switch_twice_while_same_row_is_running(self):
        from src.paths import source_set_dir
        w = self.w
        w._jobs.append({"no": 3, "ranges": "00:00:05-00:00:06", "count": 1})
        paths = [os.path.join(self.tmp, name, "前_merged.mp4") for name in ("041", "042")]
        out = os.path.join(self.tmp, "输出")
        roots = []
        for path in paths:
            os.makedirs(os.path.dirname(path))
            with open(path, "wb") as f:
                f.write(b"fixture")
            roots.append(source_set_dir(out, [path], create=True))
            self.assertTrue(save_session_snapshot(w._jobs, {}, [path], batch_dir=roots[-1])[0])
        w.files = [paths[0]]
        w.ed_out.setText(out)
        w._last_batch = roots[0]
        w._active_paths = w.files
        w.worker = mock.Mock(cancelled=False)
        w._task_progress_active = True
        w._current_task_index = 0
        w._task_run_rows = [2, 1]
        run_jobs = tuple(w._jobs[row] for row in w._task_run_rows)
        w._task_run_binding = _TaskRunBinding(
            roots[0], (paths[0],), run_jobs,
            tuple(w._set_job_key(job, [paths[0]]) for job in run_jobs))
        w._task_progress_values = {2: 35}
        def saved(row, root):
            if root == roots[0]:
                self.assertNotEqual(row, 2)
                if row == 1:
                    return None
            if root == roots[1] and row == 2:
                return SimpleNamespace(result="failed", locations=[], issues=[]), [root, "任务", "a" * 16]
            return self._completed(), [root, "任务", "a" * 16]
        try:
            with mock.patch.object(w, "_start_probe"), mock.patch.object(w, "_prefetch_siblings"), \
                    mock.patch.object(w, "_read_saved_job_result", side_effect=saved), \
                    mock.patch("src.ui.main_window.QMessageBox.critical") as error:
                # 旧版重新选素材时可能在输出根目录留下同套快照。
                old = [*w._jobs[:-1], dict(w._jobs[-1], no=65)]
                self.assertTrue(save_session_snapshot(old, {}, w.files, batch_dir=out)[0])
                w.settings.source_set_history = [out, roots[0], roots[1]]
                self.assertEqual([p for p, _ in w._source_set_choices(out)], roots)
                for pct in (60, 85):
                    w._switch_source_set(roots[1], out)
                    error.assert_not_called()
                    self.assertEqual(w.files, [paths[1]])
                    w._set_task_progress(0, pct)
                    self.assertEqual(w._task_progress_values, {0: 100, 1: 100, 2: 100})
                    self.assertEqual(w._task_progress_text(2), "失败")
                    w._switch_source_set(out if pct == 85 else roots[0], out)
                    error.assert_not_called()
                    self.assertEqual(w.files, [paths[0]])
                    self.assertEqual(w._task_progress_text(0), "100%")
                    self.assertEqual(w._visible_set_folder, roots[0])
                    self.assertIsNone(w._background_session)
                    self.assertEqual(w._task_progress_text(2), f"{pct}%")
                w._switch_source_set(roots[1], out)
                w._on_task_finished(0, "completed")
                w._on_task_started(1, 2)
                w._set_task_progress(1, 24)
                self.assertEqual(w._task_progress_text(2), "失败")
                self.assertEqual(w._task_progress_text(1), "100%")
                w._switch_source_set(roots[0], out)
                error.assert_not_called()
                self.assertEqual(w._task_progress_text(2), "100%")
                self.assertEqual(w._task_progress_text(1), "24%")
        finally:
            w.worker = None
            w._task_run_binding = None
            w._task_progress_active = False

    def test_background_same_row_and_sequential_snapshot(self):
        w = self.w
        with open(w.files[0], "wb") as f:
            f.write(b"fixture")
        jobs = w._jobs
        files = list(w.files)
        self.assertTrue(save_session_snapshot(jobs, {}, files, batch_dir=self.tmp)[0])
        w._last_batch = self.tmp
        w._active_paths = files
        w._task_progress_active = True
        w._task_run_rows = [1]
        w._jobs_running_in_other_set = jobs
        w._background_set_context = {"task_states": {}}
        w.files = [os.path.join(self.tmp, "另一套.mp4")]
        w._jobs = [dict(job) for job in jobs]
        w._task_results = {1: "completed"}
        w._task_progress_values = {1: 100}
        w._on_task_started(0, 1)
        self.assertEqual(w._task_progress_text(1), "100%")
        w._on_segment_issue(files[0], 1, "待调整", self.tmp, True, 0)
        w._on_task_finished(0, "failed")
        self.assertEqual(w._execution_state.results, {1: "pending"})
        self.assertEqual(w._task_results, {1: "completed"})
        self.assertEqual(w._task_issues, {})
        self.assertEqual(w._unstarted_job_rows(), [0])
        self.assertTrue(w._save_background_jobs(self.tmp, jobs, files)[0])
        states = w._saved_task_states(self.tmp)
        self.assertNotIn(w._set_job_key(jobs[0], files), states)
        self.assertEqual(states[w._set_job_key(jobs[1], files)]["result"], "pending")
        w._task_run_rows = [0]
        w._on_task_started(0, 1)
        w._on_task_finished(0, "completed")
        self.assertEqual(w._task_progress_text(0), "未开始")
        self.assertEqual(w._task_progress_text(1), "100%")
        w._task_progress_active = False
        w._jobs_running_in_other_set = None
        w.files, w._jobs = files, jobs
        w._visible_set_folder = self.tmp
        def saved(row, root):
            return None if row else (self._completed(), [root, "任务", "a" * 16])
        with mock.patch.object(w, "_read_saved_job_result", side_effect=saved):
            w._reload_job_results(reconcile=True)
        self.assertEqual(w._task_results, {0: "completed", 1: "pending"})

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
