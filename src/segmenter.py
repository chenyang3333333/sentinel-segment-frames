"""分段执行：把规划好的段切成文件。

两种模式：
    copy   —— 无损流复制，按关键帧切，-output_ts_offset 保留全局时间码
    encode —— libx264 重编码，-frames:v 硬约束帧数，严格等长
输出先写 .part，成功后 os.replace，崩溃残留不会被误认为成品。
"""
from __future__ import annotations

import os
import hashlib
from functools import lru_cache
import json
from concurrent.futures import ThreadPoolExecutor
import platform
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import replace

from .config import Settings, encoder_profile, save_settings
from .ffmpeg_bin import run_ffmpeg, ffmpeg_version
from .planner import Segment
from .probe import MediaInfo, probe_media
from .proc_guard import encode_threads, available_memory_gb, _Gate

_COPY_CONTAINERS = {
    "mp4": "mp4", "m4v": "mp4", "mov": "mp4",
    "ts": "ts", "m2ts": "ts", "mts": "ts", "dav": "ts",
    "mkv": "mkv", "webm": "mkv",
}
_FORMAT_MAP = {"mp4": "mp4", "ts": "mpegts", "mkv": "matroska"}
_HARDWARE_ENCODERS = ("h264_nvenc", "h264_qsv", "h264_amf", "h264_mf")
_ENCODER_AVAILABLE: dict[str, bool] = {}


def encoder_available(encoder: str) -> bool:
    """轻量探测编码器是否能真正初始化；合并前用它跳过不可用硬件。"""
    if encoder in ("", "auto", "cpu"):
        return True
    if encoder in _ENCODER_AVAILABLE:
        return _ENCODER_AVAILABLE[encoder]
    args = [
        "-f", "lavfi", "-i", "color=c=black:s=64x64:r=1",
        "-frames:v", "1", *_encoder_codec_args(encoder, Settings()),
        "-f", "null", "-",
    ]
    try:
        rc, _err = run_ffmpeg(args, hard_timeout=15.0, tag=f"encoder-available-{encoder}")
        ok = rc == 0
    except Exception:  # noqa: BLE001
        ok = False
    _ENCODER_AVAILABLE[encoder] = ok
    return ok


def encoder_codec_args(encoder: str, settings: Settings) -> list[str]:
    """硬件和 CPU 编码器统一参数，分段与合并共用。"""
    profile = encoder_profile(settings, encoder)
    quality = int(profile.get("quality", settings.crf))
    preset = str(profile.get("preset", settings.preset) or "")
    if encoder == "h264_nvenc":
        return [
            "-c:v", "h264_nvenc", "-preset", preset or "p6",
            "-tune", str(profile.get("tune") or "hq"),
            "-rc", "vbr", "-cq", str(quality), "-b:v", "0",
            "-multipass", "2",
        ]
    if encoder == "h264_qsv":
        return [
            "-c:v", "h264_qsv", "-preset", preset or "medium",
            "-global_quality", str(quality),
        ]
    if encoder == "h264_amf":
        return [
            "-c:v", "h264_amf",
            "-quality", preset or "high_quality",
            "-preset", str(profile.get("rate_control") or "qvbr"),
            "-qvbr_quality_level", str(quality),
        ]
    if encoder == "h264_mf":
        return [
            "-c:v", "h264_mf", "-rate_control", "quality",
            "-quality", str(max(1, min(100, quality))),
        ]
    return ["-c:v", "libx264", "-preset", preset or "medium",
            "-crf", str(quality)]


_FAILED_ENCODERS: set[str] = set()


def mark_encoder_failed(settings: Settings, encoder: str) -> None:
    """硬件编码失败：本会话不再尝试它，并把自动档的可复用选择落到 CPU。

    以前失败会清空 auto_encoder_choice，下一条任务又从头测速、再选回同一个
    编码器、再失败一次。现在失败即记住，后续段/任务直接用 CPU，不再重复测试。
    """
    if encoder and encoder != "cpu":
        _FAILED_ENCODERS.add(encoder)
    if (settings.hardware_encoder == "auto"
            and settings.auto_encoder_choice == encoder):
        settings.auto_encoder_choice = "cpu"
        save_settings(settings)


def clear_encoder_failure(encoder: str) -> None:
    _FAILED_ENCODERS.discard(encoder)


