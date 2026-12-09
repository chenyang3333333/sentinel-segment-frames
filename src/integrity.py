"""素材完整性检测：码流层面的丢帧、帧率骤降、时间戳异常。

和 clock.py 的分工：
- `clock.py` 看**画面烧录的时间**（OSD 跳变）——录像机对时会让时间跳几十秒，
  但帧一帧不少。
- 本模块看**码流里的帧**——摄像头/交换机/录像盘掉速会让帧真的少掉，而画面上的
  时间照样一秒一秒往前走，看不出异常。

两条路取数据：
1. `mp4index.read_track_index()`：读 moov/stts，毫秒级，覆盖现场全部 MP4 素材；
2. `ffprobe -show_packets`：通读码流，非 MP4 时兜底，几 GB 的片子要几十秒。
"""
from __future__ import annotations

import json
import math
import os
import re
import statistics
import subprocess
import threading
import time
from dataclasses import dataclass, field

from .ffmpeg_bin import ffprobe_path, media_process, run_ffmpeg, run_ffprobe
from .mp4index import read_track_index
from .paths import config_dir, long_path

GAP_RATIO = 1.55          # 间隔超过「一帧」的 1.55 倍就算丢了帧（25fps: 40→62ms）
MILD_DROP_RATIO = 1.20    # 连续偏慢超过 1.20 倍且持续 >=1s 判定为降帧
_MAX_DEFECTS = 4000       # 事件上限，坏得离谱的文件不至于把界面拖死
_CACHE_NAME = "defect_cache.json"
_CACHE_VERSION = 1
_CACHE_ALGO_VERSION = "integrity-4"
_PACKET_SCAN_TIMEOUT = 900.0
_cache_lock = threading.Lock()


@dataclass
class Defect:
    """一处异常。pts 为缺口起点（前一帧的显示时间）。"""

    pts: float
    missing: int                 # 缺了几帧
    span: float = 0.0            # 受影响区间长度；单点缺口为 0，整段降帧时 > 0
    kind: str = "drop"           # drop=丢帧 / sparse=一段帧率不足 / dup=时间戳重复

    @property
    def label(self) -> str:
        if self.kind == "dup":
            return "时间戳重复"
        if self.kind == "freeze":
            return f"画面冻结 {self.span:.1f} 秒"
        return f"缺 {self.missing} 帧"

    def to_dict(self) -> dict:
        return {"pts": round(self.pts, 3), "missing": self.missing,
                "span": round(self.span, 3), "kind": self.kind}


@dataclass
class IntegrityReport:
    ok: bool = False
    message: str = ""
    source: str = ""             # "index" / "packets"
    duration: float = 0.0
    fps: float = 0.0
    frames: int = 0
    expect: int = 0
    missing: int = 0
    max_gap: float = 0.0
    defects: list[Defect] = field(default_factory=list)
    freezes: list[Defect] = field(default_factory=list)
    elapsed: float = 0.0
    truncated: bool = False

    def to_dict(self) -> dict:
        return {
            "ok": self.ok, "message": self.message, "source": self.source,
            "duration": round(self.duration, 3), "fps": round(self.fps, 3),
            "frames": self.frames, "expect": self.expect,
            "missing": self.missing, "max_gap": round(self.max_gap, 3),
            "elapsed": round(self.elapsed, 2), "truncated": self.truncated,
            "defects": [d.to_dict() for d in self.defects],
            "freezes": [d.to_dict() for d in self.freezes],
        }


def _trim(defects: list[Defect], report: IntegrityReport) -> list[Defect]:
    """超过上限时保住最严重的那些，再按时间排回去。"""
    if len(defects) <= _MAX_DEFECTS:
        return sorted(defects, key=lambda d: d.pts)
    report.truncated = True
    worst = sorted(defects, key=lambda d: (-d.missing, d.pts))[:_MAX_DEFECTS]
    return sorted(worst, key=lambda d: d.pts)


