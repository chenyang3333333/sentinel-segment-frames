"""合并拼接：固定按文件名编号顺序，并统一到项目帧率。

不补黑帧、不读画面内置时间排序。没有指定项目帧率且片段参数一致时可无损
流复制；指定项目帧率时必须统一 CFR 编码，参数不一致时直接报错。
"""
from __future__ import annotations

import csv
import datetime
import hashlib
import math
import os
import re
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from typing import Callable

from .clock import read_clock, read_clock_boundaries
from .config import Settings, save_settings
from .ffmpeg_bin import run_ffmpeg
from .paths import logs_dir
from .probe import MediaInfo, probe_media
from .segmenter import (benchmark_auto_encoder, clear_encoder_failure,
                        encoder_candidates, encoder_codec_args,
                        mark_encoder_failed, selected_encoder)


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
    """文件名没有完整日期时间时的自然编号兜底顺序。

    例如 LOW_20261209_151544_F 排在 LOW_20261209_151625_F 之前。
    """
    name = os.path.basename(path).casefold()
    parts = tuple((0, part) if i % 2 == 0 else (1, int(part))
                  for i, part in enumerate(re.split(r"(\d+)", name)))
    return parts, os.stat(path).st_mtime_ns, os.path.normcase(path)


_FILE_STAMP_RE = re.compile(r"(?<!\d)(20\d{6})[_-](\d{6})(?!\d)")
_FILE_ORDER_CONFLICT_SECONDS = 2.0


def _embedded_stamp(path: str) -> tuple[int, int, int, int, int, int] | None:
    match = _FILE_STAMP_RE.search(os.path.basename(path))
    if not match:
        return None
    raw = match.group(1) + match.group(2)
    try:
        return (int(raw[0:4]), int(raw[4:6]), int(raw[6:8]),
                int(raw[8:10]), int(raw[10:12]), int(raw[12:14]))
    except ValueError:
        return None


def _mtime_order_key(path: str) -> tuple:
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        mtime = 0
    return mtime, os.path.normcase(path)


def _resolve_file_order(
    paths: list[str], *, probe: Callable[[str], MediaInfo],
    boundaries: Callable[[str, float], tuple[float, float, str]],
    max_workers: int, on_progress: Callable[[str], None] | None,
) -> list[str]:
    """完整文件名时间优先；mtime 一致时无需 OSD，冲突时并行读首尾帧校正。"""
    stamps = {path: _embedded_stamp(path) for path in paths}
    complete = bool(paths) and all(stamp is not None for stamp in stamps.values())
    if not complete:
        if on_progress:
            on_progress("文件名没有完整日期时间，按自然编号排序")
        return sorted(paths, key=_file_order_key)

    by_stamp = sorted(paths, key=lambda path: (
        stamps[path], _file_order_key(path)))
    by_mtime = sorted(paths, key=_mtime_order_key)
    mtime_stamp_seq = [datetime.datetime(*stamps[path]).timestamp()
                       for path in by_mtime]
    consistent = True
    highest = mtime_stamp_seq[0] if mtime_stamp_seq else 0.0
    for stamp in mtime_stamp_seq[1:]:
        # 文件保存、复制会产生一两秒的时间抖动；只有明显逆序才说明冲突。
        if highest - stamp > _FILE_ORDER_CONFLICT_SECONDS:
            consistent = False
            break
        highest = max(highest, stamp)
    if consistent:
        if on_progress:
            on_progress("文件顺序：文件名完整时间（修改时间顺序一致）")
        return by_stamp

    if on_progress:
        on_progress(f"文件名时间与修改时间冲突，并行读取 {len(paths)} 段首尾内置时间…")
    workers = max(1, min(8, int(max_workers), len(paths)))

    def _one(path: str):
        info = probe(path)
        start, end_time, error = boundaries(path, info.duration)
        return path, start, end_time, error

    resolved: dict[str, tuple[float, float]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_one, path): path for path in paths}
        done = 0
        for future in as_completed(futures):
            try:
                path, start, end_time, error = future.result()
            except Exception:  # noqa: BLE001
                path, start, end_time, error = "", 0.0, 0.0, True
            if not error and start > 0 and end_time >= start:
                resolved[path] = (start, end_time)
            done += 1
            if on_progress:
                on_progress(f"排序读取首尾内置时间 {done}/{len(paths)}")

    if len(resolved) == len(paths):
        if on_progress:
            on_progress("文件顺序：已按首帧内置时间校正")
        return sorted(paths, key=lambda path: (
            resolved[path][0], _file_order_key(path)))

    if resolved:
        if on_progress:
            on_progress("部分片段内置时间不可读，其余按文件名时间兜底")
        return sorted(paths, key=lambda path: (
            resolved[path][0] if path in resolved
            else datetime.datetime(*stamps[path]).timestamp(),
            stamps[path], _file_order_key(path)))

    if on_progress:
        on_progress("内置时间不可读，回退到文件名完整时间")
    return by_stamp


