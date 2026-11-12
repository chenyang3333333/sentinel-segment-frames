"""后台任务线程：探测 → 规划 → 切段 → 抽帧 → 校验 → 写清单。"""
from __future__ import annotations

import csv
import os
import re
import threading
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace

from PyQt6.QtCore import QThread, pyqtSignal

from . import sampling
from .config import Settings, params_fingerprint, sampling_arg
from .clock import clock_ranges_to_pts, clock_stamp, find_pts_for_epoch, read_clock
from .extractor import extract_segment
from .manifest import (DIR_FRAMES, DIR_IMAGE, DIR_META, DIR_RECORD,
                       DIR_SEGMENTS, DIR_VIDEO, RunState, SegmentRow,
                       build_frame_prefix, build_plan_id, build_seg_name,
                       camera_short, camera_tag, clean_component,
                       load_payload, rows_from_payload, segments_from_payload,
                       update_frames, update_row_from_file, write_manifest)
from .paths import logs_dir  # noqa: F401  (保留给日志路径扩展)
from .planner import (PlanStats, Segment, parse_ranges, plan, plan_ranges,
                      resolve_targets)
from .preflight import PreflightError, check_writable, free_gb
from .proc_guard import (STALLS, auto_limit, kill_all, limit, live_pids,
                         set_limit)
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
    seg_progress = pyqtSignal(int, int, int)     # row, 已完成段数, 总段数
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
        self.batch_dir = batch_dir                # 任务文件夹的父目录（输出根），空则用 output_root
        self.master = master or ""                # 没有 jobs 时的主镜头（兼容旧调用）
        self.jobs = list(jobs or [])              # [{ranges, master, label}, ...]
        self.job_dirs = list(job_dirs or [])      # 兼容旧参数：主目录版不再按任务分目录
        self._master: dict | None = None          # 当前任务主镜头算出的切分基准
        self._job_dir = ""                        # 当前主目录（所有任务共用）
        self._job_meta = {"idx": 1, "label": "", "master": ""}   # 当前任务（映射记录用）
        self._map_rows: list[dict] = []           # 内置时间 ↔ 本镜头 PTS 的映射记录（全批次累积）
        self._tags: dict[str, str] = {}           # 图片名前缀 → 源文件路径（重名时加后缀）
        self._task_name = ""                      # 当前动作名（图片文件夹名，同名任务共用）
        self._rec_name = ""                       # _记录 里的任务文件夹名（同名加 _2 防互覆）
        self._cam_name = ""                       # 当前图片名前缀（动作名_镜头）
        self._cam_tag = ""                        # 当前镜头文件夹名（左置/右对应）
        self._used_task_dirs: set[str] = set()     # 本次运行已占用的记录目录（防重名互覆）
        self._used_seg_names: dict[str, set[str]] = {}   # 段目录 → 已占用段名（同名动作第 2 条起加 _2）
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
        threading.Thread(target=self._force_stop, daemon=True).start()

    def _force_stop(self, grace: float = 6.0) -> None:
        """先给 6 秒体面退出，还不走就强杀 —— 免得「停止」按下去半天没反应，
        也免得关了程序还有 ffmpeg 赖在后台占着输出文件。"""
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if not live_pids():
                return
            time.sleep(0.3)
        n = kill_all()
        if n:
            self.log_signal.emit("warn", f"已强制结束 {n} 个未响应的 ffmpeg 进程")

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
            # 不再建「批次_时间戳」这层：任务文件夹直接挂在输出根下，
            # 一条任务 = 一个能独立拷走的文件夹（视频/图片/清单/logs 全在里面）。
            if not self.batch_dir:
                self.batch_dir = self.output_root
            # 全局进程闸门：切段与抽帧共用一套并发上限。以前是切段自己开 N 路、
            # 抽帧再开 4 路，两层叠加后机械盘被打满，界面跟着一起卡。
            cpu = os.cpu_count() or 4
            io_bound = self.settings.precision_mode == "copy"
            set_limit(auto_limit(cpu, io_bound))
            STALLS.take()                     # 清掉上轮的看门狗记录
            self.log_signal.emit(
                "info", f"进程池 {limit()} 路并行（{cpu} 核，"
                        f"{'无损搬运' if io_bound else '重编码'}）")
            # 先确认输出目录真能写，别跑了一半才发现是只读盘
            try:
                check_writable(self.batch_dir, "输出目录")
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
            run_id = time.strftime("%Y%m%d_%H%M%S")
            self.log_signal.emit(
                "info", f"运行 {run_id}｜主目录 {self.batch_dir}｜{len(jobs)} 条任务"
                        f"（视频/照片按镜头直接铺在主目录里）")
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
                # 动作名：图片文件夹直接用它（同名任务共用一个文件夹，序号接着排）；
                # 没填名称才退回「任务01_时间起__时间止」
                base = clean_component(jname, 40)
                if not base:
                    fallback = clean_component(
                        (label or "").replace("→", "__").replace(" ", ""), 34)
                    base = f"任务{no:02d}" + (f"_{fallback}" if fallback else "")
                # _记录 里的任务文件夹要唯一：同名动作加 _2、_3 …
                rec, k = base, 2
                while os.path.normcase(os.path.join(
                        self.batch_dir, DIR_RECORD, rec)) in self._used_task_dirs:
                    rec = f"{base}_{k}"
                    k += 1
                self._used_task_dirs.add(os.path.normcase(
                    os.path.join(self.batch_dir, DIR_RECORD, rec)))
                self._task_name = base
                self._rec_name = rec
                self._job_dir = self.batch_dir
                self._job_meta = {
                    "idx": no, "no": no, "name": self._task_name, "label": label,
                    "master": camera_tag(master) if master else "自动",
                }
                self.log_signal.emit(
                    "info", f"任务 {no:02d}/{len(jobs)}「{base}」：{label or '按设置'}"
                            f"｜主镜头 {camera_tag(master) if master else '自动（各镜头各读自己的画面时间）'}"
                            f"｜动作文件夹 {base}")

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
                # 没选主镜头时，方向/镜头文件夹命名仍要有一个「X置」：拿第一个镜头
                # 当命名基准（只影响目录名，切分口径仍是各镜头各读自己的画面时间）
                lens_master = master or (order[0][1] if order else "")
                for row, path in order:
                    if self.cancelled:
                        break
                    self.overall.emit(done, total, 0.0)
                    try:
                        self._process_file(row, path, job_dir=self._job_dir,
                                           ranges_text=ranges_text, master=master,
                                           lens_master=lens_master)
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
                # 映射记录跟着任务走（不再统一放批次根），一条任务一份
                self._write_mapping(self._job_dir)
            msg = f"完成 {ok_count} 个文件" + (f" · 失败 {fail_count} 个" if fail_count else "")
            if len(jobs) > 1:
                msg += f" · {len(jobs)} 个任务"
            stalls = STALLS.take()
            if stalls:
                detail = "、".join(f"{it['tag']}（{it['waited']:.0f}s）" for it in stalls[:8])
                more = "…" if len(stalls) > 8 else ""
                # 摘要行只留一句话，细节放在单独一行，别把结束提示拼成长串
                self.log_signal.emit(
                    "warn", f"看门狗终止了 {len(stalls)} 个卡住的 ffmpeg：{detail}{more}")
                msg += f" · {len(stalls)} 个 ffmpeg 被判卡死"
            if self.rescued_total or self.failed_frames:
                parts = []
                if self.rescued_total:
                    parts.append(f"{self.rescued_total} 张是兜底取到的"
                                 f"（邻近帧或段文件，见各段 _index.csv 备注列）")
                if self.failed_frames:
                    parts.append(f"{self.failed_frames} 张重试后仍失败（见 _failures.csv）")
                for part in parts:
                    self.log_signal.emit(
                        "error" if self.failed_frames else "warn", f"抽帧提示：{part}")
                if self.failed_frames:
                    msg += f" · {self.failed_frames} 张抽帧失败"
            self.finished_all.emit(fail_count == 0, msg)
        except Exception as exc:  # noqa: BLE001
            self.finished_all.emit(False, f"任务异常：{exc}")
            self.log_signal.emit("error", traceback.format_exc())

    # ---------- 任务目录 / 映射记录 ----------
    def _seg_name_for(self, seg_dir: str, action: str, ext: str) -> str:
        """段名：干净的动作名优先；本次运行里同目录撞名才加 _2、_3…（确定性编号）。

        编号只按本次运行内的占用顺序算，重跑同一批任务顺序不变 → 名字不变，
        「已存在，跳过」的判断（按 out_path）才稳定。
        """
        used = self._used_seg_names.setdefault(os.path.normcase(seg_dir), set())
        name = build_seg_name(action, None, ext)
        variant = 1
        while name.lower() in used:
            variant += 1
            name = build_seg_name(action, None, ext, variant)
        used.add(name.lower())
        return name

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

    def _write_mapping(self, root: str) -> None:
        """把全批次的「内置时间 → 各镜头 PTS」映射写成表格，放主目录\_记录 里。"""
        if not self._map_rows or not root:
            return
        try:
            from .report import write_mapping_report

            rec = os.path.join(root, DIR_RECORD)
            os.makedirs(rec, exist_ok=True)
            files = write_mapping_report(rec, self._map_rows)
            if files:
                self.log_signal.emit(
                    "ok", f"映射记录：{DIR_RECORD}\\{os.path.basename(files[0])}")
        except Exception as exc:  # noqa: BLE001
            self.log_signal.emit("warn", f"映射记录写入失败：{exc}")

    # ---------- 输出目录 ----------
    def _camera_dirs(self, path: str, root: str, lens_master: str = "") -> dict:
        """按「主目录\方向\镜头」铺开目录：

        <主目录>\<方向>\<镜头文件夹>\…mp4              分段视频平铺在镜头文件夹
        <主目录>\<方向>\<镜头文件夹>\<动作名>\…jpg      图片按动作（任务名）建文件夹
        <主目录>\_记录\<镜头文件夹>\<动作名>\           manifest / state / 报表 / 段级清单

        方向 = 本任务主镜头的机位（前/后/左/右——模特此刻在主镜头前）；
        文件夹名前冠主镜头名：主镜头那路叫「前置主镜头」，其余三路叫
        「前置左对应」「前置右对应」等；没定主镜头时退回旧的「左置/右对应」。
        机位认不出时用文件名兜底，同名不同源才加 _2 防互覆。
        """
        mst = lens_master or ""
        direction = camera_short(mst) if mst else camera_short(path)
        tag = camera_short(path)
        is_master = bool(mst) and os.path.normcase(path) == os.path.normcase(mst)
        mst_tag = camera_short(mst) if mst else ""
        if mst_tag:
            prefix = f"{mst_tag}置"        # 主镜头名：前置
            base_dir = f"{prefix}主镜头" if is_master else f"{prefix}{tag}对应"
        else:
            base_dir = f"{tag}置" if is_master else f"{tag}对应"
        dir_name, cam_name, n = base_dir, clean_component(
            f"{self._task_name}_{tag}", 60), 2
        while True:
            holder = self._tags.get(cam_name)
            if holder is None or os.path.normcase(holder) == os.path.normcase(path):
                break
            dir_name = f"{base_dir}_{n}"
            cam_name = clean_component(f"{self._task_name}_{tag}_{n}", 60)
            n += 1
        self._tags[cam_name] = path
        self._cam_name = cam_name          # 图片名前缀（动作名_镜头）
        self._cam_tag = dir_name           # 镜头文件夹名（前置主镜头/前置左对应）
        action = self._task_name or "任务"
        lens_dir = os.path.join(root, direction, dir_name)
        rec_dir = os.path.join(root, DIR_RECORD, dir_name, self._rec_name or action)
        ctx = {
            "task": root,
            "direction": direction,
            "tag": dir_name,
            "name": cam_name,
            "video": lens_dir,
            "image": os.path.join(lens_dir, action),
            "meta": rec_dir,
            "logs": os.path.join(rec_dir, "logs"),
        }
        os.makedirs(ctx["video"], exist_ok=True)
        os.makedirs(ctx["meta"], exist_ok=True)
        return ctx

    def _process_file(self, row: int, path: str, job_dir: str = "",
                      ranges_text: str = "", master: str = "",
                      lens_master: str = "") -> None:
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
        root = job_dir or self.batch_dir          # 主目录：所有镜头/动作都铺在它下面
        ctx = self._camera_dirs(path, root, lens_master)
        job_dir = root
        prev_state = None
        if self.task == "frames":
            self._process_frames_only(row, path, info, job_dir, ctx)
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
            # 终点同样照抄标称值：非整数帧率下「起点+帧数÷帧率」各镜头差几毫秒，
            # 四路文件名就对不上了；终点写任务时间段的原值，四路完全一致。
            segs = [replace(seg, ts_offset=pair[0], ts_end=pair[1])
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
        seg_dir = ctx["video"]        # <主目录>\<方向>\<镜头文件夹>\
        frames_root = ctx["image"]    # …\镜头文件夹\<动作名>\（图片平铺在这）
        meta_dir = ctx["meta"]        # <主目录>\_记录\<镜头文件夹>\<动作名>\
        log_dir = ctx["logs"]
        if s.extract_frames and self.task != "segment":
            os.makedirs(frames_root, exist_ok=True)
            check_writable(frames_root, "抽帧目录")

        state = RunState(meta_dir)
        try:
            st = os.stat(path)
            state.reset_if_changed(plan_id, params_fingerprint(s), path, st.st_size, st.st_mtime)
        except OSError:
            pass

        self.plan_ready.emit(row, segs, {**asdict(stats), "ext": ext, "job_dir": job_dir,
                                         "meta_dir": meta_dir, "camera": ctx["tag"],
                                         "clock": clock_anchor.to_dict() if clock_anchor else {}})
        self.log_signal.emit(
            "info", f"规划 {len(segs)} 段｜模式 {stats.mode}｜最大吸附偏差 {stats.max_dev:.3f}s")

        rows: list[SegmentRow] = []
        pending: list[tuple] = []
        for seg in segs:
            name = self._seg_name_for(seg_dir, self._task_name or camera_short(path), ext)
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

        # 切段与抽帧合成一条流水线：段一切完就开始抽，不必等全部段切完
        do_frames = bool(s.extract_frames) and self.task != "segment"
        self._run_pipeline(row, info, rows, pending, {seg.idx: seg for seg in segs},
                           log_dir, precision, meta_dir, frames_root, job_dir,
                           ctx["logs"], do_frames)

        if do_frames:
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

        write_manifest(meta_dir, rows, asdict(s), info_dict, stats, kstats, root=job_dir)
        self._write_range_report(meta_dir, rows, path, info, s)
        self._write_frames_index_all(frames_root, meta_dir, rows)
        self._record_mapping(rows, path)
        self.file_done.emit(row, True, job_dir)
        self.log_signal.emit("ok", f"完成：{job_dir}")

    def _write_frames_index_all(self, frames_dir: str, book_dir: str,
                                rows: list[SegmentRow]) -> None:
        """把 _记录 里的段级清单汇总成一份 _index.csv（含段号列），与图片放一起。

        失败清单同理：_failures_segNNNN.csv 汇总成动作文件夹里的 _failures.csv；
        没有失败时清掉旧的汇总失败清单，避免残留上一次的记录。
        """
        if not os.path.isdir(frames_dir):
            return
        header = ["段号", "文件名", "序号", "段内偏移(s)", "绝对时间(s)", "墙钟时间",
                  "绝对时码", "画面时码", "备注"]
        merged: list[list] = []
        merged_fail: list[list] = []
        for r in sorted(rows, key=lambda x: x.seg_index):
            src = os.path.join(book_dir, f"_index_seg{r.seg_index:04d}.csv")
            if not os.path.isfile(src):
                # 旧结构：段索引在图片目录或 segNNNN 子目录里，认一下
                src = next((p for p in (
                    os.path.join(frames_dir, f"_index_seg{r.seg_index:04d}.csv"),
                    os.path.join(frames_dir, f"seg{r.seg_index:04d}", "_index.csv"))
                    if os.path.isfile(p)), "")
            if not src:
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
            srcf = os.path.join(book_dir, f"_failures_seg{r.seg_index:04d}.csv")
            if os.path.isfile(srcf):
                try:
                    with open(srcf, "r", encoding="utf-8-sig", newline="") as f:
                        reader = csv.reader(f)
                        next(reader, None)
                        for line in reader:
                            if line:
                                merged_fail.append([r.seg_index] + line)
                except OSError:
                    pass
        try:
            if merged:
                out = os.path.join(frames_dir, "_index.csv")
                tmp = out + ".tmp"
                with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
                    w = csv.writer(f)
                    w.writerow(header)
                    w.writerows(merged)
                os.replace(tmp, out)
            out = os.path.join(frames_dir, "_failures.csv")
            if merged_fail:
                tmp = out + ".tmp"
                with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
                    w = csv.writer(f)
                    w.writerow(["段号", "序号", "段内偏移(s)", "绝对时间(s)",
                                "画面时码", "原因"])
                    w.writerows(merged_fail)
                os.replace(tmp, out)
            elif os.path.exists(out):
                os.remove(out)
        except OSError as exc:
            self.log_signal.emit("warn", f"汇总清单写入失败：{exc}")

    def _record_mapping(self, rows, path: str) -> None:
        """记一行「内置时间 → 本镜头 PTS」，本任务跑完汇总成一份映射表。"""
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

    def _process_frames_only(self, row: int, path: str, info, job_dir: str,
                             ctx: dict) -> None:
        """仅抽帧：复用已有的分段结果，不重新切。"""
        meta_dir = ctx["meta"]
        payload = load_payload(meta_dir) or load_payload(job_dir)
        if payload is None:
            # 旧结构（<任务>\<任务>_<镜头>\）里清单就在镜头目录，认一下
            legacy = os.path.join(job_dir, clean_component(
                f"{self._task_name}_{camera_short(path)}", 60))
            payload = load_payload(legacy)
            if payload is not None:
                meta_dir = legacy
        if not payload or not payload.get("segments"):
            raise RuntimeError("未找到该视频的分段结果，请先执行「开始分段」")
        segs = segments_from_payload(payload)
        rows = rows_from_payload(payload)
        if not segs:
            raise RuntimeError("清单里没有段记录，请重新分段")
        self.plan_ready.emit(row, segs, {
            "mode": payload.get("params", {}).get("precision_mode", "copy"),
            "job_dir": job_dir, "meta_dir": meta_dir, "camera": ctx["tag"],
            "ext": os.path.splitext(segs[0].ext or "mp4")[1].lstrip(".") or "mp4",
        })
        self.log_signal.emit("info", f"复用已有分段：{len(segs)} 段，开始抽帧")

        frames_root = ctx["image"]
        if not os.path.isdir(frames_root):
            # 旧批次（视频/图片/清单 结构）是「图片/抽帧」目录：两种都认
            frames_root = next((os.path.join(job_dir, d) for d in (DIR_IMAGE, DIR_FRAMES)
                                if os.path.isdir(os.path.join(job_dir, d))), frames_root)
        os.makedirs(frames_root, exist_ok=True)
        by_idx = {s.idx: s for s in segs}
        total_segs = max(1, len(rows))
        done_segs = 0
        self.seg_progress.emit(row, 0, total_segs)
        for r in rows:
            if self.cancelled:
                break
            seg = by_idx.get(r.seg_index)
            if seg is not None:
                self._extract_one(row, info, seg, r, frames_root, job_dir,
                                  meta_dir, ctx["logs"])
            done_segs += 1
            self.seg_progress.emit(row, done_segs, total_segs)
        update_frames(meta_dir, rows)
        self._write_frames_index_all(frames_root, meta_dir, rows)
        self._write_range_report(meta_dir, rows, path, info, self.settings)
        self.file_done.emit(row, True, job_dir)
        self.log_signal.emit("ok", f"抽帧完成：{job_dir}")

    def _run_pipeline(self, row: int, info, rows: list[SegmentRow], pending: list,
                      by_idx: dict, log_dir: str, precision: str, meta_dir: str,
                      frames_root: str, job_dir: str, frames_log_dir: str,
                      do_frames: bool) -> None:
        """切段与抽帧流水线：段一切完就排队抽帧，不用等全部段切完。

        以前是「全部段切完 → 再逐段抽帧」两段式：切的时候磁盘忙 CPU 闲，抽的
        时候 CPU 忙磁盘闲，总耗时是两者相加。现在切段线程还在跑，抽帧就从已经
        切好的段开始，总耗时接近两者中较大的那个，磁盘峰值也低得多。

        两处刻意没改：
        · 抽帧按段号顺序、单线程消费 —— 图片序号是「读目录现有最大号 +1」，
          并发抽会撞号；单消费者既保序，又不用动编号口径。
        · 待切段分批提交（在途不超过 workers*3+2）—— 一百段的长视频不会一次
          性切满磁盘，除非必要不留几十 GB 的中间产物。

        卡死（看门狗返回 -3/-4）在这里重试一次：多数是磁盘临时卡顿或句柄抢占，
        重跑一遍就好，不必让整条任务失败。
        """
        s = self.settings
        workers = max(1, min(s.concurrency, 4)) if precision == "copy" else 1
        window = max(2, workers * 3 + 2)
        ready: dict[int, SegmentRow] = {r.seg_index: r for r in rows
                                        if r.status == "skipped"}
        cv = threading.Condition()

        def _cut(item):
            seg, out_path, name, r = item
            try:
                if not self._wait_if_paused():
                    r.status = "cancelled"
                    return r
                self.seg_started.emit(row, seg.idx, name)
                log_path = os.path.join(log_dir, f"seg_{seg.idx:04d}_ffmpeg.log")
                ext = os.path.splitext(out_path)[1].lstrip(".")
                rc, err = 0, ""
                for attempt in (1, 2):
                    rc, err = run_segment(
                        info, seg, out_path, ext, s,
                        absolute_ts=s.keep_pts, cancel=self._cancel, log_path=log_path,
                        precision=precision, tag=f"段{seg.idx:04d}",
                    )
                    if rc in (-3, -4) and not self.cancelled and attempt == 1:
                        # 看门狗判的卡死/超时：段文件已清掉，重跑一次
                        self.log_signal.emit(
                            "warn", f"段 {seg.idx:04d} "
                                    f"{'卡住不动' if rc == -3 else '超时'}，"
                                    f"看门狗已终止该进程，重试一次…")
                        continue
                    break
                if rc in (-3, -4):
                    r.status = "failed"
                    r.error = ("该段连续两次卡住/超时被看门狗终止，"
                               "请检查源文件是否损坏、磁盘是否掉速后重跑")
                    return r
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
                    state = RunState(meta_dir) if meta_dir else RunState(
                        os.path.dirname(os.path.dirname(out_path)))
                    state.mark_seg(seg.idx, status="done", size=r.size_bytes,
                                   duration=r.duration, packets=r.packets,
                                   verify_ok=r.verify_ok, error=r.error)
                return r
            except Exception as exc:  # noqa: BLE001
                r.status = "failed"
                r.error = f"{type(exc).__name__}: {exc}"
                return r
            finally:
                # 无论怎么退出都要叫醒消费者，否则它会在自己那段上一直等
                with cv:
                    ready[seg.idx] = r
                    cv.notify_all()

        if not pending and not do_frames:
            return

        total_segs = max(1, len(rows))
        done_segs = 0
        self.seg_progress.emit(row, 0, total_segs)   # 本文件开跑：界面百分比归零

        pool = ThreadPoolExecutor(max_workers=max(1, workers))
        queue = deque(pending)
        order = sorted(r.seg_index for r in rows)
        arg = sampling_arg(s) if do_frames else 0.0

        def _submit_more() -> None:
            # 先把跑完的清出去再补：只增不减的话，凑满 window 之后就再也不提交，
            # 超过 window 的段永远等不到，主线程死等在那一段上。
            inflight[:] = [f for f in inflight if not f.done()]
            while queue and len(inflight) < window:
                inflight.append(pool.submit(_cut, queue.popleft()))

        inflight: list = []
        try:
            _submit_more()
            for seg_index in order:
                if self.cancelled:
                    break
                with cv:
                    while seg_index not in ready and not self.cancelled:
                        cv.wait(timeout=0.3)
                    r = ready.pop(seg_index, None)
                if r is None:                    # 取消了，剩下的段不等了
                    break
                self._after_segment(row, r)
                if (do_frames and not self.cancelled
                        and r.status in ("done", "skipped")):
                    seg = by_idx.get(seg_index)
                    if seg is not None:
                        self._extract_one(row, info, seg, r, frames_root, job_dir,
                                          meta_dir, frames_log_dir)
                        # 张数按「段内帧数」算，同一段在任何镜头上都应当是同一张数
                        want = sampling.expected_count(
                            s.sampling_mode, arg, seg.dur, r.frames, info.fps_float,
                            s.skip_first_frame)
                        if r.frames_extracted and r.frames_extracted != want:
                            self.log_signal.emit(
                                "warn", f"段 {r.seg_index:04d} 抽帧 "
                                        f"{r.frames_extracted} 张，按帧数应为 {want} 张"
                                        f"（差 {r.frames_extracted - want}）")
                _submit_more()                   # 消费一段补一段（背压）
                done_segs += 1
                self.seg_progress.emit(row, done_segs, total_segs)
        finally:
            if self.cancelled:
                for fut in inflight:
                    fut.cancel()
            pool.shutdown(wait=True)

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

    @staticmethod
    def _next_seq(frames_dir: str, prefix: str, ext: str) -> int:
        """动作文件夹里本前缀已占的最大序号（没有则 0），下一段的序号接着排。"""
        head = f"{prefix}_"
        best = 0
        try:
            names = os.listdir(frames_dir)
        except OSError:
            return 0
        for name in names:
            if not (name.startswith(head) and name.lower().endswith(ext)):
                continue
            # 兼容两种命名：新名「前缀_0001.jpg」、旧名「前缀_0001_18-03-10-000.jpg」
            m = re.match(r"(\d+)(?:_|\.[A-Za-z0-9]+$)", name[len(head):])
            if m:
                best = max(best, int(m.group(1)))
        return best

    @staticmethod
    def _index_names(meta_dir: str, frames_dir: str, seg_idx: int) -> list[str]:
        """从段级清单里拿本段的图片文件名（_记录 里的新版 / 图片目录里的旧版都认）。"""
        for base in (meta_dir, frames_dir):
            path = os.path.join(base, f"_index_seg{seg_idx:04d}.csv")
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8-sig", newline="") as f:
                    reader = csv.reader(f)
                    head = next(reader, [])
                    col = head.index("文件名") if "文件名" in head else 0
                    names = [row[col] for row in reader if row and len(row) > col
                             and row[col]]
                if names:
                    return names
            except (OSError, IndexError):
                continue
        return []

    def _extract_one(self, row: int, info, seg, r: SegmentRow,
                     frames_root: str, task_dir: str, meta_dir: str = "",
                     log_dir: str = "") -> None:
        s = self.settings
        if r.status not in ("done", "skipped"):
            return
        seg_path = os.path.join(task_dir, r.rel_path)
        if not os.path.exists(seg_path):
            return
        # 图片平铺在 <主目录>\<方向>\<镜头文件夹>\<动作名>\（frames_root 已含动作名）；
        # 段级清单/失败清单藏进 _记录（meta_dir），动作文件夹里只留汇总版 _index.csv
        frames_dir = frames_root
        os.makedirs(frames_dir, exist_ok=True)
        meta_dir = meta_dir or task_dir
        frame_log_dir = log_dir or os.path.join(meta_dir, "logs")
        os.makedirs(frame_log_dir, exist_ok=True)
        prefix = build_frame_prefix(self._cam_name or self._task_name or "任务")
        arg = sampling_arg(s)
        ext = "." + (s.image_format or "jpg")
        # 换个模式 / 参数 / 格式就得重抽，但只认「上次也是同一套口径」的完成记录
        mode_key = f"{s.sampling_mode}:{arg:g}:{ext}"
        try:
            prev = RunState(meta_dir).data.get("frames", {}).get(str(seg.idx), {})
            if prev.get("status") == "done" and prev.get("mode") == mode_key:
                names = self._index_names(meta_dir, frames_dir, seg.idx)
                if names and all(os.path.isfile(os.path.join(frames_dir, n))
                                 for n in names):
                    self._purge_stale_frames(frames_dir, ext, prefix)
                    self.frames_done.emit(row, seg.idx,
                                          [os.path.join(frames_dir, n) for n in names])
                    r.frames_extracted = len(names)
                    r.frames_dir = os.path.relpath(frames_dir, task_dir)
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
                log_path=os.path.join(frame_log_dir, f"seg_{seg.idx:04d}_frames.log"),
                fps=info.fps_float, mode=s.sampling_mode, quantity=arg,
                ext=ext, retries=s.frame_retries,
                dense_threshold=s.dense_threshold,
                alt_source=seg_path,
                index_name=f"_index_seg{seg.idx:04d}.csv",
                failures_name=f"_failures_seg{seg.idx:04d}.csv",
                index_dir=meta_dir,
                seq_start=self._next_seq(frames_dir, prefix, ext),
                on_note=lambda msg: self.log_signal.emit("info", msg),
            )
            status = "partial" if res.failures else "done"
            if res:
                r.frames_extracted = len(res)
                r.frames_dir = os.path.relpath(frames_dir, task_dir)
                self._purge_stale_frames(frames_dir, ext, prefix)
                self.frames_done.emit(row, seg.idx, [p for p, _ in res.items])
                self.log_signal.emit("info", f"段 {seg.idx:04d} 抽帧 {len(res)} 张"
                                              f"{'（密集）' if res.strategy == 'dense' else ''}")
            if res.rescued:
                self.rescued_total += len(res.rescued)
                pts = "、".join(f"#{r2['idx']}（{r2['note']}）" for r2 in res.rescued[:6])
                more = "…" if len(res.rescued) > 6 else ""
                self.log_signal.emit(
                    "warn", f"段 {seg.idx:04d} 有 {len(res.rescued)} 张是兜底取到的："
                            f"{pts}{more}；明细见 _记录\\_index_seg{seg.idx:04d}.csv 的「备注」列")
            if res.failures:
                self.failed_frames += len(res.failures)
                self.log_signal.emit(
                    "warn", f"段 {seg.idx:04d} 有 {len(res.failures)} 张没抽出来，"
                            f"汇总见 {os.path.relpath(frames_dir, task_dir)}\\_failures.csv")
            if res or res.failures:
                with self._lock:
                    state = RunState(meta_dir)
                    state.mark_frames(seg.idx, status=status, count=len(res),
                                      dir=r.frames_dir, interval=arg, mode=mode_key,
                                      failures=len(res.failures))
        except Exception as exc:  # noqa: BLE001
            self.log_signal.emit("error", f"段 {seg.idx:04d} 抽帧失败：{exc}")
