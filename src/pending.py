"""人工修复后的待调整视频复验与回迁。"""
from __future__ import annotations

import json
import os
import shutil
import time

from .clock import read_clock
from .manifest import (DIR_PENDING, DIR_RECORD, RunState, SegmentRow,
                       load_payload, rows_from_payload, write_manifest)
from .planner import PlanStats
from .probe import count_packets, first_last_pts, probe_media
from .report import write_job_report

DESCRIPTOR = "待调整.json"
ARCHIVE_DIR = "_待调整归档"

def descriptor_base(location: str) -> str:
    return os.path.dirname(location) if location.endswith(".json") else location


def descriptor_path(location: str) -> str:
    return location if location.endswith(".json") else os.path.join(location, DESCRIPTOR)


def _task_label(data: dict, folder: str) -> str:
    """给待调整项生成稳定、可读的任务标识；同名任务靠编号和清单路径区分。"""
    try:
        no = int(data.get("task_no") or 0)
    except (TypeError, ValueError):
        no = 0
    name = str(data.get("task_name") or "").strip()
    if not name:
        name = os.path.basename(os.path.dirname(os.path.normpath(folder)))
    camera = str(data.get("camera") or "").strip()
    try:
        segment = int(data.get("segment") or 0)
    except (TypeError, ValueError):
        segment = 0
    head = f"任务 {no:02d}" if no else "任务"
    label = f"{head}「{name}」"
    if camera:
        label += f" / {camera}"
    if segment:
        label += f" / 段 {segment:04d}"
    return label


def find_descriptors(target: str) -> list[str]:
    """target 可以是单个待调整目录，也可以是其上级目录。"""
    if os.path.isfile(target) and target.endswith(".json"):
        return [target]
    bases = [target]
    candidate = os.path.join(target, "_待调整")
    if os.path.isdir(candidate) and os.path.normcase(candidate) != os.path.normcase(target):
        bases.append(candidate)
    found: list[str] = []
    for base in bases:
        if not os.path.isdir(base):
            continue
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d != ARCHIVE_DIR]
            if DESCRIPTOR in files:
                found.append(root)
            found.extend(os.path.join(root, name) for name in files
                         if name.startswith("段") and name.endswith("_待调整.json"))
    return sorted(set(found))