def _summarize(report: IntegrityReport) -> str:
    if report.frames <= 0:
        return report.message or "未取到帧信息"
    fps_text = f"{report.fps:.3f}".rstrip("0").rstrip(".")
    head = f"{report.frames} 帧 / {fps_text}fps"
    diff = report.frames - report.expect if report.expect > 0 else 0
    if diff:
        head += (f"（按时长应有 {report.expect} 帧，"
                 f"{'少' if diff < 0 else '多'} {abs(diff)} 帧）")
    if not report.defects:
        if report.freezes:
            return (f"{head}，码流完整，未发现丢帧；"
                    f"画面疑似冻结 {len(report.freezes)} 处")
        return f"{head}，码流完整，未发现丢帧"
    kinds = {}
    for d in report.defects:
        kinds[d.kind] = kinds.get(d.kind, 0) + 1
    parts = []
    if kinds.get("drop"):
        parts.append(f"丢帧 {kinds['drop']} 处")
    if kinds.get("sparse"):
        parts.append(f"帧率骤降 {kinds['sparse']} 段")
    if kinds.get("dup"):
        parts.append(f"时间戳重复 {kinds['dup']} 处")
    text = (f"{head}，共缺 {report.missing} 帧："
            + "、".join(parts))
    if report.freezes:
        text += f"；画面疑似冻结 {len(report.freezes)} 处"
    return text


def _nominal_delta(idx, fps_hint: float = 0.0) -> int:
    """选取基准帧时长：避免大面积降帧把低帧率误当成正常基准。"""
    weight: dict[int, int] = {}
    for n, d in idx.entries:
        if d > 0 and n > 0:
            weight[d] = weight.get(d, 0) + n
    if not weight:
        return idx.base_delta
    modal = max(weight.items(), key=lambda kv: kv[1])[0]
    total = sum(weight.values())
    ts = idx.timescale or 1
    if fps_hint > 0:
        min_count = max(5, int(total * 0.05))
        matches = [
            (w, d) for d, w in weight.items()
            if w >= min_count and abs((ts / d) - fps_hint) / fps_hint <= 0.08
        ]
        if matches:
            best_d = max(matches)[1]
            if modal > best_d * 1.35:
                return best_d
    min_fast_count = max(10, int(total * 0.15))
    fast = [(w, d) for d, w in weight.items()
            if w >= min_fast_count and modal >= d * 1.45]
    if fast:
        return max(fast)[1]
    return modal


