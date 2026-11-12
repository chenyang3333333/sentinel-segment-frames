"""分段执行：把规划好的段切成文件。

两种模式：
    copy   —— 无损流复制，按关键帧切，-output_ts_offset 保留全局时间码
    encode —— libx264 重编码，-frames:v 硬约束帧数，严格等长
输出先写 .part，成功后 os.replace，崩溃残留不会被误认为成品。
"""
from __future__ import annotations

import os
import threading

from .config import Settings
from .ffmpeg_bin import run_ffmpeg
from .planner import Segment
from .probe import MediaInfo

_COPY_CONTAINERS = {
    "mp4": "mp4", "m4v": "mp4", "mov": "mp4",
    "ts": "ts", "m2ts": "ts", "mts": "ts", "dav": "ts",
    "mkv": "mkv", "webm": "mkv",
}
_FORMAT_MAP = {"mp4": "mp4", "ts": "mpegts", "mkv": "matroska"}


def container_for(source_path: str, mode: str = "auto") -> str:
    """输出容器：跟随源格式，未知源退到 mkv。"""
    if mode in _FORMAT_MAP:
        return mode
    ext = os.path.splitext(source_path)[1].lower().lstrip(".")
    return _COPY_CONTAINERS.get(ext, "mkv")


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
    if ext == "mp4":
        args += ["-movflags", "+faststart"]
    elif ext == "ts":
        args += ["-muxdelay", "0"]
    args += ["-f", _FORMAT_MAP[ext], out_path]
    return args


def build_encode_cmd(info: MediaInfo, seg: Segment, out_path: str, ext: str,
                     settings: Settings, absolute_ts: bool = True) -> list[str]:
    fps = info.fps_float
    gop = max(1, int(round(fps * 2)))
    keyint_min = max(1, int(round(fps)))
    args = [
        "-ss", _fmt_seconds(seg.start),
        "-i", info.path,
        "-t", _fmt_seconds(seg.dur + 0.2),
        "-map", "0:v:0",
    ]
    if info.has_audio:
        args += ["-map", "0:a?"]
    args += [
        "-map_metadata", "0", "-map_chapters", "-1",
        "-c:v", "libx264", "-preset", settings.preset, "-crf", str(settings.crf),
        "-pix_fmt", "yuv420p",
        # 关掉 B 帧：有 B 帧时首帧 DTS 为负，muxer 的 make_zero 会整体后移 1~3 帧，
        # 导致段文件 start_time=0.066、末帧 PTS 超过声明时长（末尾两帧被播放器丢弃），
        # 内部时间轴「起止不准」。bf=0 时首帧 PTS=0、末帧 PTS=时长-1帧，完全对齐。
        "-bf", "0",
        "-g", str(gop), "-keyint_min", str(keyint_min), "-sc_threshold", "0",
        "-fps_mode", "cfr", "-r", f"{info.fps.numerator}/{info.fps.denominator}",
        "-frames:v", str(max(1, seg.frames)),
    ]
    if info.has_audio:
        args += ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
    if absolute_ts:
        args += ["-output_ts_offset", _fmt_seconds(seg.ts_base),
                 "-avoid_negative_ts", "disabled"]
    else:
        args += ["-avoid_negative_ts", "make_zero"]
    if ext == "mp4":
        args += ["-movflags", "+faststart"]
    elif ext == "ts":
        args += ["-muxdelay", "0"]
    args += ["-f", _FORMAT_MAP[ext], out_path]
    return args


def run_segment(info: MediaInfo, seg: Segment, out_path: str, ext: str,
                settings: Settings, absolute_ts: bool = True,
                cancel: threading.Event | None = None,
                on_progress=None, log_path: str | None = None,
                precision: str | None = None,
                tag: str = "") -> tuple[int, str]:
    """切一段。返回码 0 成功 / -2 取消 / -3 卡死 / -4 超时（后两个由看门狗判）。"""
    part = out_path + ".part"
    if os.path.exists(part):
        try:
            os.remove(part)
        except OSError:
            pass
    mode = precision or settings.precision_mode
    if mode == "encode":
        args = build_encode_cmd(info, seg, part, ext, settings, absolute_ts)
    else:
        args = build_copy_cmd(info, seg, part, ext, absolute_ts)

    # 硬上限按「段时长」估：copy 只是搬运，给 3 倍余量；encode 要算，给 20 倍。
    # 都加个固定底数，免得极短的段被 1~2 秒就判超时。
    hard = seg.dur * (20.0 if mode == "encode" else 3.0) + (300.0 if mode == "encode" else 120.0)
    rc, err = run_ffmpeg(args, on_progress=on_progress, cancel=cancel, log_path=log_path,
                         hard_timeout=hard, tag=tag or os.path.basename(out_path))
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
