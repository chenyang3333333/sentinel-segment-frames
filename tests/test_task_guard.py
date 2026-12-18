"""分段、抽帧、合并和待调整复验同一时间只允许运行一个。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QMessageBox        # noqa: E402

from src.config import Settings                            # noqa: E402
from src.paths import source_set_dir                        # noqa: E402
from src.task_outputs import task_output_ref                # noqa: E402
from src.ui.main_window import MainWindow, _SetMerge, _SetOutput, _SetScan  # noqa: E402
from src.clock import ClockAnchor                          # noqa: E402
from src.session_backup import load_session_snapshot, save_session_snapshot  # noqa: E402
from src.set_queue import load_queue as load_set_queue              # noqa: E402
from src.worker import JobWorker                            # noqa: E402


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

    def test_background_scan_without_tasks_survives_restart_and_delete(self):
        from src.session_backup import delete_session_snapshot, has_batch_snapshot
        w = self.w
        path = str(Path(self.tmp, "前.mp4"))
        Path(path).touch()
        folder = str(Path(self.tmp, "输出", "甲"))
        scan = _SetScan((path,), folder, {})
        w._active_set_scan = scan
        w._set_scan_updates[path] = {"clock_done": True, "defect_done": True, "freezes": [{"pts": 5}]}
        w._save_completed_scan(scan)
        w._active_set_scan = None
        w._set_drafts.clear()
        self.assertTrue(has_batch_snapshot(folder))
        self.assertIsNone(load_session_snapshot(batch_dir=folder))
        data = w._read_set(batch_dir=folder)
        self.assertEqual(data["jobs"], [])
        self.assertEqual(w._restore_scan_records(data, [path]), 1)
        self.assertEqual(w._track_data[path]["freezes"], [{"pts": 5}])
        self.assertTrue(delete_session_snapshot(batch_dir=folder)[0])
        self.assertIsNone(w._read_set(batch_dir=folder))

    def test_exit_yes_saves_scan_only_sets_and_blocks_on_failure(self):
        w = self.w
        folders = [str(Path(self.tmp, name)) for name in ("甲", "乙")]
        for folder in folders:
            path = str(Path(folder, "前.mp4"))
            w._stage_set([], {}, [path], batch_dir=folder,
                         context={"scan_records": {path: {"clock_done": True}}})
        with (mock.patch.dict(os.environ, {"QT_QPA_PLATFORM": "windows"}),
              mock.patch.object(w, "isVisible", return_value=True),
              mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
              mock.patch.object(QMessageBox, "warning") as warn):
            with mock.patch("src.ui.main_window.save_session_snapshot",
                            side_effect=[(False, "只读"), (True, "")]) as save:
                self.assertFalse(w._save_before_exit())
                self.assertEqual(save.call_count, 2)
                warn.assert_called_once()
            self.assertTrue(w._save_before_exit())
        for folder in folders:
            self.assertTrue(load_session_snapshot(batch_dir=folder)["scan_records"])

    def test_remove_discovered_merge_set_from_menu(self):
        from PyQt6.QtWidgets import QDialog, QTreeWidget, QMenu
        w = self.w
        roots = [str(Path(self.tmp, name)) for name in ("车21", "车20")]
        for folder in roots:
            camera = Path(folder, "前")
            camera.mkdir(parents=True)
            (camera / "a.mp4").touch()
        seen = []
        def menu_action(menu, pos):
            action = menu.actions()[0]
            seen.append(action.isEnabled())
            return action if action.isEnabled() else None
        def inspect(dialog):
            dialog.show()
            table = dialog.findChild(QTreeWidget)
            if not seen:
                item = table.topLevelItem(0)
                table.customContextMenuRequested.emit(table.visualItemRect(item).center())
            seen.append([table.topLevelItem(i).text(0) for i in range(table.topLevelItemCount())])
            dialog.hide()
            return QDialog.DialogCode.Rejected
        with (mock.patch.object(QDialog, "exec", new=inspect),
              mock.patch.object(QMenu, "exec", new=menu_action),
              mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
              mock.patch.object(w, "_merge_set_candidates", return_value=[(r, 1) for r in roots])):
            w._pick_merge_set_folder(self.tmp)
            w._pick_merge_set_folder(self.tmp)
            w._unhide_merge_set(roots[0])
            w._pick_merge_set_folder(self.tmp)
        self.assertEqual(seen, [True, ["车20"], ["车20"], ["车21", "车20"]])
        self.assertTrue(Path(roots[0], "前", "a.mp4").exists())

    def test_missing_merge_folder_can_be_removed(self):
        from PyQt6.QtWidgets import QDialog, QTreeWidget, QMenu
        w = self.w
        folder = str(Path(self.tmp, "车31"))
        w._merge_tasks = [dict(folder=str(Path(folder, cam)), source_root=folder,
                               status="待处理", progress="0%", output="") for cam in "前右后左"]
        self.assertTrue(w.save_current_tasks())
        self.assertIn("合成记录 4 路（运行 0 路）", w.status_label.text())
        def inspect(dialog):
            dialog.show()
            table = dialog.findChild(QTreeWidget)
            item = table.topLevelItem(0)
            self.assertIn("目录不可用", item.text(7))
            table.customContextMenuRequested.emit(table.visualItemRect(item).center())
            self.assertEqual(table.topLevelItemCount(), 0)
            dialog.hide()
            return QDialog.DialogCode.Rejected
        with (mock.patch.object(QDialog, "exec", new=inspect),
              mock.patch.object(QMenu, "exec", new=lambda menu, pos: menu.actions()[0]),
              mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes)):
            w._pick_merge_set_folder(self.tmp)
        self.assertFalse(w._merge_tasks)
        from src.set_queue import load_merge_session
        self.assertFalse(load_merge_session().get("tasks"))

    def test_global_save_and_queue_first_restore(self):
        from src.set_queue import load_merge_session
        w = self.w
        out = str(Path(self.tmp, "输出"))
        w.ed_out.setText(out)
        roots, files = [], []
        for name in ("甲", "乙"):
            path = Path(self.tmp, name, "前_merged.mp4")
            path.parent.mkdir()
            path.touch()
            files.append([str(path)])
            roots.append(source_set_dir(out, files[-1], create=True))
        w.files = files[0]
        w._visible_set_folder = roots[0]
        w._jobs = [{"no": 65, "name": "重选", "ranges": "00:00:04-00:00:06"}]
        other = [{"no": 7, "name": "另一套", "ranges": "00:00:01-00:00:03"}]
        w._stage_set(other, {}, files[1], batch_dir=roots[1])
        w._active_set_scan = _SetScan(tuple(files[1]), roots[1], {})
        w._rescan_queue = [(files[1][0], "clock")]
        w._set_scan_updates[files[1][0]] = {"clock_done": True, "duration": 23}
        w._merge_tasks = [{"source_root": self.tmp, "folder": str(Path(self.tmp, "甲")),
                           "status": "待处理", "progress": "0%", "output": ""}]
        w._merge_queue = [w._merge_tasks[0]["folder"]]
        w._pending_job_rows.append(0)
        self.assertTrue(w.save_current_tasks())
        self.assertEqual(len(load_merge_session()["tasks"]), 1)
        self.assertEqual(load_session_snapshot(batch_dir=roots[0])["jobs"][0]["no"], 65)
        second = load_session_snapshot(batch_dir=roots[1])
        self.assertEqual(second["jobs"], other)
        self.assertEqual(second["scan_records"][files[1][0]]["duration"], 23)
        items = load_set_queue()
        self.assertEqual([i["type"] for i in items], ["scan", "output", "merge"])
        self.assertEqual(items[0]["remaining"], [[files[1][0], "clock"]])
        w._pending_job_rows.clear()
        w._active_set_scan = None
        w._rescan_queue.clear()
        w._merge_queue.clear()
        w._merge_tasks.clear()
        w._restore_merge_session()
        self.assertEqual(len(w._merge_tasks), 1)
        w._set_drafts.clear()
        w._jobs = [dict(w._jobs[0], no=24)]
        save_session_snapshot(w._jobs, {}, files[0], batch_dir=roots[0])
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                mock.patch.object(w, "_continue_work_queue"):
            w._restore_set_queue()
        self.assertEqual([j["no"] for j in w._jobs], [65])
        self.assertEqual(w._set_output_rows(), {0})
        self.assertEqual(w._task_progress_text(0), "排队")
        w._set_work = type(w._set_work)(v for v in w._set_work if isinstance(v, _SetOutput))
        w._jobs = [dict(w._jobs[0])]
        with mock.patch.object(w, "_continue_work_queue"):
            self.assertTrue(w._start_next_set_work())
        self.assertEqual(list(w._pending_job_rows), [0])

    def test_switch_dialog_tables_and_filter(self):
        from PyQt6.QtWidgets import QDialog, QTreeWidget, QLineEdit
        w = self.w
        out = str(Path(self.tmp, "输出"))
        path = Path(self.tmp, "车10", "前_merged.mp4")
        path.parent.mkdir()
        path.touch()
        folder = source_set_dir(out, [str(path)], create=True)
        w.files = [str(path)]
        w._jobs = [{"no": i, "ranges": "00:00:01-00:00:02"} for i in (1, 2, 3)]
        w._task_results = {0: "completed", 1: "pending"}
        w._stage_set(w._jobs, {}, w.files, batch_dir=folder)
        w._merge_tasks = [{"source_root": str(path.parent), "folder": str(path.parent / "前"),
                           "status": "完成", "progress": "100%"}]
        rows = []
        def inspect(dialog):
            dialog.show()
            table = dialog.findChild(QTreeWidget)
            query = dialog.findChild(QLineEdit)
            item = table.topLevelItem(0)
            rows.append([item.text(i) for i in range(8)])
            query.setText("不存在")
            self.assertTrue(item.isHidden())
            query.setText("车10")
            self.assertFalse(item.isHidden())
            dialog.hide()
            return QDialog.DialogCode.Accepted
        with mock.patch.object(QDialog, "exec", new=inspect), \
                mock.patch.object(w, "_merge_set_candidates", return_value=[(str(path.parent), 4)]):
            self.assertEqual(w._pick_source_set_folder(out), folder)
            self.assertEqual(w._pick_merge_set_folder(self.tmp), str(path.parent))
        self.assertEqual(rows[0][1:5], ["3", "1", "1", "1"])
        self.assertEqual(rows[1][1:5], ["4", "1", "0", "3"])
        self.assertTrue(all("未保存" in row[7] for row in rows))

    def test_decline_retry_never_queues_or_deletes(self):
        w = self.w
        w._jobs = [{"no": 23, "name": "靠近", "ranges": "00:00:01-00:00:03"}]
        w._task_results = {0: "pending"}
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as ask, \
                mock.patch.object(w, "_trash_job_outputs") as trash, mock.patch.object(w, "_start_task") as start:
            w.start_job_one(0)
            self.assertIn("任务 23", ask.call_args.args[2])
            self.assertFalse(w._pending_job_rows)
            self.assertFalse(w._set_work)
            trash.assert_not_called()
            start.assert_not_called()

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

    @mock.patch.object(QMessageBox, "question", new=mock.Mock(return_value=QMessageBox.StandardButton.Yes))
    def test_retry_cleans_only_its_outputs_before_starting(self):
        w = self.w
        base = Path(self.tmp)
        source = base / "素材" / "前.mp4"
        source.parent.mkdir()
        source.touch()
        w.files = [str(source)]
        output = base / "输出"
        w.ed_out.setText(str(output))
        root = Path(source_set_dir(str(output), w.files, create=True))
        jobs = [{"no": i, "name": name, "ranges": "00:00:01-00:00:02", "master": str(source)}
                for i, name in enumerate(("旧任务名", "其他任务"), 1)]
        outputs = []
        for job in jobs:
            _, name, identity = task_output_ref(str(root), w.files, job, job["no"])
            video = root / "前" / "前置主镜头" / f"{name}.mp4"
            video.parent.mkdir(parents=True, exist_ok=True)
            video.touch()
            record = root / "_记录" / "前置主镜头" / name
            record.mkdir(parents=True)
            (record / "manifest.json").write_text(json.dumps({
                "params": {"task_identity": identity},
                "segments": [{"rel_path": str(video.relative_to(root))}],
            }), encoding="utf-8")
            outputs.append((video, record))
        jobs[0]["output_refs"] = [task_output_ref(str(root), w.files, jobs[0], 1)]
        jobs[0]["name"] = "新任务名"
        w._jobs = jobs
        w._task_results[0] = "completed"
        w._refresh_jobs()
        moved = []
        fail = True

        def trash(path):
            moved.append(Path(path))
            return not fail, path

        def build_worker(*args, **kwargs):
            self.assertEqual(moved, list(outputs[0]))
            self.assertEqual([job["name"] for job in kwargs["jobs"]], ["新任务名"])
            return mock.Mock()

        with mock.patch("src.ui.main_window.QFile.moveToTrash", side_effect=trash), \
                mock.patch("src.ui.main_window.JobWorker", side_effect=build_worker) as worker, \
                mock.patch.object(QMessageBox, "warning") as warning:
            w.tbl_jobs.cellWidget(0, 6).click()
            warning.assert_called_once()
            worker.assert_not_called()
            self.assertEqual(moved, [outputs[0][0]])

            fail = False
            moved.clear()
            w.tbl_jobs.cellWidget(0, 6).click()
            worker.assert_called_once()
        self.assertEqual(len(w._jobs), 2)
        self.assertTrue(all(path.exists() for path in outputs[1]))

    @mock.patch.object(QMessageBox, "question", new=mock.Mock(return_value=QMessageBox.StandardButton.Yes))
    def test_retry_waits_until_background_job_finishes(self):
        w = self.w
        w._jobs = [{"no": 1}, {"no": 2}]
        w._task_results[1] = "failed"
        w._join_task = object()
        with mock.patch.object(w, "_start_task") as start:
            w.start_job_one(1)
            start.assert_not_called()
            w._join_task = None
            self.w._continue_work_queue()
            start.assert_called_once_with("both", only_row=1, replace_previous=True)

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

    def test_merge_queues_while_repair_is_running(self):
        self.w.cmb_merge_mode.setCurrentIndex(0)
        self.w.ed_merge_root.setText(self.tmp)
        self.w._repair_task = object()
        self.w._merge_tasks = [{"folder": self.tmp}]
        self.w.start_merge_all()
        self.assertEqual(self.w._merge_queue, [])
        self.assertTrue(any(isinstance(work, _SetMerge) for work in self.w._set_work))

    def test_merge_button_stays_available_then_shows_queued_during_segmentation(self):
        """分段运行时合并按钮应稳定可点；入队后明确变成“合并已排队”。"""
        w = self.w
        w.cmb_merge_mode.setCurrentIndex(0)
        w.ed_merge_root.setText(self.tmp)
        w._merge_tasks = [{"folder": self.tmp, "source_root": self.tmp}]
        w.worker = object()
        w._refresh_merge_start_button()
        self.assertTrue(w.btn_join.isEnabled())
        self.assertEqual(w.btn_join.text(), "开始处理")

        with mock.patch.object(w, "_save_set_queue"), \
                mock.patch.object(w, "_refresh_source_set_header"):
            w.start_merge_all()

        self.assertEqual(w.btn_join.text(), "合并已排队")
        self.assertFalse(w.btn_join.isEnabled())
        self.assertIn("等待当前任务完成", w.status_label.text())
        self.assertTrue(any(isinstance(work, _SetMerge) for work in w._set_work))

        # 程序化重复点击也不能再排入第二份。
        count = len(w._set_work)
        with mock.patch.object(w, "_save_set_queue"):
            w.start_merge_all()
        self.assertEqual(len(w._set_work), count)

        w.worker = None
        w._set_work.clear()
        w._refresh_merge_start_button()
        self.assertTrue(w.btn_join.isEnabled())
        self.assertEqual(w.btn_join.text(), "开始处理")

    def test_task_center_lists_running_and_pending_and_can_reorder(self):
        """统一任务中心应包含运行任务、来源套、预计等待并支持队列排序。"""
        w = self.w
        source_a = Path(self.tmp, "113", "前.mp4")
        source_b = Path(self.tmp, "114", "前.mp4")
        source_a.parent.mkdir()
        source_b.parent.mkdir()
        source_a.touch()
        source_b.touch()
        w.files = [str(source_a)]
        w._active_paths = [str(source_a)]
        w._last_batch = str(source_a.parent)
        w.worker = object()
        first = _SetScan((str(source_a),), str(source_a.parent), {})
        second = _SetScan((str(source_b),), str(source_b.parent), {})
        w._set_work.extend([first, second])
        with mock.patch.object(w, "_save_set_queue"):
            self.assertTrue(w._move_set_work(1, -1))
        self.assertIs(w._set_work[0], second)
        active, pending = w._task_center_counts()
        self.assertEqual((active, pending), (1, 2))
        rows = w._task_center_rows()
        self.assertEqual(rows[0]["kind"], "分段/抽帧")
        self.assertIn("扫描", [row["kind"] for row in rows])
        self.assertIn("113", [row["set"] for row in rows])
        self.assertTrue(all(row["eta"] for row in rows))
        w.worker = None

    def test_starting_a_set_claims_duplicate_queue_instead_of_running_twice(self):
        """前台开始应认领同套原排队任务，重复点开始也不能把队列翻倍。"""
        w = self.w
        folder = Path(self.tmp) / "输出" / "114"
        folder.mkdir(parents=True)
        files = [str(Path(self.tmp) / "114" / "前_merged.mp4")]
        Path(files[0]).parent.mkdir(parents=True)
        Path(files[0]).touch()
        jobs = [
            {"no": 1, "name": "任务一", "ranges": "00:00:01-00:00:02",
             "master": files[0]},
            {"no": 2, "name": "任务二", "ranges": "00:00:03-00:00:04",
             "master": files[0]},
        ]
        work = _SetOutput(
            tuple(files), str(folder), jobs,
            [(jobs[0], False), (jobs[0], False), (jobs[1], False)],
            Settings(), batch=True)
        w.files = files
        w._set_work.append(work)

        with mock.patch.object(w, "_save_set_queue"), \
                mock.patch.object(w, "_refresh_source_set_header"):
            self.assertEqual(w._dedupe_output_requested(work), 1)
            self.assertEqual(
                [job["no"] for job, _retry in work.requested], [1, 2])
            self.assertEqual(w._claim_queued_output(
                str(folder), files, [jobs[0]]), 1)
        self.assertEqual(
            [job["no"] for job, _retry in work.requested], [2])

        with mock.patch.object(w, "_save_set_queue"), \
                mock.patch.object(w, "_refresh_source_set_header"):
            self.assertEqual(w._claim_queued_output(
                str(folder), files, [jobs[1]]), 1)
        self.assertFalse(w._set_work)

    def test_duplicate_output_batches_for_same_set_are_merged(self):
        """同一套即使恢复出两个 output 批次，也只能保留一个顶层排队。"""
        w = self.w
        folder = str(Path(self.tmp) / "输出" / "114")
        files = [str(Path(self.tmp) / "114" / "前_merged.mp4")]
        jobs = [
            {"no": 1, "name": "任务一", "ranges": "00:00:01-00:00:02",
             "master": files[0]},
            {"no": 2, "name": "任务二", "ranges": "00:00:03-00:00:04",
             "master": files[0]},
        ]
        first = _SetOutput(
            tuple(files), folder, jobs, [(jobs[0], False)], Settings())
        second = _SetOutput(
            tuple(files), folder, jobs, [(jobs[1], False)], Settings())
        w._set_work.extend([first, second])
        with mock.patch.object(w, "_refresh_source_set_header"):
            self.assertEqual(w._normalize_set_work_queue(), 1)
        self.assertEqual(len(w._set_work), 1)
        merged = w._set_work[0]
        self.assertIsInstance(merged, _SetOutput)
        self.assertEqual(
            [job["no"] for job, _retry in merged.requested], [1, 2])

    def test_merge_duplicate_is_classified_and_safe_cleanup_keeps_failure(self):
        w = self.w
        output = str(Path(self.tmp, "113", "前_merged.mp4"))
        task = {"folder": str(Path(self.tmp, "113", "前")), "status": "处理中",
                "output": output, "progress": "0%"}
        w._merge_tasks = [
            {"folder": str(Path(self.tmp, "完成", "前")), "status": "完成"},
            task,
            {"folder": str(Path(self.tmp, "失败", "前")), "status": "失败",
             "error": "真实错误"},
        ]
        key = os.path.normcase(os.path.abspath(output))
        w._merge_task_by_output[key] = task
        w._merge_active[key] = mock.Mock()
        with mock.patch.object(w, "_run_next_merge"), \
                mock.patch.object(w, "_notify_completion"):
            w._on_merge_error(output, "已有同名合并结果或记录，请更换输出目录")
        self.assertEqual(task["status"], "重复")
        removed = w._clean_safe_merge_tasks()
        self.assertEqual(removed, 2)
        self.assertEqual(len(w._merge_tasks), 1)
        self.assertEqual(w._merge_tasks[0]["status"], "失败")

    def test_merge_queue_pause_keeps_current_running(self):
        w = self.w
        w._merge_queue = [str(Path(self.tmp, "114", "前"))]
        w._merge_active["active"] = mock.Mock()
        w.toggle_merge_queue_pause()
        self.assertTrue(w._merge_queue_paused)
        self.assertIn("当前 1 路继续", w.status_label.text())
        with mock.patch.object(w, "_run_next_merge") as run:
            w.toggle_merge_queue_pause()
        self.assertFalse(w._merge_queue_paused)
        run.assert_called_once()
        w._merge_active.clear()
        w._merge_queue.clear()

    def test_batch_queue_pause_keeps_current_worker_running(self):
        w = self.w
        w.worker = mock.Mock(cancelled=False)
        w._pending_job_rows.append(1)
        w.toggle_batch_queue_pause()
        self.assertTrue(w._batch_queue_paused)
        w.worker.pause.assert_not_called()
        self.assertIn("当前任务继续", w.status_label.text())
        with mock.patch.object(w, "_continue_work_queue") as resume:
            w.toggle_batch_queue_pause()
        self.assertFalse(w._batch_queue_paused)
        resume.assert_called_once()
        w.worker = None
        w._pending_job_rows.clear()

    def test_merge_mode_is_fixed_to_lossless_time_order(self):
        """合并方式固定为按视频时间顺序无损拼接，界面不显示、也不需要用户选择。"""
        w = self.w
        w._merge_tasks = [{"folder": self.tmp}]
        w.ed_merge_root.setText(self.tmp)
        self.assertEqual(w.cmb_merge_mode.count(), 1)
        self.assertEqual(w.cmb_merge_mode.currentData(), "file")
        self.assertFalse(w.cmb_merge_mode.isVisible())
        self.assertFalse(w.cmb_merge_encoder.isVisible())
        self.assertTrue(w.btn_join.isEnabled())
        with mock.patch.object(w, "_run_next_merge") as run:
            w.start_merge_all()
        run.assert_called_once()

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
        batch = source_set_dir(self.tmp, [source])
        with mock.patch.object(self.w, "_pick_source_set_folder", return_value=batch), \
                mock.patch.object(self.w, "_start_probe"), \
                mock.patch.object(self.w, "_prefetch_siblings"), \
                mock.patch.object(self.w, "_start_task") as start:
            self.w.choose_source_set()
        start.assert_not_called()
        self.assertEqual(self.w.files, [source])
        self.assertEqual(self.w._jobs[0]["name"], "靠近")
        self.assertIn(os.path.basename(batch), self.w.lbl_source_set.text())

    def test_switch_accepts_snapshot_after_source_mtime_changes(self):
        """素材被复制/touch 后 size 或 mtime 变了，仍按快照目录切回去。"""
        source = os.path.join(self.tmp, "前.mp4")
        with open(source, "wb") as f:
            f.write(b"fixture")
        output = os.path.join(self.tmp, "输出")
        os.makedirs(output, exist_ok=True)
        self.w.ed_out.setText(output)
        self.w.files = [source]
        self.w._jobs = [{"no": 1, "name": "靠近", "master": source,
                         "ranges": "00:00:01-00:00:02"}]
        self.assertTrue(self.w.save_current_tasks())
        batch = source_set_dir(output, [source])
        self.w.clear_queue()
        self.w._jobs = []
        os.utime(source, (time.time() + 30, time.time() + 30))
        with mock.patch.object(self.w, "_start_probe"), \
                mock.patch.object(self.w, "_prefetch_siblings"):
            self.w._switch_source_set(batch, output)
        self.assertEqual(self.w.files, [source])
        self.assertEqual(self.w._jobs[0]["name"], "靠近")
        self.assertIn(os.path.basename(batch), self.w.lbl_source_set.text())

    def test_switch_can_clear_target_tasks_and_caches(self):
        """勾了「切换后清空」：目标套任务不恢复，运行缓存一起清掉。"""
        from src.session_backup import load_session_snapshot
        source = os.path.join(self.tmp, "前.mp4")
        with open(source, "wb") as f:
            f.write(b"fixture")
        output = os.path.join(self.tmp, "输出")
        os.makedirs(output, exist_ok=True)
        self.w.ed_out.setText(output)
        self.w.files = [source]
        self.w._jobs = [{"no": 1, "name": "靠近", "master": source,
                         "ranges": "00:00:01-00:00:02"}]
        self.assertTrue(self.w.save_current_tasks())
        batch = source_set_dir(output, [source])
        self.w.clear_queue()
        self.w._jobs = []
        self.w._defect_cache[source] = object()
        with mock.patch.object(self.w, "_start_probe"), \
                mock.patch.object(self.w, "_prefetch_siblings"), \
                mock.patch("src.ui.main_window.clear_clock_cache") as clock_clear, \
                mock.patch("src.ui.main_window.clear_proxy_cache") as proxy_clear:
            self.w._switch_source_set(batch, output, clear=True)
        self.assertEqual(self.w.files, [source])
        self.assertEqual(self.w._jobs, [])
        self.assertEqual(self.w._defect_cache, {})
        clock_clear.assert_called_once()
        proxy_clear.assert_called_once()
        data = load_session_snapshot(batch_dir=batch) or {}
        self.assertEqual(data.get("jobs") or [], [])

    def test_switch_raw_folder_reuses_snapshot_after_mtime_changes(self):
        """直接选素材文件夹时，也要找回旧的套，而不是新建 _2 目录。"""
        source = os.path.join(self.tmp, "前.mp4")
        with open(source, "wb") as f:
            f.write(b"fixture")
        output = os.path.join(self.tmp, "输出")
        os.makedirs(output, exist_ok=True)
        self.w.ed_out.setText(output)
        self.w.files = [source]
        self.w._jobs = [{"no": 1, "name": "靠近", "master": source,
                         "ranges": "00:00:01-00:00:02"}]
        self.assertTrue(self.w.save_current_tasks())
        batch = source_set_dir(output, [source])
        self.w.clear_queue()
        self.w._jobs = []
        os.utime(source, (time.time() + 30, time.time() + 30))
        with mock.patch.object(self.w, "_start_probe"), \
                mock.patch.object(self.w, "_prefetch_siblings"):
            self.w._switch_source_set(self.tmp, output)
        self.assertEqual(self.w.files, [source])
        self.assertIn(os.path.basename(batch), self.w.lbl_source_set.text())
        self.assertFalse(os.path.isdir(batch + "_2"))

    def test_switch_relinks_missing_source_by_filename(self):
        """旧套素材丢了，选择新文件夹后按同名文件恢复并改写快照。"""
        old_folder = os.path.join(self.tmp, "旧")
        new_folder = os.path.join(self.tmp, "新")
        os.makedirs(old_folder)
        os.makedirs(new_folder)
        old = os.path.join(old_folder, "前.mp4")
        with open(old, "wb") as f:
            f.write(b"fixture")
        output = os.path.join(self.tmp, "输出")
        os.makedirs(output, exist_ok=True)
        self.w.ed_out.setText(output)
        self.w.files = [old]
        self.w._jobs = [{"no": 1, "name": "靠近", "master": old,
                         "ranges": "00:00:01-00:00:02"}]
        self.assertTrue(self.w.save_current_tasks())
        batch = source_set_dir(output, [old])
        self.w.clear_queue()
        self.w._jobs = []
        os.remove(old)
        new = os.path.join(new_folder, "前.mp4")
        with open(new, "wb") as f:
            f.write(b"fixture")
        with mock.patch.object(self.w, "_start_probe"), \
                mock.patch.object(self.w, "_prefetch_siblings"), \
                mock.patch.object(QMessageBox, "question",
                                  return_value=QMessageBox.StandardButton.Yes), \
                mock.patch.object(QMessageBox, "warning") as warn, \
                mock.patch("src.ui.main_window.QFileDialog.getExistingDirectory",
                           return_value=new_folder):
            self.w._switch_source_set(batch, output)
        warn.assert_not_called()
        self.assertEqual(self.w.files, [new])
        self.assertEqual(self.w._jobs[0]["master"], new)
        self.assertEqual(self.w._read_set(batch_dir=batch)["files"], [new])

    def test_switch_skips_saving_current_set_after_its_files_are_deleted(self):
        """当前套文件被删除后，不应因保存失效路径而阻止切换到其他套。"""
        base = Path(self.tmp)
        old_source = base / "旧" / "前_merged.mp4"
        target_source = base / "新" / "前_merged.mp4"
        old_source.parent.mkdir()
        target_source.parent.mkdir()
        old_source.write_bytes(b"old")
        target_source.write_bytes(b"new")
        output = base / "输出"
        output.mkdir()
        old_batch = source_set_dir(str(output), [str(old_source)], create=True)
        target_batch = source_set_dir(str(output), [str(target_source)], create=True)
        self.assertTrue(save_session_snapshot(
            [{"no": 1, "name": "旧任务", "master": str(old_source)}],
            {}, [str(old_source)], batch_dir=old_batch)[0])
        self.assertTrue(save_session_snapshot(
            [], {}, [str(target_source)], batch_dir=target_batch)[0])

        self.w.ed_out.setText(str(output))
        self.w.files = [str(old_source)]
        self.w._jobs = [{"no": 1, "name": "旧任务", "master": str(old_source)}]
        os.remove(old_source)
        with mock.patch.object(self.w, "_start_probe"), \
                mock.patch.object(self.w, "_prefetch_siblings"), \
                mock.patch.object(QMessageBox, "warning") as warning:
            self.w._switch_source_set(target_batch, str(output))

        warning.assert_not_called()
        self.assertEqual(self.w.files, [str(target_source)])
        self.assertEqual(self.w._jobs, [])

    def test_scan_completion_merges_results_when_set_files_changed(self):
        """扫描期间套里增删了素材，已扫到的路径仍要写回快照。"""
        a = os.path.join(self.tmp, "前.mp4")
        with open(a, "wb") as f:
            f.write(b"a")
        output = os.path.join(self.tmp, "输出")
        os.makedirs(output, exist_ok=True)
        batch = source_set_dir(output, [a])
        self.assertTrue(save_session_snapshot([], {}, [a], batch_dir=batch)[0])
        self.w._active_set_scan = SimpleNamespace(files=("other",), folder=batch, media={})
        self.w._set_scan_updates = {
            a: {"clock_done": True, "jumps": [{"pts": 1.0, "delta": 2.0}]},
            os.path.join(self.tmp, "已删除.mp4"): {"clock_done": True},
        }
        self.w._save_completed_scan(SimpleNamespace(folder=batch, files=(a, "gone.mp4")))
        data = self.w._read_set(batch_dir=batch)
        self.assertIn(a, data["scan_records"])
        self.assertNotIn(os.path.join(self.tmp, "已删除.mp4"), data["scan_records"])
        self.assertEqual(data["scan_records"][a]["jumps"][0]["delta"], 2.0)

    def test_set_snapshot_can_use_background_files_instead_of_visible_files(self):
        visible = os.path.join(self.tmp, "099.mp4")
        background = os.path.join(self.tmp, "101.mp4")
        self.w.files = [visible]
        with mock.patch("src.ui.main_window.save_session_snapshot",
                        return_value=(True, "")) as save, \
                mock.patch.object(self.w, "_remember_source_set"), \
                mock.patch.object(self.w, "_refresh_source_set_header"):
            self.assertTrue(self.w._save_set_tasks(
                os.path.join(self.tmp, "101"), [{"no": 1}], [background]))
        save.assert_not_called()
        self.assertEqual(self.w._read_set(batch_dir=os.path.join(self.tmp, "101"))["files"], [background])

    def test_priority_drains_then_falls_back_to_other_work(self):
        w = self.w
        w.settings.parallel_scan = False
        w.settings.merge_priority = True
        scan = _SetScan(("a",), self.tmp, {})
        merge = _SetMerge((), self.tmp, [{"folder": "m"}], [], Settings(), self.tmp, "copy", "cpu")
        w._set_work.extend([scan, merge])
        with mock.patch.object(w, "_save_set_queue"), mock.patch.object(w, "_run_next_merge"), \
                mock.patch.object(w, "_begin_set_scan") as begin:
            self.assertTrue(w._start_next_set_work())
            begin.assert_not_called()
            self.assertEqual(w._merge_queue, ["m"])
            w._merge_queue.clear()
            self.assertTrue(w._start_next_set_work())
            begin.assert_called_once_with(scan)

    def test_no_background_scan_while_output_or_merge_is_active(self):
        w = self.w
        with mock.patch.object(w._scan_pool, "start") as start:
            for phase in ("idle", "merge", "segment"):
                w._active_phase = phase
                with mock.patch.object(w._system_cpu_sampler, "sample") as sample:
                    w._refresh_adaptive_limits()
                    sample.assert_not_called()
            w._merge_queue.append("m")
            w._load_defects("a")
            start.assert_not_called()
            w._load_clock("a")
            self.assertFalse(start.call_args.args[0].scan)
            w._merge_queue.clear()
            w._clock_single_inflight.clear()

    def test_preview_clock_does_not_block_output(self):
        w = self.w
        w.files = ["a", "b"]
        with mock.patch.object(w._scan_pool, "start") as start:
            for path in w.files:
                w._load_clock(path)
                self.assertFalse(start.call_args.args[0].scan)
        self.assertEqual(w._clock_single_inflight, set(w.files))
        self.assertFalse(w._scan_busy())
        self.assertFalse(w._needs_set_output_queue())
        w._jobs = [{"no": 1, "ranges": "09:01:28-09:02:36"}]
        with mock.patch.object(w, "_start_job_with_feedback") as launch:
            w.start_unstarted_jobs()
            launch.assert_called_once_with(0, retry=False)

    def test_explicit_clock_scan_still_blocks_output(self):
        w = self.w
        with mock.patch.object(w._scan_pool, "start") as start:
            w._load_clock("a", force=True)
            self.assertTrue(start.call_args.args[0].scan)
            self.assertTrue(w._scan_busy())
            w._on_clock_error("a", "取消")
            self.assertFalse(w._scan_busy())

    def test_merge_drains_four_without_starting_fifth(self):
        w = self.w
        w.settings.parallel_scan = True
        w._set_work.append(_SetScan(("a",), self.tmp, {}))
        w._merge_tasks = [{"folder": "fifth", "source_root": self.tmp}]
        w._merge_queue = ["fifth"]
        w._merge_active = {str(i): mock.Mock(paused=False) for i in range(4)}
        with mock.patch.object(w, "_start_merge_folder") as start, \
                mock.patch.object(w, "_save_set_queue"), mock.patch.object(w, "_continue_work_queue"):
            while w._merge_active:
                w._run_next_merge()
                self.assertEqual(w._merge_queue, ["fifth"])
                w._merge_active.popitem()
            w._run_next_merge()
            start.assert_not_called()
            self.assertFalse(w._merge_queue)
            self.assertEqual(w._set_work[0].tasks[0]["folder"], "fifth")
            w._set_work.clear()

    def test_merge_priority_and_scan_resume(self):
        w = self.w
        scan = _SetScan(("a", "b"), self.tmp, {})
        merge = _SetMerge((), self.tmp, [{"folder": "m"}], [], Settings(), self.tmp, "copy", "cpu")
        w.settings.merge_priority = True
        w._active_set_scan = scan
        w._rescan_queue = [("b", "clock")]
        w._rescan_inflight = {str(i): "clock" for i in range(4)}
        w._set_work.append(merge)
        with mock.patch.object(w, "_save_completed_scan"), mock.patch.object(w, "_save_set_queue"), \
                mock.patch.object(w, "_run_next_merge") as start:
            with mock.patch.object(w, "_launch_scan") as launch:
                while w._rescan_inflight:
                    w._pump_rescan()
                    self.assertIs(w._active_set_scan, scan)
                    w._rescan_inflight.popitem()
                launch.assert_not_called()
            w._pump_rescan()
            self.assertIsNone(w._active_set_scan)
            self.assertEqual(w._set_work[0].remaining, (("b", "clock"),))
            self.assertTrue(w._service_priority_scan())
            start.assert_called_once()
            self.assertEqual(w._merge_queue, ["m"])
        w._merge_queue.clear()
        w._set_work.clear()

    def test_fine_scan_is_a_single_output_prerequisite(self):
        w = self.w
        output = _SetOutput(("a", "b"), self.tmp, [], [], Settings(), True, "b")
        w._set_work.append(output)
        with mock.patch.object(w, "_save_set_queue"), mock.patch.object(w, "_start_batch") as start:
            self.assertTrue(w._start_next_set_work())
            start.assert_called_once_with(["b"], "clock", force=True, limit=1)
            self.assertIs(w._set_work[0], output)
            self.assertFalse(output.fine_path)
        w._active_set_scan = None
        w._set_work.clear()

    def test_priority_scan_waits_for_output_boundary_and_releases_worker(self):
        source = os.path.join(self.tmp, "前.mp4")
        with open(source, "wb") as f:
            f.write(b"fixture")
        output = os.path.join(self.tmp, "输出")
        os.makedirs(output, exist_ok=True)
        self.w.files = [source]
        self.w.ed_out.setText(output)
        self.w.settings.parallel_scan = True
        self.w.worker = mock.Mock(cancelled=False)
        try:
            self.w.worker.scan_priority_waiting.is_set.return_value = False
            with mock.patch.object(self.w, "_start_batch") as start:
                self.w.scan_all_queue()
                start.assert_not_called()
                self.w.worker.scan_priority_hold.set.assert_called()
                self.w.worker.scan_priority_waiting.is_set.return_value = True
                self.assertTrue(self.w._service_priority_scan())
            start.assert_called_once()
            self.assertIsNotNone(self.w._active_set_scan)
            self.assertFalse(self.w._set_work)
            self.w._active_set_scan = None
            self.w._service_priority_scan()
            self.w.worker.scan_priority_hold.clear.assert_called()
        finally:
            self.w.worker = None
            self.w._active_set_scan = None

    def test_set_queue_survives_new_window(self):
        """跨套扫描入队后落盘，新窗口能恢复。"""
        source = os.path.join(self.tmp, "前.mp4")
        with open(source, "wb") as f:
            f.write(b"fixture")
        output = os.path.join(self.tmp, "输出")
        os.makedirs(output, exist_ok=True)
        self.w.files = [source]
        self.w.ed_out.setText(output)
        self.w.worker = object()
        with mock.patch.object(self.w, "_start_batch"), \
                mock.patch.object(self.w, "_continue_work_queue"):
            self.w.scan_all_queue()
        self.w.worker = None
        self.assertIn("任务 2", self.w.btn_set_queue.text())
        items = load_set_queue()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["type"], "scan")
        self.assertEqual(items[0]["files"], [source])

        self.w._set_work.clear()
        with mock.patch.object(QMessageBox, "question",
                               return_value=QMessageBox.StandardButton.Yes), \
                mock.patch.object(self.w, "_continue_work_queue"):
            self.w._restore_set_queue()
        self.assertEqual(len(self.w._set_work), 1)

    def test_switch_restores_per_set_settings_and_output_root(self):
        """每套的采样参数和输出根跟着快照走，不沿用上一套的全局值。"""
        base = Path(self.tmp)
        first, second = base / "甲", base / "乙"
        for folder in (first, second):
            folder.mkdir()
        a = first / "前.mp4"
        b = second / "前.mp4"
        a.write_bytes(b"a")
        b.write_bytes(b"b")
        out1, out2 = base / "输出1", base / "输出2"
        out1.mkdir()
        out2.mkdir()
        batch1 = source_set_dir(str(out1), [str(a)], create=True)
        batch2 = source_set_dir(str(out2), [str(b)], create=True)
        s1 = Settings(sampling_mode="time", frame_interval=1.0, output_root=str(out1))
        s2 = Settings(sampling_mode="count", sampling_value=5, output_root=str(out2),
                      gpu_sessions=1, verify_after=False)
        self.assertTrue(save_session_snapshot(
            [], {}, [str(a)], batch_dir=batch1,
            context={"settings": {f.name: getattr(s1, f.name) for f in fields(Settings)},
                     "output_root": str(out1)})[0])
        self.assertTrue(save_session_snapshot(
            [], {}, [str(b)], batch_dir=batch2,
            context={"settings": {f.name: getattr(s2, f.name) for f in fields(Settings)},
                     "output_root": str(out2)})[0])
        self.w.files = [str(a)]
        self.w.sp_gpu.setValue(4)
        self.w.ed_out.setText(str(out1))
        with mock.patch.object(self.w, "_start_probe"), \
                mock.patch.object(self.w, "_prefetch_siblings"):
            self.w._switch_source_set(batch2, str(out1))
        self.assertEqual(self.w.files, [str(b)])
        self.assertEqual(self.w.settings.sampling_mode, "count")
        self.assertEqual(self.w.settings.sampling_value, 5)
        self.assertEqual(self.w.ed_out.text(), str(out2))
        self.assertEqual(self.w.sp_gpu.value(), 4)
        self.assertTrue(self.w.ck_verify.isChecked())

    def test_switch_during_processing_keeps_run_and_new_set_separate(self):
        w = self.w
        base = Path(self.tmp)
        out = base / "输出"
        left, right = [base / name / "前_merged.mp4" for name in ("041", "042")]
        for source in (left, right):
            source.parent.mkdir()
            source.touch()
        roots = [source_set_dir(str(out), [str(path)], create=True) for path in (left, right)]
        w.files = [str(left)]
        w.ed_out.setText(str(out))
        w._last_batch = roots[0]
        w._active_paths = [str(left)]
        w._jobs = [{"no": 1, "name": "旧套正在处理", "master": str(left),
                    "ranges": "00:00:01-00:00:02"},
                   {"no": 2, "name": "旧套排队", "master": str(left),
                    "ranges": "00:00:03-00:00:04"}]
        active_jobs = w._jobs
        w.worker = mock.Mock(cancelled=False)
        w._task_progress_active = True
        w._task_run_rows = [0]
        w._queue_rows = [0, 1]
        w._pending_job_rows.append(1)
        w._batch_run_active = True
        w._current_task_index = 0
        queued = {"no": 1, "name": "新套准备", "master": str(right), "ranges": "00:00:04-00:00:06"}
        anchor = ClockAnchor(ok=True, offset=100.0, scanned=True)
        self.assertTrue(save_session_snapshot([queued], {}, [str(right)], batch_dir=roots[1],
                                             context={"scan_records": {str(right): {
                                                 "anchor": anchor.to_dict(), "clock_done": True}}})[0])
        with mock.patch.object(w, "_start_probe"), mock.patch.object(w, "_prefetch_siblings"), \
                mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                mock.patch.object(QMessageBox, "warning") as warn:
            w._switch_source_set(roots[1], str(out))
            warn.assert_not_called()
        self.assertEqual(w.files, [str(right)])
        self.assertEqual(w._jobs[0]["name"], "新套准备")
        self.assertIs(w._processing_jobs(), active_jobs)
        self.assertEqual(w._last_batch, roots[0])
        self.assertIn("后台处理中：041", w.lbl_source_set.text())
        self.assertTrue(w._track_data[str(right)]["clock_done"])
        self.assertEqual(w._read_set(batch_dir=roots[0])["jobs"][0]["name"], "旧套正在处理")
        w._set_task_progress(0, 60)
        self.assertEqual(w.tbl_jobs.item(0, 5).text(), "未开始")
        self.assertIn("旧套正在处理", w.progress.toolTip())
        w.start_job_one(0)
        self.assertEqual(list(w._pending_job_rows), [1])
        self.assertEqual(w.tbl_jobs.item(0, 5).text(), "排队")
        self.assertEqual(w._job_buttons[0].text(), "排队")
        w._on_task_finished(0, "completed")
        with mock.patch.object(w, "refresh_frame_jobs"):
            w._on_finished(True, "测试完成")
        self.assertIs(w._processing_jobs(), active_jobs)
        with mock.patch("src.ui.main_window.JobWorker") as next_worker:
            w._continue_work_queue()
        args, options = next_worker.call_args
        self.assertEqual((args[0], args[2]), ([str(left)], roots[0]))
        self.assertEqual(options["jobs"][0]["name"], "旧套排队")
        self.assertEqual(w._jobs[0]["name"], "新套准备")
        self.assertFalse(w._pending_job_rows)
        w._on_task_finished(0, "completed")
        with mock.patch.object(w, "refresh_frame_jobs"):
            w._on_finished(True, "测试完成")
        self.assertEqual(w._jobs[0]["name"], "新套准备")
        self.assertIsNone(w._jobs_running_in_other_set)
        with mock.patch("src.ui.main_window.JobWorker") as queued_worker:
            w._continue_work_queue()
        args, options = queued_worker.call_args
        self.assertEqual((args[0], args[2]), ([str(right)], roots[1]))
        self.assertEqual(options["jobs"][0]["name"], "新套准备")

    def test_queue_pause_cancels_only_early_encode(self):
        w = self.w
        w._pending_job_rows.append(1)
        ahead = mock.Mock()
        w._ahead = ahead
        with mock.patch.object(w, "worker") as worker:
            w.toggle_batch_queue_pause()
            ahead.cancel.assert_called_once()
            self.assertIsNone(w._ahead)
            worker.pause.assert_not_called()
            worker.cancel.assert_not_called()
            self.assertEqual(list(w._pending_job_rows), [1])

    def test_batch_hands_early_encode_to_matching_next_worker(self):
        w = self.w
        source = Path(self.tmp) / "前_merged.mp4"
        source.touch()
        w.files = [str(source)]
        w.ed_out.setText(str(Path(self.tmp) / "输出"))
        w._jobs = [
            {"no": 1, "name": "一", "master": str(source), "ranges": "00:00:01-00:00:02"},
            {"no": 2, "name": "二", "master": str(source), "ranges": "00:00:03-00:00:04"},
        ]
        w._pending_job_rows.append(1)
        w._set_performance_mode("custom")
        w.sp_conc.setValue(4)
        w.cmb_encoder.setCurrentIndex(w.cmb_encoder.findData("h264_nvenc"))
        try:
            with mock.patch("src.ui.main_window.JobWorker") as worker, mock.patch(
                    "src.ui.main_window.selected_encoder", return_value="h264_nvenc"):
                w._start_task("both", only_row=0)
                ahead = w._ahead
                self.assertIsNotNone(ahead)
                self.assertIs(worker.return_value.ahead_out, ahead)
                w.worker = None
                w._pending_job_rows.clear()
                worker.return_value = mock.Mock()
                w._start_task("both", only_row=1)
                self.assertIs(worker.return_value.ahead_in, ahead)
                self.assertIsNone(w._ahead)
        finally:
            w.worker = None
            w._task_progress_active = False

    def test_segment_queue_passes_next_job_for_prefetch_only(self):
        w = self.w
        source = Path(self.tmp) / "前_merged.mp4"
        source.touch()
        w.files = [str(source)]
        w.ed_out.setText(str(Path(self.tmp) / "输出"))
        w._jobs = [
            {"no": 1, "name": "当前", "master": str(source), "ranges": "00:00:01-00:00:02"},
            {"no": 2, "name": "下一条", "master": str(source), "ranges": "00:00:03-00:00:04"},
        ]
        w._pending_job_rows.append(1)
        try:
            with mock.patch("src.ui.main_window.JobWorker") as worker:
                w._start_task("both", only_row=0)
            options = worker.call_args.kwargs
            self.assertEqual([job["no"] for job in options["jobs"]], [1])
            self.assertEqual(options["queued_next_job"]["no"], 2)
            self.assertEqual(list(w._pending_job_rows), [1])
        finally:
            w.worker = None
            w._task_progress_active = False

    def test_batch_output_queues_across_sets_without_switching_preview(self):
        w = self.w
        root = str(Path(self.tmp) / "输出")
        w.ed_out.setText(root)
        sets = []
        for name in ("041", "042", "043"):
            source = Path(self.tmp) / name / "前_merged.mp4"
            source.parent.mkdir()
            source.touch()
            files = [str(source)]
            folder = source_set_dir(root, files, create=True)
            job = {"no": 1, "name": name, "ranges": "00:00:04-00:00:06", "master": files[0]}
            self.assertTrue(save_session_snapshot([job], {}, files, batch_dir=folder)[0])
            sets.append((folder, files))
        with mock.patch.object(w, "_start_probe"), mock.patch.object(w, "_prefetch_siblings"),                 mock.patch.object(w, "refresh_frame_jobs"), mock.patch("src.ui.main_window.JobWorker") as worker:
            for folder, files in sets:
                w._switch_source_set(folder, root)
                self.assertEqual(w.files, files)
                w._on_task_run_control()
                if folder != sets[0][0]:
                    self.assertEqual(w.btn_start_unstarted.text(), "任务已排队")
                    self.assertEqual(w.tbl_jobs.item(0, 5).text(), "排队")
                    self.assertEqual(worker.call_count, 1)
            for i in range(3):
                args, kwargs = worker.call_args
                self.assertEqual((args[2], args[0]), sets[i])
                self.assertEqual(kwargs["jobs"][0]["name"], str(41 + i).zfill(3))
                self.assertEqual(w.files, sets[-1][1])
                w._on_task_finished(0, "completed")
                w._on_finished(True, "测试完成")
                w._continue_work_queue()
            self.assertEqual(worker.call_count, 3)
            self.assertFalse(w._set_work)

    def test_switch_restores_saved_playhead_and_zoom_after_probe(self):
        w = self.w
        source = Path(self.tmp) / "042" / "右_merged.mp4"
        source.parent.mkdir()
        source.touch()
        files = [str(source)]
        output = str(Path(self.tmp) / "输出")
        w.ed_out.setText(output)
        batch = source_set_dir(output, files, create=True)
        self.assertTrue(save_session_snapshot([], {}, files, batch_dir=batch, context={
            "active_file": files[0], "timeline_view": {"playhead": 42.0, "start": 35.0, "span": 20.0},
        })[0])
        with mock.patch.object(w, "_start_probe"), mock.patch.object(w, "_prefetch_siblings"):
            w._switch_source_set(batch, output)
        self.assertEqual(w.cur_path, files[0])
        self.assertIsNotNone(w._pending_set_view)
        info = SimpleNamespace(duration=120.0, fps_float=30.0, rotation=0,
                               width=1920, height=1080)
        with mock.patch.object(w.vplayer, "open"), mock.patch.object(w.vplayer, "seek") as seek, \
                mock.patch.object(w, "_hint_quality"), mock.patch.object(w, "_load_clock"), \
                mock.patch.object(w, "_load_defects"), mock.patch.object(w, "_prefetch_siblings"):
            w._on_probe_done(files[0], {"info": info})
        self.assertEqual(w.timeline.playhead, 42.0)
        self.assertEqual(w.timeline.view_start, 35.0)
        self.assertEqual(w.timeline.view_span, 20.0)
        seek.assert_called_once_with(42.0, immediate=True)

    def test_new_rows_restore_start_and_append_without_resuming(self):
        w = self.w
        w.files = [os.path.join(self.tmp, "前.mp4")]
        w._jobs = [{"no": 1}, {"no": 2}]
        w.worker = JobWorker([], Settings(), self.tmp)
        w._task_progress_active = True
        w._task_run_rows = [0]
        w._current_task_index = 0
        w._batch_run_active = True
        w._pending_job_rows.append(1)
        button = w.btn_start_unstarted
        with mock.patch.object(w, "_set_worker_paused") as pause, mock.patch.object(w, "_start_task") as start:
            for no, paused in ((3, False), (4, True)):
                w._batch_run_paused = w._batch_queue_paused = paused
                w._jobs.append({"no": no})
                w._refresh_jobs()
                self.assertEqual(button.text(), "开始处理")
                self.assertTrue(button.isEnabled())
                button.click()
                self.assertEqual(list(w._pending_job_rows), list(range(1, no)))
                self.assertEqual(button.text(), "继续处理" if paused else "暂停任务")
                self.assertEqual(w._batch_queue_paused, paused)
            pause.assert_not_called()
            start.assert_not_called()
        w.worker = None

    def test_batch_button_resumes_same_worker_without_starting_again(self):
        w = self.w
        worker = JobWorker([], Settings(), self.tmp)
        w._jobs = [{"no": 1}, {"no": 2}]
        w.worker = worker
        w._task_progress_active = True
        w._task_run_rows = [0]
        w._current_task_index = 0
        w._batch_run_active = True
        w._pending_job_rows.append(1)
        w._refresh_jobs()
        button = w.btn_start_unstarted
        self.assertEqual(button.text(), "暂停任务")
        row = w.tbl_jobs.cellWidget(0, 6)
        with mock.patch.object(w, "start_unstarted_jobs") as start:
            row.click()
            self.assertEqual(row.text(), "开始")
            self.assertEqual(button.text(), "暂停任务")
            button.click()
            self.assertEqual(button.text(), "继续处理")
            self.assertFalse(worker._pause.is_set())
            row.click()
            self.assertEqual(button.text(), "继续处理")
            self.assertTrue(worker._pause.is_set())
            self.assertTrue(w._batch_run_paused)
            start.assert_not_called()
        self.assertIs(w.worker, worker)
        self.assertEqual(list(w._pending_job_rows), [1])
        w.worker = None
        w._task_progress_active = False
        w._task_results[0] = "completed"
        with mock.patch.object(w, "_start_task") as launch:
            w._continue_work_queue()
            launch.assert_not_called()
            button.click()
            launch.assert_called_once_with("both", only_row=1)

    def test_worker_pause_suspends_and_resumes_current_processes(self):
        worker = JobWorker([], Settings(), self.tmp)
        with mock.patch("src.worker.suspend_all", return_value=2) as suspend:
            worker.pause()
        suspend.assert_called_once_with(output_only=True)
        self.assertFalse(worker._pause.is_set())
        with mock.patch("src.worker.resume_all", return_value=2) as resume:
            worker.resume()
        resume.assert_called_once_with(output_only=True)
        self.assertTrue(worker._pause.is_set())

    def test_paused_batch_can_manually_start_a_queued_row(self):
        w = self.w
        w._jobs = [{"no": 1}, {"no": 2}]
        w._batch_run_active = w._batch_run_paused = True
        w._pending_job_rows.extend([0, 1])
        w._refresh_jobs()
        self.assertEqual(w.tbl_jobs.item(1, 5).text(), "排队")
        self.assertEqual(w.tbl_jobs.cellWidget(1, 6).text(), "开始")
        with mock.patch.object(w, "_start_task") as start:
            w.tbl_jobs.cellWidget(1, 6).click()
            start.assert_called_once_with("both", only_row=1)
        self.assertEqual(list(w._pending_job_rows), [0])
        self.assertTrue(w._batch_run_paused)

    def test_merge_pause_requires_current_task_then_resumes_queue(self):
        self.w._merge_queue = ["a", "b"]
        self.w._join_task = mock.Mock()
        with mock.patch("src.ui.main_window.suspend_all", return_value=2) as suspend:
            self.w.toggle_merge_pause()
        suspend.assert_called_once_with(output_only=True)
        self.assertTrue(self.w._merge_paused)
        self.assertEqual(self.w.btn_merge_pause.text(), "继续")
        with mock.patch("src.ui.main_window.resume_all", return_value=2) as resume:
            self.w.toggle_merge_pause()
        resume.assert_called_once_with(output_only=True)
        self.assertFalse(self.w._merge_paused)
        self.assertEqual(self.w.btn_merge_pause.text(), "暂停")

    def test_stop_prerequisite_scan_does_not_start_unchecked_output(self):
        w = self.w
        a = _SetOutput(("a",), str(Path(self.tmp, "甲")), [], [], Settings())
        b = _SetScan(("b",), str(Path(self.tmp, "乙")), {})
        w._active_set_scan = _SetScan(a.files, a.folder, {}, output_prerequisite=True)
        w._set_work.extend([a, b])
        with mock.patch("src.ui.main_window.QTimer.singleShot"):
            w.stop_scan_set()
        self.assertEqual(list(w._set_work), [b])
        self.assertIsNone(w._active_set_scan)

    def test_stop_scan_set_waits_for_cancel_and_advances(self):
        w = self.w
        a = _SetScan(("a", "b"), str(Path(self.tmp, "甲")), {})
        b = _SetScan(("c",), str(Path(self.tmp, "乙")), {})
        w._active_set_scan = a
        w._set_work.extend([a, b])
        w._rescan_inflight.update(a="clock", b="defects")
        w._batch_running.update(a.files)
        w._rescan_queue.append(("a", "defects"))
        event = w._visual_cancel
        w._refresh_scan_buttons()
        timer = self.enterContext(mock.patch("src.ui.main_window.QTimer.singleShot"))
        with mock.patch.object(w, "_begin_set_scan") as start:
            w.btn_scan_stop.click()
            self.assertTrue(event.is_set())
            self.assertFalse(w._rescan_queue)
            self.assertEqual(list(w._set_work), [b])
            w._on_rescan_error("a", "停止")
            self.assertIs(w._active_set_scan, a)
            w._on_rescan_defects("b", None)
            self.assertIsNone(w._active_set_scan)
            self.assertFalse(w._visual_cancel.is_set())
            self.assertFalse(w._set_scan_updates)
            self.assertIn(w._continue_work_queue, [c.args[1] for c in timer.call_args_list])
            w._continue_work_queue()
            start.assert_called_once_with(b)

    def test_stop_output_set_advances_without_clearing_scan(self):
        w = self.w
        a = _SetOutput(("a",), str(Path(self.tmp, "甲")), [], [], Settings())
        b = _SetOutput(("b",), str(Path(self.tmp, "乙")), [], [], Settings())
        scan = _SetScan(("a",), a.folder, {})
        w._set_work.extend([a, b, scan])
        w._pending_job_rows.append(1)
        w._pending_retry_jobs[1] = {}
        w._retry_approvals = {(w._merge_set_key(a.folder), "甲"), (w._merge_set_key(b.folder), "乙")}
        w._task_progress_active = True
        w.worker = mock.Mock(cancelled=False)
        w._sync_task_run_controls()
        with mock.patch.object(w, "_output_root_for_current_set", return_value=a.folder):
            w.btn_output_stop.click()
        w.worker.cancel.assert_called_once_with(force_cleanup=False)
        self.assertFalse(w._pending_job_rows)
        self.assertFalse(w._pending_retry_jobs)
        self.assertEqual(list(w._set_work), [b, scan])
        self.assertEqual(w._retry_approvals, {(w._merge_set_key(b.folder), "乙")})
        w._task_progress_active = False

    def test_output_cancel_callback_continues_other_set(self):
        w = self.w
        w.worker = mock.Mock(cancelled=False)
        w.worker.isRunning.return_value = False
        w._task_progress_active = True
        w._pending_job_rows.append(1)
        b = _SetScan(("b",), str(Path(self.tmp, "乙")), {})
        w._set_work.append(b)
        timer = self.enterContext(mock.patch("src.ui.main_window.QTimer.singleShot"))
        with (mock.patch.object(w, "_begin_set_scan") as start,
              mock.patch.object(w, "_report_consistency"),
              mock.patch.object(w, "_notify_completion"),
              mock.patch.object(w, "_output_root_for_current_set", return_value=self.tmp)):
            w.stop_output_set()
            w.worker.cancelled = True
            w._on_finished(False, "取消")
            self.assertIn(w._continue_work_queue, [c.args[1] for c in timer.call_args_list])
            w._continue_work_queue()
            start.assert_called_once_with(b)

    def test_last_cancelled_merge_advances_to_next_set(self):
        w = self.w
        output = str(Path(self.tmp, "甲.mp4"))
        key = w._merge_set_key(output)
        runner = mock.Mock()
        w._merge_active[key] = runner
        w._join_task = runner
        task = dict(folder=str(Path(self.tmp, "甲", "前")), status="处理中",
                    output=output, progress="10%", source_root=str(Path(self.tmp, "甲")))
        w._merge_task_by_output[key] = task
        w._merge_tasks = [task]
        b = _SetMerge((), str(Path(self.tmp, "乙")), [{"folder": "b"}],
                      [], Settings(), self.tmp, "copy", "cpu")
        w._set_work.append(b)
        timer = self.enterContext(mock.patch("src.ui.main_window.QTimer.singleShot"))
        with mock.patch.object(w, "_start_merge_folder", return_value=False) as start:
            w.stop_merge_set()
            w._on_merge_error(output, "取消")
            self.assertIn(w._run_next_merge, [c.args[1] for c in timer.call_args_list])
            w._run_next_merge()
            self.assertIn(w._continue_work_queue, [c.args[1] for c in timer.call_args_list])
            w._continue_work_queue()
            start.assert_called_once_with("b")
        self.assertEqual(task["status"], "已停止")

    def test_stop_merge_set_only_removes_matching_cameras(self):
        w = self.w
        a, b = [str(Path(self.tmp, n)) for n in ("甲", "乙")]
        tasks = [dict(source_root=root, folder=str(Path(root, cam)), status="待处理",
                      progress="0%", output="") for root in (a,b) for cam in "前后左右"]
        w._merge_tasks = tasks
        w._merge_view_set = a
        w._merge_queue = [tasks[2]["folder"], tasks[5]["folder"]]
        w._set_work.append(_SetMerge((), a, [tasks[3], tasks[6]], [], Settings(), self.tmp, "copy", "cpu"))
        for i in (0, 1, 4):
            w._merge_task_by_output[str(i)] = tasks[i]
            w._merge_active[str(i)] = mock.Mock()
        w._refresh_merge_start_button()
        w.btn_merge_set_stop.click()
        for i in ("0", "1"):
            w._merge_active[i].cancel.assert_called_once()
        w._merge_active["4"].cancel.assert_not_called()
        self.assertEqual(w._merge_queue, [tasks[5]["folder"]])
        self.assertEqual(w._set_work[0].tasks, [tasks[6]])
        self.assertEqual(w._set_work[0].folder, b)
        self.assertFalse(w._merge_stopped)
        w._merge_active.clear()
        w._merge_task_by_output.clear()

    def test_merge_only_offers_set_stop(self):
        self.assertEqual(self.w.btn_merge_set_stop.text(), "停止本套")
        self.assertFalse(hasattr(self.w, "btn_merge_stop"))

if __name__ == "__main__":
    unittest.main()
