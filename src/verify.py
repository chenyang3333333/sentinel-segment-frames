"""独立校验：只读 manifest.json 与段文件复算，不信任 state.json。

命令行：
    python -m src.verify "D:\\工具\\哨兵分段抽帧\\output\\xxx_20261109_120000"
"""
from __future__ import annotations

import csv
import json
import os
import sys
from fractions import Fraction

from .manifest import DIR_META, DIR_RECORD
from .paths import long_path
from .probe import count_packets, first_last_pts, probe_media


def _fps_of(text: str, default: float = 25.0) -> float:
    try:
        f = Fraction(text)
        return float(f) if f > 0 else default
    except Exception:
        return default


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
    旧任务版：清单\\<镜头>\\manifest.json；清单直接躺在目录根上的也认。
    """
    out: list[str] = []
    if os.path.isfile(os.path.join(task_dir, "manifest.json")):
        out.append(task_dir)
    for root_name in (DIR_RECORD, DIR_META):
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
