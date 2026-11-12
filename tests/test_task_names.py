"""从拍摄表格读任务名：只认「任务名称」列或 rename 表的 C 列，别把场景/车型当任务名。"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.joblist import read_task_names       # noqa: E402


def _xlsx(path: str, sheets: dict[str, list[list]]) -> str:
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title)
        for row in rows:
            ws.append(row)
    wb.save(path)
    return path


class TaskNamesTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="names_")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_rename_sheet_c_column_drops_mp4(self):
        """A 列是 rename → C 列新文件名去掉 .mp4 就是任务名。"""
        p = _xlsx(os.path.join(self.dir, "a.xlsx"), {"Sheet1": [
            ["rename", r"C:\x\1.mp4", "靠近_地上停车场_晴天.mp4", "靠近", "地上停车场", "晴天"],
            ["rename", r"C:\x\2.mp4", "徘徊_地上停车场_晴天.mp4", "徘徊", "地上停车场", "晴天"],
        ]})
        names, notes = read_task_names(p)
        self.assertEqual(names, ["靠近_地上停车场_晴天", "徘徊_地上停车场_晴天"])
        self.assertTrue(any("Sheet1" in n for n in notes))

    def test_trailing_time_suffix_stripped(self):
        """旧版程序拼在名字尾部的画面时间戳（_起__止）读表时剥掉，正文里的日期不动。"""
        p = _xlsx(os.path.join(self.dir, "t.xlsx"), {"任务": [
            ["序号", "任务名称"],
            [1, "靠近 地上停车场_晴天_09-06-15-000__09-07-15-000"],
            [2, "拍照 地上停车场_晴天_09-12-56-000__09-13-36-000"],
            [3, "2026-09-06 新闻"],          # 日期在正文，不在尾部 → 保留
        ]})
        names, _ = read_task_names(p)
        self.assertEqual(names, ["靠近 地上停车场_晴天", "拍照 地上停车场_晴天",
                                 "2026-09-06 新闻"])

    def test_header_task_name_column_wins(self):
        p = _xlsx(os.path.join(self.dir, "b.xlsx"), {"任务": [
            ["序号", "地点", "任务名称", "备注"],
            [1, "大厅", "东门进车", ""],
            [2, "大厅", "", ""],
        ]})
        names, _ = read_task_names(p)
        self.assertEqual(names, ["东门进车"])

    def test_scene_column_is_not_a_task_name(self):
        """行人/汽车表的 C 列是场景、车型，不能当任务名。"""
        p = _xlsx(os.path.join(self.dir, "c.xlsx"), {
            "行人": [["序号", "模特", "场景", "前"], [1, 1, "", "踹车"]],
            "汽车": [["车子", "事件", "场景"], ["车1", "靠近/开门", "白天"]],
        })
        names, notes = read_task_names(p)
        self.assertEqual(names, [])
        self.assertTrue(notes and "没找到任务名" in notes[0])

    def test_duplicates_collapsed_in_order(self):
        p = _xlsx(os.path.join(self.dir, "d.xlsx"), {"Sheet1": [
            ["rename", "a.mp4", "靠近_x_y.mp4"],
            ["rename", "b.mp4", "窥视_x_y.mp4"],
            ["rename", "c.mp4", "靠近_x_y.mp4"],
        ]})
        names, notes = read_task_names(p)
        self.assertEqual(names, ["靠近_x_y", "窥视_x_y"])
        self.assertTrue(any("重复" in n for n in notes))

    def test_csv_supported(self):
        p = os.path.join(self.dir, "e.csv")
        with open(p, "w", encoding="utf-8-sig", newline="") as f:
            f.write("序号,地点,任务名称\n1,大厅,东门进车\n")
        names, _ = read_task_names(p)
        self.assertEqual(names, ["东门进车"])

    def test_real_shot_sheet_if_present(self):
        """真实拍摄表格：6 个 sheet 里只有 Sheet1 出任务名，正好 11 个。"""
        real = os.path.join(os.path.dirname(self.dir), "_tmp", "拍摄表格.xlsx")
        cand = "D:/工具/哨兵分段抽帧/_tmp/拍摄表格.xlsx"
        path = real if os.path.exists(real) else (cand if os.path.exists(cand) else "")
        if not path:
            self.skipTest("没有真实拍摄表格")
        names, _ = read_task_names(path)
        self.assertEqual(len(names), 11)
        self.assertIn("靠近_地上停车场_晴天", names)


if __name__ == "__main__":
    unittest.main()
