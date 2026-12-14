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
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from . import sampling
from .ffmpeg_bin import run_ffmpeg
from .planner import Segment
from .timecode import format_tc

_MAX_WORKERS = 4


@dataclass
class ExtractResult:
    """一段的抽帧结果：成功的图、失败的点、兜底替代的记录、用的策略。"""
    items: list[tuple[str, float]] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    strategy: str = "sparse"
    rescued: list[dict] = field(default_factory=list)   # 兜底取到的点（非原定点）
    timings: dict[str, float] = field(default_factory=dict)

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


def _seek_args(source: str, abs_seconds: float, out_path: str, quality: int,
               scale: str | None, ext: str, variant: str) -> list[str]:
    """三种 seek 口径，逐级放宽：正常 → 输入后 seek → 双段 seek。

    「-ss 前置」最快且帧精确，但当关键帧索引异常、或目标点紧贴文件尾时可能
    一张都出不来；后两种更宽容（要完全解码到目标帧），作为兜底只在失败时用。
    """
    sec = max(0.0, abs_seconds)
    if variant == "accurate":
        args = ["-i", source, "-ss", f"{sec:.6f}", "-frames:v", "1"]
    elif variant == "double":
        head = max(0.0, sec - 1.0)
        args = ["-ss", f"{head:.6f}", "-i", source, "-ss", f"{sec - head:.6f}",
                "-frames:v", "1"]
    else:
        args = ["-ss", f"{sec:.6f}", "-i", source, "-frames:v", "1"]
    if scale:
        args += ["-vf", scale]
    if ext == ".png":
        args += ["-pix_fmt", "rgb24", "-compression_level", "6"]
    else:
        args += ["-q:v", str(quality), "-pix_fmt", "yuvj420p"]
    args.append(out_path)
    return args


