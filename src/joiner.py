"""按画面内置时间或文件时间拼接多个视频片段。"""
from __future__ import annotations

import csv
import hashlib
import math
import os
import re
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable

from .clock import read_clock, read_clock_boundaries
from .config import Settings, save_settings
from .ffmpeg_bin import run_ffmpeg
from .paths import logs_dir
from .probe import MediaInfo, probe_media
from .segmenter import benchmark_auto_encoder, encoder_candidates, encoder_codec_args


@dataclass
class JoinClip:
    path: str
    info: MediaInfo
    start: float
    end: float
    trim: float = 0.0
    duration: float = 0.0
    gap_before: float = 0.0
    fill_before: float = 0.0

    @property
    def usable(self) -> float:
        return max(0.0, self.duration - self.trim)


@dataclass
class JoinPlan:
    clips: list[JoinClip]
    gaps: list[float]
    width: int
    height: int
    fps: float
    with_audio: bool
    has_osd: bool = True

    @property
    def duration(self) -> float:
        return sum(c.usable + c.fill_before for c in self.clips)


def _file_order_key(path: str) -> tuple:
    name = os.path.basename(path).casefold()
    parts = tuple(int(part) if i % 2 else part
                  for i, part in enumerate(re.split(r"(\d+)", name)))
    return os.stat(path).st_mtime_ns, parts, os.path.normcase(path)


def plan_join(paths: list[str], on_progress: Callable[[str], None] | None = None,
              probe: Callable[[str], MediaInfo] = probe_media,
              clock: Callable | None = None,
              boundaries: Callable | None = None,
              max_workers: int = 4, *, direct: bool = False,
              file_order: bool = False) -> JoinPlan:
    """按来源排序，按所选方式拼接或处理接缝。"""
    if not paths:
        raise RuntimeError("没有可拼接的视频")
    if file_order:
        paths = sorted(paths, key=_file_order_key)
    clips: list[JoinClip] = []
    total = max(1, len(paths))
    infos: list[MediaInfo] = []
    for i, path in enumerate(paths, 1):
        if on_progress:
            on_progress(f"读取视频信息 {i}/{total}：{os.path.basename(path)}")
        try:
            info = probe(path)
        except Exception as exc:
            raise RuntimeError(f"{_clip_label(path, i, total)} 探测失败：{exc}") from exc
        infos.append(info)
    if file_order:
        clips = [JoinClip(info.path, info, 0.0, 0.0, duration=info.duration) for info in infos]
        base = infos[0]
        return JoinPlan(clips, [], base.width, base.height, base.fps_float or 25.0,
                        all(info.has_audio for info in infos), has_osd=False)
    indices = {info.path: i for i, info in enumerate(infos, 1)}

    if clock is not None:
        # 单元测试和旧调用可注入完整 anchor 读取函数。
        for i, info in enumerate(infos, 1):
            if on_progress:
                on_progress(
                    f"读取内置时间 {i}/{total}：{os.path.basename(info.path)}")
            anchor = clock(info.path, info.duration)
            if not getattr(anchor, "ok", False):
                raise RuntimeError(
                    f"{_clip_label(info.path, i, total)} 读不到画面内置时间："
                    f"{getattr(anchor, 'message', '')}")
            start = anchor.osd_epoch_at(0.0)
            end = anchor.osd_epoch_at(max(0.0, info.duration))
            clips.append(JoinClip(
                info.path, info, start, max(start, end), duration=info.duration))
    else:
        boundary_reader = boundaries or read_clock_boundaries

        def _one(info: MediaInfo) -> JoinClip:
            start, end, error = boundary_reader(info.path, info.duration)
            if error:
                # 只有首尾读取异常的单条素材才回退完整时钟扫描。
                anchor = read_clock(info.path, info.duration)
                if not getattr(anchor, "ok", False):
                    raise RuntimeError(
                        f"{_clip_label(info.path, indices[info.path], total)} "
                        f"读不到首尾画面时间：{error}；完整扫描：{getattr(anchor, 'message', '')}")
                start = anchor.osd_epoch_at(0.0)
                end = anchor.osd_epoch_at(max(0.0, info.duration))
            return JoinClip(
                info.path, info, start, max(start, end), duration=info.duration)

        workers = max(1, min(int(max_workers), len(infos)))
        if workers == 1:
            for i, info in enumerate(infos, 1):
                clips.append(_one(info))
                if on_progress:
                    on_progress(f"读取首尾内置时间 {i}/{total}")
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(_one, info): info for info in infos}
                done = 0
                for future in as_completed(futures):
                    clips.append(future.result())
                    done += 1
                    if on_progress:
                        on_progress(f"读取首尾内置时间 {done}/{total}")

    clips.sort(key=lambda c: (c.start, c.path))
    if not clips:
        raise RuntimeError("没有可拼接的视频")

    base = clips[0].info
    width, height = base.width, base.height
    fps = base.fps_float or 25.0
    if direct:
        return JoinPlan(clips, [], width, height, fps,
                        all(c.info.has_audio for c in clips))
    cursor: float | None = None
    gaps: list[float] = []
    rounded: list[JoinClip] = []
    frame = 1.0 / fps
    for clip in clips:
        if cursor is not None:
            if clip.start > cursor + frame:
                clip.gap_before = clip.start - cursor
                gaps.append(clip.gap_before)
            elif clip.start < cursor:
                clip.trim = min(clip.duration, cursor - clip.start)
        if clip.usable <= frame:
            continue
        rounded.append(clip)
        cursor = max(cursor or clip.end, clip.end)
    if not rounded:
        raise RuntimeError("按内置时间裁掉重叠后没有可拼接内容")
    with_audio = all(c.info.has_audio for c in rounded)
    return JoinPlan(rounded, gaps, width, height, fps, with_audio)


