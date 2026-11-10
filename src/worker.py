"""后台任务线程：探测 → 规划 → 切段 → 抽帧 → 校验 → 写清单。"""
from __future__ import annotations

import csv
import os
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, replace

from PyQt6.QtCore import QThread, pyqtSignal

from . import sampling
from .config import Settings, params_fingerprint, sampling_arg
from .clock import clock_ranges_to_pts, clock_stamp, find_pts_for_epoch, read_clock
from .extractor import extract_segment
from .manifest import (DIR_FRAMES, DIR_IMAGE, DIR_LOGS, DIR_SEGMENTS, DIR_VIDEO,
                       RunState, SegmentRow, build_frame_prefix, build_plan_id,
                       build_seg_name, camera_short, camera_tag, clean_component,
                       frame_index_name, load_payload, make_batch_dir,
                       rows_from_payload, segments_from_payload, update_frames,
                       update_row_from_file, write_manifest)
from .paths import logs_dir  # noqa: F401  (保留给日志路径扩展)
from .planner import (PlanStats, Segment, parse_ranges, plan, plan_ranges,
                      resolve_targets)
from .preflight import PreflightError, check_writable, free_gb
from .probe import keyframe_stats, list_keyframes, probe_media, verify_segment
from .quality import pct_to_qv
from .segmenter import container_for, run_segment, tail_error
from .timecode import format_clock, parse_clock_ranges


def _is_disk_full(text: str) -> bool:
    """识别 ffmpeg / 系统的「磁盘写满」错误，给出人话提示。"""
    low = (text or "").lower()
    return ("no space left" in low or "errno 28" in low or "winerror 112" in low
            or "not enough space" in low or "磁盘空间不足" in (text or ""))