def _unlink(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def grab_frame(source: str, abs_seconds: float, out_path: str, quality: int = 2,
               scale: str | None = None, log_path: str | None = None,
               retries: int = 0, cancel: threading.Event | None = None) -> tuple[bool, str]:
    """从源视频精确取某绝对时间的一帧。返回 (是否成功, 失败原因)。

    失败不是直接放弃：先按同一命令重试 `retries` 次（瞬时 IO 故障），
    再换两种 seek 口径各试一次（索引异常 / 贴片尾）。三层都失败才算失败。
    取消事件会一路传到 ffmpeg：排队中的请求立刻放弃，运行中的进程由看门狗
    结束，换 seek 口径前也会再检查一次，避免停止后继续起新进程。
    """
    ext = os.path.splitext(out_path)[1].lower()
    err = ""
    rc = -1
    if cancel is not None and cancel.is_set():
        return False, "已取消"
    for i, variant in enumerate(("fast", "accurate", "double")):
        if cancel is not None and cancel.is_set():
            return False, "已取消"
        tries = max(0, retries) + 1 if i == 0 else 1
        args = _seek_args(source, abs_seconds, out_path, quality, scale, ext, variant)
        for _ in range(tries):
            if cancel is not None and cancel.is_set():
                return False, "已取消"
            try:
                # 单帧正常几秒就完；20s 没心跳多半是句柄/解码卡死，直接掐掉重试
                rc, err = run_ffmpeg(args, log_path=log_path, stall_timeout=20.0,
                                     hard_timeout=120.0, cancel=cancel,
                                     kind="extract",
                                     io_paths=(source, out_path),
                                     tag=os.path.basename(out_path))
            except Exception as exc:  # noqa: BLE001
                rc, err = -1, str(exc)
            if rc == -2 or (cancel is not None and cancel.is_set()):
                return False, "已取消"
            if rc == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                return True, ""
            _unlink(out_path)                 # 半截文件，免得被当成成功
    return False, (err.strip().splitlines()[-1] if err.strip() else f"ffmpeg 退出码 {rc}")


def _rescue_frame(source: str, abs_sec: float, out_path: str, seg: Segment,
                  quality: int, scale: str | None, log_path: str | None,
                  fps: float, alt_source: str = "",
                  cancel: threading.Event | None = None) -> tuple[bool, str]:
    """三层 seek 都失败后的兜底：先取邻近帧，再从已切好的段文件取。

    返回 (是否成功, 备注)。备注写进 _index.csv，标明这一张不是原定点。
    """
    if cancel is not None and cancel.is_set():
        return False, ""
    frame = 1.0 / fps if fps > 0 else 0.04
    for k in (-1, 1, -2, 2):
        cand = abs_sec + k * frame
        if cand < seg.start - 1e-6 or cand >= seg.end:
            continue                          # 不跨出本段，免得抽到别段的内容
        if grab_frame(source, cand, out_path, quality, scale, log_path, 0,
                      cancel=cancel)[0]:
            return True, f"邻近帧替代 {k * frame * 1000:+.0f}ms"
    if alt_source and os.path.isfile(alt_source):
        for base in (seg.start, seg.ts_base):
            off = abs_sec - base
            if off < 0:
                continue
            if grab_frame(alt_source, off, out_path, quality, scale, log_path, 0,
                          cancel=cancel)[0]:
                return True, "段文件替代"
    return False, ""



def clock_sampling(seg, mode, value, fps):
    """画面秒与媒体时长不一致时按时钟寻帧。手选物理段仍按帧长采样。"""
    return (mode == "time" and value >= 1 and float(value).is_integer()
            and fps > 0 and seg.frames > 0 and not seg.sample_span
            and seg.ts_offset >= 0 and seg.ts_end > seg.ts_offset
            and abs(seg.ts_end - seg.ts_offset - seg.dur) > .5 / fps)


def _find_clock_frame(read, target, guess, low, high, cancel):
    """先试上次命中点外推的位置；跨秒时二分，识别失败时检查相邻帧。"""
    pending = [(low, high, guess)]
    unknown = 0
    while pending:
        lo, hi, pos = pending.pop()
        while lo <= hi:
            if cancel is not None and cancel.is_set():
                return None
            pos = min(hi, max(lo, pos))
            stamp = read(pos)
            if stamp is None:
                unknown += 1
                if unknown >= 12:
                    return None
                pending.append((pos+1, hi, pos+1))
                hi = pos-1
                pos = hi
                continue
            delta = (stamp-target+43200) % 86400-43200
            if not delta:
                return pos
            if delta < 0:
                lo = pos+1
            else:
                hi = pos-1
            pos = (lo+hi)//2
    return None


def _clock_extract(source, segment_source, seg, pairs, fps, frames_dir, prefix, ext,
                   quality, scale, log_path, retries, cancel, on_progress,
                   base_wallclock, index_path, failure_path):
    from tempfile import TemporaryDirectory
    from .clock import _Ocr
    reader = _Ocr()
    result = ExtractResult(strategy="clock")
    rows = []
    start = time.monotonic()
    last, last_target = -1, None
    limit = min(seg.frames, round(seg.dur*fps))-1
    if not pairs:
        _write_index(index_path, [])
        return result
    with TemporaryDirectory(dir=frames_dir, prefix=".clock-") as temp:
        probe = os.path.join(temp, "probe"+ext)
        # 一次解码取得整秒候选，保留真实 PTS。只在候选漏秒时单独寻帧。
        candidates = {}
        if len(pairs) >= 3 and seg.dur <= len(pairs)*4:
            physical = replace(seg, start=0., end=seg.dur) if segment_source else seg
            dense = extract_segment_dense(
                segment_source or source, physical, temp, list(range(math.ceil(seg.dur))),
                quality, scale, ext, fps, log_path, cancel, seg.dur, physical_pts=True)
            if len(dense["files"]) == len(dense["pts"]):
                for path, t in zip(dense["files"], dense["pts"]):
                    if cancel is not None and cancel.is_set():
                        return result
                    if not 0 <= t < seg.dur:
                        continue
                    with open(path, "rb") as f:
                        stamp = reader.read(f.read())
                    if stamp is not None:
                        key = stamp.hour*3600 + stamp.minute*60 + stamp.second
                        candidates.setdefault(key, (round(t*fps), path))

        def read(frame):
            # 微小回退避免毫秒取整把精确帧推到下一帧。
            off = max(0., frame/fps - .0001)
            for path, at in ((segment_source, off), (source, seg.start+off)):
                if not path or (cancel is not None and cancel.is_set()):
                    continue
                ok, _ = grab_frame(path, at, probe, quality, scale, log_path, retries, cancel=cancel)
                if ok:
                    with open(probe, "rb") as f:
                        stamp = reader.read(f.read())
                    if stamp is not None:
                        return stamp.hour*3600 + stamp.minute*60 + stamp.second
            return None

        for i, (seq, offset) in enumerate(pairs):
            if cancel is not None and cancel.is_set():
                break
            target = round(seg.ts_base+offset)
            guess = (round(offset*fps) if last_target is None
                     else last + round((target-last_target)*fps))
            # 在相邻秒范围内复核；为前进跳时留出时间差。
            radius = math.ceil((2+abs(seg.ts_end-seg.ts_base-seg.dur))*fps)
            frame, selected = candidates.get(target % 86400, (-1, probe))
            if not last < frame <= limit or abs(frame-guess) > radius:
                selected = probe
                right = min(limit, guess+radius)
                following = candidates.get((target+1) % 86400)
                if following and last+1 < following[0] <= right:
                    right = following[0]-1
                    guess = (last+1+right)//2
                frame = _find_clock_frame(read, target, guess, max(last+1, guess-radius),
                                          right, cancel)
            if cancel is not None and cancel.is_set():
                break
            clock = format_tc(target % 86400)
            if frame is None:
                result.failures.append(dict(idx=seq, offset=offset, abs=seg.start+offset,
                                            clock=clock, error="未找到可确认该画面秒的帧"))
            else:
                last, last_target = frame, target
                path = os.path.join(frames_dir, f"{prefix}_{seq:04d}{ext}")
                os.replace(selected, os.path.join(temp, os.path.basename(path)))
                item = (path, seg.start+frame/fps)
                result.items.append(item)
                row = _rows_for([item], [seq], seg, base_wallclock)[0]
                row[6:] = [clock, "画面时钟核验"]
                rows.append(row)
            if on_progress:
                on_progress((i+1)/len(pairs))
        if cancel is not None and cancel.is_set():
            return ExtractResult(strategy="clock")
        # 补抽失败时保留旧版索引及其图片，不混用两次的序号。
        if result.failures and os.path.isfile(index_path):
            _write_failures(failure_path, result.failures)
            result.items.clear()
            return result
        for path, _ in result.items:
            os.replace(os.path.join(temp, os.path.basename(path)), path)
    _write_index(index_path, rows)
    if result.failures:
        _write_failures(failure_path, result.failures)
    elif os.path.isfile(failure_path):
        _write_failures(failure_path, [])
    result.timings["画面时钟抽帧"] = time.monotonic()-start
    return result


def _offsets(mode: str, value: float, seg: Segment, fps: float,
             skip_first: bool, sampling_duration: float | None = None
             ) -> list[tuple[int, float]]:
    span = (float(sampling_duration)
            if sampling_duration is not None and sampling_duration > 0
            else seg.dur)
    if clock_sampling(seg, mode, value, fps):
        span = seg.ts_end - seg.ts_offset
    if fps > 0 and seg.frames > 0:
        pairs = sampling.build_offsets(mode, value, span, seg.frames, fps, skip_first)
        if seg.bound_photos and not clock_sampling(seg, mode, value, fps):
            pairs = [(number, offset) for number, offset in pairs if offset < seg.dur - 1e-6]
        return pairs if seg.photo_limit < 0 else pairs[:seg.photo_limit]
    if mode != "time":
        return []                             # 没有帧率算不了「按帧」口径
    # 没有帧率信息时按秒走，等价于旧口径：k*间隔 < 段长
    pairs, k = [], 0
    while k * value < span - 1e-6:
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


def _dense_filter(step: float, scale: str | None, fps: float = 30.0, physical_pts=False) -> str:
    """密集采样滤镜：选每个目标秒后的第一帧，再按目标时间轴重排。

    不能用 fps 滤镜：它按最近帧重采样，运动画面会和逐张 seek 的首帧语义差一帧。
    select 选择“距上一采样达到一步”的第一帧，与 grab_frame 的落帧口径一致。
    """
    threshold = max(1e-6 / max(fps, 1.0), step - 0.5 / max(fps, 1.0))
    parts = [f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{threshold:.10g})'"]
    if not physical_pts:
        parts.append(f"setpts=N*{step:.10g}/TB")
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
                          cancel: threading.Event | None = None,
                          sampling_duration: float | None = None, on_progress=None,
                          physical_pts: bool = False) -> dict:
    """一次解码抽完一整段。返回 {ok, files, pts, error}；失败由调用方回退稀疏。"""
    if len(offsets) < 2 or fps <= 0:
        return {"ok": False, "files": [], "pts": [], "error": "可用采样点太少"}
    step = offsets[1] - offsets[0]
    if step <= 0:
        return {"ok": False, "files": [], "pts": [], "error": "采样间隔无效"}
    os.makedirs(frames_dir, exist_ok=True)
    pattern = os.path.join(frames_dir, f"_dense_%05d{ext}")
    span = (float(sampling_duration)
            if sampling_duration is not None and sampling_duration > 0
            else seg.dur)
    vf = _dense_filter(step, scale, fps, physical_pts)
    args = ["-ss", f"{seg.start:.6f}", "-t", f"{span + 1.0 / fps:.6f}",
            "-i", source, "-vf", vf, "-fps_mode", "vfr",
            "-frames:v", str(len(offsets)), "-start_number", "1"]
    if ext == ".png":
        args += ["-pix_fmt", "rgb24", "-compression_level", "6"]
    else:
        args += ["-q:v", str(quality), "-pix_fmt", "yuvj420p"]
    args.append(pattern)
    try:
        rc, err = run_ffmpeg(args, log_path=log_path, cancel=cancel,
                             on_progress=(lambda t: on_progress(min(1.0, t / max(span, 0.001))))
                             if on_progress else None,
                             stall_timeout=30.0, kind="extract",
                             io_paths=(source, frames_dir), tag="dense")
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
                scale: str | None, fps: float, log_path: str | None,
                cancel: threading.Event | None = None):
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
    salvage_last = ""
    try:
        os.makedirs(tmp, exist_ok=True)
        for i in idxs:
            if cancel is not None and cancel.is_set():
                _cleanup_dense(frames_dir, ext)
                return None, "已取消"
            ref = os.path.join(tmp, f"ref_{i:05d}{ext}")
            ok, _ = grab_frame(source, seg.start + offs[i], ref, quality, scale, log_path,
                               cancel=cancel)
            if not ok:
                _cleanup_dense(frames_dir, ext)
                return None, "闸门参照帧没抽出来"
            diff = _pixel_diff(files[i], ref)
            if diff >= 3.0:
                if i == idxs[-1]:
                    # 末帧最容易落在段尾、跳变或半开区间边界。前两张已经证明
                    # 批量路径正确，此时只替换末帧即可，没必要整段重抽。
                    try:
                        os.remove(files[-1])
                        shutil.move(ref, files[-1])
                    except OSError:
                        _cleanup_dense(frames_dir, ext)
                        return None, "末帧精确替换失败"
                    salvage_last = f"末帧差 {diff:.1f}，已单独精确替换"
                else:
                    _cleanup_dense(frames_dir, ext)
                    return None, f"第 {i + 1} 张与逐张抽取的画面差 {diff:.1f}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    items: list[tuple[str, float]] = []
    for k, (path, seq) in enumerate(zip(files, seqs)):
        abs_sec = seg.start + pts[k]
        name = f"{prefix}_{seq:04d}{ext}"
        final = os.path.join(frames_dir, name)
        try:
            os.replace(path, final)
        except OSError:
            final = path
        items.append((final, abs_sec))
    return items, salvage_last


