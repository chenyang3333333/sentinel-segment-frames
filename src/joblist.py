"""任务表：给任务列表的每条任务编号，导出 xlsx 让用户在 Excel 里批量填名称，再导回来。

只搬「编号 → 名称」这一件事，不动时间段与主镜头，避免在 Excel 里编辑时
手滑改了切分口径。编号是配对依据，所以导出的是什么号，导回时就按什么号认。
"""
from __future__ import annotations

import csv
import os
import re

from .timecode import format_clock, parse_clock_ranges

TASK_XLSX = "任务清单.xlsx"
TASK_CSV = "任务清单.csv"
HEADER = ["编号", "名称（在这里填，可留空）", "起始（内置时间）", "结束（内置时间）",
          "段数", "主镜头", "时间段"]

_NAME_HEAD = "名称"


def _split_range(text: str) -> tuple[str, str]:
    """'18:03:30-18:03:40' → ('18:03:30', '18:03:40')；多段只取第一段。"""
    try:
        pairs = parse_clock_ranges(text or "")
    except ValueError:
        return "", ""
    if not pairs:
        return "", ""
    a, b = pairs[0]
    return format_clock(round(a)), format_clock(round(b))


def task_rows(jobs: list[dict], master_cn=None) -> list[list]:
    """任务列表 → 表格行（不含表头）。编号缺失时按行号补。"""
    rows: list[list] = []
    for i, job in enumerate(jobs, 1):
        no = job.get("no") or i
        start, end = _split_range(job.get("ranges", ""))
        master = job.get("master") or ""
        who = master_cn(master) if (master_cn and master) else ("自动" if not master else master)
        rows.append([no, job.get("name", ""), start, end,
                     job.get("count", 1), who, job.get("ranges", "")])
    return rows


def export_xlsx(path: str, jobs: list[dict], batch_hint: str = "", master_cn=None) -> str:
    """导出任务表（xlsx）。返回实际写出的路径。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    rows = task_rows(jobs, master_cn)
    wb = Workbook()
    ws = wb.active
    ws.title = "任务清单"
    ncol = len(HEADER)

    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncol)
    c = ws.cell(row=1, column=1, value="任务清单（填「名称」列后导回程序即可重命名）")
    c.font = Font(size=13, bold=True)
    c.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 24

    hint = ws.cell(row=2, column=1,
                   value=(f"运行编号：{batch_hint}｜" if batch_hint else "")
                   + "改完存成 xlsx，回到程序点「导入名称」。编号列请勿改动，"
                     "名称就是输出目录名：输出根\\<名称>\\视频|图片|清单\\<镜头>")
    hint.font = Font(size=9, color="808080")
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=ncol)

    head_fill = PatternFill("solid", fgColor="2F5597")
    name_fill = PatternFill("solid", fgColor="FFF2CC")
    for j, text in enumerate(HEADER, 1):
        cell = ws.cell(row=4, column=j, value=text)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border

    for i, row in enumerate(rows, 5):
        for j, value in enumerate(row, 1):
            cell = ws.cell(row=i, column=j, value=value)
            cell.border = border
            cell.alignment = Alignment(
                horizontal="left" if j == 7 else "center", vertical="center")
            if j == 2:                       # 名称列留空待填，标黄提醒
                cell.fill = name_fill

    widths = [8, 26, 18, 18, 8, 10, 40]
    for j, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(j)].width = w
    ws.freeze_panes = "A5"

    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    wb.save(path)
    return path


def export_csv(path: str, jobs: list[dict], master_cn=None) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        w.writerows(task_rows(jobs, master_cn))
    return path


def export_tasks(target: str, jobs: list[dict], batch_hint: str = "",
                 master_cn=None) -> list[str]:
    """导出任务表。target 是目录时写成 任务清单.xlsx（openpyxl 不可用则退 csv）。"""
    written: list[str] = []
    if os.path.isdir(target) or not os.path.splitext(target)[1]:
        os.makedirs(target, exist_ok=True)
        xlsx_path = os.path.join(target, TASK_XLSX)
    else:
        os.makedirs(os.path.dirname(os.path.abspath(target)) or ".", exist_ok=True)
        xlsx_path = target
    if xlsx_path.lower().endswith(".csv"):
        return [export_csv(xlsx_path, jobs, master_cn)]
    try:
        written.append(export_xlsx(xlsx_path, jobs, batch_hint, master_cn))
    except ImportError:
        written.append(export_csv(os.path.splitext(xlsx_path)[0] + ".csv", jobs, master_cn))
    return written


# ------------------------------------------------------------------ 导入名称
def _to_no(value) -> int | None:
    """单元格里的编号 → int；认不出返回 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value == int(value) else None
    text = str(value).strip()
    if not text:
        return None
    digits = "".join(ch for ch in text if ch.isdigit())
    return int(digits) if digits else None


def _rows_from_xlsx(path: str) -> list[tuple[int, list]]:
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb.active
        return list(enumerate(ws.iter_rows(values_only=True), 1))
    finally:
        wb.close()


