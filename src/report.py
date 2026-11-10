"""时间区间记录表：每条源视频一份（xlsx 为主，csv 为兼容备份）。

表格内容就是「这段从哪一秒到哪一秒、多长、多少帧、对应哪个文件、抽了几张图」，
给需要交付/归档的人直接看，不掺 manifest 里的内部字段。
"""
from __future__ import annotations

import csv
import os
from dataclasses import dataclass

from .timecode import format_tc, format_tc_short

XLSX_NAME = "时间区间记录.xlsx"
CSV_NAME = "时间区间记录.csv"

HEADER = ["段序号", "源文件", "画面起始", "画面结束", "起始时间", "结束时间",
          "时长", "时长(秒)", "帧数", "分段文件名", "抽帧张数", "备注"]

_STATUS_CN = {"pending": "待处理", "done": "完成", "skipped": "完成（已存在）",
              "failed": "失败", "cancelled": "已停止"}


@dataclass
class RangeRow:
    idx: int
    start: float
    end: float
    frames: int = 0
    filename: str = ""
    extracted: int = 0
    note: str = ""
    clock_start: str = ""
    clock_end: str = ""

    @property
    def dur(self) -> float:
        return max(0.0, self.end - self.start)


def _hms(text: str) -> str:
    """画面时间 'YYYY-MM-DD HH:MM:SS' → 'HH:MM:SS'；没有则返回空串。"""
    t = (text or "").strip()
    return t[-8:] if len(t) >= 8 else t


def _cells(row: RangeRow, source_name: str) -> list:
    return [
        row.idx,
        source_name,
        row.clock_start,
        row.clock_end,
        # 按画面时间切分时，「起始/结束时间」也直接给画面时间，避免和视频内 PTS 混淆
        _hms(row.clock_start) or format_tc(row.start),
        _hms(row.clock_end) or format_tc(row.end),
        format_tc_short(row.dur),
        round(row.dur, 3),
        row.frames,
        row.filename,
        row.extracted,
        row.note,
    ]


def from_segment_rows(rows, source_name: str) -> list[RangeRow]:
    """把 worker 的 SegmentRow 列表转成报表行。"""
    out: list[RangeRow] = []
    for r in rows:
        out.append(RangeRow(
            idx=int(getattr(r, "seg_index", 0)),
            start=float(getattr(r, "actual_start", 0.0)),
            end=float(getattr(r, "actual_end", 0.0)),
            frames=int(getattr(r, "frames", 0)),
            filename=os.path.basename(getattr(r, "rel_path", "") or ""),
            extracted=int(getattr(r, "frames_extracted", 0)),
            note=_STATUS_CN.get(getattr(r, "status", ""), getattr(r, "status", "")),
            clock_start=str(getattr(r, "clock_start", "") or ""),
            clock_end=str(getattr(r, "clock_end", "") or ""),
        ))
    return out


def from_segments(segs, names: dict[int, str] | None = None) -> list[RangeRow]:
    """把规划结果（planner.Segment）转成报表行，用于「还没跑就导出方案」。"""
    names = names or {}
    out: list[RangeRow] = []
    for s in segs:
        clock = getattr(s, "ts_offset", -1) >= 0
        out.append(RangeRow(
            idx=s.idx, start=s.start, end=s.end, frames=s.frames,
            filename=names.get(s.idx, ""),
            clock_start=format_tc_short(s.ts_base) if clock else "",
            clock_end=format_tc_short(s.end if not clock else s.ts_base + s.dur) if clock else "",
        ))
    return out


def _write_csv(path: str, source_name: str, rows: list[RangeRow]) -> None:
    tmp = path + ".tmp"
    # utf-8-sig：Excel 双击直接打开不乱码
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        for r in rows:
            w.writerow(_cells(r, source_name))
    os.replace(tmp, path)


