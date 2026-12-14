"""任务编号与名称：编号要稳定，名称/时间段支持单元格内直接编辑。

命名规则：
  ① 双击名称列后在单元格内直接修改；
  ② pick_task_names 读拍摄表 → 弹窗逐条映射 → 确定后一次写回；
  ② 弹窗始终列出全部任务，每条任务单独选择名称；
  ③ 允许任务 1 和任务 2 选择同一个名称；
  ④ 名称和时间段提交时统一校验，非法值恢复原值。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QPoint, Qt                    # noqa: E402
from PyQt6.QtWidgets import QTableWidget
from PyQt6.QtWidgets import (QApplication, QComboBox, QDialog, QDialogButtonBox,  # noqa: E402
                             QHeaderView, QLabel, QMenu, QMessageBox)

from src.clock import ClockAnchor                      # noqa: E402
from src.config import load_settings                   # noqa: E402
from src.paths import config_dir                       # noqa: E402
from src.ui.main_window import (MainWindow, _NamePickDialog,
                                _TaskSheetPickDialog)  # noqa: E402

DAY0 = _dt.datetime(2026, 11, 8).timestamp()


class _FakeInfo:
    duration = 60.0
    fps_float = 30.0
    width, height, rotation = 1920, 1080, 0
    fps = None


class JobNamesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.cfg = os.path.join(config_dir(), "settings.json")
        cls.backup = None
        if os.path.exists(cls.cfg):
            fd, cls.backup = tempfile.mkstemp(suffix=".json")
            os.close(fd)
            shutil.copy2(cls.cfg, cls.backup)

    @classmethod
    def tearDownClass(cls):
        if cls.backup and os.path.exists(cls.backup):
            shutil.copy2(cls.backup, cls.cfg)
            os.unlink(cls.backup)

    def setUp(self):
        from tests._isolate_session import isolate
        isolate(self)
        self.w = MainWindow()
        w = self.w
        w.settings.task_sheet_path = ""
        w.settings.task_sheet_pinned = False
        w.cur_path = os.path.join(tempfile.gettempdir(), "fake.mp4")
        w.cur_info = _FakeInfo()
        w.cur_keys = []
        w.cur_clock = ClockAnchor(ok=True, offset=DAY0, scanned=True)
        w._jobs.clear()
        w._refresh_jobs()
        for text in ("00:00:00-00:00:10", "00:00:20-00:00:30", "00:00:40-00:00:50"):
            w._push_job(text, master="")
        w.replan()

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()

    # ---------------------------------------------------------------- 编号
    def test_numbers_start_at_one_and_step(self):
        nos = [j["no"] for j in self.w._jobs]
        self.assertEqual(nos, [1, 2, 3])
        self.assertEqual(self.w.tbl_jobs.item(2, 0).text(), "03")

    def test_delete_keeps_other_numbers(self):
        """删中间一条：剩下的号不动，新增拿 max+1，免得名称对错任务。"""
        self.w.tbl_jobs.selectRow(1)
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            self.w.del_job()
        self.assertEqual([j["no"] for j in self.w._jobs], [1, 3])
        self.w._push_job("00:00:50-00:00:58", master="")
        self.assertEqual([j["no"] for j in self.w._jobs], [1, 3, 4])
        self.assertEqual(self.w.tbl_jobs.item(2, 0).text(), "04")

    # ---------------------------------------------------------------- 命名入口
    def test_action_cache_hides_numbers_without_renumbering_jobs(self):
        w = self.w
        w.settings.batch_name_history = {"action": ["并排停放-1", "并排停放-2", "靠近-4", "并排停放"]}
        original = ["并排停放-3_停车场-2_多云", "并排停放-1_停车场-2_多云", "靠近-4_停车场-2_多云"]
        for job, name in zip(w._jobs, original):
            job["name"] = name
        def confirm(dialog):
            table = dialog.findChild(QTableWidget)
            combo = table.cellWidget(0, 1)
            self.assertEqual(combo.currentText(), "并排停放")
            items = [combo.itemText(i) for i in range(combo.count())]
            self.assertEqual(items.count("并排停放"), 1)
            self.assertFalse(any(v.startswith(("并排停放-", "靠近-")) for v in items))
            return QDialog.DialogCode.Accepted
        with mock.patch.object(QDialog, "exec", new=confirm):
            w.pick_structured_task_names()
        self.assertEqual([j["name"] for j in w._jobs], original)
        self.assertEqual(load_settings().batch_name_history["action"], ["并排停放", "靠近"])

    def test_batch_name_order_presets_and_manual_history(self):
        w = self.w
        w._jobs[0]["name"] = "徘徊_阴天_地上停车场"
        w._refresh_jobs()
        w.tbl_jobs.selectRow(2)
        w.settings.batch_name_history = {"site": ["地上停车场"], "weather": ["阴天"]}

        def fill(dialog):
            site, weather = dialog.findChildren(QComboBox)[:2]
            table = dialog.findChild(QTableWidget)
            self.assertEqual(table.rowCount(), 3)
            self.assertEqual([table.item(i, 0).text() for i in range(3)], ["01", "02", "03"])
            self.assertTrue(all(isinstance(table.cellWidget(i, 1), QComboBox) for i in range(3)))
            action = table.cellWidget(0, 1)
            self.assertEqual((site.currentText(), weather.currentText()),
                             ("地上停车场", "阴天"))
            self.assertGreaterEqual(action.findText("扎轮胎放气"), 0)
            self.assertGreaterEqual(action.findText("人员拍打车身"), 0)
            self.assertGreaterEqual(weather.findText("夜晚"), 0)
            action.setEditText("自定义动作")
            site.setEditText("厂区")
            weather.setEditText("薄雾")
            self.assertEqual(action.toolTip(), "自定义动作_厂区_薄雾")
            self.assertEqual(table.item(2, 2).text(), w.tbl_jobs.item(2, 2).text())
            return QDialog.DialogCode.Accepted

        with mock.patch.object(QDialog, "exec", new=fill):
            w.pick_structured_task_names()
        self.assertEqual(w._jobs[0]["name"], "自定义动作_厂区_薄雾")
        self.assertEqual(load_settings().batch_name_history,
                         {"action": ["自定义动作"], "site": ["厂区", "地上停车场"], "weather": ["薄雾", "阴天"]})
        w._jobs[1]["name"] = ""
        w._refresh_jobs()
        w.tbl_jobs.selectRow(1)

        def reopen(dialog):
            site, weather, action = dialog.findChildren(QComboBox)[:3]
            self.assertEqual((site.currentText(), weather.currentText()), ("厂区", "薄雾"))
            self.assertGreaterEqual(action.findText("自定义动作"), 0)
            return QDialog.DialogCode.Rejected

        with mock.patch.object(QDialog, "exec", new=reopen):
            w.pick_structured_task_names()
        self.assertEqual(w._jobs[1]["name"], "")

    def test_batch_name_defaults_to_last_site_weather_and_new_options(self):
        """场地/天气默认上一次；动作和天气使用新清单。"""
        w = self.w
        w._jobs[0]["name"] = "靠近_地下停车场_晴天"
        w._refresh_jobs()
        w.tbl_jobs.selectRow(0)
        w.settings.batch_name_history = {"site": ["厂区"], "weather": ["薄雾"]}

        def inspect(dialog):
            site, weather = dialog.findChildren(QComboBox)[:2]
            action = dialog.findChild(QTableWidget).cellWidget(0, 1)
            self.assertEqual((site.currentText(), weather.currentText()), ("厂区", "薄雾"))
            for text in ("徘徊", "人员破坏", "人员拍打车身", "扎轮胎放气", "拔电枪"):
                self.assertGreaterEqual(action.findText(text), 0, text)
            for text in ("晴天", "雨天", "阴天", "白天", "夜晚"):
                self.assertGreaterEqual(weather.findText(text), 0, text)
            return QDialog.DialogCode.Rejected

        with mock.patch.object(QDialog, "exec", new=inspect):
            w.pick_structured_task_names()
        self.assertEqual(w._jobs[0]["name"], "靠近_地下停车场_晴天")

    def test_batch_name_preset_can_be_deleted_and_restored(self):
        w = self.w
        w.settings.batch_name_history = {}
        w.settings.batch_name_hidden = {}

        def fill(dialog):
            action = dialog.findChild(QTableWidget).cellWidget(0, 1)
            self.assertGreaterEqual(action.findText("徘徊"), 0)
            action.setEditText("徘徊")

            def delete_first(menu, *args, **kwargs):
                menu.actions()[0].trigger()

            with mock.patch.object(QMenu, "exec", new=delete_first):
                action.lineEdit().customContextMenuRequested.emit(QPoint(1, 1))
            self.assertLess(action.findText("徘徊"), 0)
            self.assertIn("徘徊", load_settings().batch_name_hidden.get("action", []))

            def restore_last(menu, *args, **kwargs):
                menu.actions()[-1].trigger()

            with mock.patch.object(QMenu, "exec", new=restore_last):
                action.lineEdit().customContextMenuRequested.emit(QPoint(1, 1))
            self.assertGreaterEqual(action.findText("徘徊"), 0)
            self.assertNotIn("action", load_settings().batch_name_hidden)
            return QDialog.DialogCode.Rejected

        with mock.patch.object(QDialog, "exec", new=fill):
            w.pick_structured_task_names()

    def test_name_and_time_columns_are_inline_editable(self):
        """名称、时间段双击后直接在单元格编辑，其余列只读。"""
        w = self.w
        for col in range(6):
            editable = bool(w.tbl_jobs.item(0, col).flags()
                            & Qt.ItemFlag.ItemIsEditable)
            self.assertEqual(editable, col in (1, 2), f"第 {col} 列可编辑状态不符")
        self.assertEqual(
            [w.tbl_jobs.horizontalHeaderItem(i).text() for i in (1, 2)],
            ["名称", "时间段"])

    def test_duplicate_jobs_drops_name(self):
        """复制一行不能连名称一起抄（否则等于绕过命名入口，还会撞同一个输出文件夹）。"""
        self.w._jobs[0]["name"] = "东门"
        self.w.duplicate_jobs([0])
        self.assertEqual(len(self.w._jobs), 4)
        self.assertEqual(self.w._jobs[0]["name"], "东门")
        self.assertEqual(self.w._jobs[3]["name"], "", "复制出来的任务名称要清空")

    def test_inline_name_edit_updates_job_and_undo(self):
        w = self.w
        w.tbl_jobs.item(0, 1).setText("  东门   进车  ")
        self.assertEqual(w._jobs[0]["name"], "东门 进车")
        self.assertEqual(w.tbl_jobs.item(0, 1).text(), "东门 进车")
        w.undo_job()
        self.assertEqual(w._jobs[0]["name"], "")

    def test_inline_time_edit_updates_job(self):
        w = self.w
        w.tbl_jobs.item(0, 2).setText("18:04:00-18:04:10")
        self.assertEqual(w._jobs[0]["ranges"], "18:04:00-18:04:10")
        self.assertEqual(w._jobs[0]["count"], 1)

    def test_segment_navigation_from_task_context_menu(self):
        w = self.w
        w.tbl_jobs.selectRow(1)
        parts = w._job_segment_indices(1)
        self.assertTrue(parts)

        def choose_segment(menu, _pos):
            submenu = next(a.menu() for a in menu.actions() if a.text() == "定位到分段")
            action = submenu.actions()[0]
            self.assertIn("第 1 段", action.text())
            self.assertEqual(action.text().count("段"), 1)
            action.trigger()
            return action

        with mock.patch.object(QMenu, "exec", choose_segment), \
                mock.patch.object(w, "_on_segment_clicked") as seek:
            w._jobs_context_menu(QPoint())
        seek.assert_called_once_with(parts[0])

    def test_invalid_inline_edit_restores_display_and_shows_error(self):
        w = self.w
        item = w.tbl_jobs.item(0, 2)
        label = item.text()
        old_ranges = w._jobs[0]["ranges"]
        item.setText("")
        self.assertEqual(item.text(), label)
        self.assertEqual(w._jobs[0]["ranges"], old_ranges)
        self.assertEqual(item.toolTip(), "请输入时间段。")
        item.setText("18:04:00-18:04:10")
        self.assertEqual(w._jobs[0]["ranges"], "18:04:00-18:04:10")
        self.assertNotEqual(w.tbl_jobs.item(0, 2).toolTip(), "请输入时间段。")

    def test_log_details_can_be_shown_without_hiding_warnings(self):
        w = self.w
        w.log("info", "文件耗时 1s")
        w.log("warn", "后路缺画面")
        self.assertNotIn("文件耗时 1s", w.log_view.toPlainText())
        self.assertIn("后路缺画面", w.log_view.toPlainText())
        self.assertIn("文件耗时 1s", w._full_log_text())
        w.chk_log_details.setChecked(True)
        self.assertIn("文件耗时 1s", w.log_view.toPlainText())
        w.log("ok", "导出完成")
        w.chk_log_details.setChecked(False)
        self.assertIn("导出完成", w.log_view.toPlainText())
        self.assertNotIn("文件耗时 1s", w.log_view.toPlainText())

    # ---------------------------------------------------------------- 名称校验
    def test_check_name_normalizes(self):
        chk = self.w._check_job_name
        self.assertEqual(chk("  东门   进车  ")[0], "东门 进车", "首尾空白去掉、内部空白压一个")
        self.assertEqual(chk("靠近_地上停车场_晴天")[0], "靠近_地上停车场_晴天", "下划线要保留")
        self.assertEqual(chk("东门...")[0], "东门", "结尾的点要去掉（Windows 目录名）")

    def test_check_name_rejects_illegal_and_long(self):
        chk = self.w._check_job_name
        for bad in ("东门/西侧", "a\\b", "前:后", "x*y", 'q"q', "1<2", "1>2", "a|b"):
            name, err = chk(bad)
            self.assertEqual(name, "", bad)
            self.assertTrue(err, bad)
        name, err = chk("名" * 41)
        self.assertEqual(name, "")
        self.assertIn("40", err)
        self.assertEqual(chk("名" * 40)[0], "名" * 40, "正好 40 字要能用")
        self.assertTrue(chk("   ")[1], "空名称不可用")

    # ---------------------------------------------------------------- 批量写回（按顺序）
    def test_apply_picked_names_by_order(self):
        got = self.w._apply_picked_names([0, 1, 2], ["靠近_东门", "敲打_西侧", "走动_中庭"],
                                         "拍摄表.xlsx")
        self.assertEqual(got, 3)
        self.assertEqual([j["name"] for j in self.w._jobs],
                         ["靠近_东门", "敲打_西侧", "走动_中庭"])
        self.assertEqual(self.w.tbl_jobs.item(1, 1).text(), "敲打_西侧")

    def test_apply_picked_names_maps_to_given_rows_only(self):
        """只改传进来的行（选中 2 条时不能动第三条）。"""
        self.w._apply_picked_names([2, 0], ["给第三条", "给第一条"], "x.xlsx")
        self.assertEqual([j["name"] for j in self.w._jobs], ["给第一条", "", "给第三条"])

    def test_apply_picked_names_rejects_count_mismatch(self):
        got = self.w._apply_picked_names([0, 1, 2], ["只有一个"], "x.xlsx")
        self.assertEqual(got, 0, "数量不一致整批不写")
        self.assertEqual([j["name"] for j in self.w._jobs], ["", "", ""])

    def test_apply_picked_names_skips_unselected_rows(self):
        self.w._jobs[1]["name"] = "表格以外的旧名称"
        got = self.w._apply_picked_names([0, 1, 2], ["新名称", "", ""], "拍摄表.xlsx")
        self.assertEqual(got, 1)
        self.assertEqual([j["name"] for j in self.w._jobs],
                         ["新名称", "表格以外的旧名称", ""])
        self.w.undo_job()
        self.assertEqual([j["name"] for j in self.w._jobs],
                         ["", "表格以外的旧名称", ""])

    def test_apply_picked_names_is_one_undo_step(self):
        """一次批量命名 = 一个撤销点（撤销一次全回到没名字）。"""
        self.w._apply_picked_names([0, 1], ["甲", "乙"], "x.xlsx")
        self.assertEqual([j["name"] for j in self.w._jobs], ["甲", "乙", ""])
        self.w.undo_job()
        self.assertEqual([j["name"] for j in self.w._jobs], ["", "", ""])

    def test_apply_picked_names_numbers_duplicate_names(self):
        got = self.w._apply_picked_names(
            [0, 1, 2], ["同一任务名称", "同一任务名称", "另一个名称"], "x.xlsx")
        self.assertEqual(got, 3)
        self.assertEqual([j["name"] for j in self.w._jobs],
                         ["同一任务名称-1", "同一任务名称-2", "另一个名称"])

    def test_number_duplicate_actions_on_one_track(self):
        w = self.w
        name = "并排停放_地下停车场_多云"
        for job, master in zip(w._jobs, ("前.mp4", "后.mp4", "前.mp4")):
            job["master"] = master
        w._apply_picked_names([0, 1, 2], [name] * 3, "测试")
        self.assertEqual([j["name"] for j in w._jobs],
                         ["并排停放-1_地下停车场_多云", name, "并排停放-2_地下停车场_多云"])
        w._jobs[1]["master"] = "前.mp4"
        w._sync_jobs()
        self.assertEqual(w._jobs[1]["name"], "并排停放-3_地下停车场_多云")
        w._sync_jobs()
        self.assertEqual(w.tbl_jobs.item(1, 1).text(), w._jobs[1]["name"])

    def test_naming_dialog_always_targets_all_task_rows(self):
        """主表只选中一行时，命名窗口仍必须覆盖全部任务。"""
        captured = {}
        sheet_dir = tempfile.mkdtemp(prefix="remember_sheet_")
        self.addCleanup(shutil.rmtree, sheet_dir, True)
        sheet = os.path.join(sheet_dir, "remembered_sheet.xlsx")
        with open(sheet, "wb") as f:
            f.write(b"xlsx")
        self.w.settings.task_sheet_path = sheet

        class FakeDialog:
            def __init__(self, _parent, names, targets, sheet, scope,
                         initial_names=None):
                captured["names"] = list(names)
                captured["targets"] = list(targets)
                captured["scope"] = scope
                captured["initial"] = list(initial_names or [])

            def exec(self):
                return QDialog.DialogCode.Accepted

            def picked_names(self):
                return ["甲", "乙", "丙"]

        self.w.tbl_jobs.selectRow(0)
        with mock.patch(
                    "src.ui.main_window.read_task_names",
                    return_value=(["甲", "乙", "丙"], [])), \
                mock.patch("src.ui.main_window._NamePickDialog", FakeDialog), \
                mock.patch(
                    "src.ui.main_window._TaskSheetPickDialog") as pick:
            self.w.pick_task_names()

        pick.assert_not_called()
        self.assertEqual([no for no, _label in captured["targets"]], [1, 2, 3])
        self.assertIn("共 3 条", captured["scope"])
        self.assertEqual([j["name"] for j in self.w._jobs], ["甲", "乙", "丙"])

    def test_task_sheet_path_can_be_saved_for_next_click(self):
        root = tempfile.mkdtemp(prefix="sheet_remember_")
        self.addCleanup(shutil.rmtree, root, True)
        sheet = os.path.join(root, "拍摄表.xlsx")
        with open(sheet, "wb") as f:
            f.write(b"xlsx")

        class FakePick:
            def __init__(self, *_a, **_k):
                pass

            def exec(self):
                return QDialog.DialogCode.Accepted

            def selected_path(self):
                return sheet

            def remember(self):
                return True

        class FakeName:
            def __init__(self, *_a, **_k):
                pass

            def exec(self):
                return QDialog.DialogCode.Accepted

            def picked_names(self):
                return ["甲", "乙", "丙"]

        with mock.patch("src.ui.main_window._TaskSheetPickDialog", FakePick), \
                mock.patch("src.ui.main_window._NamePickDialog", FakeName), \
                mock.patch(
                    "src.ui.main_window.read_task_names",
                    return_value=(["甲", "乙", "丙"], [])):
            self.w.pick_task_names()
        self.assertEqual(self.w.settings.task_sheet_path, sheet)

    def test_task_sheet_path_is_cleared_when_not_remembered(self):
        root = tempfile.mkdtemp(prefix="sheet_forget_")
        self.addCleanup(shutil.rmtree, root, True)
        sheet = os.path.join(root, "拍摄表.xlsx")
        with open(sheet, "wb") as f:
            f.write(b"xlsx")
        self.w.settings.task_sheet_path = os.path.join(root, "old.xlsx")

        class FakePick:
            def __init__(self, *_a, **_k):
                pass

            def exec(self):
                return QDialog.DialogCode.Accepted

            def selected_path(self):
                return sheet

            def remember(self):
                return False

        class FakeName:
            def __init__(self, *_a, **_k):
                pass

            def exec(self):
                return QDialog.DialogCode.Accepted

            def picked_names(self):
                return ["甲", "乙", "丙"]

        with mock.patch("src.ui.main_window._TaskSheetPickDialog", FakePick), \
                mock.patch("src.ui.main_window._NamePickDialog", FakeName), \
                mock.patch(
                    "src.ui.main_window.read_task_names",
                    return_value=(["甲", "乙", "丙"], [])):
            self.w.pick_task_names()
        self.assertEqual(self.w.settings.task_sheet_path, "")

    def test_pinned_task_sheet_path_cannot_be_cleared_by_dialog(self):
        root = tempfile.mkdtemp(prefix="sheet_pinned_")
        self.addCleanup(shutil.rmtree, root, True)
        sheet = os.path.join(root, "拍摄表.xlsx")
        with open(sheet, "wb") as f:
            f.write(b"xlsx")
        self.w.settings.task_sheet_path = os.path.join(root, "old.xlsx")
        self.w.settings.task_sheet_pinned = True

        class FakePick:
            def __init__(self, *_a, **_k):
                pass

            def exec(self):
                return QDialog.DialogCode.Accepted

            def selected_path(self):
                return sheet

            def remember(self):
                return False

        class FakeName:
            def __init__(self, *_a, **_k):
                pass

            def exec(self):
                return QDialog.DialogCode.Accepted

            def picked_names(self):
                return ["甲", "乙", "丙"]

        with mock.patch("src.ui.main_window._TaskSheetPickDialog", FakePick), \
                mock.patch("src.ui.main_window._NamePickDialog", FakeName), \
                mock.patch(
                    "src.ui.main_window.read_task_names",
                    return_value=(["甲", "乙", "丙"], [])):
            self.w.pick_task_names()
        self.assertTrue(self.w.settings.task_sheet_pinned)
        self.assertEqual(self.w.settings.task_sheet_path, sheet)

    def test_task_sheet_picker_has_remember_checkbox(self):
        dlg = _TaskSheetPickDialog(None)
        self.assertTrue(hasattr(dlg, "ck_remember"))
        self.assertIn("之后不能取消", dlg.ck_remember.text())
        dlg.deleteLater()

    def test_old_saved_sheet_path_migrates_as_pinned(self):
        path = os.path.join(tempfile.mkdtemp(prefix="sheet_migrate_"), "settings.json")
        self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"task_sheet_path": r"D:\表.xlsx"}, f)
        with mock.patch("src.config.config_path", return_value=path):
            loaded = load_settings()
        self.assertTrue(loaded.task_sheet_pinned)

    def test_once_task_sheet_is_pinned_checkbox_cannot_be_unchecked(self):
        dlg = _TaskSheetPickDialog(None)
        dlg.ck_remember.setChecked(True)
        self.assertFalse(dlg.ck_remember.isEnabled())
        dlg.deleteLater()

    # ---------------------------------------------------------------- 逐条映射窗口
    def test_dialog_maps_each_task_and_allows_shared_name(self):
        names = ["拉车门_地上停车场_晴天", "划车破坏_地上停车场_晴天"]
        dlg = _NamePickDialog(
            None, names,
            [(1, "17:04:40 → 17:05:05"), (2, "17:05:15 → 17:05:40"),
             (3, "17:05:56 → 17:06:21"), (4, "17:06:30 → 17:06:55")],
            "拍摄表格.xlsx", "当前任务列表共 4 条")
        ok = dlg.btn.button(QDialogButtonBox.StandardButton.Ok)
        self.assertFalse(ok.isEnabled(), "没有选择名称时不能确定")
        dlg._combos[0].setCurrentIndex(dlg._combos[0].findData(names[0]))
        self.assertTrue(ok.isEnabled(), "只选择一条也可以提交")
        self.assertIn("3 条未选择，保留原名", dlg.lbl_map.text())
        self.assertEqual(dlg.picked_names(), [names[0], "", "", ""])
        repeated = dlg._combos[1].findData(names[0])
        self.assertIn("已选", dlg._combos[1].itemText(repeated))
        self.assertIsNotNone(dlg._combos[1].itemData(
            repeated, Qt.ItemDataRole.ForegroundRole))
        dlg._combos[1].setCurrentIndex(dlg._combos[1].findData(names[0]))
        dlg._combos[2].setCurrentIndex(dlg._combos[2].findData(names[1]))
        self.assertTrue(ok.isEnabled())
        dlg._combos[3].setCurrentIndex(dlg._combos[3].findData(names[1]))
        self.assertEqual(dlg.picked_names(), [names[0], names[0], names[1], names[1]])
        self.assertTrue(ok.isEnabled())
        self.assertEqual(dlg.tbl.columnCount(), 4)
        self.assertEqual(
            [dlg.tbl.horizontalHeaderItem(i).text() for i in range(4)],
            ["编号", "时间段", "名称", "状态"])
        self.assertEqual(dlg.tbl.item(0, 3).text(), "已选")
        self.assertIn("已选择 4 / 4", dlg.lbl_map.text())
        self.assertNotIn("任务 01  ←", dlg.lbl_map.text())
        dlg.deleteLater()

    def test_dialog_filter_keeps_one_scrollable_table(self):
        dlg = _NamePickDialog(
            None, ["甲", "乙"],
            [(1, "17:04:40 → 17:05:20"), (2, "17:05:25 → 17:06:05")],
            "拍摄表格.xlsx", "当前任务列表共 2 条")
        dlg.ed_filter.setText("02")
        self.assertTrue(dlg.tbl.isRowHidden(0))
        self.assertFalse(dlg.tbl.isRowHidden(1))
        self.assertEqual(dlg.tbl.rowCount(), 2)
        dlg.deleteLater()

    def test_dialog_prefills_existing_names_per_task(self):
        dlg = _NamePickDialog(
            None, ["甲", "乙"], [(1, ""), (2, "")], "s.xlsx", "当前任务列表共 2 条",
            ["乙", "甲"])
        self.assertEqual(dlg.picked_names(), ["乙", "甲"])
        self.assertTrue(dlg.btn.button(QDialogButtonBox.StandardButton.Ok).isEnabled())
        dlg.deleteLater()

    def test_dialog_name_column_expands_for_long_names(self):
        long_name = "贴条_地上停车场_晴天_东入口_长名称完整显示"
        dlg = _NamePickDialog(
            None, [long_name], [(1, "17:04:40 → 17:05:20")],
            "拍摄表格.xlsx", "当前任务列表共 1 条", [long_name])
        self.assertGreaterEqual(dlg.width(), 1000)
        self.assertEqual(
            dlg.tbl.horizontalHeader().sectionResizeMode(2),
            QHeaderView.ResizeMode.Stretch)
        self.assertEqual(dlg._combos[0].minimumContentsLength(), 40)
        self.assertEqual(dlg._combos[0].toolTip(), long_name)
        dlg.deleteLater()

    # ---------------------------------------------------------------- 编号+名称持久化
    def test_numbers_survive_settings_roundtrip(self):
        """存设置再读回来，编号与名称都还在。"""
        w = self.w
        w._apply_picked_names([0], ["东门"], "x.xlsx")
        s = w.collect_settings()
        self.assertEqual(list(s.job_nos), [1, 2, 3])
        self.assertEqual(list(s.job_names)[0], "东门")
        w._jobs.clear()
        w._restore_jobs_from_text(s.custom_ranges, s.job_nos, s.job_names)
        self.assertEqual([j["no"] for j in w._jobs], [1, 2, 3])
        self.assertEqual(w._jobs[0]["name"], "东门")


if __name__ == "__main__":
    unittest.main()