def _clip_label(path: str, index: int, total: int) -> str:
    folder, name = os.path.split(path)
    return f"镜头「{os.path.basename(folder)}」第 {index}/{total} 个片段「{name}」"


def build_join_cmd(plan: JoinPlan, out_path: str, *, preset: str = "medium",
                   crf: int = 20, threads: int = 0,
                   settings: Settings | None = None,
                   encoder: str = "cpu") -> list[str]:
    args: list[str] = []
    for clip in plan.clips:
        if clip.trim > 1e-6:
            args += ["-ss", f"{clip.trim:.6f}"]
        args += ["-t", f"{clip.usable:.6f}", "-i", clip.path]

    parts: list[str] = []
    labels: list[str] = []
    for i, clip in enumerate(plan.clips):
        if clip.fill_before:
            duration = f"{clip.fill_before:.9f}"
            parts.append(f"color=c=black:s={plan.width}x{plan.height}:"
                         f"r={plan.fps:.6f}:d={duration},setsar=1,format=yuv420p[gap{i}]")
            labels.append(f"[gap{i}]")
            if plan.with_audio:
                parts.append("anullsrc=r=44100:cl=stereo,"
                             f"atrim=duration={duration},"
                             f"aformat=sample_fmts=fltp[gap_a{i}]")
                labels.append(f"[gap_a{i}]")
        parts.append(
            f"[{i}:v:0]setpts=PTS-STARTPTS,fps={plan.fps:.6f},"
            f"scale={plan.width}:{plan.height}:force_original_aspect_ratio=decrease,"
            f"pad={plan.width}:{plan.height}:(ow-iw)/2:(oh-ih)/2,"
            f"setsar=1,format=yuv420p[v{i}]")
        labels.append(f"[v{i}]")
        if plan.with_audio:
            parts.append(
                f"[{i}:a:0]asetpts=PTS-STARTPTS,aresample=44100,"
                f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]")
            labels.append(f"[a{i}]")
    count = sum(1 + bool(clip.fill_before) for clip in plan.clips)
    if plan.with_audio:
        parts.append("".join(labels) + f"concat=n={count}:v=1:a=1[outv][outa]")
        audio_args = ["-map", "[outa]", "-c:a", "aac", "-b:a", "128k"]
    else:
        parts.append("".join(labels) + f"concat=n={count}:v=1:a=0[outv]")
        audio_args = ["-an"]

    codec_settings = settings or Settings(preset=preset, crf=crf)
    args_out = [
        *args, "-filter_complex", ";".join(parts),
        "-map", "[outv]", *encoder_codec_args(encoder, codec_settings),
    ]
    if threads > 0 and encoder == "cpu":
        args_out += ["-threads", str(threads)]
    return [*args_out, "-pix_fmt", "yuv420p", *audio_args,
            "-movflags", "+faststart", out_path]