def analyze_index(idx, fps_hint: float = 0.0, duration: float = 0.0) -> IntegrityReport:
    """按 stts 表判断丢帧与降帧。纯计算，不碰文件，便于单测。"""
    report = IntegrityReport(source="index")
    ts = idx.timescale or 1
    base = _nominal_delta(idx, fps_hint)
    if base <= 0:
        report.message = "索引里的帧时长全为 0，无法判断丢帧"
        return report

    real_fps = ts / base
    report.fps = real_fps
    report.frames = idx.samples
    # 用视频轨自己的时长算「应有帧数」：容器总时长常含音频尾巴，拿它算会凭空
    # 多出几十帧，界面上就成了莫名其妙的「-64」，反而让人以为丢了帧。
    report.duration = idx.duration or duration
    report.expect = int(round(report.duration * real_fps))

    defects: list[Defect] = []
    missing_total = 0
    max_gap = 0.0
    pos = 0.0
    slow_start = 0.0
    slow_frames = 0
    slow_ticks = 0

    def _flush_slow() -> None:
        nonlocal slow_frames, slow_ticks, missing_total, max_gap
        if slow_frames >= 10 and slow_ticks / ts >= 1.0:
            span_sec = slow_ticks / ts
            est_missing = max(1, int(round(slow_ticks / base)) - slow_frames)
            missing_total += est_missing
            max_gap = max(max_gap, span_sec)
            defects.append(Defect(slow_start, est_missing, span_sec, "sparse"))
        slow_frames = 0
        slow_ticks = 0

    for count, delta in idx.entries:
        span = count * delta / ts
        if delta <= 0:                       # 该帧时长为 0：时间戳重复
            _flush_slow()
            defects.append(Defect(pos, 0, 0.0, "dup"))
        elif delta > base * GAP_RATIO:
            _flush_slow()
            # delta / base 是「这一帧实际占了几帧的时间」，多出来的就是缺掉的
            each = max(1, int(round(delta / base)) - 1)
            missing_total += count * each
            max_gap = max(max_gap, span if count > 1 else delta / ts)
            # 两种情况的 span 都表示「这段画面多长没有」：单点缺口是被跳过的那几帧，
            # 整段降帧则就是这一整段，轨道上按这个宽度铺色块。
            defects.append(Defect(pos, count * each,
                                  span if count > 1 else each * base / ts,
                                  "drop" if count == 1 else "sparse"))
        elif delta > base * MILD_DROP_RATIO:
            if slow_frames == 0:
                slow_start = pos
            slow_frames += count
            slow_ticks += count * delta
        else:
            _flush_slow()
        pos += span
    _flush_slow()

    report.missing = missing_total
    report.max_gap = max_gap
    report.defects = _trim(defects, report)
    report.ok = not report.defects
    report.message = _summarize(report)
    if report.truncated:
        report.message += f"（异常超过 {_MAX_DEFECTS} 处，已保留最严重部分）"

    # 容器标称帧率与实际写入不一致（VFR 或 fps 标签写错）时点一句，
    # 免得用户拿 probe 的 fps 去核帧数，越核越糊涂。
    if fps_hint > 0 and abs(real_fps - fps_hint) / fps_hint > 0.1:
        report.message += f"（索引实际 {real_fps:.3f}fps，探测值 {fps_hint:.2f}fps）"
    return report


def _scan_index(path: str, fps_hint: float, duration: float,
                t0: float) -> IntegrityReport | None:
    idx = read_track_index(path)
    if idx is None:
        return None
    report = analyze_index(idx, fps_hint, duration)
    report.elapsed = time.perf_counter() - t0
    return report


def _list_packet_pts(path: str, duration: float = 0.0,
                     on_progress=None) -> tuple[list[float], str]:
    cmd = [
        ffprobe_path(), "-hide_banner", "-v", "error",
        "-select_streams", "v:0", "-show_packets",
        "-show_entries", "packet=pts_time", "-of", "csv=p=0", long_path(path),
    ]
    pts: list[float] = []

    def append_pts(line: str) -> bool:
        # MPEG-TS 的 CSV 会在时间戳后带 side data 字段。
        try:
            val = float(line.partition(",")[0].strip())
        except ValueError:
            return False
        if not math.isfinite(val):
            return False
        pts.append(val)
        return True

    if on_progress is None or duration <= 0:
        rc, out, err = run_ffprobe(cmd[2:], timeout=_PACKET_SCAN_TIMEOUT)
        if rc != 0:
            return [], f"ffprobe 读取失败：{err.strip() or '无输出'}"
        for line in out.splitlines():
            append_pts(line)
    else:
        try:
            with media_process(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding="utf-8", errors="replace") as cp:
                errors: list[str] = []

                def read_packets() -> None:
                    origin = None
                    last_emit = time.monotonic() - 1
                    with cp.stdout as stream:
                        for line in stream:
                            if not append_pts(line):
                                if line.strip() not in ("", "N/A") and len(errors) < 5:
                                    errors.append(line.strip())
                                continue
                            if origin is None:
                                origin = pts[-1]
                            now = time.monotonic()
                            if now - last_emit >= 0.25:
                                on_progress(max(0.0, min(0.99, (pts[-1] - origin) / duration)))
                                last_emit = now

                reader = threading.Thread(target=read_packets, daemon=True)
                reader.start()
                try:
                    cp.wait(timeout=_PACKET_SCAN_TIMEOUT)
                except subprocess.TimeoutExpired:
                    cp.kill()
                    cp.wait()
                    reader.join()
                    return [], "ffprobe 超时"
                reader.join()
                if cp.returncode != 0:
                    return [], f"ffprobe 读取失败：{' '.join(errors) or '无输出'}"
        except OSError as exc:
            return [], f"ffprobe 启动失败：{exc}"
    pts.sort()
    if pts and pts[0] != 0.0:
        origin = pts[0]
        pts = [value - origin for value in pts]
    return pts, ""