def _rows_for(items: list[tuple[str, float]], seqs: list[int], seg: Segment,
              base_wallclock: str, notes: list[str] | None = None) -> list[list]:
    rows = []
    for k, (path, abs_sec) in enumerate(items):
        offset = abs_sec - seg.start
        rows.append([os.path.basename(path), seqs[k] if k < len(seqs) else 0,
                     f"{offset:.3f}", f"{abs_sec:.3f}",
                     _wallclock(base_wallclock, abs_sec), format_tc(abs_sec),
                     format_tc(seg.ts_base + offset),
                     notes[k] if notes and k < len(notes) else ""])
    return rows


def _write_index(path: str, rows: list[list]) -> None:
    try:
        with open(path, "w",
                  encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["文件名", "序号", "段内偏移(s)", "绝对时间(s)", "墙钟时间",
                        "绝对时码", "画面时码", "备注"])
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
                    alt_source: str = "",
                    index_name: str = "_index.csv",
                    failures_name: str = "_failures.csv",
                    index_dir: str = "",
                    seq_start: int = 0,
                    on_note=None,
                    sampling_duration: float | None = None,
                    segment_source: str = "", excluded=()) -> ExtractResult:
    """抽一段的帧，返回 ExtractResult（含失败清单），并写 _index.csv。

    alt_source 传本段已切好的段文件路径：源视频某张抽不出来时，退回段文件取，
    保证张数与画面都不缺（备注列会标明这一张来自段文件）。
    segment_source 指定优先读取的分段视频，文件内从零计时，清单仍使用原视频时间。
    seq_start 是动作文件夹里已占的序号数（本段从 seq_start+1 接着排），
    让同一动作文件夹里的序号连续；缺省 0 = 从 0001 数起。
    index_dir 是清单/失败清单的落盘目录（缺省与图片同目录）；主目录版把段级
    清单藏进 _记录，动作文件夹里只留汇总后的 _index.csv / _failures.csv。
    """
    value = float(interval if quantity is None else quantity)
    ext = ext if ext.startswith(".") else f".{ext}"
    if cancel is not None and cancel.is_set():
        return ExtractResult()
    if value <= 0 and mode != "count":
        return ExtractResult()
    os.makedirs(frames_dir, exist_ok=True)
    idx_dir = index_dir or frames_dir
    if os.path.normcase(idx_dir) != os.path.normcase(frames_dir):
        os.makedirs(idx_dir, exist_ok=True)
    prefix = prefix or f"seg_{seg.idx:04d}"
    scale = _scale_filter(width, height, long_edge)

    pairs = _offsets(mode, value, seg, fps, skip_first, sampling_duration)
    if excluded:
        omitted = {item["seq"] for item in excluded}
        pairs = [(seq, off) for seq, off in pairs if seq not in omitted]
        dense_threshold = 0
    if seq_start and pairs:
        # 让本段第一张正好落在 seq_start+1：跳过首帧时段内起号是 2，也要接得上
        offset = int(seq_start) - (pairs[0][0] - 1)
        pairs = [(seq + offset, off) for seq, off in pairs]
    if clock_sampling(seg, mode, value, fps):
        return _clock_extract(source, segment_source, seg, pairs, fps, frames_dir, prefix,
                              ext, quality, scale, log_path, retries, cancel, on_progress,
                              base_wallclock, os.path.join(idx_dir, index_name),
                              os.path.join(idx_dir, failures_name))
    # 时间型采样一次解码；先写 _dense_*，三道闸门全过才改名，否则回退逐张 seek。
    # 默认 1 秒/张只有几十张，旧阈值会一直走逐张 seek，每个段启动几十个 ffmpeg。
    span = (sampling_duration
            if sampling_duration is not None and sampling_duration > 0
            else seg.dur)
    first_is_zero = bool(pairs) and abs(pairs[0][1]) < 1e-6
    force_dense = first_is_zero and mode in ("time", "fps")
    strategy_dense = (
        sampling.strategy(mode, value, span, seg.frames, fps,
                          dense_threshold) == "dense")
    use_dense = bool(
        dense_threshold > 0 and fps > 0 and len(pairs) > 1
        and (force_dense or strategy_dense))
    timings: dict[str, float] = {}
    if use_dense:
        offs = [o for _, o in pairs]
        seqs = [s for s, _ in pairs]
        dense_source = segment_source or source
        dense_seg = (replace(seg, start=0.0, end=seg.dur,
                             target_start=0.0, target_end=seg.dur)
                     if segment_source else seg)
        dense_started = time.monotonic()
        dense = extract_segment_dense(dense_source, dense_seg, frames_dir, offs, quality, scale,
                                      ext, fps, log_path, cancel, span, on_progress=on_progress)
        timings["密集解码"] = time.monotonic() - dense_started
        gate_started = time.monotonic()
        items, note = _gate_dense(dense, seqs, offs, dense_source, dense_seg, frames_dir,
                                  prefix, ext, quality, scale, fps, log_path, cancel)
        timings["密集校验"] = time.monotonic() - gate_started
        if cancel is not None and cancel.is_set():
            _cleanup_dense(frames_dir, ext)
            return ExtractResult(timings=timings)
        if items is not None:
            if abs(dense_seg.start - seg.start) > 1e-9:
                shift = seg.start - dense_seg.start
                items = [(path, seconds + shift) for path, seconds in items]
            if on_note:
                suffix = f"；{note}" if note else ""
                on_note(f"段 {seg.idx:04d} 用密集采样一次解码，"
                        f"{len(items)} 张{suffix}")
            rows = _rows_for(items, seqs, seg, base_wallclock)
            _write_index(os.path.join(idx_dir, index_name), rows)
            return ExtractResult(items, [], "dense", timings=timings)
        if on_note:
            on_note(f"段 {seg.idx:04d} 密集采样未通过自证，已回退逐张抽取（{note}）")

    sparse_started = time.monotonic()
    jobs: list[tuple[int, float, str]] = []
    for seq, offset in pairs:
        abs_sec = seg.start + offset
        # 文件名用「画面时间」（按画面时间切分时 ts_base 就是画面时间当天秒），
        # 这样打开图片就能和监控画面上的时间直接对照
        name = f"{prefix}_{seq:04d}{ext}"
        jobs.append((seq, abs_sec, os.path.join(frames_dir, name)))

    done = 0
    results: list[tuple[str, float]] = []
    seq_by_path = {p: seq for seq, _, p in jobs}
    failures: list[dict] = []
    rescued: list[dict] = []
    note_by_path: dict[str, str] = {}
    lock = threading.Lock()

    def _one(job):
        nonlocal done
        if cancel is not None and cancel.is_set():
            return None
        seq, abs_sec, path = job
        note = ""
        ok = False
        if segment_source:
            ok, _ = grab_frame(segment_source, abs_sec - seg.start, path, quality,
                               scale, log_path, retries, cancel=cancel)
        if ok:
            err = ""
        else:
            ok, err = grab_frame(source, abs_sec, path, quality, scale, log_path, retries,
                                 cancel=cancel)
            if ok and segment_source:
                note = "分段取帧失败，回读原视频"
        if not ok and not (cancel is not None and cancel.is_set()):
            ok, note = _rescue_frame(source, abs_sec, path, seg, quality, scale,
                                     log_path, fps, alt_source, cancel=cancel)
        with lock:
            done += 1
            if on_progress:
                on_progress(done / max(1, len(jobs)))
        if cancel is not None and cancel.is_set():
            return None
        return (ok, path, abs_sec, seq, err, note)

    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    futures = [pool.submit(_one, job) for job in jobs]
    try:
        for future in as_completed(futures):
            if cancel is not None and cancel.is_set():
                for item in futures:
                    item.cancel()
            try:
                item = future.result()
            except CancelledError:
                continue
            if not item:
                continue
            ok, path, abs_sec, seq, err, note = item
            if ok:
                results.append((path, abs_sec))
                if note:
                    note_by_path[path] = note
                    rescued.append({
                        "idx": seq, "offset": abs_sec - seg.start, "abs": abs_sec,
                        "clock": format_tc(seg.ts_base + (abs_sec - seg.start)),
                        "note": note,
                    })
            else:
                failures.append({
                    "idx": seq, "offset": abs_sec - seg.start, "abs": abs_sec,
                    "clock": format_tc(seg.ts_base + (abs_sec - seg.start)), "error": err,
                })
    finally:
        pool.shutdown(wait=True, cancel_futures=True)

    results.sort(key=lambda x: x[1])
    failures.sort(key=lambda r: r["idx"])
    rescued.sort(key=lambda r: r["idx"])
    rows = []
    for path, abs_sec in results:
        offset = abs_sec - seg.start
        rows.append([os.path.basename(path), seq_by_path.get(path, 0), f"{offset:.3f}",
                     f"{abs_sec:.3f}", _wallclock(base_wallclock, abs_sec),
                     format_tc(abs_sec), format_tc(seg.ts_base + offset),
                     note_by_path.get(path, "")])
    _write_index(os.path.join(idx_dir, index_name), rows)
    if failures:
        _write_failures(os.path.join(idx_dir, failures_name), failures)
    timings["稀疏抽帧"] = time.monotonic() - sparse_started
    return ExtractResult(results, failures, "sparse", rescued, timings)