class JobWorker(QThread):
    log_signal = pyqtSignal(str, str)            # level, message
    file_started = pyqtSignal(int, str)          # row, path
    probe_done = pyqtSignal(int, dict)           # row, info
    plan_ready = pyqtSignal(int, list, dict)     # row, segments, stats
    seg_started = pyqtSignal(int, int, str)      # row, seg_idx, name
    seg_done = pyqtSignal(int, int, dict)        # row, seg_idx, row_dict
    frames_done = pyqtSignal(int, int, list)     # row, seg_idx, [paths]
    file_done = pyqtSignal(int, bool, str)       # row, ok, message
    overall = pyqtSignal(int, int, float)        # 已完成文件, 总文件, 当前文件进度 0..1
    finished_all = pyqtSignal(bool, str)

    def __init__(self, files: list[str], settings: Settings, output_root: str,
                 task: str = "both", batch_dir: str = "", master: str = "",
                 parent=None, jobs: list[dict] | None = None,
                 job_dirs: list[str] | None = None):
        super().__init__(parent)
        self.files = list(files)
        self.settings = settings
        self.output_root = output_root
        self.task = task                          # segment | frames | both
        self.batch_dir = batch_dir                # 本次运行的批次目录，空则 run 里新建
        self.master = master or ""                # 没有 jobs 时的主镜头（兼容旧调用）
        self.jobs = list(jobs or [])              # [{ranges, master, label}, ...]
        self.job_dirs = list(job_dirs or [])      # 指定任务目录（只抽帧时复用已有目录）
        self._master: dict | None = None          # 当前任务主镜头算出的切分基准
        self._job_dir = ""                        # 当前任务的输出目录
        self._job_meta = {"idx": 1, "label": "", "master": ""}   # 当前任务（映射记录用）
        self._map_rows: list[dict] = []           # 内置时间 ↔ 本镜头 PTS 的映射记录
        self._tags: dict[str, str] = {}           # 镜头目录名 → 源文件路径（重名时加后缀）
        self._task_name = ""                       # 当前任务主文件夹名（= 任务名称）
        self._cam_name = ""                        # 当前镜头文件夹名（任务名_镜头）
        self._used_task_dirs: set[str] = set()     # 本批次已占用的任务目录（防重名互覆）
        self._cancel = threading.Event()
        self._pause = threading.Event()
        self._pause.set()                        # set 表示允许继续
        self._lock = threading.Lock()
        self.current_proc = None
        self.rescued_total = 0                   # 兜底取到的张数（全批次）
        self.failed_frames = 0                   # 三层重试 + 兜底后仍失败的张数

    # ---------- 控制 ----------
    def pause(self) -> None:
        self._pause.clear()
        self.log_signal.emit("info", "已暂停：当前段结束后不再启动新段")

    def resume(self) -> None:
        self._pause.set()
        self.log_signal.emit("info", "已继续")

    def cancel(self) -> None:
        self._cancel.set()
        self._pause.set()
        self.log_signal.emit("warn", "正在停止，等待当前 ffmpeg 退出…")

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def _wait_if_paused(self) -> bool:
        while not self._pause.wait(timeout=0.2):
            if self._cancel.is_set():
                return False
        return not self._cancel.is_set()

    # ---------- 主流程 ----------
    def run(self) -> None:  # noqa: C901
        ok_count, fail_count = 0, 0
        try:
            if not self.batch_dir:
                self.batch_dir = make_batch_dir(self.output_root)
            # 先确认输出目录真能写，别跑了一半才发现是只读盘
            try:
                check_writable(self.batch_dir, "批次输出目录")
            except PreflightError as exc:
                self.log_signal.emit("error", str(exc))
                self.finished_all.emit(False, str(exc))
                return
            free = free_gb(self.batch_dir)
            if 0 <= free < 2.0:
                msg = (f"输出盘空间不足：当前只剩 {free:.1f}GB。切段与抽帧图都要写在"
                       f"「{self.batch_dir}」，请把输出目录换到空间充足的磁盘（如 E:\\输出）后重试")
                self.log_signal.emit("error", msg)
                self.finished_all.emit(False, msg)
                return
            jobs = self.jobs or [{"ranges": "", "master": self.master, "label": ""}]
            total = max(1, len(jobs) * len(self.files))
            done = 0
            for ji, job in enumerate(jobs, 1):
                if self.cancelled:
                    break
                # 每条任务都重新定基准：主镜头和时间段都可能换成另一组
                self._master = None
                self._tags.clear()
                master = job.get("master") or ""
                ranges_text = job.get("ranges") or ""
                label = job.get("label") or self._range_label(ranges_text)
                no = int(job.get("no") or ji)
                jname = (job.get("name") or "").strip()
                self._job_dir = (self.job_dirs[ji - 1] if ji - 1 < len(self.job_dirs)
                                 and self.job_dirs[ji - 1]
                                 else self._task_dir(no, jname, label))
                if not self._task_name:
                    # 复用已有任务目录（只抽帧）：拿目录名当任务名
                    self._task_name = os.path.basename(
                        os.path.normpath(self._job_dir)) or f"任务{no:02d}"
                os.makedirs(self._job_dir, exist_ok=True)
                check_writable(self._job_dir, f"任务 {no:02d} 目录")
                self._job_meta = {
                    "idx": no, "no": no, "name": self._task_name or jname, "label": label,
                    "master": camera_tag(master) if master else "自动",
                }
                self.log_signal.emit(
                    "info", f"任务 {no:02d}/{len(jobs)}" + (f"「{jname}」" if jname else "")
                            + f"：{label or '按设置'}"
                            f"｜主镜头 {camera_tag(master) if master else '自动（各镜头各读自己的画面时间）'}"
                            f"｜输出 {os.path.basename(self._job_dir)}")

                order = list(enumerate(self.files))
                if master:
                    if any(os.path.normcase(p) == os.path.normcase(master)
                           for p in self.files):
                        # 主镜头先跑：它定下内置时间，其余镜头照着对齐
                        order.sort(key=lambda t: 0 if os.path.normcase(t[1])
                                   == os.path.normcase(master) else 1)
                        self.log_signal.emit(
                            "info", f"本次以 {camera_tag(master)} 为主镜头："
                                    f"它定下画面内置时间，其余镜头各自按自己的内置时间对齐切分")
                    else:
                        self.log_signal.emit(
                            "warn", "选定的主镜头不在本次队列里，改按各镜头自己的画面时间切分")
                        master = ""
                for row, path in order:
                    if self.cancelled:
                        break
                    self.overall.emit(done, total, 0.0)
                    try:
                        self._process_file(row, path, job_dir=self._job_dir,
                                           ranges_text=ranges_text, master=master)
                        ok_count += 1
                    except Exception as exc:  # noqa: BLE001
                        fail_count += 1
                        msg = str(exc)
                        if _is_disk_full(msg) and "磁盘" not in msg:
                            msg = f"磁盘已满，写入失败：{msg}。请更换输出目录或清理磁盘后重跑"
                        self.log_signal.emit("error", f"{os.path.basename(path)}：{msg}")
                        if not _is_disk_full(msg):
                            self.log_signal.emit("error", traceback.format_exc(limit=3))
                        self.file_done.emit(row, False, msg)
                    done += 1
                    self.overall.emit(done, total, 1.0)
            self._write_mapping()
            msg = f"完成 {ok_count} 个文件" + (f"，失败 {fail_count} 个" if fail_count else "")
            if len(jobs) > 1:
                msg += f"（{len(jobs)} 个任务）"
            if self.rescued_total or self.failed_frames:
                parts = []
                if self.rescued_total:
                    parts.append(f"{self.rescued_total} 张是兜底取到的"
                                 f"（邻近帧或段文件，见各段 _index.csv 备注列）")
                if self.failed_frames:
                    parts.append(f"{self.failed_frames} 张重试后仍失败（见 _failures.csv）")
                tip = "抽帧提示：" + "，".join(parts)
                self.log_signal.emit("error" if self.failed_frames else "warn", tip)
                msg += "｜" + tip
            self.finished_all.emit(fail_count == 0, msg)
        except Exception as exc:  # noqa: BLE001
            self.finished_all.emit(False, f"任务异常：{exc}")
            self.log_signal.emit("error", traceback.format_exc())

    # ---------- 任务目录 / 映射记录 ----------
    def _range_label(self, text: str) -> str:
        """把时间段文本变成显示用的内置时间标签，如 18:03:30 → 18:03:40。"""
        try:
            pairs = parse_clock_ranges(text)
        except ValueError:
            return ""
        if not pairs:
            return ""
        head = f"{format_clock(round(pairs[0][0]))} → {format_clock(round(pairs[0][1]))}"
        return head + (f" 等 {len(pairs)} 段" if len(pairs) > 1 else "")

    def _task_dir(self, no: int, name: str, label: str) -> str:
        """批次下的任务主文件夹：直接用任务名称（如「_地上停车场_晴天」）。

        没填名称才退回「任务01_18-03-30__18-03-40」；同一批次里重名自动加 _2，
        免得两条任务写进同一个目录。
        """
        base = clean_component(name, 40)
        if not base:
            fallback = clean_component(
                (label or "").replace("→", "__").replace(" ", ""), 34)
            base = f"任务{no:02d}" + (f"_{fallback}" if fallback else "")
        stem, k = base, 2
        while os.path.normcase(os.path.join(self.batch_dir, stem)) in self._used_task_dirs:
            stem = f"{base}_{k}"
            k += 1
        self._used_task_dirs.add(os.path.normcase(os.path.join(self.batch_dir, stem)))
        self._task_name = stem            # 镜头目录、段文件名、图片名都跟着它
        path = os.path.join(self.batch_dir, stem)
        os.makedirs(path, exist_ok=True)
        return path

    def _write_mapping(self) -> None:
        """把本次所有任务的内置时间 → 本镜头 PTS 映射写成表格，放在批次根目录。"""
        if not self._map_rows:
            return
        try:
            from .report import write_mapping_report

            files = write_mapping_report(self.batch_dir, self._map_rows)
            if files:
                self.log_signal.emit("ok", f"映射记录：{os.path.basename(files[0])}")
        except Exception as exc:  # noqa: BLE001
            self.log_signal.emit("warn", f"映射记录写入失败：{exc}")

    # ---------- 输出目录 ----------
    def _camera_dir(self, path: str, job_dir: str) -> str:
        """任务目录下的镜头文件夹：<任务名>_<镜头>（左/右/前/后，跟文件名一致）。"""
        tag = camera_short(path)
        cam_name = clean_component(f"{self._task_name}_{tag}", 60)
        holder = self._tags.get(cam_name)
        if holder is not None and os.path.normcase(holder) != os.path.normcase(path):
            n = 2
            while f"{cam_name}_{n}" in self._tags:
                n += 1
            cam_name = f"{cam_name}_{n}"
        self._tags[cam_name] = path
        self._cam_name = cam_name          # 段文件名与图片名都用它打头
        cam_dir = os.path.join(job_dir, cam_name)
        os.makedirs(cam_dir, exist_ok=True)
        return cam_dir

    def _process_file(self, row: int, path: str, job_dir: str = "",
                      ranges_text: str = "", master: str = "") -> None:
        s = self.settings
        self.file_started.emit(row, path)
        self.log_signal.emit("info", f"开始处理：{path}")

        info = probe_media(path)
        keys = (list_keyframes(path, info.fps_float)
                if self.task != "frames" else [])
        kstats = keyframe_stats(keys) if keys else keyframe_stats([])
        info_dict = info.to_dict()
        info_dict["keyframe"] = kstats
        self.probe_done.emit(row, info_dict)
        self.log_signal.emit(
            "info",
            f"时长 {info.duration:.1f}s｜{info.width}×{info.height}｜{info.fps_float:.3f}fps"
            + (f"｜关键帧 {kstats['count']} 个（GOP 中位 {kstats['median_gop']}s，最大 {kstats['max_gop']}s）"
               if keys else ""))

        fp = params_fingerprint(s)
        job_dir = self._camera_dir(path, job_dir or self.batch_dir)
        prev_state = None
        if self.task == "frames":
            self._process_frames_only(row, path, info, job_dir)
            return

        clock_anchor = None
        clock_day0 = 0.0
        clock_pairs: list[tuple[float, float]] = []
        precision = s.precision_mode
        is_master = bool(master) and os.path.normcase(path) == os.path.normcase(master)
        follow = (self._master is not None and not is_master
                  and s.segment_mode == "ranges" and s.time_base == "clock")

        if follow:
            segs, stats, clock_day0, clock_pairs, precision = self._follow_master(
                self._master, info, path, s)
        elif s.segment_mode == "ranges":
            if s.time_base == "clock":
                clock_anchor, precision = self._resolve_clock(path, info, s)
                ranges_osd = parse_clock_ranges(ranges_text or s.custom_ranges)
                # 输入时间统一四舍五入到最近整秒，并按帧数固定段长：
                # 四个镜头用同一套秒数 → 同一段帧数完全一致
                ranges, notes, clock_day0, clock_pairs = clock_ranges_to_pts(
                    ranges_osd, clock_anchor, info.duration, info.fps_float)
                for note in notes:
                    level = "warn" if ("跳过" in note or "收拢" in note or "重叠" in note) else "info"
                    self.log_signal.emit(level, note)
                if not ranges:
                    raise RuntimeError("时间段全部落在视频画面时间范围之外，请核对输入时间")
                # 录像机中途对时（OSD 跳时）或码流丢帧时，线性锚点会整体偏掉：
                # 在画面里逐帧找「目标秒」的真实位置，再切
                if s.land_frames:
                    ranges, _n = self._land_ranges(
                        path, info, clock_anchor, clock_day0, ranges, clock_pairs, "")
            else:
                ranges = parse_ranges(ranges_text or s.custom_ranges)
            segs, stats = plan_ranges(ranges, keys, info.duration, info.fps_float,
                                      s.snap_policy, precision)
        else:
            targets = resolve_targets(s.segment_mode, info.duration, s.seg_length,
                                      s.custom_cuts, info.fps_float)
            segs, stats = plan(s.precision_mode, targets, info.duration, info.fps_float,
                               keys, s.snap_policy, s.min_tail)

        clock_sec: dict[int, tuple[float, float]] = {}
        if clock_pairs and len(clock_pairs) == len(segs):
            # 段文件时间戳直接用校准后的整秒（内置时间口径），播放器时间轴与画面
            # 烧录时间逐秒对齐；不拿 PTS 反推，避免各镜头带进不到一帧的锚定残差。
            segs = [replace(seg, ts_offset=pair[0])
                    for seg, pair in zip(segs, clock_pairs)]
            clock_sec = {seg.idx: pair for seg, pair in zip(segs, clock_pairs)}
        elif clock_anchor is not None:
            segs = [replace(seg, ts_offset=round(
                clock_anchor.osd_epoch_at(seg.start) - clock_day0))
                for seg in segs]

        if not segs:
            raise RuntimeError("没有可切分的段，请检查时间段/段长设置")
        # 写盘前先算账：段文件 + 抽帧图，空间不够就别开跑
        self._ensure_space(info, segs, job_dir, path)
        # 主镜头定下的切点：其余镜头照此切（帧数、时长、文件名时间完全一致）
        if is_master and clock_anchor is not None:
            self._master = {
                "path": path,
                "tag": camera_tag(path),
                "day0": clock_day0,
                "ranges": [(seg.start, seg.end) for seg in segs],
                "frames": [seg.frames for seg in segs],
                "pairs": [clock_sec.get(seg.idx,
                                        (seg.ts_offset, seg.ts_offset + seg.dur))
                          for seg in segs],
            }
            self.log_signal.emit(
                "ok", f"主镜头 {self._master['tag']} 已定下 {len(segs)} 段的切点，"
                      f"其余镜头将按此切分")
        if clock_sec or clock_anchor is not None:
            # 逐段报出画面时间与帧数：四个镜头对照着看，帧数应当完全一致
            for seg in segs:
                sb, sf = clock_sec.get(seg.idx, (None, None))
                if sb is None:
                    cs = clock_anchor.osd_text_at(seg.start, False)
                    ce = clock_anchor.osd_text_at(seg.end, False)
                else:
                    cs = clock_stamp(clock_day0, sb, False)
                    ce = clock_stamp(clock_day0, sf, False)
                self.log_signal.emit(
                    "info",
                    f"段 {seg.idx:04d}：画面 {cs} → {ce}｜{seg.frames} 帧｜{seg.dur:.3f}s")
        for w in stats.warnings:
            self.log_signal.emit("warn", w)
        if (s.precision_mode == "copy" and s.segment_mode == "fixed" and s.seg_length
                and s.seg_length <= kstats["max_gop"]):
            self.log_signal.emit(
                "warn", f"段长 {s.seg_length:.0f}s 不大于最大关键帧间隔 {kstats['max_gop']}s，"
                        f"无损模式会产生合并切点")

        ext = container_for(path, s.container_mode)
        plan_id = (prev_state or {}).get("plan_id") or build_plan_id(fp, path)
        seg_dir = os.path.join(job_dir, DIR_VIDEO)      # <任务>_<镜头>\视频\
        frames_root = os.path.join(job_dir, DIR_IMAGE)  # <任务>_<镜头>\图片\
        log_dir = os.path.join(job_dir, DIR_LOGS)
        for d in (seg_dir, frames_root, log_dir):
            os.makedirs(d, exist_ok=True)
        if s.extract_frames and self.task != "segment":
            check_writable(frames_root, "抽帧目录")

        state = RunState(job_dir)
        try:
            st = os.stat(path)
            state.reset_if_changed(plan_id, params_fingerprint(s), path, st.st_size, st.st_mtime)
        except OSError:
            pass

        self.plan_ready.emit(row, segs, {**asdict(stats), "ext": ext, "job_dir": job_dir,
                                         "clock": clock_anchor.to_dict() if clock_anchor else {}})
        self.log_signal.emit(
            "info", f"规划 {len(segs)} 段｜模式 {stats.mode}｜最大吸附偏差 {stats.max_dev:.3f}s")

        rows: list[SegmentRow] = []
        pending: list[tuple] = []
        for seg in segs:
            name = build_seg_name(self._cam_name or camera_short(path), seg, ext)
            out_path = os.path.join(seg_dir, name)
            r = SegmentRow(
                plan_id=plan_id,
                source_file=os.path.basename(path),
                source_duration=round(info.duration, 3),
                source_fps=f"{info.fps.numerator}/{info.fps.denominator}",
                seg_index=seg.idx,
                target_start=round(seg.target_start, 3),
                actual_start=round(seg.start, 3),
                actual_end=round(seg.end, 3),
                duration=round(seg.dur, 3),
                frames=seg.frames,
                snap_dev=round(seg.snap_dev, 3),
                rel_path=os.path.relpath(out_path, job_dir),
                mode=stats.mode,
                policy=stats.policy,
                ts_offset=round(seg.ts_base, 3) if seg.ts_offset >= 0 else -1.0,
                pts_start=(round(seg.ts_base, 3) if seg.ts_offset >= 0
                           else round(seg.start, 3)) if s.keep_pts else 0.0,
            )
            fallback_end = segs[seg.idx].target_start if seg.idx < len(segs) else info.duration
            r.target_end = round(seg.target_end or fallback_end, 3)
            if seg.idx in clock_sec:
                sb, sf = clock_sec[seg.idx]
                r.clock_start = clock_stamp(clock_day0, sb)
                r.clock_end = clock_stamp(clock_day0, sf)
            elif clock_anchor is not None:
                r.clock_start = clock_anchor.osd_text_at(seg.start)
                r.clock_end = clock_anchor.osd_text_at(seg.end)

            if state.is_seg_done(seg.idx, out_path):
                r.status = "skipped"
                r.packets = state.seg_entry(seg.idx).get("packets", -1)
                r.verify_ok = int(bool(state.seg_entry(seg.idx).get("verify_ok", 0)))
                update_row_from_file(r, out_path)
                self.log_signal.emit("info", f"段 {seg.idx:04d} 已存在，跳过切分")
            else:
                pending.append((seg, out_path, name, r))
            rows.append(r)

        if pending:
            self._run_segments(row, info, pending, seg_dir, log_dir, precision)

        # 抽帧（串行，避免与切段抢磁盘）；「仅分段」任务不抽帧
        if s.extract_frames and self.task != "segment":
            arg = sampling_arg(s)
            for r in rows:
                if self.cancelled:
                    break
                seg = segs[r.seg_index - 1]
                self._extract_one(row, info, seg, r, frames_root, job_dir)
                # 张数按「段内帧数」算，同一段在任何镜头上都应当是同一张数
                want = sampling.expected_count(
                    s.sampling_mode, arg, seg.dur, r.frames, info.fps_float,
                    s.skip_first_frame)
                if r.frames_extracted and r.frames_extracted != want:
                    self.log_signal.emit(
                        "warn", f"段 {r.seg_index:04d} 抽帧 {r.frames_extracted} 张，"
                                f"按帧数应为 {want} 张（差 {r.frames_extracted - want}）")
            done_shots = [f"段 {r.seg_index:04d} {r.frames_extracted} 张"
                          for r in sorted(rows, key=lambda x: x.seg_index)
                          if r.frames_extracted]
            if done_shots:
                self.log_signal.emit("info", "抽帧汇总：" + "｜".join(done_shots))
            failed = [r for r in rows if r.status == "partial"]
            if failed:
                self.log_signal.emit(
                    "warn", f"{len(failed)} 个段有缺帧，详见各段 _failures.csv；"
                            f"重跑只补失败的点")

        write_manifest(job_dir, rows, asdict(s), info_dict, stats, kstats)
        self._write_range_report(job_dir, rows, path, info, s)
        self._write_frames_index_all(job_dir, rows)
        self._record_mapping(rows, path)
        self.file_done.emit(row, True, job_dir)
        self.log_signal.emit("ok", f"完成：{job_dir}")

    def _write_frames_index_all(self, job_dir: str, rows: list[SegmentRow]) -> None:
        """把各段 _index_segNNNN.csv 合成一份全量清单（图片平铺后靠它一次看全）。"""
        frames_dir = next((os.path.join(job_dir, d) for d in (DIR_IMAGE, DIR_FRAMES)
                           if os.path.isdir(os.path.join(job_dir, d))), "")
        if not frames_dir:
            return
        header = ["段号", "文件名", "序号", "段内偏移(s)", "绝对时间(s)", "墙钟时间",
                  "绝对时码", "画面时码", "备注"]
        merged: list[list] = []
        for r in sorted(rows, key=lambda x: x.seg_index):
            src = os.path.join(frames_dir, f"_index_seg{r.seg_index:04d}.csv")
            if not os.path.exists(src):
                continue
            try:
                with open(src, "r", encoding="utf-8-sig", newline="") as f:
                    reader = csv.reader(f)
                    next(reader, None)
                    for line in reader:
                        if line:
                            merged.append([r.seg_index] + line)
            except OSError:
                continue
        if not merged:
            return
        out = os.path.join(frames_dir, "_index.csv")
        tmp = out + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(header)
                w.writerows(merged)
            os.replace(tmp, out)
        except OSError as exc:
            self.log_signal.emit("warn", f"汇总清单写入失败：{exc}")

    def _record_mapping(self, rows, path: str) -> None:
        """记一行「内置时间 → 本镜头 PTS」，批次结束后汇总成一份映射表。"""
        meta = self._job_meta
        tag = camera_short(path)
        with self._lock:
            for r in rows:
                self._map_rows.append({
                    "task": meta.get("idx", 1),
                    "name": meta.get("name", ""),
                    "label": meta.get("label", ""),
                    "master": meta.get("master", ""),
                    "camera": tag,
                    "source": os.path.basename(path),
                    "idx": r.seg_index,
                    "clock_start": r.clock_start,
                    "clock_end": r.clock_end,
                    "pts_start": r.actual_start,
                    "pts_end": r.actual_end,
                    "frames": r.frames,
                    "extracted": r.frames_extracted,
                    "file": os.path.basename(r.rel_path),
                })

    def _follow_master(self, mst: dict, info, path: str, s: Settings,
                       ) -> tuple[list[Segment], PlanStats, float,
                                  list[tuple[float, float]], str]:
        """跟随主镜头：内置时间照抄主镜头，切点按本镜头自己的画面时间换算。

        主镜头定下的是「画面内置时间」区间（已校准到整秒，如 18:03:30→18:03:40）。
        其余镜头各自读自己的 OSD 锚点，在**自己的视频**里找同一段内置时间，换成
        自己的帧号——这样每段画面上的秒数与主镜头完全一致。直接把主镜头的 PTS
        搬过来是不行的：各镜头时钟本身就差着零点几秒，搬过来后画面水印会对不上。
        读不到本镜头画面时间时退回照抄主镜头 PTS，并明确提示。
        """
        anchor = None
        if s.time_base == "clock":
            tag = camera_tag(path)
            self.log_signal.emit(
                "info", f"跟随主镜头 {mst['tag']}：用它的内置时间在本镜头画面里找同样的段")
            self.log_signal.emit("info", f"读取 {tag} 自己的画面时间，用于对齐主镜头的内置时间…")
            anchor = read_clock(path, info.duration)
            if anchor.ok:
                self.log_signal.emit(
                    "info", f"{tag} 画面时间 {anchor.osd_text_at(0)} → "
                            f"{anchor.osd_text_at(info.duration)}（{anchor.message}）")
            else:
                self.log_signal.emit(
                    "warn", f"{tag} 读不到画面时间（{anchor.message}），"
                            f"改按主镜头的 PTS 直接切分，本镜头画面秒数可能与主镜头差半秒")
        return self._segs_following(mst, info, anchor, camera_tag(path),
                                    bool(s.time_base == "clock"), path=path)

    def _segs_following(self, mst: dict, info, anchor, tag: str = "",
                        use_clock: bool = True, path: str = "",
                        ) -> tuple[list[Segment], PlanStats, float,
                                   list[tuple[float, float]], str]:
        """按主镜头的内置时间区间，在 (本镜头 + 本镜头锚点) 上重算切点。

        anchor 为空或不 ok 时退回照抄主镜头的 PTS。
        返回 (段列表, 统计, 当天零点, 各段内置秒区间, 精度)。
        """
        fps = info.fps_float or 25.0
        stats = PlanStats(mode="encode", policy="frame", targets=len(mst["ranges"]))
        segs: list[Segment] = []
        pairs: list[tuple[float, float]] = []
        day0 = mst["day0"]
        has_clock = use_clock and anchor is not None and getattr(anchor, "ok", False)

        for idx, ((p0_m, _p1_m), frames_m, pair) in enumerate(
                zip(mst["ranges"], mst["frames"], mst["pairs"]), start=1):
            want_b, want_e = float(pair[0]), float(pair[1])
            label = (f"段 {idx}：内置时间 "
                     f"{clock_stamp(day0, want_b, False)} → {clock_stamp(day0, want_e, False)}")
            p0, frames = p0_m, frames_m
            if has_clock:
                got, notes, own_day0, _own = clock_ranges_to_pts(
                    [(want_b, want_e)], anchor, info.duration, fps)
                for note in notes:
                    level = "warn" if ("跳过" in note or "收拢" in note) else "info"
                    self.log_signal.emit(level, f"{tag}：{note}")
                if not got:
                    stats.collapsed += 1
                    stats.warnings.append(f"{label} 不在本镜头画面时间里，已跳过（本镜头少这一段）")
                    continue
                p0 = got[0][0]
                # 帧数一律照抄主镜头：四路同一段必须同样长；跨时钟跳变时主镜头
                # 已经按真实内容算过，跟随镜头不再各自重算，免得四路长短不一
                frames = frames_m
                if own_day0:
                    day0 = own_day0
                if path and getattr(getattr(self, "settings", None), "land_frames", False):
                    landed = find_pts_for_epoch(
                        path, day0 + want_b, p0, info.duration, fps)
                    if landed is not None:
                        if abs(landed - p0) >= 0.2:
                            self.log_signal.emit(
                                "info", f"{tag} 落点校正 {landed - p0:+.2f}s："
                                        f"段 {idx} 画面 {clock_stamp(day0, want_b, False)}")
                        p0 = landed
                    else:
                        self.log_signal.emit(
                            "warn", f"{tag}：段 {idx} 未能按画面时间定位到帧，沿用估算切点")
            if p0 >= info.duration - 1e-3:
                stats.collapsed += 1
                stats.warnings.append(f"{label} 的起点超出本镜头时长，已跳过")
                continue
            if p0 + frames / fps > info.duration + 1e-3:
                frames = int((info.duration - p0) * fps)
                stats.warnings.append(f"{label} 的终点超出本镜头时长，已收拢"
                                      f"（该段帧数会比主镜头少）")
            if frames < 1:
                stats.collapsed += 1
                continue
            segs.append(Segment(
                idx=idx, start=p0, end=p0 + frames / fps,
                target_start=p0, target_end=p0 + frames / fps, frames=frames))
            pairs.append((want_b, want_e))
            if frames != frames_m:
                stats.warnings.append(
                    f"{label}：本镜头 {frames} 帧，主镜头 {frames_m} 帧")

        if stats.collapsed:
            stats.warnings.append(
                f"{stats.collapsed} 段在本镜头上找不到，已跳过（与主镜头段数不一致）")
        if not segs:
            raise RuntimeError("主镜头的内置时间全部落在本镜头画面时间之外，无法跟随切分")
        if has_clock:
            self.log_signal.emit(
                "info", f"{tag} 已按自己的画面时间对齐主镜头的内置时间："
                        + "｜".join(f"段 {x.idx:04d} {x.frames} 帧" for x in segs))
        return segs, stats, day0, pairs, "encode"

    def _land_ranges(self, path: str, info, anchor, day0: float,
                     ranges: list[tuple[float, float]],
                     pairs: list[tuple[float, float]], tag: str = "",
                     ) -> tuple[list[tuple[float, float]], int]:
        """按画面时间逐帧校正切点。

        线性锚点只在画面时钟连续时成立；录像机中途对时会瞬间跳几十秒到几分钟，
        码流丢帧也会让相邻两帧差出好几秒。这里用二分在画面里找「首个画面时间
        ≥ 目标秒」的真实帧，作为段的起点；段内帧数仍按整秒差计算，四个镜头同一
        段仍是同样的帧数。
        """
        if not ranges or anchor is None or not getattr(anchor, "ok", False):
            return ranges, 0
        fps = info.fps_float or 25.0
        head = anchor.osd_epoch_at(0.0)
        out: list[tuple[float, float]] = []
        fixed = 0
        for (p0, p1), (sb, sf) in zip(ranges, pairs):
            frames = max(1, int(round((p1 - p0) * fps)))
            target = day0 + sb
            if frames < 1 or target < head - 2.0:
                out.append((p0, p1))
                continue
            landed = find_pts_for_epoch(path, target, p0, info.duration, fps)
            if landed is None:
                self.log_signal.emit(
                    "warn", f"{tag}画面 {clock_stamp(day0, sb, False)} 未能定位到帧，沿用估算切点")
                out.append((p0, p1))
                continue
            delta = landed - p0
            end = min(info.duration, landed + frames / fps)
            # 段内跨过 OSD 跳变：时钟被拨过去的那段在码流里不存在，秒数差不等于
            # 真实内容长度，终点也按画面时间落点，末帧才真的停在请求的结束秒
            if getattr(anchor, "jumps", None) and anchor.jump_crossing(p0, p1):
                landed_e = find_pts_for_epoch(path, day0 + sf, p1, info.duration, fps)
                if landed_e is not None and landed_e > landed:
                    end = min(info.duration, landed_e)
                    self.log_signal.emit(
                        "warn", f"{tag}段 {clock_stamp(day0, sb, False)}-"
                                f"{clock_stamp(day0, sf, False)} 跨过时钟跳变："
                                f"标称 {sf - sb:.1f}s，实际只有 {end - landed:.1f}s 画面"
                                f"（其余时间被跳过，录像里没有）")
            out.append((landed, end))
            if abs(delta) >= 0.2:
                fixed += 1
                self.log_signal.emit(
                    "info", f"{tag}落点校正 {delta:+.2f}s：{clock_stamp(day0, sb, False)} "
                            f"→ 第 {int(round(landed * fps))} 帧")
        if fixed:
            self.log_signal.emit(
                "ok", f"{tag}已按画面时间逐帧校正 {fixed} 个切点（抵消时钟跳变/丢帧）")
        return out, fixed

    def _need_gb(self, info, segs) -> float:
        """估算本次写入要占多少 GB：段文件 + 抽帧图（不再镜像原视频）。"""
        s = self.settings
        covered = min(1.0, sum(max(0.0, x.dur) for x in segs) / max(1.0, info.duration))
        # 重编码后码率与源接近，留 15% 余量
        src_bytes = float(getattr(info, "size", 0) or 0)
        seg_bytes = src_bytes * covered * 1.15
        frames_mb = 0.0
        if s.extract_frames and self.task != "segment":
            arg = sampling_arg(s)
            per_mb = 0.25 if s.image_format == "jpg" else 1.5      # 2MP 单张估算
            scale = max(0.25, (info.width * info.height) / (1920 * 1080))
            for seg in segs:
                n = sampling.expected_count(
                    s.sampling_mode, arg, seg.dur, seg.frames, info.fps_float,
                    s.skip_first_frame)
                frames_mb += max(0, n) * per_mb * scale
        total = seg_bytes / 1e9 + frames_mb / 1000.0
        return total * 1.1 + 0.5

    def _ensure_space(self, info, segs, dirpath: str, src_path: str) -> None:
        free = free_gb(dirpath)
        if free < 0:
            return
        need = self._need_gb(info, segs)
        if free < need:
            raise RuntimeError(
                f"磁盘空间不足：{os.path.basename(src_path)} 预计需要约 {need:.1f}GB"
                f"（段文件 + 抽帧图），当前只剩 {free:.1f}GB。"
                f"请把「输出目录」换到空间充足的磁盘后重跑")

    def _resolve_clock(self, path: str, info, s: Settings):
        """读画面内置时间并锚定；按画面时间切分必须精确重编码才能保证每段等长。"""
        self.log_signal.emit("info", "正在读取画面内置时间（首次约需数秒）…")
        anchor = read_clock(path, info.duration,
                            scan=bool(getattr(s, "scan_jumps", True)))
        if not anchor.ok:
            raise RuntimeError(
                f"未能读取画面内置时间：{anchor.message}。"
                "可在「分段」页把「时间基准」切到「视频内时间」后重试。")
        self.log_signal.emit(
            "info", f"画面时间 {anchor.osd_text_at(0)} → {anchor.osd_text_at(info.duration)}"
                    f"（{anchor.message}）")
        self._log_jumps(anchor)
        for sample in anchor.samples:
            if not sample[3]:
                self.log_signal.emit(
                    "warn", f"画面时钟校验不一致：预测 {sample[1]}，实际 {sample[2]}")
        if s.precision_mode != "encode":
            self.log_signal.emit(
                "info", "按画面时间切分：已自动改用精确重编码，保证每段时长严格等于输入")
        return anchor, "encode"

    def _log_jumps(self, anchor) -> None:
        """把全片扫描结果打到日志：突变逐条列出，缓慢漂移汇总一句。"""
        jumps = list(getattr(anchor, "jumps", []) or [])
        if not jumps:
            if getattr(anchor, "scanned", False):
                self.log_signal.emit("info", "全片扫描：画面时钟连续，未发现跳变")
            return
        prev_off = anchor.offset
        big: list[tuple[float, float, float]] = []
        drift_n = 0
        drift_sum = 0.0
        for item in jumps:
            try:
                p, off = float(item[0]), float(item[1])
                is_big = bool(item[2]) if len(item) > 2 else False
            except (TypeError, ValueError, IndexError):
                continue
            delta = off - prev_off
            prev_off = off
            if is_big:
                big.append((p, off, delta))
            elif abs(delta) >= 0.5:
                drift_n += 1
                drift_sum += delta
        if big:
            self.log_signal.emit(
                "info", f"全片扫描到 {len(big)} 处画面时钟跳变（录像机对时），"
                        f"下面按跳变分段换算，不再用一条直线套全片：")
            for i, (p, off, delta) in enumerate(big, start=1):
                word = "前跳" if delta >= 0 else "回拨"
                self.log_signal.emit(
                    "warn", f"第 {i} 处：码流 {self._hms(p)} 处，画面 "
                            f"{self._stamp(off - delta + p)} → {self._stamp(off + p)}，"
                            f"{word} {abs(delta):.0f} 秒")
        if drift_n:
            self.log_signal.emit(
                "info", f"另有 {drift_n} 个采样点存在缓慢漂移（累计 {drift_sum:+.0f} 秒），"
                        f"已逐点修正换算基准")
        if not big and not drift_n:
            self.log_signal.emit("info", "全片扫描：画面时钟连续，未发现跳变")

    @staticmethod
    def _hms(seconds: float) -> str:
        total = int(round(max(0.0, seconds))) % 86400
        return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"

    @staticmethod
    def _stamp(epoch: float) -> str:
        try:
            import datetime as _d
            return _d.datetime.fromtimestamp(epoch).strftime("%H:%M:%S")
        except Exception:  # noqa: BLE001
            return "--:--:--"

    def _write_range_report(self, job_dir: str, rows, path: str, info, s) -> None:
        """每个源视频在任务目录写一份「时间区间记录」（xlsx + csv）。"""
        try:
            from .report import write_job_report

            mode_label = {"ranges": "时间段列表", "fixed": "固定时长等分",
                          "custom": "自定义切点"}.get(s.segment_mode, s.segment_mode)
            precision = "无损流复制" if s.precision_mode == "copy" else "精确重编码"
            extra: list[tuple[str, str]] = []
            meta = self._job_meta
            if meta.get("idx"):
                extra.append(("任务编号", f"{int(meta['idx']):02d}"))
            if meta.get("name"):
                extra.append(("任务名称", str(meta["name"])))
            files = write_job_report(
                job_dir, rows, os.path.basename(path),
                info.duration if info is not None else 0.0,
                f"{mode_label} / {precision}", extra)
            if files:
                self.log_signal.emit("info", f"时间区间记录：{os.path.basename(files[0])}")
        except Exception as exc:  # noqa: BLE001
            self.log_signal.emit("warn", f"时间区间记录生成失败：{exc}")

    def _process_frames_only(self, row: int, path: str, info, job_dir: str) -> None:
        """仅抽帧：复用已有的分段结果，不重新切。"""
        payload = load_payload(job_dir)
        if not payload or not payload.get("segments"):
            raise RuntimeError("未找到该视频的分段结果，请先执行「开始分段」")
        segs = segments_from_payload(payload)
        rows = rows_from_payload(payload)
        if not segs:
            raise RuntimeError("清单里没有段记录，请重新分段")
        self.plan_ready.emit(row, segs, {
            "mode": payload.get("params", {}).get("precision_mode", "copy"),
            "job_dir": job_dir, "ext": os.path.splitext(segs[0].ext or "mp4")[1].lstrip(".") or "mp4",
        })
        self.log_signal.emit("info", f"复用已有分段：{len(segs)} 段，开始抽帧")

        # 旧批次是「抽帧」，新批次是「图片」：两种都认，免得只抽帧模式找不到目录
        frames_root = next((os.path.join(job_dir, d) for d in (DIR_IMAGE, DIR_FRAMES)
                            if os.path.isdir(os.path.join(job_dir, d))),
                           os.path.join(job_dir, DIR_IMAGE))
        os.makedirs(frames_root, exist_ok=True)
        by_idx = {s.idx: s for s in segs}
        for r in rows:
            if self.cancelled:
                break
            seg = by_idx.get(r.seg_index)
            if seg is not None:
                self._extract_one(row, info, seg, r, frames_root, job_dir)
        update_frames(job_dir, rows)
        self._write_frames_index_all(job_dir, rows)
        self._write_range_report(job_dir, rows, path, info, self.settings)
        self.file_done.emit(row, True, job_dir)
        self.log_signal.emit("ok", f"抽帧完成：{job_dir}")

    def _run_segments(self, row: int, info, pending: list, seg_dir: str,
                      log_dir: str, precision: str = "copy") -> None:
        s = self.settings
        workers = max(1, min(s.concurrency, 4)) if precision == "copy" else 1

        def _one(item):
            seg, out_path, name, r = item
            if not self._wait_if_paused():
                r.status = "cancelled"
                return r
            self.seg_started.emit(row, seg.idx, name)
            log_path = os.path.join(log_dir, f"seg_{seg.idx:04d}_ffmpeg.log")
            rc, err = run_segment(
                info, seg, out_path, os.path.splitext(out_path)[1].lstrip("."), s,
                absolute_ts=s.keep_pts, cancel=self._cancel, log_path=log_path,
                precision=precision,
            )
            if rc == -2 or self.cancelled:
                r.status = "cancelled"
                return r
            if rc != 0:
                r.status = "failed"
                msg = tail_error(err)
                r.error = ("磁盘已满，写入失败：请把输出目录换到空间充足的磁盘后重跑"
                           if _is_disk_full(msg) or _is_disk_full(err) else msg)
                return r
            update_row_from_file(r, out_path)
            r.status = "done"
            # 校验首帧 PTS 要按实际写入的时间轴：keep_pts=True 时是画面时间当天秒，
            # False 时段文件从 0 开始（兼容性最好）
            expect_pts = (seg.ts_base if seg.ts_offset >= 0 else seg.start) \
                if s.keep_pts else 0.0
            check = verify_segment(out_path, expect_pts, seg.dur, info.fps_float,
                                   absolute_ts=s.keep_pts) if s.verify_after else {
                "ok": True, "packets": -1, "notes": ""}
            r.packets = check.get("packets", -1)
            r.verify_ok = int(bool(check.get("ok")))
            if check.get("notes"):
                r.error = check["notes"]
            with self._lock:
                state = RunState(os.path.dirname(os.path.dirname(out_path)))
                state.mark_seg(seg.idx, status="done", size=r.size_bytes,
                               duration=r.duration, packets=r.packets,
                               verify_ok=r.verify_ok, error=r.error)
            return r

        if workers == 1:
            for item in pending:
                r = _one(item)
                self._after_segment(row, r)
                if self.cancelled:
                    break
            return

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_one, item) for item in pending]
            for fut in as_completed(futures):
                try:
                    r = fut.result()
                except Exception as exc:  # noqa: BLE001
                    self.log_signal.emit("error", f"段任务异常：{exc}")
                    continue
                self._after_segment(row, r)

    def _after_segment(self, row: int, r: SegmentRow) -> None:
        if r.status == "done":
            self.log_signal.emit(
                "ok", f"段 {r.seg_index:04d} 完成：{r.duration:.2f}s，{r.size_bytes/1e6:.1f}MB"
                      + (f"，校验提示：{r.error}" if r.error else ""))
        elif r.status == "failed":
            self.log_signal.emit("error", f"段 {r.seg_index:04d} 失败：{r.error}")
        self.seg_done.emit(row, r.seg_index, asdict(r))

    def _purge_stale_frames(self, frames_dir: str, ext: str, prefix: str = "") -> None:
        """换格式或改参数重抽后，把**本段**的旧格式图与临时文件清掉。

        图片现在平铺在同一个「图片」目录里，只能按前缀（任务名_镜头_seg0001）筛，
        不能像以前那样整目录扫——否则会把别的段、别的镜头的图删掉。
        """
        stale_ext = tuple(e for e in (".jpg", ".jpeg", ".png") if e != ext.lower())
        head = f"{prefix}_" if prefix else ""
        for name in os.listdir(frames_dir):
            low = name.lower()
            is_tmp = low.startswith("_dense_")
            mine = (not head) or name.startswith(head)
            if not (is_tmp or mine):
                continue
            if name.startswith("_") and not is_tmp:
                continue
            if is_tmp or low.endswith(stale_ext):
                try:
                    os.remove(os.path.join(frames_dir, name))
                except OSError:
                    pass

    @staticmethod
    def _list_frames(frames_dir: str, prefix: str, ext: str) -> list[str]:
        """本段已抽出的图（按前缀过滤，不含 _index/_failures 这类下划线文件）。"""
        try:
            names = os.listdir(frames_dir)
        except OSError:
            return []
        head = f"{prefix}_"
        return sorted(n for n in names
                      if n.startswith(head) and n.lower().endswith(ext))

    def _extract_one(self, row: int, info, seg, r: SegmentRow,
                     frames_root: str, job_dir: str) -> None:
        s = self.settings
        if r.status not in ("done", "skipped"):
            return
        seg_path = os.path.join(job_dir, r.rel_path)
        if not os.path.exists(seg_path):
            return
        frames_dir = frames_root                       # 图片平铺：<任务>_<镜头>\图片\
        prefix = build_frame_prefix(self._cam_name or self._task_name or "任务", seg)
        arg = sampling_arg(s)
        ext = "." + (s.image_format or "jpg")
        # 换个模式 / 参数 / 格式就得重抽，但只认「上次也是同一套口径」的完成记录
        mode_key = f"{s.sampling_mode}:{arg:g}:{ext}"
        try:
            prev = RunState(job_dir).data.get("frames", {}).get(str(seg.idx), {})
            if (prev.get("status") == "done" and prev.get("mode") == mode_key
                    and os.path.isdir(frames_dir)):
                existing = self._list_frames(frames_dir, prefix, ext)
                if len(existing) == prev.get("count"):
                    self._purge_stale_frames(frames_dir, ext, prefix)
                    self.frames_done.emit(row, seg.idx,
                                          [os.path.join(frames_dir, n) for n in existing])
                    r.frames_extracted = len(existing)
                    r.frames_dir = os.path.relpath(frames_dir, job_dir)
                    self.log_signal.emit("info", f"段 {seg.idx:04d} 抽帧已存在，跳过")
                    return

            # 从源视频按绝对时间抽帧：段文件带非零 start_time 与 edit list，
            # 滤镜链内部时间轴会被重定位，直接用源视频 seek 才能保证时间准确。
            res = extract_segment(
                info.path, seg, frames_dir, s.frame_interval,
                pct_to_qv(s.quality_pct),
                info.width, info.height, s.scale_long, s.skip_first_frame,
                s.base_wallclock, prefix=prefix,
                cancel=self._cancel,
                log_path=os.path.join(job_dir, DIR_LOGS, f"seg_{seg.idx:04d}_frames.log"),
                fps=info.fps_float, mode=s.sampling_mode, quantity=arg,
                ext=ext, retries=s.frame_retries,
                dense_threshold=s.dense_threshold,
                alt_source=seg_path,
                index_name=frame_index_name(seg),
                failures_name=f"_failures_seg{seg.idx:04d}.csv",
                on_note=lambda msg: self.log_signal.emit("info", msg),
            )
            status = "partial" if res.failures else "done"
            if res:
                r.frames_extracted = len(res)
                r.frames_dir = os.path.relpath(frames_dir, job_dir)
                self._purge_stale_frames(frames_dir, ext, prefix)
                self.frames_done.emit(row, seg.idx, [p for p, _ in res.items])
                self.log_signal.emit("info", f"段 {seg.idx:04d} 抽帧 {len(res)} 张"
                                              f"{'（密集）' if res.strategy == 'dense' else ''}")
            if res.rescued:
                self.rescued_total += len(res.rescued)
                pts = "、".join(f"#{r['idx']}（{r['note']}）" for r in res.rescued[:6])
                more = "…" if len(res.rescued) > 6 else ""
                self.log_signal.emit(
                    "warn", f"段 {seg.idx:04d} 有 {len(res.rescued)} 张是兜底取到的："
                            f"{pts}{more}；明细见 _index_seg{seg.idx:04d}.csv 的「备注」列")
            if res.failures:
                self.failed_frames += len(res.failures)
                self.log_signal.emit(
                    "warn", f"段 {seg.idx:04d} 有 {len(res.failures)} 张没抽出来，"
                            f"清单见 {DIR_IMAGE}\\_failures_seg{seg.idx:04d}.csv")
            if res or res.failures:
                with self._lock:
                    state = RunState(job_dir)
                    state.mark_frames(seg.idx, status=status, count=len(res),
                                      dir=r.frames_dir, interval=arg, mode=mode_key,
                                      failures=len(res.failures))
        except Exception as exc:  # noqa: BLE001
            self.log_signal.emit("error", f"段 {seg.idx:04d} 抽帧失败：{exc}")