def _scan_packets(path: str, fps_hint: float, duration: float,
                  t0: float, on_progress=None) -> IntegrityReport:
    report = IntegrityReport(source="packets")
    pts, error = _list_packet_pts(path, duration=duration, on_progress=on_progress)
    if not pts:
        report.message = error or "没读到视频帧"
        report.elapsed = time.perf_counter() - t0
        return report

    if len(pts) < 3:
        report.frames = len(pts)
        report.message = "帧数太少，无法判断"
        report.elapsed = time.perf_counter() - t0
        return report

    # 用主流帧间隔中位数作为标称步长，避免中间大量丢帧把平均步长拉偏
    deltas = [b - a for a, b in zip(pts, pts[1:]) if b - a > 1e-6]
    if len(deltas) > 20000:
        stride = max(1, len(deltas) // 10000)
        step = statistics.median(deltas[::stride])
    elif deltas:
        step = statistics.median(deltas)
    else:
        step = 1.0 / fps_hint if fps_hint > 0 else 0.0
    if fps_hint > 0 and step > 0 and abs((1.0 / step) - fps_hint) / fps_hint > 0.25:
        # 若文件大半区间降帧，参考探测帧率修正标称步长
        hint_step = 1.0 / fps_hint
        fast_count = sum(1 for d in deltas[:5000] if abs(d - hint_step) <= hint_step * 0.15)
        if fast_count >= min(10, len(deltas[:5000]) * 0.10):
            step = hint_step

    report.fps = 1.0 / step if step > 0 else fps_hint
    report.frames = len(pts)
    report.duration = duration or (pts[-1] - pts[0])
    report.expect = int(round(report.duration * report.fps))

    defects: list[Defect] = []
    missing_total = 0
    max_gap = 0.0
    run_start = 0.0
    run_span = 0.0
    run_frames = 0
    run_severe = False

    def _flush_run() -> None:
        nonlocal run_frames, run_span, run_severe, missing_total, max_gap
        if run_frames == 0:
            return
        if run_frames == 1 and run_severe:
            each = max(1, int(round(run_span / step)) - 1)
            missing_total += each
            max_gap = max(max_gap, run_span)
            defects.append(Defect(run_start, each, each * step, "drop"))
        elif run_severe or (run_frames >= 10 and run_span >= 1.0):
            est = max(1, int(round(run_span / step)) - run_frames)
            missing_total += est
            max_gap = max(max_gap, run_span)
            defects.append(Defect(run_start, est, run_span, "sparse"))
        run_frames = 0
        run_span = 0.0
        run_severe = False

    for a, b in zip(pts, pts[1:]):
        d = b - a
        if d <= 1e-6:
            _flush_run()
            defects.append(Defect(a, 0, 0.0, "dup"))
        elif d > step * GAP_RATIO:
            if run_frames == 0:
                run_start = a
            run_frames += 1
            run_span += d
            run_severe = True
        elif d > step * MILD_DROP_RATIO:
            if run_frames == 0:
                run_start = a
            run_frames += 1
            run_span += d
        else:
            _flush_run()
    _flush_run()

    report.missing = missing_total
    report.max_gap = max_gap
    report.defects = _trim(defects, report)
    report.ok = not report.defects
    report.message = _summarize(report)
    if report.truncated:
        report.message += f"（异常超过 {_MAX_DEFECTS} 处，已保留最严重部分）"
    report.elapsed = time.perf_counter() - t0
    return report


def _file_signature(path: str) -> tuple[str, int, int] | None:
    try:
        absolute = os.path.normcase(os.path.abspath(os.fspath(path)))
        stat = os.stat(long_path(absolute))
        return absolute, int(stat.st_size), int(stat.st_mtime_ns)
    except (OSError, TypeError, ValueError):
        return None


def _cache_key(signature: tuple[str, int, int],
               duration: float, fps: float, suffix: str = "") -> str:
    path, size, mtime_ns = signature
    return "|".join((_CACHE_ALGO_VERSION, path, str(size), str(mtime_ns),
                     f"{float(duration):.6f}", f"{float(fps):.6f}", suffix))


def _load_cache(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as stream:
            data = json.load(stream)
        if (isinstance(data, dict)
                and data.get("version") == _CACHE_VERSION
                and isinstance(data.get("entries"), dict)):
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {"version": _CACHE_VERSION, "entries": {}}


def _report_from_dict(data: dict) -> IntegrityReport:
    known = set(IntegrityReport.__dataclass_fields__)
    values = {key: value for key, value in data.items() if key in known}
    values["defects"] = [
        Defect(**{key: value for key, value in item.items()
                  if key in Defect.__dataclass_fields__})
        for item in data.get("defects", [])
        if isinstance(item, dict)
    ]
    values["freezes"] = [
        Defect(**{key: value for key, value in item.items()
                  if key in Defect.__dataclass_fields__})
        for item in data.get("freezes", [])
        if isinstance(item, dict)
    ]
    return IntegrityReport(**values)


def _cache_get(path: str, key: str) -> IntegrityReport | None:
    with _cache_lock:
        item = _load_cache(path).get("entries", {}).get(key)
    try:
        report_data = item["report"]
        return _report_from_dict(report_data)
    except (KeyError, TypeError, ValueError):
        return None


def _cache_put(path: str, key: str, report: IntegrityReport) -> None:
    with _cache_lock:
        data = _load_cache(path)
        data["entries"][key] = {
            "saved_at": round(time.time(), 3),
            "report": report.to_dict(),
        }
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        temporary = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(temporary, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, separators=(",", ":"))
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)


_FREEZE_RE = re.compile(
    r"lavfi\.freezedetect\.freeze_(start|duration|end):\s*([0-9]+(?:\.[0-9]+)?)")


def _parse_freeze_events(text: str, total_duration: float = 0.0) -> list[Defect]:
    """把 freezedetect 的 stderr 元数据转成冻结区间。"""
    events: list[Defect] = []
    start: float | None = None
    duration: float | None = None
    for line in (text or "").splitlines():
        match = _FREEZE_RE.search(line)
        if match is None:
            continue
        key, raw = match.group(1), match.group(2)
        try:
            value = float(raw)
        except ValueError:
            continue
        if key == "start":
            if start is not None and duration is not None:
                events.append(Defect(start, 0, duration, "freeze"))
            start, duration = value, None
        elif key == "duration":
            if start is not None:
                duration = value
                events.append(Defect(start, 0, duration, "freeze"))
                start = None
        elif key == "end" and start is not None:
            events.append(Defect(start, 0, max(0.0, value - start), "freeze"))
            start, duration = None, None
    if start is not None and duration is not None:
        events.append(Defect(start, 0, duration, "freeze"))
    elif start is not None and total_duration > start:
        # 视频在冻结中结束：freezedetect 只输出 start，没有 duration/end。
        events.append(Defect(start, 0, total_duration - start, "freeze"))
    return sorted(events, key=lambda item: item.pts)


def scan_freeze(path: str, duration: float = 0.0, *,
                noise: float = 0.001, min_duration: float = 0.5,
                on_progress=None,
                cancel: threading.Event | None = None) -> tuple[list[Defect], str]:
    """用 freezedetect 检测画面重复造成的冻结；不重编码。"""
    if not os.path.isfile(path):
        return [], "文件不存在"
    vf = (f"scale=320:-2:flags=fast_bilinear,"
          f"freezedetect=n={max(0.0, float(noise)):.6f}:"
          f"d={max(0.1, float(min_duration)):.3f}")
    args = [
        "-v", "info", "-i", long_path(path), "-an", "-sn", "-vf", vf,
        "-f", "null", "-",
    ]
    timeout = max(300.0, min(6 * 3600.0, max(0.0, duration) * 3.0 + 600.0))
    try:
        rc, err = run_ffmpeg(
            args, on_progress=on_progress, cancel=cancel,
            hard_timeout=timeout, tag="freeze-scan", kind="scan",
            io_paths=(path,))
    except Exception as exc:  # noqa: BLE001
        return [], str(exc)
    events = _parse_freeze_events(err, duration or 0.0)
    if rc == -2:
        return events, "已取消"
    if rc != 0 and not events:
        tail = next((line for line in reversed((err or "").splitlines())
                     if line.strip()), "冻结检测失败")
        return [], tail
    return events, ""


def scan_integrity(path: str, duration: float = 0.0,
                   fps: float = 0.0,
                   cache_path: str | os.PathLike | None = None,
                   on_progress=None, *, deep: bool = False,
                   freeze_min_duration: float = 0.5,
                   freeze_noise: float = 0.001,
                   cancel: threading.Event | None = None) -> IntegrityReport:
    """检测一个素材的码流完整性。不抛异常，失败写进 report.message。

    deep=True 时额外做全片 freezedetect，检测“PTS 正常但画面重复”的冻结。
    """
    t0 = time.perf_counter()
    signature = _file_signature(path)
    memory_path = (os.fspath(cache_path) if cache_path is not None
                   else os.path.join(config_dir(), _CACHE_NAME))
    suffix = (f"deep=1:{float(freeze_noise):.6f}:"
              f"{float(freeze_min_duration):.3f}" if deep else "shallow")
    key = _cache_key(signature, duration, fps, suffix) if signature is not None else ""
    if key:
        try:
            cached = _cache_get(memory_path, key)
        except Exception:  # noqa: BLE001
            cached = None
        if cached is not None:
            cached.elapsed = time.perf_counter() - t0
            return cached

    try:
        report = _scan_index(path, fps, duration, t0)
        if report is None:
            report = _scan_packets(path, fps, duration, t0, on_progress=on_progress)
    except Exception as exc:  # noqa: BLE001
        report = IntegrityReport(
            message=f"检测失败：{exc}", elapsed=time.perf_counter() - t0)

    if deep and report.frames > 0:
        freezes, freeze_error = scan_freeze(
            path, duration or report.duration,
            noise=freeze_noise, min_duration=freeze_min_duration,
            on_progress=on_progress, cancel=cancel)
        report.freezes = freezes
        if freezes:
            report.message += f"；画面疑似冻结 {len(freezes)} 处"
        elif freeze_error and freeze_error != "已取消":
            report.message += f"；冻结检测未完成：{freeze_error}"
        report.elapsed = time.perf_counter() - t0

    if (key and report.source and report.frames > 0
            and _file_signature(path) == signature):
        try:
            _cache_put(memory_path, key, report)
        except Exception:  # noqa: BLE001
            pass
    return report


def describe_defect(d: Defect, fps: float = 0.0) -> str:
    """给日志用的一行中文说明。fps 只用于把帧数折算成秒。"""
    from .timecode import format_tc

    where = format_tc(d.pts)
    if d.kind == "dup":
        return f"码流 {where} 处时间戳重复（该帧时长为 0）"
    if d.kind == "freeze":
        return f"画面 {where} 起疑似冻结 {d.span:.1f} 秒"
    if d.kind == "sparse":
        return f"码流 {where} 起 {d.span:.1f} 秒内帧率不足，共缺 {d.missing} 帧"
    gap = d.span or (d.missing / fps if fps > 0 else 0.0)
    return f"码流 {where} 处丢帧 {d.missing} 帧（缺口约 {gap:.2f} 秒）"