def plan_join(paths: list[str], on_progress: Callable[[str], None] | None = None,
              probe: Callable[[str], MediaInfo] = probe_media,
              clock: Callable | None = None,
              boundaries: Callable | None = None,
              max_workers: int = 4, *, direct: bool = False,
              file_order: bool = False,
              project_fps: float | None = None) -> JoinPlan:
    """按来源排序，按所选方式拼接或处理接缝。"""
    if not paths:
        raise RuntimeError("没有可拼接的视频")
    if project_fps is not None and (
            not math.isfinite(float(project_fps)) or float(project_fps) <= 0):
        raise RuntimeError("项目帧率必须大于 0")
    if file_order:
        paths = _resolve_file_order(
            list(paths), probe=probe, boundaries=boundaries or read_clock_boundaries,
            max_workers=max_workers, on_progress=on_progress)
    clips: list[JoinClip] = []
    total = max(1, len(paths))
    infos: list[MediaInfo] = []
    probe_workers = max(1, min(int(max_workers), len(paths)))
    if probe_workers <= 1:
        for i, path in enumerate(paths, 1):
            if on_progress:
                on_progress(f"读取视频信息 {i}/{total}：{os.path.basename(path)}")
            try:
                info = probe(path)
            except Exception as exc:
                raise RuntimeError(f"{_clip_label(path, i, total)} 探测失败：{exc}") from exc
            infos.append(info)
    else:
        if on_progress:
            on_progress(f"并行读取视频信息：{len(paths)} 段，{probe_workers} 路")
        by_path: dict[str, MediaInfo] = {}

        def _probe_one(path: str) -> tuple[str, MediaInfo]:
            return path, probe(path)

        with ThreadPoolExecutor(max_workers=probe_workers) as pool:
            futures = {pool.submit(_probe_one, path): (index, path)
                       for index, path in enumerate(paths, 1)}
            done = 0
            for future in as_completed(futures):
                index, path = futures[future]
                try:
                    resolved, info = future.result()
                except Exception as exc:
                    raise RuntimeError(
                        f"{_clip_label(path, index, total)} 探测失败：{exc}") from exc
                by_path[resolved] = info
                done += 1
                if on_progress:
                    on_progress(f"读取视频信息 {done}/{total}：{os.path.basename(resolved)}")
        infos = [by_path[path] for path in paths]
    if file_order:
        clips = [JoinClip(info.path, info, 0.0, 0.0, duration=info.duration) for info in infos]
        base = infos[0]
        fps = float(project_fps) if project_fps else (base.fps_float or 25.0)
        return JoinPlan(clips, [], base.width, base.height, fps,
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
    fps = float(project_fps) if project_fps else (base.fps_float or 25.0)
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


def _stream_copy_blocker(plan: JoinPlan, out_path: str) -> str:
    """返回无法无损直拼的原因；空串表示可以做纯复制的首尾相接。"""
    if not plan.clips:
        return "没有可拼接的视频"
    if not out_path.lower().endswith(".mp4"):
        return "无损拼接只支持输出 mp4 容器"
    if any(c.trim > 1e-6 for c in plan.clips):
        return "片段之间存在时间重叠，需要裁头，无法无损拼接"
    if any(c.fill_before for c in plan.clips):
        return "片段之间存在接缝缺口，补黑需要重编码，无法无损拼接"
    first = plan.clips[0].info
    # concat demuxer 会按每段实际包时间戳重新排列时间轴，因此帧率字段不同
    # 仍可安全地只复制码流；不能放宽编码、分辨率、像素格式和时间基等解码参数。
    fields = ("format_name", "vcodec", "pix_fmt", "width", "height",
              "time_base", "rotation")
    labels = {"vcodec": "视频编码", "pix_fmt": "像素格式", "width": "画面宽度",
              "height": "画面高度", "fps": "帧率", "time_base": "时间基",
              "rotation": "旋转", "format_name": "封装", "acodec": "音频编码"}
    for clip in plan.clips:
        info = clip.info
        if any(not hasattr(info, name) for name in fields):
            return f"缺少「{os.path.basename(clip.path)}」的视频参数，无法无损拼接"
        for name in fields:
            if getattr(info, name) != getattr(first, name):
                return (f"各片段{labels.get(name, name)}不一致，无法无损拼接："
                        f"「{os.path.basename(clip.path)}」与首段不同")
    if plan.with_audio:
        for clip in plan.clips[1:]:
            if getattr(clip.info, "acodec", "") != getattr(first, "acodec", ""):
                return (f"各片段音频编码不一致，无法无损拼接："
                        f"「{os.path.basename(clip.path)}」与首段不同")
    return ""


def _can_stream_copy(plan: JoinPlan, out_path: str) -> bool:
    """能否无损直拼（视频、音频都只做复制）。"""
    return not _stream_copy_blocker(plan, out_path)


def _write_concat_list(plan: JoinPlan, path: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("ffconcat version 1.0\n")
        for clip in plan.clips:
            filename = os.path.abspath(clip.path).replace("\\", "/").replace("'", r"'\''")
            f.write(f"file '{filename}'\n")
            f.write(f"duration {clip.usable:.6f}\n")


def build_streamcopy_join_cmd(plan: JoinPlan, list_path: str,
                              out_path: str) -> list[str]:
    """同参数片段只复制视频流和音频流，不改动任何画面/声音数据。"""
    args = [
        "-f", "concat", "-safe", "0", "-i", list_path,
        "-map", "0:v:0",
    ]
    if plan.with_audio:
        args += ["-map", "0:a:0?", "-c:a", "copy"]
    else:
        args += ["-an"]
    # 本地交付不需要把 moov 再搬到文件头：faststart 会在大文件完成后额外读写
    # 一整遍，纯复制合并的耗时会接近翻倍。
    return [*args, "-c:v", "copy", out_path]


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
    return [*args, "-pix_fmt", "yuv420p", out_path]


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
             on_process: Callable[[int], None] | None = None,
             log_path: str | None = None, *, preset: str = "medium",
             crf: int = 20, threads: int = 0,
             settings: Settings | None = None,
             cancel: threading.Event | None = None,
             confirm_gap: Callable[[JoinClip], bool] | None = None,
             direct: bool = False, auto_fill_gaps: bool = False, file_order: bool = False,
             encoder: str | None = None, private_report: bool = False,
             project_fps: float | None = None,
             probe: Callable[[str], MediaInfo] | None = None,
             volume_cap: int | None = None) -> dict:
    output_key = os.path.normcase(os.path.abspath(out_path))
    if any(os.path.normcase(os.path.abspath(p)) == output_key for p in paths):
        raise RuntimeError("输出文件不能覆盖任何一个输入视频，请换一个文件名")
    if os.path.lexists(out_path) or os.path.lexists(join_report_path(out_path)):
        raise RuntimeError(f"已有同名合并结果或记录，请更换输出目录：{out_path}")
    plan = plan_join(paths, on_progress=on_progress,
                     probe=probe or probe_media, direct=direct,
                     file_order=file_order, project_fps=project_fps)
    if project_fps:
        plan.fps = float(project_fps)
    if cancel is not None and cancel.is_set():
        raise RuntimeError("已取消合并")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    # 合并优先无损复制；只有帧率不一致时才统一帧率并重编码。
    blocker = _stream_copy_blocker(plan, out_path)
    first_fps = float(getattr(plan.clips[0].info, "fps_float", 0.0) or 0.0)
    target_fps = float(project_fps or plan.fps or first_fps)
    mixed_timing = any(
        abs(float(getattr(clip.info, "fps_float", 0.0) or 0.0) - target_fps) > 0.01
        for clip in plan.clips)
    if blocker and not (mixed_timing and "帧率不一致" in blocker):
        raise RuntimeError(blocker)
    fd, part = tempfile.mkstemp(prefix=".join_video_", suffix=".part.mp4",
                                dir=os.path.dirname(os.path.abspath(out_path)))
    os.close(fd)
    if on_progress:
        on_progress(
            f"预计 {plan.duration:.1f}s｜{len(plan.clips)} 段，"
            f"开始{'统一帧率重编码' if mixed_timing else '无损拼接'}")
    rc, err = -1, ""
    mode = "encode" if mixed_timing else "copy"
    encoder_used = "" if mixed_timing else "copy"
    fd, list_path = tempfile.mkstemp(
        prefix=".join_", suffix=".ffconcat",
        dir=os.path.dirname(os.path.abspath(out_path)) or ".")
    os.close(fd)
    if mixed_timing:
        _write_concat_cut_list(plan, list_path)
    else:
        _write_concat_list(plan, list_path)
    if mixed_timing:
        # 所有方向共用首段的项目帧率。fps 滤镜只在这里统一时间轴，输出仍是
        # 一次完整编码，不会先生成大量临时片再二次复制。
        if on_progress:
            on_progress(
                f"预计 {plan.duration:.1f}s｜检测到混合帧率，统一为 "
                f"{plan.fps:.3f} fps 后合成：{len(plan.clips)} 段")
        configured = encoder or selected_encoder(settings or Settings())
        chosen_settings = settings or Settings()
        for candidate in encoder_candidates(chosen_settings, configured=configured):
            if cancel is not None and cancel.is_set():
                rc = -2
                break
            if os.path.exists(part):
                try:
                    os.remove(part)
                except OSError:
                    pass
            candidate_settings = replace(chosen_settings, hardware_encoder=candidate)
            rc, err = run_ffmpeg(
                build_concat_reencode_cmd(
                    plan, list_path, part, preset=preset, crf=crf,
                    threads=threads, settings=candidate_settings,
                    encoder=candidate),
                on_progress=on_ffmpeg_progress,
                on_process=on_process,
                cancel=cancel,
                log_path=log_path,
                hard_timeout=max(1800.0, plan.duration * 20.0),
                io_paths=tuple(paths) + (out_path,),
                volume_cap=volume_cap,
                tag=os.path.basename(out_path),
                kind="encode" if candidate == "cpu" else "gpu",
            )
            if rc == -2 or (cancel is not None and cancel.is_set()):
                rc = -2
                break
            if (rc == 0 and os.path.isfile(part)
                    and os.path.getsize(part) > 0):
                clear_encoder_failure(candidate)
                encoder_used = candidate
                break
            if candidate != "cpu":
                err += f"\n硬件编码 {candidate} 失败，回退 CPU"
                mark_encoder_failed(chosen_settings, candidate)
    else:
        rc, err = run_ffmpeg(
            build_streamcopy_join_cmd(plan, list_path, part),
            on_progress=on_ffmpeg_progress,
            on_process=on_process,
            cancel=cancel,
            log_path=log_path,
            hard_timeout=max(1800.0, plan.duration * 20.0),
            io_paths=tuple(paths) + (out_path,),
            volume_cap=volume_cap,
            tag=os.path.basename(out_path),
        )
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
        if rc == -2 or (cancel is not None and cancel.is_set()):
            raise RuntimeError("已取消合并")
        raise RuntimeError(f"拼接失败（退出码 {rc}）：{tail}")
    report = ""
    try:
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
