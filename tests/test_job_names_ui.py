"""任务编号与名称：编号要稳定（Excel 靠它配对），名称要能回写到任务字典。

编号一旦重排，用户按导出表填好的名称就会错位到别的任务上，所以这里把
「删中间一条不重排、新增拿新号」也锁死。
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
from PyQt6.QtWidgets import QApplication               # noqa: E402

from src.clock import ClockAnchor                      # noqa: E402
from src.paths import config_dir                       # noqa: E402
from src.ui.main_window import MainWindow              # noqa: E402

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
        """删中间一条：剩下的号不动，新增拿 max+1，免得 Excel 表错位。"""
        self.w.tbl_jobs.selectRow(1)
        self.w.del_job()
        self.assertEqual([j["no"] for j in self.w._jobs], [1, 3])
        self.w._push_job("00:00:50-00:00:58", master="")
        self.assertEqual([j["no"] for j in self.w._jobs], [1, 3, 4])
        self.assertEqual(self.w.tbl_jobs.item(2, 0).text(), "04")

    # ---------------------------------------------------------------- 名称列
    def test_only_name_column_is_editable(self):
        w = self.w
        self.assertEqual(w.tbl_jobs.columnCount(), 5)
        self.assertTrue(w.tbl_jobs.item(0, 1).flags() & Qt.ItemFlag.ItemIsEditable)
        for col in (0, 2, 3, 4):
            self.assertFalse(w.tbl_jobs.item(0, col).flags() & Qt.ItemFlag.ItemIsEditable,
                             f"第 {col} 列不该可编辑")

    def test_edit_name_cell_writes_back(self):
        item = self.w.tbl_jobs.item(1, 1)
        item.setText("  东门进车  ")
        self.assertEqual(self.w._jobs[1]["name"], "东门进车", "首尾空格要去掉")
        self.assertEqual(item.text(), "东门进车")

    def test_edit_name_to_blank_clears(self):
        self.w.tbl_jobs.item(0, 1).setText("前场")
        self.w.tbl_jobs.item(0, 1).setText("")
        self.assertEqual(self.w._jobs[0]["name"], "")

    # ---------------------------------------------------------------- 批量导入
    def test_apply_names_matches_by_no(self):
        changed, same, missing = self.w._apply_task_names({1: "东门", 3: "后场"})
        self.assertEqual((changed, same, missing), (2, 0, []))
        self.assertEqual([j["name"] for j in self.w._jobs], ["东门", "", "后场"])
        self.assertEqual(self.w.tbl_jobs.item(0, 1).text(), "东门")

    def test_apply_names_reports_unknown_no(self):
        changed, _, missing = self.w._apply_task_names({2: "中庭", 9: "不存在"})
        self.assertEqual(changed, 1)
        self.assertEqual(missing, [9])
        self.assertEqual(self.w._jobs[1]["name"], "中庭")

    def test_apply_names_blank_keeps_old(self):
        self.w._jobs[0]["name"] = "旧名"
        changed, same, _ = self.w._apply_task_names({1: "旧名"})
        self.assertEqual((changed, same), (0, 1))
        self.assertEqual(self.w._jobs[0]["name"], "旧名")

    def test_numbers_survive_settings_roundtrip(self):
        """存设置再读回来，编号与名称都还在（下次启动不用重排）。"""
        w = self.w
        w._jobs[0]["name"] = "东门"
        s = w.collect_settings()
        self.assertEqual(list(s.job_nos), [1, 2, 3])
        self.assertEqual(list(s.job_names)[0], "东门")
        w._jobs.clear()
        w._restore_jobs_from_text(s.custom_ranges, s.job_nos, s.job_names)
        self.assertEqual([j["no"] for j in w._jobs], [1, 2, 3])
        self.assertEqual(w._jobs[0]["name"], "东门")


if __name__ == "__main__":
    unittest.main()