def _write_xlsx(path: str, source_name: str, meta: list[tuple[str, str]],
                rows: list[RangeRow]) -> bool:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except Exception:
        return False

    wb = Workbook()
    ws = wb.active
    ws.title = "时间区间"
    ncol = len(HEADER)

    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncol)
    c = ws.cell(row=1, column=1, value="时间区间记录")
    c.font = Font(size=14, bold=True)
    c.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 24

    # 元信息：两行，键值对平铺
    meta_row = 2
    for i, (k, v) in enumerate(meta):
        col = 1 + (i % 5) * 2
        if i and i % 5 == 0:
            meta_row += 1
        ws.cell(row=meta_row, column=col, value=k).font = Font(bold=True, color="666666")
        ws.cell(row=meta_row, column=col + 1, value=v)
    header_row = meta_row + 2

    fill = PatternFill("solid", fgColor="2F6FD0")
    for j, title in enumerate(HEADER, start=1):
        c = ws.cell(row=header_row, column=j, value=title)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = fill
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border
    ws.row_dimensions[header_row].height = 20

    for i, r in enumerate(rows, start=header_row + 1):
        for j, value in enumerate(_cells(r, source_name), start=1):
            c = ws.cell(row=i, column=j, value=value)
            c.border = border
            if j in (3, 4, 5, 6, 7):
                c.alignment = Alignment(horizontal="center")   # 时间列居中
            elif j == 8:
                c.number_format = "0.000"
            elif j == 1:
                c.alignment = Alignment(horizontal="center")

    widths = [8, 26, 14, 14, 15, 15, 11, 11, 9, 40, 10, 12]
    for j, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(j)].width = w
    ws.freeze_panes = ws.cell(row=header_row + 1, column=1)

    tmp = path + ".tmp"
    wb.save(tmp)
    try:
        os.replace(tmp, path)
    except OSError:
        os.remove(path) if os.path.exists(path) else None
        os.replace(tmp, path)
    return True


def write_report(target: str, source_name: str, rows: list[RangeRow],
                 meta: list[tuple[str, str]], also_csv: bool = True) -> list[str]:
    """写表格。target 可以是目录、.xlsx 或 .csv 路径。

    返回实际写出的文件路径列表；一个都没写成会抛 OSError。
    """
    written: list[str] = []
    if target.lower().endswith(".csv"):
        os.makedirs(os.path.dirname(os.path.abspath(target)) or ".", exist_ok=True)
        _write_csv(target, source_name, rows)
        return [target]

    if os.path.isdir(target) or not os.path.splitext(target)[1]:
        os.makedirs(target, exist_ok=True)
        xlsx_path = os.path.join(target, XLSX_NAME)
    else:
        os.makedirs(os.path.dirname(os.path.abspath(target)) or ".", exist_ok=True)
        xlsx_path = target

    if _write_xlsx(xlsx_path, source_name, meta, rows):
        written.append(xlsx_path)
    if also_csv:
        csv_path = os.path.splitext(xlsx_path)[0] + ".csv"
        _write_csv(csv_path, source_name, rows)
        written.append(csv_path)
    if not written:
        raise OSError("没有可用的表格写出方式（缺少 openpyxl 且未启用 csv）")
    return written


def write_job_report(job_dir: str, rows, source_name: str,
                     source_duration: float, mode_label: str,
                     extra: list[tuple[str, str]] | None = None) -> list[str]:
    """在任务目录写一份该视频专属的时间区间记录。"""
    import time as _time

    report_rows = from_segment_rows(rows, source_name)
    total = sum(r.dur for r in report_rows)
    meta = [
        ("源文件", source_name),
        ("源时长", format_tc(source_duration)),
        ("输出段数", f"{len(report_rows)} 段"),
        ("区间合计", format_tc(total)),
        ("切分方式", mode_label),
    ]
    for k, v in (extra or []):
        meta.append((k, v))
    meta.append(("生成时间", _time.strftime("%Y-%m-%d %H:%M:%S")))
    return write_report(job_dir, source_name, report_rows, meta)