def _rows_from_csv(path: str) -> list[tuple[int, list]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return list(enumerate(csv.reader(f), 1))


def read_names(path: str) -> tuple[dict[int, str], list[str]]:
    """读回「编号 → 名称」。返回 (映射, 提示信息)。

    表头行不要求在第 4 行：前 20 行里找同时含「编号」和「名称」的那行当表头，
    这样用户在 Excel 里插删行也不会读错列。
    """
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    rows = (_rows_from_csv(path) if path.lower().endswith(".csv") else _rows_from_xlsx(path))

    head_idx = -1
    no_col = name_col = -1
    for line_no, cells in rows[:20]:
        texts = ["" if v is None else str(v) for v in cells]
        has_no = next((i for i, t in enumerate(texts) if t.strip() == "编号"), -1)
        has_name = next((i for i, t in enumerate(texts) if t.strip().startswith(_NAME_HEAD)), -1)
        if has_no >= 0 and has_name >= 0:
            head_idx, no_col, name_col = line_no, has_no, has_name
            break
    if head_idx < 0:
        raise ValueError("没找到表头：需要同时有「编号」和「名称」两列。"
                         "请用程序导出的任务表来填。")

    names: dict[int, str] = {}
    notes: list[str] = []
    for line_no, cells in rows:
        if line_no <= head_idx:
            continue
        cells = list(cells)
        if len(cells) <= max(no_col, name_col):
            continue
        no = _to_no(cells[no_col])
        raw = cells[name_col]
        name = "" if raw is None else str(raw).strip()
        if no is None:
            if name:
                notes.append(f"第 {line_no} 行没有编号，已跳过（名称「{name}」）")
            continue
        if not name:
            continue
        names[no] = name
    if not names:
        notes.append("表里没有填任何名称，任务列表未改动")
    return names, notes


# ------------------------------------------------------------------ 从拍摄表格取任务名
_MEDIA_EXT = (".mp4", ".mov", ".mkv", ".avi", ".m4v", ".ts", ".flv", ".wmv")
# 这些表头说明 C 列是属性、不是任务名，别硬塞进候选
_NOT_NAME_HEAD = ("场景", "车子", "车型", "动物", "个数", "状态", "容器", "模特",
                  "序号", "编号", "事件", "骑行", "单/双")


# 任务名尾部的画面时间戳：_09-06-15-000 或 _09-06-15-000__09-07-15-000（程序旧版自动拼的），
# 从表里读名字时剥掉，输出目录与文件名都用干净的任务名
_TAIL_TIME_RE = re.compile(r"(_\d{2}-\d{2}-\d{2}-\d{3}(?:__\d{2}-\d{2}-\d{2}-\d{3})?)+$")


def _clean_task_name(value) -> str:
    """单元格 → 任务名：去视频扩展名、去尾部时间戳、去首尾空白、压掉换行。"""
    if value is None or isinstance(value, (int, float, bool)):
        return ""
    text = " ".join(str(value).split()).strip()
    low = text.lower()
    for ext in _MEDIA_EXT:
        if low.endswith(ext):
            text = text[: -len(ext)].strip()
            break
    text = _TAIL_TIME_RE.sub("", text)
    return text[:48].rstrip(" .")


def _sheet_task_names(rows: list[tuple]) -> tuple[list[str], str]:
    """一个 sheet 里找任务名列：优先表头「任务名称」，其次 rename 表的 C 列。"""
    head_col = -1
    head_line = 0
    for line, cells in rows[:6]:
        for i, v in enumerate(cells or ()):
            if isinstance(v, str) and "任务名称" in v:
                head_col, head_line = i, line
                break
        if head_col >= 0:
            break
    if head_col >= 0:
        col, why = head_col, "按表头「任务名称」"
    else:
        renamed = any(isinstance((r or [None])[0], str)
                      and (r[0] or "").strip().lower() == "rename" for _, r in rows)
        if not renamed:
            return [], ""
        col, why = 2, "按 rename 表的 C 列"        # A=命令 B=源路径 C=新文件名
        for cells in [r for _, r in rows[:6]]:
            cell = cells[col] if cells and len(cells) > col else None
            if isinstance(cell, str) and any(h in cell for h in _NOT_NAME_HEAD):
                return [], ""
    out: list[str] = []
    for line, cells in rows:
        if line <= head_line:                     # 表头自己不算任务名
            continue
        if not cells or len(cells) <= col:
            continue
        name = _clean_task_name(cells[col])
        if name and not name.isdigit():
            out.append(name)
    return out, why


def read_task_names(path: str) -> tuple[list[str], list[str]]:
    """从拍摄表格里读任务名候选（去重、保持表里顺序）。

    两种认法：① 表头里有「任务名称」→ 用那一列；② 该 sheet 的 A 列是 rename
    （导出重命名脚本用的表）→ 用 C 列的新文件名，去掉 .mp4 就是任务名。
    其余 sheet（行人/汽车/动物… 的 C 列是场景、车型）一律跳过，不当候选。
    """
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    notes: list[str] = []
    names: list[str] = []
    if path.lower().endswith(".csv"):
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            books = [("CSV", list(enumerate(csv.reader(f), 1)))]
    else:
        from openpyxl import load_workbook

        wb = load_workbook(path, read_only=True, data_only=True)
        try:
            books = [(ws.title, list(enumerate(ws.iter_rows(values_only=True), 1)))
                     for ws in wb.worksheets]
        finally:
            wb.close()

    for title, rows in books:
        got, why = _sheet_task_names(rows)
        if got:
            notes.append(f"{title}：{why}，读到 {len(got)} 个任务名")
            names += got
    seen: set[str] = set()
    uniq = [n for n in names if not (n in seen or seen.add(n))]
    if not uniq:
        notes.append("这张表里没找到任务名：需要表头「任务名称」，"
                     "或 A 列是 rename、C 列写新文件名的重命名表")
    elif len(uniq) < len(names):
        notes.append(f"去掉重复后 {len(uniq)} 个")
    return uniq, notes