def reset_encoder_failures() -> None:
    """换机器/换驱动或测试隔离时清空失败记录。"""
    _FAILED_ENCODERS.clear()


def encoder_failed(encoder: str) -> bool:
    return encoder in _FAILED_ENCODERS


def encoder_candidates(settings: Settings, *, configured: str | None = None) -> list[str]:
    """按设置给出实际尝试顺序，硬件失败时最后回退 CPU。"""
    configured = configured or settings.hardware_encoder or "cpu"
    if configured == "auto":
        choice = settings.auto_encoder_choice
        if choice == "cpu":
            return ["cpu"]
        if choice:
            return ["cpu"] if choice in _FAILED_ENCODERS else [choice, "cpu"]
        return [codec for codec in
                ("h264_nvenc", "h264_qsv", "h264_amf", "h264_mf")
                if codec not in _FAILED_ENCODERS] + ["cpu"]
    if configured == "cpu":
        return ["cpu"]
    return ["cpu"] if configured in _FAILED_ENCODERS else [configured, "cpu"]


def selected_encoder(settings: Settings) -> str:
    """当前设置最终会使用的首选编码器；自动模式取本机测速结果。"""
    configured = settings.hardware_encoder or "cpu"
    if configured == "auto":
        choice = settings.auto_encoder_choice or "cpu"
        return "cpu" if choice in _FAILED_ENCODERS else choice
    return "cpu" if configured in _FAILED_ENCODERS else configured


_encoder_codec_args = encoder_codec_args


@lru_cache(maxsize=1)
def _encoder_signature() -> str:
    gpu = ""
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command",
                 "(Get-CimInstance Win32_VideoController | "
                 "ForEach-Object { $_.Name + ':' + $_.DriverVersion }) -join ';'"],
                capture_output=True, text=True, timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            gpu = result.stdout.strip()
        except Exception:  # noqa: BLE001
            gpu = ""
    raw = f"v3|{platform.node()}|{platform.processor()}|{os.cpu_count()}|{gpu}|{ffmpeg_version()}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _quality_ssim(reference: str, candidate: str) -> float:
    rc, err = run_ffmpeg([
        "-i", candidate, "-i", reference,
        "-lavfi", "[0:v][1:v]ssim", "-f", "null", "-",
    ], hard_timeout=60.0, tag="encoder-ssim")
    if rc != 0:
        return 0.0
    match = re.search(r"All:([0-9.]+)", err)
    return float(match.group(1)) if match else 0.0


def trial_key(settings, encoder):
    return json.dumps(encoder_profile(settings, encoder), sort_keys=True)


def measured(settings, encoder):
    records = settings.encoder_trials
    row = records.get(encoder) if isinstance(records, dict) else None
    if (isinstance(row, dict)
            and row.get("workers") in (1, 2, 3, 4)
            and type(row.get("threads")) is int and 0 <= row["threads"] <= 64):
        return row
    return {}


def tuned_phase(phase, settings):
    from .phase_policy import automatic_phase_budget
    phase = automatic_phase_budget(phase)
    row = measured(settings, phase.encoder)
    if settings.precision_mode == "copy":
        return phase
    if not row:
        if settings.auto_encoder_signature:
            return replace(phase, segment_workers=1)
        return phase
    threads = row["threads"] or phase.main_encoder_threads
    return replace(phase, segment_workers=row["workers"], main_encoder_threads=threads,
                   follower_encoder_threads=row["threads"] or phase.follower_encoder_threads)


def signature_for(settings):
    return _encoder_signature()