# ---------------------------------------------------------------- 映射记录
MAP_XLSX = "映射记录.xlsx"
MAP_CSV = "映射记录.csv"
MAP_HEADER = ["任务", "任务名称", "时间段(内置)", "主镜头", "镜头", "段号", "画面起始", "画面结束",
              "本镜头起点(PTS)", "本镜头终点(PTS)", "帧数", "抽帧张数", "源文件", "段文件"]


def _map_cells(it: dict) -> list:
    return [
        f"任务{int(it.get('task', 0)):02d}",
        it.get("name", ""),
        it.get("label", ""),
        it.get("master", ""),
        it.get("camera", ""),
        int(it.get("idx", 0)),
        _hms(it.get("clock_start", "")),      # 内置时间：开始
        _hms(it.get("clock_end", "")),        # 内置时间：结束
        format_tc(float(it.get("pts_start", 0.0))),
        format_tc(float(it.get("pts_end", 0.0))),
        int(it.get("frames", 0)),
        int(it.get("extracted", 0)),
        it.get("source", ""),
        it.get("file", ""),
    ]


def _write_map_xlsx(path: str, rows: list[list], meta: list[tuple[str, str]]) -> bool:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except Exception:
        return False

    wb = Workbook()
    ws = wb.active
    ws.title = "映射记录"
    ncol = len(MAP_HEADER)
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncol)
    c = ws.cell(row=1, column=1, value="内置时间 → 本镜头切点 映射记录")
    c.font = Font(size=14, bold=True)
    c.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 24

    row_i = 2
    for i, (k, v) in enumerate(meta):
        col = 1 + (i % 4) * 3
        if i and i % 4 == 0:
            row_i += 1
        ws.cell(row=row_i, column=col, value=k).font = Font(bold=True, color="666666")
        ws.cell(row=row_i, column=col + 1, value=v)
    header_row = row_i + 2

    fill = PatternFill("solid", fgColor="2F6FD0")
    for j, title in enumerate(MAP_HEADER, start=1):
        c = ws.cell(row=header_row, column=j, value=title)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = fill
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border
    ws.row_dimensions[header_row].height = 20

    for i, values in enumerate(rows, start=header_row + 1):
        for j, value in enumerate(values, start=1):
            c = ws.cell(row=i, column=j, value=value)
            c.border = border
            if j in (1, 2, 6, 7, 8, 9, 10, 11, 12):
                c.alignment = Alignment(horizontal="center")

    widths = [10, 18, 28, 8, 8, 7, 12, 12, 16, 16, 8, 10, 28, 44]
    for j, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(j)].width = w
    ws.freeze_panes = ws.cell(row=header_row + 1, column=1)

    tmp = path + ".tmp"
    wb.save(tmp)
    os.replace(tmp, path)
    return True


def write_mapping_report(batch_dir: str, items: list[dict]) -> list[str]:
    """批次根目录写一份总映射表：每条任务、每个镜头、每段的内置时间与本镜头 PTS。"""
    if not items:
        return []
    import time as _time

    ordered = sorted(items, key=lambda it: (int(it.get("task", 0)),
                                            str(it.get("camera", "")),
                                            int(it.get("idx", 0))))
    rows = [_map_cells(it) for it in ordered]
    tasks = sorted({int(it.get("task", 0)) for it in ordered})
    cams = sorted({str(it.get("camera", "")) for it in ordered})
    meta = [
        ("批次", os.path.basename(os.path.abspath(batch_dir))),
        ("任务数", f"{len(tasks)} 个"),
        ("镜头", "、".join(cams)),
        ("记录条数", f"{len(rows)} 条"),
        ("生成时间", _time.strftime("%Y-%m-%d %H:%M:%S")),
    ]

    os.makedirs(batch_dir, exist_ok=True)
    written: list[str] = []
    xlsx_path = os.path.join(batch_dir, MAP_XLSX)
    if _write_map_xlsx(xlsx_path, rows, meta):
        written.append(xlsx_path)
    csv_path = os.path.join(batch_dir, MAP_CSV)
    tmp = csv_path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(MAP_HEADER)
        w.writerows(rows)
    os.replace(tmp, csv_path)
    written.append(csv_path)
    return written