def _can_stream_copy(plan: JoinPlan, out_path: str) -> bool:
    """仅在容器和视频流参数完全一致、且无需裁头时走快速拼接。"""
    if not plan.clips or not out_path.lower().endswith(".mp4"):
        return False
    if any(c.trim > 1e-6 or c.fill_before for c in plan.clips):
        return False
    first = plan.clips[0].info
    fields = (
        "format_name", "vcodec", "pix_fmt", "width", "height",
        "fps", "time_base", "rotation",
    )
    if any(not hasattr(first, name) for name in fields):
        return False
    expected = (
        first.format_name, first.vcodec, first.pix_fmt, first.width,
        first.height, first.fps, first.time_base, first.rotation,
    )
    for clip in plan.clips[1:]:
        info = clip.info
        if any(not hasattr(info, name) for name in fields):
            return False
        actual = (
            info.format_name, info.vcodec, info.pix_fmt, info.width,
            info.height, info.fps, info.time_base, info.rotation,
        )
        if actual != expected:
            return False
    return True


def _write_concat_list(plan: JoinPlan, path: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("ffconcat version 1.0\n")
        for clip in plan.clips:
            filename = os.path.abspath(clip.path).replace("\\", "/").replace("'", r"'\''")
            f.write(f"file '{filename}'\n")
            f.write(f"duration {clip.usable:.6f}\n")


def build_streamcopy_join_cmd(plan: JoinPlan, list_path: str,
                              out_path: str) -> list[str]:
    """同参数片段只复制视频流，音频统一转 AAC 后封装为最终 MP4。"""
    args = [
        "-f", "concat", "-safe", "0", "-i", list_path,
        "-map", "0:v:0",
    ]
    if plan.with_audio:
        args += ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "128k",
                 "-ar", "44100", "-ac", "2"]
    else:
        args += ["-an"]
    return [*args, "-c:v", "copy", "-movflags", "+faststart", out_path]


def _same_video_params(plan: JoinPlan) -> bool:
    if not plan.clips:
        return False
    first = plan.clips[0].info
    # concat demuxer 能处理时间基/帧率差异，之后由统一 fps 滤镜归一化；
    # 这里只要求解码参数一致，避免把 173 个输入重新塞回超长命令行。
    fields = ("vcodec", "pix_fmt", "width", "height", "rotation")
    if any(not hasattr(first, name) for name in fields):
        return False
    expected = tuple(getattr(first, name) for name in fields)
    return all(
        all(hasattr(clip.info, name) for name in fields)
        and tuple(getattr(clip.info, name) for name in fields) == expected
        for clip in plan.clips[1:])


def _write_concat_cut_list(plan: JoinPlan, path: str) -> None:
    """写带裁头的 concat 清单，避免把上百个输入文件塞进命令行。"""
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("ffconcat version 1.0\n")
        for clip in plan.clips:
            filename = os.path.abspath(clip.path).replace("\\", "/").replace("'", r"'\''")
            f.write(f"file '{filename}'\n")
            if clip.trim > 1e-6:
                f.write(f"inpoint {clip.trim:.6f}\n")
            f.write(f"outpoint {clip.trim + clip.usable:.6f}\n")
            f.write(f"duration {clip.usable:.6f}\n")


