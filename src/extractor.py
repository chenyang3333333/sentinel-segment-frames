"""抽帧：按采样序列对每个时间点做精确 seek 单帧抽取。

为什么默认不用 fps/select 滤镜一次抽完：
    实测带 edit list、非零 start_time 的段文件，ffmpeg 滤镜链内部时间轴会被
    重定位，fps 滤镜首帧落在源 62.4s、select 滤镜偏移 4.92s，均无法稳定对齐。
    改为对每个目标时间点独立 seek 源视频，-ss 前置 + 转码单帧是帧精确的，
    抽到的时间由我们自己定义，与文件名、清单天然一致。
    张数很多时（见 sampling.strategy）才切到「源视频窗口 + 滤镜」的密集模式，
    并且必须过三道自证闸门，见 extract_segment_dense。
"""
from __future__ import annotations

import csv
import math
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import sampling
from .ffmpeg_bin import run_ffmpeg
from .planner import Segment
from .timecode import format_tc, format_tc_file

_MAX_WORKERS = 4


@dataclass
class ExtractResult:
    """一段的抽帧结果：成功的图、失败的点、用的策略。"""
    items: list[tuple[str, float]] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    strategy: str = "sparse"

    def __len__(self) -> int:
        return len(self.items)

    def __bool__(self) -> bool:
        return bool(self.items)

    def __iter__(self):
        return iter(self.items)


def expected_count(duration: float, interval: float) -> int:
    """无帧率时的兜底张数（旧口径，保留给外部调用）。"""
    if interval <= 0:
        return 0
    return int(math.floor(duration / interval + 1e-9)) + 1


def interval_count(frames: int, interval: float, fps: float) -> int:
    """按「段内帧数」算抽帧张数（间隔模式的薄封装，公式见 sampling.count_for_step）。"""
    return sampling.count_for_step(frames, interval * fps)


def _scale_filter(width: int, height: int, long_edge: int) -> str | None:
    if not long_edge or not width or not height:
        return None
    if max(width, height) <= long_edge:      # 只缩小，不放大
        return None
    return f"scale={long_edge}:-2" if width >= height else f"scale=-2:{long_edge}"


def _wallclock(base: str, seconds: float) -> str:
    if not base:
        return ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            start = datetime.strptime(base.strip(), fmt)
            return (start + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        except ValueError:
            continue
    return ""


def grab_frame(source: str, abs_seconds: float, out_path: str, quality: int = 2,
               scale: str | None = None, log_path: str | None = None,
               retries: int = 0) -> tuple[bool, str]:
    """从源视频精确取某绝对时间的一帧。返回 (是否成功, 失败原因)。"""
    ext = os.path.splitext(out_path)[1].lower()
    args = ["-ss", f"{max(0.0, abs_seconds):.6f}", "-i", source, "-frames:v", "1"]
    if scale:
        args += ["-vf", scale]
    if ext == ".png":
        args += ["-pix_fmt", "rgb24", "-compression_level", "6"]
    else:
        args += ["-q:v", str(quality), "-pix_fmt", "yuvj420p"]
    args.append(out_path)

    err = ""
    for attempt in range(max(0, retries) + 1):
        try:
            rc, err = run_ffmpeg(args, log_path=log_path)
        except Exception as exc:  # noqa: BLE001
            rc, err = -1, str(exc)
        if rc == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            return True, ""
        if attempt < retries:
            try:                              # 半截文件先删掉，免得下次被当成成功
                if os.path.exists(out_path):
                    os.remove(out_path)
            except OSError:
                pass
    return False, (err.strip().splitlines()[-1] if err.strip() else f"ffmpeg 退出码 {rc}")


def _offsets(mode: str, value: float, seg: Segment, fps: float,
             skip_first: bool) -> list[tuple[int, float]]:
    if fps > 0 and seg.frames > 0:
        return sampling.build_offsets(mode, value, seg.dur, seg.frames, fps, skip_first)
    if mode != "time":
        return []                             # 没有帧率算不了「按帧」口径
    # 没有帧率信息时按秒走，等价于旧口径：k*间隔 < 段长
    pairs, k = [], 0
    while k * value < seg.dur - 1e-6:
        pairs.append((k + 1, k * value))
        k += 1
    return pairs[1:] if skip_first else pairs


def _write_failures(path: str, rows: list[dict]) -> None:
    try:
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["序号", "段内偏移(s)", "绝对时间(s)", "画面时码", "原因"])
            for r in rows:
                w.writerow([r["idx"], f"{r['offset']:.3f}", f"{r['abs']:.3f}",
                            r["clock"], r["error"]])
    except OSError:
        pass


