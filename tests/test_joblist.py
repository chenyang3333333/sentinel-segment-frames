"""任务表（编号 → 名称）导出/导入的单测。

要防的错就三类：编号错位、名称串行、表头挪了位置读不到。
"""
import os
import shutil
import tempfile
import unittest

from src.joblist import export_csv, export_tasks, read_names, task_rows


JOBS = [
    {"no": 1, "ranges": "18:03:30-18:03:40", "master": "", "name": "",
     "label": "18:03:30 → 18:03:40", "count": 1},
    {"no": 2, "ranges": "18:05:00-18:05:10", "master": "", "name": "大厅",
     "label": "18:05:00 → 18:05:10", "count": 1},
    {"no": 3, "ranges": "18:10:00-18:10:30", "master": "", "name": "",
     "label": "18:10:00 → 18:10:30", "count": 2},
]


class TestTaskSheet(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="jobsheet_")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _fill(self, path, mapping, row_offset=0):
        """模拟用户在 Excel 里填「名称」列：mapping = {编号: 名称}。"""
        from openpyxl import load_workbook

        wb = load_workbook(path)
        ws = wb.active
        head = None
        for r in range(1, 15):
            if str(ws.cell(row=r, column=1).value or "").strip() == "编号":
                head = r
                break
        self.assertIsNotNone(head, "导出表里应有「编号」表头")
        for no, name in mapping.items():
            # 数据行紧跟在表头后面，按导出顺序排
            ws.cell(row=head + no + row_offset, column=2, value=name)
        wb.save(path)

    def test_export_rows_have_no_and_time(self):
        rows = task_rows(JOBS)
        self.assertEqual([r[0] for r in rows], [1, 2, 3])
        self.assertEqual(rows[0][2], "18:03:30")
        self.assertEqual(rows[0][3], "18:03:40")
        self.assertEqual(rows[2][4], 2)          # 段数
        self.assertEqual(rows[1][1], "大厅")      # 已填的名称跟着导出

    def test_export_rows_fill_missing_no(self):
        rows = task_rows([{"ranges": "18:03:30-18:03:40"}, {"ranges": "18:03:40-18:03:50"}])
        self.assertEqual([r[0] for r in rows], [1, 2], "没编号就按行号补")

    def test_xlsx_roundtrip(self):
        path = os.path.join(self.dir, "任务清单.xlsx")
        export_tasks(path, JOBS)
        self._fill(path, {1: "东门进车", 3: "后场"})
        names, notes = read_names(path)
        self.assertEqual(names, {1: "东门进车", 2: "大厅", 3: "后场"},
                         "只回填有名称的行，编号与名称不能串")
        self.assertEqual(notes, [])

    def test_xlsx_roundtrip_accepts_shifted_header(self):
        """用户在表头上面插了行，也要能认出来。"""
        path = os.path.join(self.dir, "任务清单.xlsx")
        export_tasks(path, JOBS)
        from openpyxl import load_workbook

        wb = load_workbook(path)
        ws = wb.active
        ws.insert_rows(1, amount=2)
        wb.save(path)
        self._fill(path, {2: "中庭"}, row_offset=0)
        names, _ = read_names(path)
        self.assertEqual(names.get(2), "中庭")

    def test_csv_roundtrip(self):
        path = os.path.join(self.dir, "任务清单.csv")
        export_csv(path, JOBS)
        with open(path, "r", encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
        lines[1] = lines[1].replace(",", ",东门进车,", 1)   # 第 2 列（名称）
        with open(path, "w", encoding="utf-8-sig") as f:
            f.write("\n".join(lines) + "\n")
        names, _ = read_names(path)
        self.assertEqual(names.get(1), "东门进车")

    def test_blank_names_do_not_clear_existing(self):
        """名称列留空的行不返回，等同「保持原样」。"""
        path = os.path.join(self.dir, "任务清单.xlsx")
        export_tasks(path, [dict(j, name="") for j in JOBS])
        names, notes = read_names(path)
        self.assertEqual(names, {})
        self.assertTrue(notes, "一条都没填要有提示")

    def test_unknown_no_and_missing_no_column(self):
        path = os.path.join(self.dir, "坏表.xlsx")
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.append(["名字"])            # 没有「编号」列
        wb.save(path)
        with self.assertRaises(ValueError):
            read_names(path)


if __name__ == "__main__":
    unittest.main()