def build_concat_reencode_cmd(plan: JoinPlan, list_path: str,
                              out_path: str, *, preset: str = "medium",
                              crf: int = 20, threads: int = 0,
                              settings: Settings | None = None,
                              encoder: str = "cpu") -> list[str]:
    """用 concat demuxer 读取长清单，再做统一规格重编码。"""
    codec_settings = settings or Settings(preset=preset, crf=crf)
    video_filter = (
        "setpts=PTS-STARTPTS,"
        f"fps={plan.fps:.6f},"
        f"scale={plan.width}:{plan.height}:force_original_aspect_ratio=decrease,"
        f"pad={plan.width}:{plan.height}:(ow-iw)/2:(oh-ih)/2,"
        "setsar=1,format=yuv420p"
    )
    args = [
        "-f", "concat", "-safe", "0", "-i", list_path,
        "-map", "0:v:0", "-vf", video_filter,
        *encoder_codec_args(encoder, codec_settings),
        "-fps_mode", "passthrough",
    ]
    if plan.with_audio:
        args += [
            "-map", "0:a:0?", "-af",
            "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo",
            "-c:a", "aac", "-b:a", "128k",
        ]
    else:
        args += ["-an"]
    if threads > 0 and encoder == "cpu":
        args += ["-threads", str(threads)]
    return [*args, "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path]


def join_report_path(path: str) -> str:
    return os.path.splitext(path)[0] + "_拼接记录.csv"


def _private_join_report(path: str, media: str) -> str:
    stat = os.stat(media)
    identity = os.path.normcase(os.path.abspath(path)), stat.st_size, stat.st_mtime_ns
    key = hashlib.sha256(repr(identity).encode("utf-8")).hexdigest()
    return os.path.join(logs_dir(), "合并记录", f"{key}.csv")


def join_set_root(path: str) -> str:
    """识别由合并页生成的分套产物所属根目录。"""
    folder = os.path.dirname(os.path.abspath(path))
    root = os.path.dirname(folder)
    if (os.path.basename(path) == f"{os.path.basename(folder)}_合并.mp4"
            and os.path.isfile(os.path.join(root, ".source-set"))
            and os.path.isfile(join_report_path(path))):
        return os.path.normcase(root)
    return ""


def write_join_report(plan: JoinPlan, out_path: str, *, auto_fill_gaps: bool = False,
                      report_path: str = "") -> str:
    path = report_path or join_report_path(out_path)
    with open(path, "x", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["顺序", "源文件", "画面起点", "画面终点",
                    "源时长(s)", "与前段间隔(s)", "裁掉头部(s)", "实际拼接(s)",
                    "接缝位置(s)", "补黑帧(s)", "接缝处理",
                    "缺口起点(epoch)", "缺口终点(epoch)", "填补方式"])
        offset = 0.0
        for i, c in enumerate(plan.clips, 1):
            w.writerow([
                i, os.path.basename(c.path),
                _clock_text(c.start) if plan.has_osd else "",
                _clock_text(c.end) if plan.has_osd else "",
                f"{c.duration:.3f}", f"{c.gap_before:.3f}",
                f"{c.trim:.3f}", f"{c.usable:.3f}",
                f"{offset:.6f}", f"{c.fill_before:.6f}",
                "已确认缺画面" if c.fill_before else ("待核对" if c.gap_before else ""),
                f"{c.start - c.gap_before:.6f}" if c.gap_before else "",
                f"{c.start:.6f}" if c.gap_before else "",
                "自动补空白" if c.fill_before and auto_fill_gaps else "",
            ])
            offset += c.usable + c.fill_before
    return path


def read_join_gaps(path: str) -> list[dict]:
    """读取合并记录里的接缝位置，供轨道展示以及避开已补画面。"""
    result = []
    try:
        report = join_report_path(path)
        if not os.path.isfile(report):
            report = _private_join_report(path, path)
        with open(report, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                kind = row.get("接缝处理")
                if kind not in ("待核对", "已确认缺画面"):
                    continue
                try:
                    start = float(row["接缝位置(s)"])
                    span = float(row["补黑帧(s)"])
                    gap = float(row["与前段间隔(s)"])
                    wall_start = float(row["缺口起点(epoch)"])
                    wall_end = float(row["缺口终点(epoch)"])
                except (KeyError, ValueError, TypeError):
                    continue
                if not all(math.isfinite(x) and x >= 0 for x in (
                        start, span, gap, wall_start, wall_end)):
                    continue
                result.append({"start": start, "end": start + span, "join_gap": True,
                               "filled": kind == "已确认缺画面" and span > 0,
                               "wall_start": wall_start, "wall_end": wall_end,
                               "reason": f"{row.get('填补方式') or kind}｜片段「{row.get('源文件', '')}」前"
                                         f"画面时间间隔 {gap:.2f} 秒\n"
                                         f"{_clock_text(wall_start)} → {_clock_text(wall_end)}"
                                         + (f"，已补黑帧 {span:.2f} 秒" if span else "，未补画面")})
    except (OSError, UnicodeError, csv.Error):
        return []
    return result


def overlaps_filled_gap(gaps: list[dict], start: float, end: float,
                        wall_range: tuple[float, float] | None = None) -> bool:
    """判断切段范围是否会碰到已确认的补黑帧区间。"""
    return any(
        gap["filled"] and (
            (start < gap["end"] - 1e-6 and end > gap["start"] + 1e-6)
            or (wall_range is not None
                and wall_range[0] < gap["wall_end"] - 1e-6
                and wall_range[1] > gap["wall_start"] + 1e-6))
        for gap in gaps)


def _check_join_duration(path: str, plan: JoinPlan) -> None:
    duration = probe_media(path).duration
    if (not math.isfinite(duration) or duration <= 0
            or abs(duration - plan.duration) > max(0.2, 2.0 / plan.fps)):
        raise RuntimeError(
            f"拼接输出时长 {duration:.3f}s 与计划 {plan.duration:.3f}s 偏差过大")


def run_join(paths: list[str], out_path: str,
             on_progress: Callable[[str], None] | None = None,
             on_ffmpeg_progress: Callable[[float], None] | None = None,
             log_path: str | None = None, *, preset: str = "medium",
             crf: int = 20, threads: int = 0,
             settings: Settings | None = None,
             cancel: threading.Event | None = None,
             confirm_gap: Callable[[JoinClip], bool] | None = None,
             direct: bool = False, auto_fill_gaps: bool = False, file_order: bool = False,
             encoder: str | None = None, private_report: bool = False) -> dict:
    output_key = os.path.normcase(os.path.abspath(out_path))
    if any(os.path.normcase(os.path.abspath(p)) == output_key for p in paths):
        raise RuntimeError("输出文件不能覆盖任何一个输入视频，请换一个文件名")
    if os.path.lexists(out_path) or os.path.lexists(join_report_path(out_path)):
        raise RuntimeError(f"已有同名合并结果或记录，请更换输出目录：{out_path}")
    plan = plan_join(paths, on_progress=on_progress, direct=direct, file_order=file_order)
    for clip in plan.clips:
        if clip.gap_before <= 0:
            continue
        if on_progress and not auto_fill_gaps:
            on_progress(f"接缝待核对：{os.path.basename(clip.path)} 前 "
                        f"{clip.gap_before:.2f}s")
        if auto_fill_gaps or (confirm_gap is not None and confirm_gap(clip)):
            clip.fill_before = max(1, round(clip.gap_before * plan.fps)) / plan.fps
            if auto_fill_gaps and on_progress:
                on_progress(f"自动补空白：{os.path.basename(clip.path)} 前 {clip.fill_before:.2f}s")
        if cancel is not None and cancel.is_set():
            raise RuntimeError("已取消合并")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    fd, part = tempfile.mkstemp(prefix=".join_video_", suffix=".part.mp4",
                                dir=os.path.dirname(os.path.abspath(out_path)))
    os.close(fd)
    if on_progress:
        on_progress(f"开始拼接：{len(plan.clips)} 段，预计 {plan.duration:.1f}s")
    rc, err = -1, ""
    mode = "copy" if _can_stream_copy(plan, out_path) else "encode"
    encoder_used = "copy"
    list_path = ""
    if mode == "copy":
        fd, list_path = tempfile.mkstemp(
            prefix=".join_", suffix=".ffconcat",
            dir=os.path.dirname(os.path.abspath(out_path)) or ".")
        os.close(fd)
        _write_concat_list(plan, list_path)
        if on_progress:
            on_progress("视频流参数一致，使用快速复制拼接")
        rc, err = run_ffmpeg(
            build_streamcopy_join_cmd(plan, list_path, part),
            on_progress=on_ffmpeg_progress,
            cancel=cancel,
            log_path=log_path,
            hard_timeout=max(1800.0, plan.duration * 20.0),
            io_paths=tuple(paths) + (out_path,),
            tag=os.path.basename(out_path),
        )
        if rc == 0 and os.path.isfile(part) and os.path.getsize(part) > 0:
            try:
                _check_join_duration(part, plan)
            except Exception as exc:  # noqa: BLE001
                if on_progress:
                    on_progress(f"快速复制校验失败（{exc}），自动回退重编码")
                try:
                    os.remove(part)
                except OSError:
                    pass
                mode = "encode"
        else:
            if on_progress:
                on_progress("快速复制拼接失败，自动回退重编码")
            try:
                if os.path.exists(part):
                    os.remove(part)
            except OSError:
                pass
            mode = "encode"
    if mode == "encode":
        codec_settings = settings or Settings(preset=preset, crf=crf)
        configured = encoder or codec_settings.hardware_encoder or "cpu"
        if encoder == "auto":
            if on_progress and not codec_settings.auto_encoder_choice:
                on_progress("自动编码器首次本机测速中…")
            benchmark_auto_encoder(codec_settings, paths[0])
        candidates = encoder_candidates(codec_settings, configured=configured)
        for candidate in candidates:
            if cancel is not None and cancel.is_set():
                rc, err = -2, "用户取消"
                break
            if on_progress:
                on_progress(f"合并重编码：{candidate}")
            if _same_video_params(plan) and not any(c.fill_before for c in plan.clips):
                fd, cut_list = tempfile.mkstemp(
                    prefix=".join_cut_", suffix=".ffconcat",
                    dir=os.path.dirname(os.path.abspath(out_path)) or ".")
                os.close(fd)
                _write_concat_cut_list(plan, cut_list)
                try:
                    rc, err = run_ffmpeg(
                        build_concat_reencode_cmd(
                            plan, cut_list, part, preset=preset, crf=crf,
                            threads=threads, settings=codec_settings,
                            encoder=candidate),
                        on_progress=on_ffmpeg_progress,
                        cancel=cancel,
                        log_path=log_path,
                        hard_timeout=max(1800.0, plan.duration * 20.0),
                        kind="encode" if candidate == "cpu" else "gpu",
                        io_paths=tuple(paths) + (out_path,),
                        tag=os.path.basename(out_path),
                    )
                finally:
                    try:
                        os.remove(cut_list)
                    except OSError:
                        pass
            else:
                rc, err = run_ffmpeg(
                    build_join_cmd(
                        plan, part, preset=preset, crf=crf, threads=threads,
                        settings=codec_settings, encoder=candidate),
                    on_progress=on_ffmpeg_progress,
                    cancel=cancel,
                    log_path=log_path,
                    hard_timeout=max(1800.0, plan.duration * 20.0),
                    kind="encode" if candidate == "cpu" else "gpu",
                    io_paths=tuple(paths) + (out_path,),
                    tag=os.path.basename(out_path),
                )
            if rc == 0 and os.path.isfile(part) and os.path.getsize(part) > 0:
                encoder_used = candidate
                break
            if rc == -2:
                break
            if candidate != "cpu":
                if on_progress:
                    on_progress(f"{candidate} 失败，自动回退 CPU")
                if (configured == "auto"
                        and codec_settings.auto_encoder_choice == candidate):
                    codec_settings.auto_encoder_choice = ""
                    save_settings(codec_settings)
    if list_path:
        try:
            os.remove(list_path)
        except OSError:
            pass
    if rc != 0 or not os.path.isfile(part) or os.path.getsize(part) <= 0:
        tail = " | ".join(err.strip().splitlines()[-4:])
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
        raise RuntimeError(f"拼接失败（退出码 {rc}）：{tail}")
    report = ""
    try:
        if mode != "copy":
            _check_join_duration(part, plan)
        report_path = _private_join_report(out_path, part) if private_report else ""
        if report_path:
            os.makedirs(os.path.dirname(report_path), exist_ok=True)
        report = write_join_report(plan, out_path, auto_fill_gaps=auto_fill_gaps,
                                   report_path=report_path)
        if os.name == "nt":
            os.rename(part, out_path)
        else:
            os.link(part, out_path)
    except Exception:
        if report:
            os.unlink(report)
        raise
    finally:
        if os.path.isfile(part):
            os.unlink(part)
    return {
        "output": out_path,
        "report": report,
        "clips": len(plan.clips),
        "gaps": plan.gaps,
        "duration": plan.duration,
        "with_audio": plan.with_audio,
        "mode": mode,
        "encoder": encoder_used,
    }


def _clock_text(epoch: float) -> str:
    import datetime as dt
    try:
        return dt.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return ""