def _dense_filter(step: float, scale: str | None) -> str:
    """密集采样的滤镜链：fps 抽稀 → 缩放 → showinfo（必须最后，用来核对时间戳）。"""
    parts = [f"fps={1.0 / step:.10g}"]
    if scale:
        parts.append(scale)
    parts.append("showinfo")
    return ",".join(parts)


def _parse_showinfo(err: str) -> list[float]:
    """从 ffmpeg stderr 里取出每个输出帧的 pts_time。"""
    times: list[float] = []
    for line in err.splitlines():
        if "Parsed_showinfo" not in line or "pts_time:" not in line:
            continue
        seg = line.split("pts_time:", 1)[1].strip().split()
        if not seg:
            continue
        try:
            times.append(float(seg[0]))
        except ValueError:
            continue
    return times


def _read_gray(path: str):
    """读灰度图。cv2.imread 在中文路径下会返回 None，所以走 imdecode。"""
    try:
        import cv2
        import numpy as np

        with open(path, "rb") as f:
            buf = np.frombuffer(f.read(), dtype=np.uint8)
        return cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE)
    except Exception:  # noqa: BLE001
        return None


def _pixel_diff(a: str, b: str) -> float:
    """两张图的平均绝对差（0~255），用来确认抽到的是同一帧。"""
    try:
        import cv2
        import numpy as np

        ia = _read_gray(a)
        ib = _read_gray(b)
        if ia is None or ib is None or ia.shape != ib.shape:
            return 999.0
        return float(np.mean(cv2.absdiff(ia, ib)))
    except Exception:  # noqa: BLE001
        return 999.0


def extract_segment_dense(source: str, seg: Segment, frames_dir: str,
                          offsets: list[float], quality: int = 2,
                          scale: str | None = None, ext: str = ".jpg",
                          fps: float = 30.0, log_path: str | None = None,
                          cancel: threading.Event | None = None) -> dict:
    """一次解码抽完一整段。返回 {ok, files, pts, error}；失败由调用方回退稀疏。"""
    if len(offsets) < 2 or fps <= 0:
        return {"ok": False, "files": [], "pts": [], "error": "可用采样点太少"}
    step = offsets[1] - offsets[0]
    if step <= 0:
        return {"ok": False, "files": [], "pts": [], "error": "采样间隔无效"}
    os.makedirs(frames_dir, exist_ok=True)
    pattern = os.path.join(frames_dir, f"_dense_%05d{ext}")
    args = ["-ss", f"{seg.start:.6f}", "-t", f"{seg.dur + 1.0 / fps:.6f}",
            "-i", source, "-vf", _dense_filter(step, scale), "-fps_mode", "vfr",
            "-frames:v", str(len(offsets)), "-start_number", "1"]
    if ext == ".png":
        args += ["-pix_fmt", "rgb24", "-compression_level", "6"]
    else:
        args += ["-q:v", str(quality), "-pix_fmt", "yuvj420p"]
    args.append(pattern)
    try:
        rc, err = run_ffmpeg(args, log_path=log_path, cancel=cancel)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "files": [], "pts": [], "error": str(exc)}
    if rc != 0:
        return {"ok": False, "files": [], "pts": [],
                "error": err.strip().splitlines()[-1] if err.strip() else f"退出码 {rc}"}
    files = sorted(glob_dense(frames_dir, ext))
    pts = _parse_showinfo(err)
    return {"ok": len(files) == len(offsets), "files": files, "pts": pts,
            "error": "" if len(files) == len(offsets)
            else f"只出了 {len(files)}/{len(offsets)} 张"}


