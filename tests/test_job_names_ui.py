"""任务编号与名称：编号要稳定，名称只能来自「从拍摄表取名」这一个入口。

命名规则（锁死，防止以后又长出第二条命名途径）：
  ① 唯一入口是 pick_task_names：读拍摄表 → 弹窗勾选 → 确定后一次性批量写回；
  ② 勾选顺序 = 任务序列号的顺序（第 1 个勾的给 01，第 2 个给 02…）；
  ③ 勾选数量必须等于目标任务数，否则不能确定（不会只改一半）；
  ④ 名称列不可就地编辑，也没有「导入名称 / 按编号回填 / 复制任务行连名带抄」。
"""
from __future__ import annotations

import datetime as _dt
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt                            # noqa: E402
from PyQt6.QtWidgets import QApplication, QDialogButtonBox  # noqa: E402

from src.clock import ClockAnchor                      # noqa: E402
from src.paths import config_dir                       # noqa: E402
from src.ui.main_window import MainWindow, _NamePickDialog  # noqa: E402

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
        self.w.del_job()
        self.assertEqual([j["no"] for j in self.w._jobs], [1, 3])
        self.w._push_job("00:00:50-00:00:58", master="")
        self.assertEqual([j["no"] for j in self.w._jobs], [1, 3, 4])
        self.assertEqual(self.w.tbl_jobs.item(2, 0).text(), "04")

    # ---------------------------------------------------------------- 只剩一个命名入口
    def test_name_column_not_editable(self):
        """名称列也要锁死：就地编辑等于绕过校验的第三条命名途径。"""
        w = self.w
        for col in range(5):
            self.assertFalse(w.tbl_jobs.item(0, col).flags() & Qt.ItemFlag.ItemIsEditable,
                             f"第 {col} 列不该可编辑")

    def test_no_other_naming_entry_exists(self):
        w = self.w
        for gone in ("import_task_names", "_apply_task_names", "_on_job_item_changed",
                     "rename_job", "copy_job_name"):
            self.assertFalse(hasattr(w, gone), f"{gone} 应该已经移除（多出来的命名途径）")
        self.assertTrue(hasattr(w, "pick_task_names"), "拍摄表取名入口要在")
        self.assertFalse(hasattr(w, "btn_import_tasks"))
        self.assertTrue(hasattr(w, "btn_pick_names"))

    def test_duplicate_jobs_drops_name(self):
        """复制一行不能连名称一起抄（否则等于绕过命名入口，还会撞同一个输出文件夹）。"""
        self.w._jobs[0]["name"] = "东门"
        self.w.duplicate_jobs([0])
        self.assertEqual(len(self.w._jobs), 4)
        self.assertEqual(self.w._jobs[0]["name"], "东门")
        self.assertEqual(self.w._jobs[3]["name"], "", "复制出来的任务名称要清空")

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

    def test_apply_picked_names_is_one_undo_step(self):
        """一次批量命名 = 一个撤销点（撤销一次全回到没名字）。"""
        self.w._apply_picked_names([0, 1], ["甲", "乙"], "x.xlsx")
        self.assertEqual([j["name"] for j in self.w._jobs], ["甲", "乙", ""])
        self.w.undo_job()
        self.assertEqual([j["name"] for j in self.w._jobs], ["", "", ""])

    # ---------------------------------------------------------------- 勾选窗口
    def test_dialog_follows_check_order(self):
        names = ["靠近_东门", "敲打_西侧", "走动_中庭"]
        dlg = _NamePickDialog(None, names, [(1, "00:00:00 → 00:00:10"),
                                            (2, "00:00:20 → 00:00:30")],
                              "拍摄表.xlsx", "选中的 2 条任务")
        ok = dlg.btn.button(QDialogButtonBox.StandardButton.Ok)
        self.assertFalse(ok.isEnabled(), "一个都没勾时不能确定")

        dlg.lst.item(2).setCheckState(Qt.CheckState.Checked)      # 先勾第 3 个
        dlg.lst.item(0).setCheckState(Qt.CheckState.Checked)      # 再勾第 1 个
        self.assertEqual(dlg.picked_names(), ["走动_中庭", "靠近_东门"], "顺序＝勾选先后")
        self.assertTrue(ok.isEnabled())
        self.assertIn("任务 01  ←  走动_中庭", dlg.lbl_map.text())
        self.assertIn("任务 02  ←  靠近_东门", dlg.lbl_map.text())

        dlg.lst.item(0).setCheckState(Qt.CheckState.Unchecked)    # 少一个 → 不能确定
        self.assertFalse(ok.isEnabled())
        self.assertEqual(dlg.picked_names(), ["走动_中庭"])
        dlg.lst.item(1).setCheckState(Qt.CheckState.Checked)
        self.assertEqual(dlg.picked_names(), ["走动_中庭", "敲打_西侧"],
                         "取消再勾要排到末尾")
        self.assertTrue(ok.isEnabled())
        dlg.deleteLater()

    def test_dialog_list_shows_check_sequence(self):
        dlg = _NamePickDialog(None, ["甲", "乙"], [(1, ""), (2, "")], "s.xlsx", "全部 2 条")
        dlg.lst.item(1).setCheckState(Qt.CheckState.Checked)
        dlg.lst.item(0).setCheckState(Qt.CheckState.Checked)
        self.assertTrue(dlg.lst.item(1).text().startswith("1. "), dlg.lst.item(1).text())
        self.assertTrue(dlg.lst.item(0).text().startswith("2. "), dlg.lst.item(0).text())
        self.assertTrue(dlg.btn.button(QDialogButtonBox.StandardButton.Ok).isEnabled())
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