def read_descriptor(folder: str) -> dict:
    try:
        with open(descriptor_path(folder), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def pending_output_dir(folder: str) -> str:
    """打开待调整产物所在的目录，也兼容记录仍单独保存的旧任务。"""
    data = read_descriptor(folder)
    if not isinstance(data, dict) or not data:
        return ""
    root = os.path.realpath(str(data.get("root") or folder))
    keys = ("pending_file", "pending_video", "pending_images")
    if data.get("kind") == "frame_extract":
        keys = ("pending_images", "pending_file", "pending_video")
    for key in keys:
        value = data.get(key)
        if not isinstance(value, str) or not value:
            continue
        path = os.path.realpath(os.path.join(descriptor_base(folder), value))
        try:
            if os.path.commonpath((root, path)) != root or path == root:
                continue
        except ValueError:
            continue
        if key == "pending_images" and os.path.isdir(path):
            try:
                with os.scandir(path) as entries:
                    if any(entry.is_file() and entry.name.lower().endswith((".jpg", ".jpeg", ".png"))
                           for entry in entries):
                        return path
            except OSError:
                continue
        elif key != "pending_images" and os.path.isfile(path):
            return os.path.dirname(path)
    return ""


def frame_retry_records(root: str, meta_dir: str) -> dict[int, tuple[str, dict]]:
    """找到正式清单中仍需补抽的各段及其独立待调整目录。"""
    wanted = os.path.normcase(os.path.abspath(meta_dir))
    out = {}
    for folder in find_descriptors(root):
        data = read_descriptor(folder)
        if (data.get("kind") != "frame_extract" and not data.get("in_place")) or data.get("status") != "needs_adjustment":
            continue
        formal = data.get("formal_meta")
        if not isinstance(formal, str) or os.path.normcase(os.path.abspath(formal)) != wanted:
            continue
        try:
            idx = int(data.get("segment") or 0)
        except (TypeError, ValueError):
            continue
        if idx > 0:
            out[idx] = (folder, data)
    return out


def archive_pending(target: str) -> dict:
    """把待调整包移到 _待调整归档；兼容旧版根目录 _待调整。"""
    root = os.path.abspath(target)
    pending = ""
    if os.path.basename(os.path.normpath(root)) == "_待调整":
        pending = root
        root = os.path.dirname(root)
    else:
        candidate = os.path.join(root, "_待调整")
        if os.path.isdir(candidate):
            pending = candidate
    archive_root = os.path.join(root, ARCHIVE_DIR)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    archive = os.path.join(archive_root, f"归档_{stamp}")
    n = 2
    while os.path.exists(archive):
        archive = os.path.join(archive_root, f"归档_{stamp}_{n}")
        n += 1

    moved = 0
    # 旧版目录和新目录共存时，同一次操作一并归档。
    if pending and os.path.isdir(pending):
        entries = list(os.scandir(pending))
        if entries:
            os.makedirs(archive_root, exist_ok=True)
            has_marked_records = os.path.isdir(os.path.join(root, DIR_RECORD + DIR_PENDING))
            if has_marked_records and root == os.path.abspath(target):
                os.makedirs(archive, exist_ok=True)
                shutil.move(pending, os.path.join(archive, DIR_PENDING))
                moved = len(entries)
            else:
                shutil.move(pending, archive)
            os.makedirs(pending, exist_ok=True)
            if not moved:
                return {"ok": True, "archive": archive, "moved": len(entries)}

    # 清单、视频和图片分别按相对路径归档。
    folders = [item for item in find_descriptors(target) if not item.endswith(".json")]
    if not folders:
        if moved:
            return {"ok": True, "archive": archive, "moved": moved}
        return {"ok": False, "message": "没有待调整内容"}
    base_root = os.path.abspath(target)
    if os.path.basename(os.path.normpath(base_root)) == "_待调整":
        base_root = os.path.dirname(base_root)
    if os.path.isfile(os.path.join(base_root, DESCRIPTOR)):
        base_root = os.path.dirname(base_root)
    os.makedirs(archive, exist_ok=True)
    move_paths: set[str] = set()
    parents: set[str] = set()
    for folder in folders:
        move_paths.add(os.path.abspath(folder))
        try:
            with open(os.path.join(folder, DESCRIPTOR), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        for key in ("pending_file", "pending_images"):
            raw = str(data.get(key) or "").strip()
            if not raw:
                continue
            item = raw if os.path.isabs(raw) else os.path.join(folder, raw)
            item = os.path.abspath(item)
            if os.path.exists(item) and item != os.path.abspath(folder):
                move_paths.add(item)
    for source in sorted(move_paths, key=lambda p: (p.count(os.sep), p), reverse=True):
        rel = os.path.relpath(source, base_root)
        outside_root = rel == os.pardir or rel.startswith(os.pardir + os.sep)
        if outside_root:
            rel = os.path.basename(source)
        dest = os.path.join(archive, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.exists(dest):
            continue
        shutil.move(source, dest)
        if not outside_root:
            parents.add(os.path.dirname(source))
        moved += 1
    # 仅清理归档后确实为空的标记目录。
    for parent in sorted(parents, key=len, reverse=True):
        while parent != base_root and os.path.basename(parent).endswith(DIR_PENDING):
            try:
                os.rmdir(parent)
            except OSError:
                break
            parent = os.path.dirname(parent)
    return {"ok": bool(moved), "archive": archive, "moved": moved}


def pending_counts(target: str, meta_dir: str,
                   seg_indices: list[int] | None = None) -> dict[str, int]:
    """统计某份清单关联的待调整项，按 formal_meta 归一化路径匹配。"""
    counts = {"active": 0, "resolved": 0}
    if not target or not os.path.isdir(target):
        return counts
    want_meta = os.path.normcase(os.path.abspath(meta_dir))
    wanted = {int(i) for i in seg_indices} if seg_indices is not None else None
    for folder in find_descriptors(target):
        path = descriptor_path(folder)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        formal = str(data.get("formal_meta") or "")
        if not formal or os.path.normcase(os.path.abspath(formal)) != want_meta:
            continue
        try:
            segment = int(data.get("segment") or 0)
        except (TypeError, ValueError):
            continue
        if wanted is not None and segment not in wanted:
            continue
        status = str(data.get("status") or "")
        if status == "needs_adjustment":
            counts["active"] += 1
        elif status in ("resolved", "repaired"):
            counts["resolved"] += 1
    return counts


def repair_pending(target: str) -> dict:
    """复验所有待调整文件；全部通过的条目回迁正式目录并写回清单。"""
    folders = find_descriptors(target)
    if not folders:
        raise RuntimeError(f"没有找到待调整目录或 {DESCRIPTOR}：{target}")
    issues: list[str] = []
    repaired = 0
    skipped = 0
    for folder in folders:
        path = descriptor_path(folder)
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("status") in ("repaired", "resolved"):
            skipped += 1
            continue
        if data.get("kind") == "frame_extract":
            issues.append(
                f"{_task_label(data, folder)}：请在抽帧页对该任务重新处理")
            continue
        if data.get("kind") == "video_verify":
            issues.append(f"{_task_label(data, folder)}：画面时间未通过验收，请重新分段")
            continue
        problem = _check_one(folder, data)
        if problem:
            issues.append(f"{_task_label(data, folder)}：{problem}")
            continue
        _promote(folder, data)
        repaired += 1
    return {
        "ok": not issues,
        "checked": len(folders),
        "repaired": repaired,
        "skipped": skipped,
        "issues": issues,
    }


def _check_one(folder: str, data: dict) -> str:
    path = os.path.join(descriptor_base(folder), data.get("pending_file") or "")
    if not data.get("pending_file") or not os.path.isfile(path):
        return "待调整视频不存在"
    info = probe_media(path)
    need = int(data.get("required_frames") or 0)
    fps = info.fps_float or 1.0
    packets = count_packets(path)
    if packets != need:
        return f"帧数 {packets}，要求 {need}"
    expect_dur = need / fps
    if abs(info.duration - expect_dur) > 1.0 / fps + 0.08:
        return f"时长 {info.duration:.3f}s，要求约 {expect_dur:.3f}s"
    anchor = read_clock(path, info.duration, scan=False, use_cache=False)
    if not anchor.ok:
        return f"读不到修复视频的画面时间：{anchor.message}"
    first = anchor.osd_text_at(0.0, False)
    last = anchor.osd_text_at(max(0.0, info.duration - 1.0 / fps), False)
    if first != data.get("master_clock_start"):
        return f"首帧画面时间 {first}，要求 {data.get('master_clock_start')}"
    if last != data.get("expected_last_clock"):
        return f"尾帧画面时间 {last}，要求 {data.get('expected_last_clock')}"
    target = str(data.get("formal_file") or "")
    if not target:
        return "缺少正式目标路径"
    if os.path.exists(target) and os.path.normcase(os.path.abspath(target)) != os.path.normcase(os.path.abspath(path)):
        return f"正式目标已存在，不能覆盖：{target}"
    return ""


def mark_frame_fixed(root: str, meta_dir: str, seg_indices: list[int]) -> int:
    """抽帧页成功重跑后，把对应 frame_extract 待调整项标记为已解决。"""
    if not os.path.isdir(root):
        return 0
    want_meta = os.path.normcase(os.path.abspath(meta_dir))
    wanted = set(int(i) for i in seg_indices)
    fixed = 0
    for folder in find_descriptors(root):
        path = descriptor_path(folder)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if data.get("kind") != "frame_extract" or data.get("status") != "needs_adjustment":
            continue
        if (os.path.normcase(os.path.abspath(str(data.get("formal_meta") or "")))
                != want_meta or int(data.get("segment") or 0) not in wanted):
            continue
        data["status"] = "resolved"
        data["resolved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        fixed += 1
    return fixed


def resolve_in_place(meta_dir: str, identity: str, rows) -> None:
    """重跑通过后解除原目录中的段级待调整标记。"""
    for row in rows:
        if row.status not in ("done", "skipped"):
            continue
        path = os.path.join(meta_dir, f"段{row.seg_index:04d}_待调整.json")
        data = read_descriptor(path)
        if data.get("status") != "needs_adjustment" or data.get("task_identity") != identity:
            continue
        data["status"] = "resolved"
        data["resolved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)


def _promote(folder: str, data: dict) -> None:
    source = os.path.join(descriptor_base(folder), data["pending_file"])
    target = data["formal_file"]
    os.makedirs(os.path.dirname(target), exist_ok=True)
    if os.path.normcase(os.path.abspath(source)) != os.path.normcase(os.path.abspath(target)):
        shutil.move(source, target)

    root = os.path.abspath(data["root"])
    meta = data["formal_meta"]
    os.makedirs(meta, exist_ok=True)
    info = probe_media(target)
    first_pts, _last = first_last_pts(target)
    fps = info.fps_float or 1.0
    frames = int(data["required_frames"])
    actual_start = float(first_pts if first_pts is not None else data["start_pts"])
    row = SegmentRow(
        plan_id=str(data.get("plan_id") or "manual"),
        source_file=os.path.basename(data["source"]),
        source_duration=float(data.get("source_duration") or 0.0),
        source_fps=str(data.get("source_fps") or f"{info.fps.numerator}/{info.fps.denominator}"),
        seg_index=int(data.get("segment") or 1),
        target_start=float(data.get("start_seconds") or 0.0),
        target_end=float(data.get("end_seconds") or 0.0),
        actual_start=actual_start,
        actual_end=actual_start + frames / fps,
        duration=frames / fps,
        frames=frames,
        packets=count_packets(target),
        rel_path=os.path.relpath(target, root),
        size_bytes=os.path.getsize(target),
        frames_dir="",
        mode="encode",
        policy="frame",
        verify_ok=1,
        status="done",
        clock_start=str(data.get("clock_start") or ""),
        clock_end=str(data.get("clock_end") or ""),
        ts_offset=float(data.get("start_seconds") or 0.0),
        pts_start=actual_start,
    )
    payload = load_payload(meta)
    old_rows = rows_from_payload(payload) if payload else []
    merged = [old for old in old_rows if old.seg_index != row.seg_index] + [row]
    merged.sort(key=lambda r: r.seg_index)
    stats = PlanStats(mode="encode", policy="frame", targets=len(merged))
    prior = payload or {}
    media = prior.get("media") or data.get("media") or info.to_dict()
    write_manifest(meta, merged, prior.get("params") or data.get("params") or {},
                   media, stats, prior.get("keyframe_stats") or {}, root=root)
    state = RunState(meta)
    state.mark_seg(row.seg_index, status="done", size=row.size_bytes,
                   duration=row.duration, packets=row.packets, verify_ok=1)
    write_job_report(
        meta, merged, row.source_file, row.source_duration,
        "人工修正后回迁 / 精确重编码",
        [("任务编号", f"{int(data.get('task_no') or 0):02d}"),
         ("任务名称", str(data.get("task_name") or "")),
         ("记录名", str(data.get("record_name") or "")),
         ("镜头", str(data.get("camera") or ""))])

    data["status"] = "repaired"
    data["repaired_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    data["formal_file"] = target
    with open(descriptor_path(folder), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