def benchmark_auto_encoder(settings: Settings, source: str = "", *,
                           force: bool = False, sample_seconds: float = 6.0,
                           on_progress=None, cancel=None, persist: bool = True) -> str:
    """按同一片段的总吞吐选档。取消或整轮失败时保留原配置。"""
    if force:
        _encoder_signature.cache_clear()
    signature = signature_for(settings)
    configured = settings.hardware_encoder
    auto = configured == "auto"
    if not force and settings.auto_encoder_signature and settings.auto_encoder_choice:
        if settings.auto_encoder_signature != signature:
            settings.encoder_trials = {}
            settings.auto_encoder_choice = "cpu"
            settings.gpu_sessions = 1
            if on_progress:
                on_progress(1, 1, "本机档案不匹配，请手动重新检测", "提示", 0)
        return settings.auto_encoder_choice if auto else configured
    _FAILED_ENCODERS.clear()
    _ENCODER_AVAILABLE.clear()
    candidates = ["cpu", *_HARDWARE_ENCODERS] if auto else [configured]
    seconds = max(2.0, float(sample_seconds))
    inputs = ["-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30"]
    if source and os.path.isfile(source):
        media = probe_media(source)
        seconds = min(seconds, media.duration)
        inputs = ["-ss", _fmt_seconds((media.duration - seconds) / 2), "-i", source]
    started = time.monotonic()
    records = {}
    # 空闲检测使用独立额度，避免上一批的单路上限让多路样本实际串行。
    gate = _Gate()
    gate.set_limit(4)
    with tempfile.TemporaryDirectory(prefix="sentinel_encoder_probe_") as folder, ThreadPoolExecutor(4) as pool:
        reference = os.path.join(folder, "cpu-1-0.mp4")
        for index, codec in enumerate(candidates, 1):
            best = {}
            samples = []
            for count in range(1, 5):
                if cancel and cancel.is_set():
                    return selected_encoder(settings)
                free = available_memory_gb()
                if count > 1 and 0 < free < 2 + count * 0.6:
                    break
                threads = 0
                if codec == "cpu":
                    threads = max(1, min(16, (os.cpu_count() or 4) // count))
                    threads = min(threads, encode_threads() or threads)
                if on_progress:
                    on_progress(index, len(candidates), f"{codec} × {count} 路", "start",
                                time.monotonic() - started)
                args = [*inputs, "-t", _fmt_seconds(seconds), *_encoder_codec_args(codec, settings),
                        "-pix_fmt", "yuv420p", "-bf", "0", "-an"]
                if threads:
                    args += ["-threads", str(threads)]
                files = [os.path.join(folder, f"{codec}-{count}-{n}.mp4") for n in range(count)]
                before = time.monotonic()
                jobs = [pool.submit(run_ffmpeg, [*args, path], cancel=cancel,
                                    benchmark_gate=gate, volume_cap=count,
                                    hard_timeout=max(60, seconds * 15), tag=f"encoder-probe-{codec}")
                        for path in files]
                results = [job.result() for job in jobs]
                elapsed = max(0.001, time.monotonic() - before)
                if cancel and cancel.is_set():
                    return selected_encoder(settings)
                if any(rc for rc, _ in results):
                    break
                try:
                    if any(not os.path.getsize(path) or
                           abs(probe_media(path).duration - seconds) > 0.5 for path in files):
                        break
                except (RuntimeError, OSError, ValueError):
                    break
                if auto and codec != "cpu" and count == 1:
                    if "cpu" not in records or _quality_ssim(reference, files[0]) < 0.97:
                        break
                speed = seconds * count / elapsed
                samples.append([count, threads, round(speed, 4)])
                if best and speed < best["speed"] * 1.05:
                    break
                best = dict(workers=count, threads=threads, speed=speed,
                            profile=trial_key(settings, codec), samples=samples)
            if best:
                records[codec] = best
            if on_progress:
                status = f"推荐 {best['workers']} 路" if best else "未通过"
                on_progress(index, len(candidates), codec, status, time.monotonic() - started)
    if cancel and cancel.is_set():
        return selected_encoder(settings)
    if not records:
        raise RuntimeError("编码测速未通过，请检查素材、驱动和编码参数")
    choice = max(records, key=lambda c: records[c]["speed"])
    if auto and records["cpu"]["speed"] >= records[choice]["speed"] * 0.9:
        choice = "cpu"
    if not auto and signature == settings.auto_encoder_signature:
        records = {**settings.encoder_trials, **records}
    settings.encoder_trials = records
    settings.auto_encoder_signature = signature
    settings.auto_encoder_choice = choice
    if persist:
        save_settings(settings)
    return choice


def container_for(source_path: str, mode: str = "auto") -> str:
    """所有导出视频统一使用 MP4。"""
    return "mp4"


def _fmt_seconds(value: float) -> str:
    return f"{max(0.0, value):.6f}"


def build_copy_cmd(info: MediaInfo, seg: Segment, out_path: str, ext: str,
                   absolute_ts: bool = True) -> list[str]:
    # 加半个 tick 的余量：seg.start 本身是关键帧时间，若因浮点表示略小，
    # 输入侧 seek 会退到前一个关键帧（实测会整整早一个 GOP）。
    tick = float(info.time_base) if info.time_base else 1e-6
    seek = seg.start + tick * 0.5
    args = [
        "-ss", _fmt_seconds(seek),
        "-i", info.path,
        # copy 模式下 -t 的边界会多带 1~2 帧，改用 -frames:v 精确控帧，
        # -t 仅作为上界保险，保证相邻段严格衔接不重叠。
        "-t", _fmt_seconds(seg.dur + 0.5),
        "-frames:v", str(max(1, seg.frames)),
        "-map", "0:v:0",
    ]
    if info.has_audio:
        args += ["-map", "0:a?"]
    args += ["-map_metadata", "0", "-map_chapters", "-1", "-c", "copy"]
    if absolute_ts:
        args += ["-output_ts_offset", _fmt_seconds(seg.ts_base),
                 "-avoid_negative_ts", "disabled"]
    else:
        args += ["-avoid_negative_ts", "make_zero"]
    if ext == "ts":
        args += ["-muxdelay", "0"]
    elif ext == "mp4":
        args += ["-video_track_timescale", "90000"]
    args += ["-f", _FORMAT_MAP[ext], out_path]
    return args


def build_encode_cmd(info: MediaInfo, seg: Segment, out_path: str, ext: str,
                     settings: Settings, absolute_ts: bool = True) -> list[str]:
    fps = info.fps_float
    fps_num = max(1, info.fps.numerator)
    fps_den = max(1, info.fps.denominator)
    gop = max(1, int(round(fps * 2)))
    keyint_min = max(1, int(round(fps)))
    args = [
        "-ss", _fmt_seconds(seg.start),
        "-i", info.path,
        # 音视频必须共同止于主镜头段长；只靠 -frames:v 时音频仍会多写尾部，
        # probe 得到的容器时长就与四轨统一帧数口径不一致。
        "-t", _fmt_seconds(seg.dur),
        "-map", "0:v:0",
    ]
    if info.has_audio:
        args += ["-map", "0:a?"]
    args += ["-map_metadata", "0", "-map_chapters", "-1"]
    encoder = selected_encoder(settings)
    args += encoder_codec_args(encoder, settings)
    args += [
        "-pix_fmt", "yuv420p",
        # 关掉 B 帧：有 B 帧时首帧 DTS 为负，muxer 的 make_zero 会整体后移 1~3 帧，
        # 导致段文件 start_time=0.066、末帧 PTS 超过声明时长（末尾两帧被播放器丢弃），
        # 内部时间轴「起止不准」。bf=0 时首帧 PTS=0、末帧 PTS=时长-1帧，完全对齐。
        "-bf", "0",
        "-g", str(gop), "-keyint_min", str(keyint_min), "-sc_threshold", "0",
        # 不能再用 cfr + -r 重采样：29.98fps 源按有理帧率重采样时 h264_mf 会补 1 帧，
        # 该帧会形成重复 DTS（实测第 1107 帧），播放器在该点冻结/拒绝播放。
        # 按解码帧序号重写 PTS，再 passthrough 原样交给封装，既保留帧数也不补假帧。
        "-vf", f"settb=AVTB,setpts=N*{fps_den}/({fps_num}*TB)",
        "-fps_mode", "passthrough",
        "-frames:v", str(max(1, seg.frames)),
    ]
    threads = encode_threads()
    if threads and encoder == "cpu":
        args += ["-threads", str(threads)]
    if info.has_audio:
        args += ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
    if absolute_ts:
        args += ["-output_ts_offset", _fmt_seconds(seg.ts_base),
                 "-avoid_negative_ts", "disabled"]
    else:
        args += ["-avoid_negative_ts", "make_zero"]
    if ext == "ts":
        args += ["-muxdelay", "0"]
    elif ext == "mp4":
        args += ["-video_track_timescale", "90000"]
    args += ["-f", _FORMAT_MAP[ext], out_path]
    return args


def run_segment(info: MediaInfo, seg: Segment, out_path: str, ext: str,
                settings: Settings, absolute_ts: bool = True,
                cancel: threading.Event | None = None,
                on_progress=None, log_path: str | None = None,
                precision: str | None = None,
                tag: str = "",
                hard_scale: float = 1.0,
                on_process=None) -> tuple[int, str]:
    """切一段。返回码 0 成功 / -2 取消 / -3 卡死 / -4 超时（后两个由看门狗判）。

    hard_scale 用于超时重试：第一次被看门狗判超时后，调用方可以放宽上限再跑。
    """
    part = out_path + ".part"
    if os.path.exists(part):
        try:
            os.remove(part)
        except OSError:
            pass
    mode = precision or settings.precision_mode
    if mode == "encode":
        configured = settings.hardware_encoder or "cpu"
        candidates = encoder_candidates(settings)
    else:
        candidates = ["cpu"]
    rc, err = -1, ""
    for candidate in candidates:
        if cancel is not None and cancel.is_set():
            return -2, ""
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass
        if mode == "encode":
            chosen = replace(settings, hardware_encoder=candidate)
            args = build_encode_cmd(info, seg, part, ext, chosen, absolute_ts)
        else:
            args = build_copy_cmd(info, seg, part, ext, absolute_ts)
        hard = (seg.dur * (20.0 if mode == "encode" else 3.0)
                + (300.0 if mode == "encode" else 120.0)) * max(1.0, hard_scale)
        rc, err = run_ffmpeg(
            args, on_progress=on_progress, on_process=on_process,
            cancel=cancel, log_path=log_path,
            hard_timeout=hard, kind="encode" if candidate == "cpu" else "gpu",
            io_paths=(info.path, out_path),
            tag=tag or os.path.basename(out_path))
        if rc == 0 and os.path.exists(part) and os.path.getsize(part) > 0:
            clear_encoder_failure(candidate)
            break
        if candidate != "cpu" and mode == "encode":
            err += f"\n硬件编码 {candidate} 失败，自动回退 CPU（本会话不再重复测试）"
            mark_encoder_failed(settings, candidate)
    ok = rc == 0 and os.path.exists(part) and os.path.getsize(part) > 0
    if ok:
        os.replace(part, out_path)
    else:
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
    return rc, err


def tail_error(err: str, lines: int = 6) -> str:
    text = [ln for ln in (err or "").strip().splitlines() if ln.strip()]
    return " | ".join(text[-lines:])[:600] if text else ""


def retime_segment(path: str, duration: float, master_duration: float, verify,
                   cancel: threading.Event | None = None) -> dict | None:
    """微调跟随镜头的播放时间戳，复验通过后才替换原文件。"""
    if abs(duration - master_duration) >= 1.0 or (cancel and cancel.is_set()):
        return None
    whole = int(master_duration)
    target = min(max(duration, whole + 0.04), whole + 0.96)
    if abs(target - duration) >= 1.0:
        target = master_duration
    factor = target / duration
    info = probe_media(path)
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if ext not in _FORMAT_MAP:
        return None
    fd, staged = tempfile.mkstemp(prefix=".duration-", suffix=f".part.{ext}",
                                  dir=os.path.dirname(os.path.abspath(path)))
    os.close(fd)
    try:
        stamp = (f"setts=pts=STARTPTS+(PTS-STARTPTS)*{factor:.12f}"
                 f":dts=STARTDTS+(DTS-STARTDTS)*{factor:.12f}"
                 f":duration=DURATION*{factor:.12f}")
        args = ["-y", "-copyts", "-i", path, "-map", "0:v:0", "-map", "0:a?",
                "-c:v", "copy", "-bsf:v", stamp]
        if info.has_audio:
            args += ["-c:a", "aac", "-af", f"atempo={1.0 / factor:.12f}"]
        if ext == "mp4":
            args += ["-video_track_timescale", "90000"]
        args += ["-avoid_negative_ts", "disabled", "-f", _FORMAT_MAP[ext], staged]
        rc, _err = run_ffmpeg(args, cancel=cancel, hard_timeout=max(60.0, duration * 2.0),
                              io_paths=(path, staged))
        if rc != 0 or (cancel and cancel.is_set()):
            return None
        adjusted = verify(staged)
        if (not adjusted["ok"] or int(adjusted["duration"]) != whole
                or abs(adjusted["duration"] - duration) >= 1.0
                or (info.nb_frames and probe_media(staged).nb_frames != info.nb_frames)
                or (cancel and cancel.is_set())):
            return None
        os.replace(staged, path)
        return adjusted
    finally:
        if os.path.isfile(staged):
            os.unlink(staged)