def glob_dense(frames_dir: str, ext: str) -> list[str]:
    try:
        return [os.path.join(frames_dir, n) for n in os.listdir(frames_dir)
                if n.startswith("_dense_") and n.lower().endswith(ext.lower())]
    except OSError:
        return []


def _cleanup_dense(frames_dir: str, ext: str) -> None:
    for path in glob_dense(frames_dir, ext):
        try:
            os.remove(path)
        except OSError:
            pass


def _gate_dense(dense: dict, seqs: list[int], offs: list[float], source: str,
                seg: Segment, frames_dir: str, prefix: str, ext: str, quality: int,
                scale: str | None, fps: float, log_path: str | None):
    """三道闸门：张数 → showinfo 时间戳 → 首/中/尾像素比对。返回 (items, 说明)。"""
    files = dense.get("files") or []
    pts = dense.get("pts") or []
    if not dense.get("ok") or len(files) != len(offs):
        _cleanup_dense(frames_dir, ext)
        return None, dense.get("error") or "出图张数不符"
    tol = 1.0 / max(fps, 1e-6) + 0.001
    if len(pts) != len(offs):
        _cleanup_dense(frames_dir, ext)
        return None, f"showinfo 只有 {len(pts)} 条时间戳，采样点 {len(offs)} 个"
    dev = max(abs(p - o) for p, o in zip(pts, offs))
    if dev > tol:
        _cleanup_dense(frames_dir, ext)
        return None, f"时间戳最大偏差 {dev:.3f}s，超过一帧（{tol:.3f}s）"

    idxs = sorted({0, len(offs) // 2, len(offs) - 1})
    tmp = os.path.join(frames_dir, "_gate")
    try:
        os.makedirs(tmp, exist_ok=True)
        for i in idxs:
            ref = os.path.join(tmp, f"ref_{i:05d}{ext}")
            ok, _ = grab_frame(source, seg.start + offs[i], ref, quality, scale, log_path)
            if not ok:
                _cleanup_dense(frames_dir, ext)
                return None, "闸门参照帧没抽出来"
            diff = _pixel_diff(files[i], ref)
            if diff >= 3.0:
                _cleanup_dense(frames_dir, ext)
                return None, f"第 {i + 1} 张与逐张抽取的画面差 {diff:.1f}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    items: list[tuple[str, float]] = []
    for k, (path, seq) in enumerate(zip(files, seqs)):
        abs_sec = seg.start + pts[k]
        name = f"{prefix}_{seq:04d}_{format_tc_file(seg.ts_base + pts[k])}{ext}"
        final = os.path.join(frames_dir, name)
        try:
            os.replace(path, final)
        except OSError:
            final = path
        items.append((final, abs_sec))
    return items, ""


def _rows_for(items: list[tuple[str, float]], seqs: list[int], seg: Segment,
              base_wallclock: str) -> list[list]:
    rows = []
    for k, (path, abs_sec) in enumerate(items):
        offset = abs_sec - seg.start
        rows.append([os.path.basename(path), seqs[k] if k < len(seqs) else 0,
                     f"{offset:.3f}", f"{abs_sec:.3f}",
                     _wallclock(base_wallclock, abs_sec), format_tc(abs_sec),
                     format_tc(seg.ts_base + offset)])
    return rows


def _write_index(frames_dir: str, rows: list[list]) -> None:
    try:
        with open(os.path.join(frames_dir, "_index.csv"), "w",
                  encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["文件名", "序号", "段内偏移(s)", "绝对时间(s)", "墙钟时间",
                        "绝对时码", "画面时码"])
            w.writerows(rows)
    except OSError:
        pass


def extract_segment(source: str, seg: Segment, frames_dir: str, interval: float,
                    quality: int = 2, width: int = 0, height: int = 0,
                    long_edge: int = 0, skip_first: bool = False,
                    base_wallclock: str = "", prefix: str = "",
                    cancel: threading.Event | None = None,
                    on_progress=None, log_path: str | None = None,
                    fps: float = 0.0, mode: str = "time",
                    quantity: float | None = None, ext: str = ".jpg",
                    retries: int = 1, workers: int = _MAX_WORKERS,
                    dense_threshold: int = 240,
                    on_note=None) -> ExtractResult:
    """抽一段的帧，返回 ExtractResult（含失败清单），并写 _index.csv。"""
    value = float(interval if quantity is None else quantity)
    ext = ext if ext.startswith(".") else f".{ext}"
    if value <= 0 and mode != "count":
        return ExtractResult()
    os.makedirs(frames_dir, exist_ok=True)
    prefix = prefix or f"seg_{seg.idx:04d}"
    scale = _scale_filter(width, height, long_edge)

    pairs = _offsets(mode, value, seg, fps, skip_first)
    # 张数很多时一次解码；先写 _dense_*，三道闸门全过才改名，否则回退逐张 seek
    if (dense_threshold > 0 and fps > 0 and len(pairs) > 1
            and sampling.strategy(mode, value, seg.dur, seg.frames, fps,
                                  dense_threshold) == "dense"):
        offs = [o for _, o in pairs]
        seqs = [s for s, _ in pairs]
        dense = extract_segment_dense(source, seg, frames_dir, offs, quality, scale,
                                      ext, fps, log_path, cancel)
        items, note = _gate_dense(dense, seqs, offs, source, seg, frames_dir, prefix,
                                  ext, quality, scale, fps, log_path)
        if items is not None:
            if on_note:
                on_note(f"段 {seg.idx:04d} 用密集采样一次解码，{len(items)} 张")
            rows = _rows_for(items, seqs, seg, base_wallclock)
            _write_index(frames_dir, rows)
            return ExtractResult(items, [], "dense")
        if on_note:
            on_note(f"段 {seg.idx:04d} 密集采样未通过自证，已回退逐张抽取（{note}）")

    jobs: list[tuple[int, float, str]] = []
    for seq, offset in pairs:
        abs_sec = seg.start + offset
        # 文件名用「画面时间」（按画面时间切分时 ts_base 就是画面时间当天秒），
        # 这样打开图片就能和监控画面上的时间直接对照
        name = f"{prefix}_{seq:04d}_{format_tc_file(seg.ts_base + offset)}{ext}"
        jobs.append((seq, abs_sec, os.path.join(frames_dir, name)))

    done = 0
    results: list[tuple[str, float]] = []
    seq_by_path = {p: seq for seq, _, p in jobs}
    failures: list[dict] = []
    lock = threading.Lock()

    def _one(job):
        nonlocal done
        if cancel is not None and cancel.is_set():
            return None
        seq, abs_sec, path = job
        ok, err = grab_frame(source, abs_sec, path, quality, scale, log_path, retries)
        with lock:
            done += 1
            if on_progress:
                on_progress(done / max(1, len(jobs)))
        return (ok, path, abs_sec, seq, err)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for item in pool.map(_one, jobs):
            if not item:
                continue
            ok, path, abs_sec, seq, err = item
            if ok:
                results.append((path, abs_sec))
            else:
                failures.append({
                    "idx": seq, "offset": abs_sec - seg.start, "abs": abs_sec,
                    "clock": format_tc(seg.ts_base + (abs_sec - seg.start)), "error": err,
                })

    results.sort(key=lambda x: x[1])
    failures.sort(key=lambda r: r["idx"])
    rows = []
    for path, abs_sec in results:
        offset = abs_sec - seg.start
        rows.append([os.path.basename(path), seq_by_path.get(path, 0), f"{offset:.3f}",
                     f"{abs_sec:.3f}", _wallclock(base_wallclock, abs_sec),
                     format_tc(abs_sec), format_tc(seg.ts_base + offset)])
    _write_index(frames_dir, rows)
    if failures:
        _write_failures(os.path.join(frames_dir, "_failures.csv"), failures)
    return ExtractResult(results, failures, "sparse")
