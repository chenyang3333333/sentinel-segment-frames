"""独立校验：只读 manifest.json 与段文件复算，不信任 state.json。

命令行：
    python -m src.verify "D:\\工具\\哨兵分段抽帧\\output\\xxx_20261109_120000"
"""
from __future__ import annotations

import csv
import datetime as _dt
import json
import os
import re
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from fractions import Fraction
from pathlib import Path

from .manifest import DIR_META, DIR_PENDING, DIR_RECORD, camera_short, task_segment_name
from .paths import long_path
from .probe import count_packets, first_last_pts, probe_media
from .session_backup import resolve_snapshot_paths


def _fps_of(text: str, default: float = 25.0) -> float:
    try:
        f = Fraction(text)
        return float(f) if f > 0 else default
    except Exception:
        return default


def _batch_snapshot(snapshot: str | os.PathLike | dict) -> dict:
    if isinstance(snapshot, dict):
        return snapshot
    with open(snapshot, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("任务快照格式无效")
    return resolve_snapshot_paths(data, snapshot)


def _job_ranges(text: str) -> list[tuple[str, str]]:
    pairs = re.findall(
        r"(\d{1,2}[:：]\d{1,2}[:：]\d{1,2})\s*[-—→]\s*"
        r"(\d{1,2}[:：]\d{1,2}[:：]\d{1,2})",
        str(text or ""))
    return [(a.replace("：", ":"), b.replace("：", ":")) for a, b in pairs]


def expected_batch_outputs(root: str, snapshot: str | os.PathLike | dict,
                           ) -> list[dict]:
    """按快照和当前输出结构列出每个应当生成的镜头文件。

    同名动作在同一镜头目录内按任务/区间顺序使用 `_2`、`_3`。返回值同时保留
    `base_video`，供审计同名潜在覆盖风险。
    """
    data = _batch_snapshot(snapshot)
    files = [str(p) for p in (data.get("files") or []) if p]
    jobs = [j for j in (data.get("jobs") or []) if isinstance(j, dict)]
    used_names: Counter[str] = Counter()
    rows: list[dict] = []
    root_abs = os.path.abspath(root)
    for job_index, job in enumerate(jobs, 1):
        master = str(job.get("master") or "")
        name = str(job.get("name") or "").strip()
        if not name:
            continue
        variant = used_names[name.casefold()]
        used_names[name.casefold()] += 1
        storage_name = name if variant == 0 else f"{name}_{variant + 1}"
        mtag = camera_short(master) if master else ""
        ranges = _job_ranges(job.get("ranges") or "") or [("", "")]
        job_no = int(job.get("no") or job_index)
        for source in files:
            tag = camera_short(source)
            group = (f"{mtag}置主镜头"
                     if master and os.path.normcase(source) == os.path.normcase(master)
                     else f"{mtag}置{tag}对应")
            # 第一层是“主镜头方向”，第二层才是具体镜头对应关系。
            camera_dir = os.path.join(root_abs, mtag or tag, group)
            for range_index, (start, end) in enumerate(ranges, 1):
                video = os.path.join(camera_dir, task_segment_name(
                    storage_name, "mp4", range_index, len(ranges)))
                rows.append({
                    "job_no": job_no,
                    "name": name,
                    "range": f"{start}-{end}" if start else "",
                    "start": start,
                    "end": end,
                    "master": master,
                    "camera": tag,
                    "group": group,
                    "video": os.path.abspath(video),
                    "base_video": os.path.abspath(
                        os.path.join(camera_dir, task_segment_name(
                            name, "mp4", range_index, len(ranges)))),
                    "manifest": os.path.abspath(os.path.join(
                        root_abs, DIR_RECORD, group, storage_name, "manifest.json")),
                })
    return rows


def _read_batch_manifests(root: str) -> list[dict]:
    record = os.path.join(root, DIR_RECORD)
    if not os.path.isdir(record):
        return []
    rows: list[dict] = []
    for folder, _dirs, names in os.walk(record):
        if "manifest.json" not in names:
            continue
        manifest_path = os.path.join(folder, "manifest.json")
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception as exc:  # noqa: BLE001
            rows.append({"manifest": manifest_path, "error": str(exc)})
            continue
        media_root = str(payload.get("root") or root)
        segments = payload.get("segments") or []
        for seg in segments:
            rel_path = str(seg.get("rel_path") or "")
            video = (rel_path if os.path.isabs(rel_path)
                     else os.path.join(media_root, rel_path))
            frames_dir = str(seg.get("frames_dir") or "")
            if frames_dir:
                frames = (frames_dir if os.path.isabs(frames_dir)
                          else os.path.join(media_root, frames_dir))
            else:
                frames = os.path.splitext(video)[0]
            rows.append({
                "manifest": manifest_path,
                "root": media_root,
                "rel_path": rel_path,
                "video": os.path.abspath(video),
                "frames_dir": os.path.abspath(frames),
                "clock_start": str(seg.get("clock_start") or ""),
                "clock_end": str(seg.get("clock_end") or ""),
                "status": str(seg.get("status") or ""),
                "seg_index": int(seg.get("seg_index") or 0),
                "multi_segment": len(segments) > 1,
                "verify_ok": int(bool(seg.get("verify_ok"))),
                "declared_images": int(seg.get("frames_extracted") or 0),
            })
    return rows


def _audit_image_count(row: dict) -> int:
    directory = row["frames_dir"]
    if not os.path.isdir(directory):
        return 0
    index = os.path.join(os.path.dirname(row["manifest"]),
                         f"_index_seg{row['seg_index']:04d}.csv")
    if not os.path.isfile(index):
        if row["multi_segment"]:
            return 0
        return sum(name.lower().endswith((".jpg", ".jpeg", ".png"))
                   for name in os.listdir(directory))
    try:
        with open(index, encoding="utf-8-sig", newline="") as f:
            names = {item["文件名"] for item in csv.DictReader(f) if item.get("文件名")}
    except OSError:
        return 0
    return sum(os.path.isfile(os.path.join(directory, name)) for name in names)


def _previous_second(value: str) -> str:
    try:
        stamp = _dt.datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
        return (stamp - _dt.timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return ""


def verify_output_osd(path: str, clock_start: str, clock_end: str,
                      *, start_only: bool = False, master_last: str = "",
                      duration: float | None = None,
                      fps: float | None = None) -> dict:
    """核对正式视频首帧与末帧 OSD；时间区间按 [起点, 终点) 解释。"""
    from .clock import _Ocr, _frame_probe, grab_head_frames

    info = None
    if duration is None or fps is None or not start_only:
        info = probe_media(path)
    media_duration = float(duration if duration is not None else info.duration)
    media_fps = float(fps if fps is not None else (info.fps_float or 30.0))
    reader = _Ocr()
    probe = (None if start_only else
             _frame_probe(path, reader, 1.0 / media_fps, media_duration, nearby=False))
    # 首帧从文件开头顺序解码，避免定位解码返回后面的画面。
    _, head = grab_head_frames(path, 1, timeout=30.0)
    start = reader.read(head[0]) if head else None
    start_epoch = start.timestamp() if start is not None else None
    last_epoch = (None if start_only else
                  probe(max(0.0, media_duration - 1.0 / media_fps))[1])
    actual_start = ("" if start_epoch is None else _dt.datetime.fromtimestamp(
        start_epoch).strftime("%Y-%m-%d %H:%M:%S"))
    actual_last = ("" if last_epoch is None else _dt.datetime.fromtimestamp(
        last_epoch).strftime("%Y-%m-%d %H:%M:%S"))
    expected_last = _previous_second(clock_end)
    # OSD 只有整秒精度。最后一帧的 PTS 可能位于终点前不足一帧的位置，
    # 此时画面已经显示终点整秒；只要视频时长/PTS 校验通过，两种末帧都有效。
    valid_last = {expected_last, clock_end}
    if master_last:
        master_time = _dt.datetime.fromisoformat(master_last)
        valid_last = {(master_time + _dt.timedelta(seconds=offset)).isoformat(sep=" ")
                      for offset in (-1, 0, 1)}
    return {
        "ok": bool(actual_start and actual_start == clock_start
                   and (start_only or actual_last in valid_last)),
        "actual_start": actual_start,
        "actual_last": actual_last,
        "expected_start": clock_start,
        "expected_last": expected_last,
        "boundary_last": clock_end,
        "duration": media_duration,
    }


def _audit_osd(rows: list[dict], max_workers: int = 4) -> list[dict]:
    """对已生成视频做首末帧 OCR；仅在显式开启时调用。"""
    from .clock import _Ocr, _frame_probe

    reader = _Ocr()

    def one(row: dict) -> dict:
        video = row["video"]
        info = probe_media(video)
        fps = info.fps_float or 30.0
        probe = _frame_probe(video, reader, 1.0 / fps, info.duration)
        _, start_epoch = probe(0.0)
        _, last_epoch = probe(max(0.0, info.duration - 1.0 / fps))
        actual_start = ("" if start_epoch is None else _dt.datetime.fromtimestamp(
            start_epoch).strftime("%Y-%m-%d %H:%M:%S"))
        actual_last = ("" if last_epoch is None else _dt.datetime.fromtimestamp(
            last_epoch).strftime("%Y-%m-%d %H:%M:%S"))
        return {
            **row,
            "actual_start": actual_start,
            "actual_last": actual_last,
            "start_ok": bool(actual_start) and actual_start == row["clock_start"],
            "last_ok": bool(actual_last) and actual_last in {
                _previous_second(row["clock_end"]), row["clock_end"]},
        }

    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as pool:
        futures = {pool.submit(one, row): row for row in rows}
        for future in as_completed(futures):
            source = futures[future]
            try:
                results.append(future.result())
            except Exception as exc:  # noqa: BLE001
                results.append({
                    **source, "actual_start": "", "actual_last": "",
                    "start_ok": False, "last_ok": False,
                    "osd_error": f"{type(exc).__name__}: {exc}",
                })
    return sorted(results, key=lambda item: item["video"].lower())


def audit_batch_output(root: str, snapshot: str | os.PathLike | dict,
                       verify_osd: bool = False, max_workers: int = 4) -> dict:
    """只读审计一批输出，返回可直接写入 JSON 的结构化结果。"""
    root = os.path.abspath(root)
    expected = expected_batch_outputs(root, snapshot)
    actual = _read_batch_manifests(root)
    by_video = {os.path.normcase(os.path.abspath(row["video"])): row
                for row in actual if row.get("video")}
    expected_by_video = {os.path.normcase(row["video"]): row for row in expected}
    missing_outputs = [
        row for row in expected if os.path.normcase(row["video"]) not in by_video
    ]
    extra_outputs = [
        row for row in actual if row.get("video")
        and os.path.normcase(row["video"]) not in expected_by_video
    ]

    base_groups: dict[str, list[dict]] = defaultdict(list)
    for row in expected:
        base_groups[os.path.normcase(row["base_video"])].append(row)
    collisions = [
        {
            "base_video": rows[0]["base_video"],
            "jobs": sorted({row["job_no"] for row in rows}),
            "ranges": sorted({row["range"] for row in rows if row["range"]}),
            "outputs": len(rows),
        }
        for rows in base_groups.values() if len(rows) > 1
    ]

    data = _batch_snapshot(snapshot)
    actual_ranges = {(row["clock_start"][-8:], row["clock_end"][-8:])
                     for row in actual
                     if row.get("clock_start") and row.get("clock_end")}
    missing_jobs = []
    for job in data.get("jobs") or []:
        ranges = _job_ranges(job.get("ranges") or "")
        if not ranges or not any(pair in actual_ranges for pair in ranges):
            missing_jobs.append({
                "job_no": int(job.get("no") or 0),
                "name": str(job.get("name") or ""),
                "ranges": str(job.get("ranges") or ""),
                "master": str(job.get("master") or ""),
            })

    manifest_problems: list[dict] = []
    image_problems: list[dict] = []
    for row in actual:
        if row.get("error"):
            manifest_problems.append(row)
            continue
        if not os.path.isfile(row["video"]):
            manifest_problems.append({**row, "problem": "视频文件缺失"})
        if row.get("status") not in ("done", "skipped"):
            manifest_problems.append({
                **row, "problem": f"状态为 {row.get('status') or '空'}"})
        if not row.get("verify_ok"):
            manifest_problems.append({**row, "problem": "清单 verify_ok=0"})
        actual_images = _audit_image_count(row)
        row["actual_images"] = actual_images
        if actual_images != row["declared_images"]:
            image_problems.append(row)

    ranges: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in actual:
        if row.get("clock_start") and row.get("clock_end"):
            ranges[(row["clock_start"], row["clock_end"])].append(row)
    camera_problems = []
    for (start, end), rows in ranges.items():
        cameras = {Path(p).parts[1] for p in (row["rel_path"] for row in rows)
                   if len(Path(p).parts) > 1}
        counts = sorted({row.get("actual_images", 0) for row in rows})
        if len(rows) != 4 or len(cameras) != 4 or len(counts) != 1:
            camera_problems.append({
                "clock_start": start, "clock_end": end,
                "manifests": len(rows), "cameras": sorted(cameras),
                "image_counts": counts,
            })

    osd_rows = _audit_osd(actual, max_workers) if verify_osd and actual else []
    osd_bad = [row for row in osd_rows
               if not row.get("start_ok") or not row.get("last_ok")]
    summary = {
        "jobs": len(data.get("jobs") or []),
        "files_per_job": len(data.get("files") or []),
        "expected_outputs": len(expected),
        "expected_unique_paths": len(expected_by_video),
        "base_unique_paths": len(base_groups),
        "actual_manifests": len(actual),
        "actual_unique_videos": len(by_video),
        "missing_outputs": len(missing_outputs),
        "extra_outputs": len(extra_outputs),
        "missing_jobs": len(missing_jobs),
        "base_collision_groups": len(collisions),
        "manifest_problems": len(manifest_problems),
        "image_problems": len(image_problems),
        "camera_problems": len(camera_problems),
        "osd_checked": len(osd_rows),
        "osd_bad": len(osd_bad),
    }
    # base 同名冲突是输入事实；只要 variant 路径完整、实际文件与清单一致，
    # 就不算失败。碰撞信息仍保留在报告里，供检查防重命名是否真正生效。
    summary["ok"] = not any((
        missing_outputs, extra_outputs, missing_jobs,
        manifest_problems, image_problems, camera_problems, osd_bad,
    ))
    return {
        "ok": summary["ok"],
        "summary": summary,
        "collisions": collisions,
        "missing_outputs": missing_outputs,
        "extra_outputs": extra_outputs,
        "missing_jobs": missing_jobs,
        "manifest_problems": manifest_problems,
        "image_problems": image_problems,
        "camera_problems": camera_problems,
        "osd": osd_rows,
        "osd_bad": osd_bad,
    }


def audit_report_markdown(result: dict) -> str:
    """把 audit_batch_output 结果转成便于人工阅读的 Markdown。"""
    s = result["summary"]
    lines = [
        "# 批次输出验收报告",
        "",
        f"- 结论：{'通过' if result.get('ok') else '不通过'}",
        f"- 任务：{s['jobs']}",
        f"- 每任务镜头：{s['files_per_job']}",
        f"- 应输出：{s['expected_outputs']}",
        f"- 实际 manifest：{s['actual_manifests']}",
        f"- 实际唯一视频：{s['actual_unique_videos']}",
        f"- 缺失输出：{s['missing_outputs']}",
        f"- 多余/历史输出：{s['extra_outputs']}",
        f"- 缺失任务：{s['missing_jobs']}",
        f"- 同名冲突组：{s['base_collision_groups']}",
        f"- 图片数量异常：{s['image_problems']}",
        f"- 四路不一致：{s['camera_problems']}",
        f"- OSD 检查：{s['osd_checked']}，异常 {s['osd_bad']}",
    ]
    if result["missing_jobs"]:
        lines += ["", "## 缺失任务", ""]
        lines += [f"- {j['job_no']:02d} {j['name']} {j['ranges']}"
                  for j in result["missing_jobs"]]
    if result["collisions"]:
        lines += ["", "## 同名冲突", ""]
        lines += [f"- {item['base_video']}：任务 "
                  f"{','.join(f'{n:02d}' for n in item['jobs'])}"
                  for item in result["collisions"]]
    if result["osd_bad"]:
        lines += ["", "## 首尾 OSD 异常", ""]
        lines += [f"- {row['rel_path']}："
                  f"{row.get('actual_start') or '--'} / "
                  f"{row.get('actual_last') or '--'}"
                  for row in result["osd_bad"]]
    return "\n".join(lines) + "\n"


def verify_job(job_dir: str, tol_frames: float = 1.5) -> dict:
    manifest_path = os.path.join(job_dir, "manifest.json")
    if not os.path.exists(manifest_path):
        raise FileNotFoundError(f"找不到 {manifest_path}")
    with open(manifest_path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    # 清单可以放在 <任务>\清单\<镜头>\ 里，段文件的相对路径仍以任务目录为基准
    base_dir = payload.get("root") or job_dir

    segs = payload.get("segments") or []
    contiguous = (payload.get("params") or {}).get("segment_mode") != "ranges"
    fps = _fps_of(segs[0].get("source_fps", "25/1")) if segs else 25.0
    frame = 1.0 / fps
    rows: list[list] = []
    issues: list[str] = []
    total_packets = 0
    prev_last: float | None = None
    prev_idx = 0

    for seg in segs:
        idx = int(seg.get("seg_index", 0))
        path = os.path.join(base_dir, seg.get("rel_path", ""))
        if not os.path.exists(path):
            rows.append([idx, "文件存在", "是", "否", "不通过", path])
            issues.append(f"段 {idx} 文件缺失")
            prev_last = None
            continue

        info = probe_media(path)
        packets = count_packets(path)
        first_pts, last_pts = first_last_pts(path)
        total_packets += max(0, packets)
        expect_dur = float(seg.get("duration", 0.0))
        expect_start = float(seg.get("actual_start", 0.0))
        # 首帧 PTS 期望以清单记录的「实际写入基准」为准（pts_start）；
        # 旧清单没有该字段时回退：ts_offset>=0 按画面时间，否则按源内 PTS（均为旧行为）
        ts_offset = float(seg.get("ts_offset", -1.0))
        pts_start = float(seg.get("pts_start", -1.0))
        if pts_start >= 0:
            expect_pts = pts_start
        else:
            expect_pts = ts_offset if ts_offset >= 0 else expect_start

        if abs(info.duration - expect_dur) > frame + 0.08:
            issues.append(f"段 {idx} 时长 {info.duration:.3f}s ≠ 清单 {expect_dur:.3f}s")
        if packets >= 0 and abs(packets - int(seg.get("frames", 0))) > 1:
            issues.append(f"段 {idx} 包数 {packets} ≠ 清单帧数 {seg.get('frames')}")
        if first_pts is not None and abs(first_pts - expect_pts) > frame + 0.05:
            issues.append(f"段 {idx} 首帧 PTS {first_pts:.3f} ≠ 期望 {expect_pts:.3f}")

        if contiguous and prev_last is not None and first_pts is not None:
            gap = first_pts - prev_last
            if gap < -frame * 0.5:
                issues.append(f"段 {prev_idx}→{idx} 重叠 {-gap * 1000:.0f}ms")
            elif gap > frame * tol_frames:
                issues.append(f"段 {prev_idx}→{idx} 缺口 {gap * 1000:.0f}ms")
        prev_last = last_pts
        prev_idx = idx

        rows.append([
            idx, "时长(s)", f"{expect_dur:.3f}", f"{info.duration:.3f}",
            "通过" if abs(info.duration - expect_dur) <= frame + 0.08 else "偏差",
            seg.get("rel_path", ""),
        ])
        rows.append([
            idx, "视频包数", str(seg.get("frames", "")), str(packets),
            "通过" if packets < 0 or abs(packets - int(seg.get("frames", 0))) <= 1 else "偏差",
            "",
        ])
        rows.append([
            idx, "首帧PTS(s)", f"{expect_pts:.3f}",
            "-" if first_pts is None else f"{first_pts:.3f}",
            "通过" if first_pts is None or abs(first_pts - expect_pts) <= frame + 0.05 else "偏差",
            "",
        ])

    source = (payload.get("media") or {}).get("path", "")
    # 时间段模式只切视频的一部分，拿全片包数跟各段合计比没有意义
    if contiguous and source and os.path.exists(source):
        src_packets = count_packets(long_path(source))
        if src_packets > 0 and total_packets > 0:
            diff = abs(src_packets - total_packets)
            if diff > len(segs):
                issues.append(f"全片包数 {src_packets} 与各段合计 {total_packets} 差 {diff}")
            rows.append(["-", "全片包数", str(src_packets), str(total_packets),
                         "通过" if diff <= len(segs) else "偏差", "源文件"])

    report_path = os.path.join(job_dir, "verify_report.csv")
    with open(report_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["段序号", "检查项", "期望", "实际", "结论", "说明"])
        w.writerows(rows)

    return {
        "ok": not issues,
        "segments": len(segs),
        "issues": issues,
        "report": report_path,
    }


def manifest_dirs(task_dir: str) -> list[str]:
    """目录下所有镜头的清单目录。

    主目录版：_记录\\<镜头文件夹>\\<动作>\\manifest.json（四路镜头各一份）；
    待调整清单在 _记录_待调整 下使用相同层级。
    旧任务版：清单\\<镜头>\\manifest.json；清单直接躺在目录根上的也认。
    """
    out: list[str] = []
    if os.path.isfile(os.path.join(task_dir, "manifest.json")):
        out.append(task_dir)
    for root_name in (DIR_RECORD, DIR_RECORD + DIR_PENDING, DIR_META):
        meta_root = os.path.join(task_dir, root_name)
        if not os.path.isdir(meta_root):
            continue
        for name in sorted(os.listdir(meta_root)):
            folder = os.path.join(meta_root, name)
            if os.path.isfile(os.path.join(folder, "manifest.json")):
                out.append(folder)
            if not os.path.isdir(folder):
                continue
            # 主目录版再往下一层是动作文件夹
            for sub in sorted(os.listdir(folder)):
                sub_folder = os.path.join(folder, sub)
                if os.path.isfile(os.path.join(sub_folder, "manifest.json")):
                    out.append(sub_folder)
                elif root_name == DIR_RECORD + DIR_PENDING and os.path.isdir(sub_folder):
                    for leaf in sorted(os.listdir(sub_folder)):
                        segment_folder = os.path.join(sub_folder, leaf)
                        if os.path.isfile(os.path.join(segment_folder, "manifest.json")):
                            out.append(segment_folder)
    return out

def verify_task(task_dir: str, tol_frames: float = 1.5) -> dict:
    """校验一个**任务目录**（下面可能有四个镜头的清单），汇总结果。

    传进来的若是输出根目录（下面一层才是任务），就把每个任务都查一遍。
    """
    dirs = manifest_dirs(task_dir)
    if not dirs:
        subs = [os.path.join(task_dir, n) for n in sorted(os.listdir(task_dir))
                if os.path.isdir(os.path.join(task_dir, n))
                and manifest_dirs(os.path.join(task_dir, n))]
        if not subs:
            raise FileNotFoundError(
                f"{task_dir} 下没有 manifest.json（新结构在「{DIR_META}\\<镜头>」里）")
        ok, segments, issues, reports = True, 0, [], []
        for sub in subs:
            one = verify_task(sub, tol_frames)
            name = os.path.basename(sub)
            reports += one.get("reports") or [one["report"]]
            segments += int(one.get("segments", 0))
            ok = ok and bool(one.get("ok"))
            issues += [f"[{name}] {s}" for s in one.get("issues", [])]
        return {"ok": ok, "segments": segments, "issues": issues,
                "report": reports[0], "reports": reports}
    if len(dirs) == 1:
        return verify_job(dirs[0], tol_frames)
    ok, segments, issues, reports = True, 0, [], []
    for d in dirs:
        one = verify_job(d, tol_frames)
        cam = os.path.basename(d)
        reports.append(one["report"])
        segments += int(one.get("segments", 0))
        ok = ok and bool(one.get("ok"))
        issues += [f"[{cam}] {s}" for s in one.get("issues", [])]
    return {"ok": ok, "segments": segments, "issues": issues,
            "report": reports[0], "reports": reports}


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法：python -m src.verify <任务输出目录>")
        return 2
    result = verify_task(argv[1])
    print(f"段数 {result['segments']}｜{'全部通过' if result['ok'] else '发现问题'}")
    for issue in result["issues"]:
        print("  -", issue)
    print("报告：", result["report"])
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
