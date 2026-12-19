"""后台任务线程：探测 → 规划 → 切段 → 抽帧 → 校验 → 写清单。"""
from __future__ import annotations

import csv
import ctypes
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import threading
import tempfile
import time
import traceback
from collections import Counter, OrderedDict, deque
from contextlib import contextmanager
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import asdict, replace
from fractions import Fraction

from PyQt6.QtCore import QThread, pyqtSignal

from . import sampling
from .config import Settings, params_fingerprint, sampling_arg
from .clock import (_Ocr, _frame_probe, clock_ranges_to_pts, clock_stamp,
                    find_pts_for_epoch, load_cached_clock, read_clock)
from .extractor import extract_segment, _offsets, clock_sampling
from .visual_scan import excluded_samples, saved_findings, serious_overlap
from .ffmpeg_bin import run_ffmpeg, update_volume_cap_override, volume_cap_override
from .joiner import overlaps_filled_gap, read_join_gaps
from .landing_cache import LandingCache
from .manifest import (DIR_FRAMES, DIR_IMAGE, DIR_META, DIR_PENDING, DIR_RECORD,
                       DIR_SEGMENTS, DIR_VIDEO, RunState, SegmentRow,
                       build_frame_prefix, build_plan_id, build_seg_name,
                       camera_short, camera_tag, clean_component, frame_index_names,
                       load_payload, rows_from_payload, segments_from_payload,
                       numbered_task_names, task_identity, task_segment_name, task_storage_name,
                       update_frames, update_row_from_file, write_manifest)
from .paths import logs_dir  # noqa: F401  (保留给日志路径扩展)
from .phase_policy import detect_phase_profile
from .pending import descriptor_base, frame_retry_records, mark_frame_fixed, read_descriptor, resolve_in_place
from .planner import (PlanStats, Segment, parse_ranges, plan, plan_ranges,
                      resolve_targets)
from .preflight import PreflightError, check_writable, free_gb
from .proc_guard import (GATE, STALLS, kill_all,
                         live_pids, resolve_low_spec, resume_all, suspend_all,
                         available_memory_gb as _available_memory_gb,
                         set_encode_thread_cap)
from .probe import keyframe_stats, list_keyframes, probe_media, verify_segment
from .quality import pct_to_qv
from .segmenter import (benchmark_auto_encoder, build_encode_cmd, container_for, retime_segment,
                        run_segment, selected_encoder, tail_error, measured, tuned_phase)
from .task_outputs import remember_frame_export
from .timecode import format_clock, job_clock_ranges, marked_master_range, parse_clock_ranges
from .verify import verify_output_osd


def _is_disk_full(text: str) -> bool:
    """识别 ffmpeg / 系统的「磁盘写满」错误，给出人话提示。"""
    low = (text or "").lower()
    return ("no space left" in low or "errno 28" in low or "winerror 112" in low
            or "not enough space" in low or "磁盘空间不足" in (text or ""))


def _process_memory_mb() -> float:
    """当前进程工作集；低配置机器上用于发现长期任务的内存峰值。"""
    if os.name != "nt":
        try:
            import resource
            return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0
        except Exception:  # noqa: BLE001
            return 0.0

    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    try:
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        get_current = kernel32.GetCurrentProcess
        get_current.restype = ctypes.c_void_p
        get_memory = psapi.GetProcessMemoryInfo
        get_memory.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ProcessMemoryCounters),
            ctypes.c_ulong,
        ]
        get_memory.restype = ctypes.c_int
        handle = get_current()
        ok = get_memory(handle, ctypes.byref(counters), counters.cb)
        return counters.WorkingSetSize / (1024 * 1024) if ok else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


class _ResourceSampler:
    """低频采样当前任务的进程 CPU/内存峰值，不干扰业务线程。"""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._cpu_samples: list[float] = []
        self._memory_samples: list[float] = []
        self._available_samples: list[float] = []
        self._last_cpu = time.process_time()
        self._last_at = time.monotonic()

    def start(self) -> "_ResourceSampler":
        self._thread.start()
        return self

    def _run(self) -> None:
        cpu_count = max(1, os.cpu_count() or 1)
        while not self._stop.wait(0.5):
            now = time.monotonic()
            cpu_now = time.process_time()
            span = max(1e-6, now - self._last_at)
            self._cpu_samples.append(
                max(0.0, min(100.0, (cpu_now - self._last_cpu) / span / cpu_count * 100.0)))
            self._last_cpu, self._last_at = cpu_now, now
            self._memory_samples.append(_process_memory_mb())
            self._available_samples.append(_available_memory_gb())

    def stop(self) -> dict:
        self._stop.set()
        self._thread.join(timeout=2.0)
        cpu_avg = (sum(self._cpu_samples) / len(self._cpu_samples)
                   if self._cpu_samples else 0.0)
        cpu_peak = max(self._cpu_samples, default=0.0)
        memory_peak = max(self._memory_samples, default=_process_memory_mb())
        available_min = (min(x for x in self._available_samples if x > 0)
                         if any(x > 0 for x in self._available_samples) else 0.0)
        return {
            "cpu_avg": cpu_avg,
            "cpu_peak": cpu_peak,
            "memory_peak_mb": memory_peak,
            "available_min_gb": available_min,
        }


class FollowerShortageError(RuntimeError):
    """跟随镜头素材不足，需要放进待调整目录人工处理。"""

    def __init__(self, segment: Segment | None, required: int, available: int,
                 pair: tuple[float, float], reason: str,
                 start_pts: float = 0.0, *, segment_index: int = 1):
        super().__init__(reason)
        self.segment = segment
        self.segment_index = segment.idx if segment is not None else segment_index
        self.required = int(required)
        self.available = max(0, int(available))
        self.pair = pair
        self.reason = reason
        self.start_pts = float(start_pts)


class OsdUnreadableError(RuntimeError):
    """主镜头画面时间不可读：当前文件快速失败，不影响批次后续文件。"""


class EncodeAhead:
    """仅跨相邻两条任务传递临时视频，清单、验收和正式文件仍由原流程管理。"""

    def __init__(self, root, files, job):
        self.root = root
        self.files = tuple(files)
        self.identity = self._identity(job)
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.entries = {}
        self.finished = set()
        self.plans = []

    @staticmethod
    def _identity(job):
        return (job.get("master"), job.get("ranges"), marked_master_range(job))

    def matches(self, root, files, job):
        return (not self.stop.is_set() and self.root == root and self.files == tuple(files)
                and self.identity == self._identity(job))

    @staticmethod
    def _key(info, seg, ext, settings):
        st = os.stat(info.path)
        args = build_encode_cmd(info, seg, "", ext, settings, settings.keep_pts)
        return (st.st_size, st.st_mtime_ns, tuple(args[:-1]))

    @staticmethod
    def _discard(path):
        # 只清理 mkdtemp 为这个进程分配的文件；目录非空时保留。
        try:
            os.unlink(path)
        except OSError:
            pass
        try:
            os.rmdir(os.path.dirname(path))
        except OSError:
            pass

    def cancel(self):
        self.stop.set()
        with self.lock:
            self.plans.clear()
            entries, self.entries = self.entries, {}
        for future, path, _ in entries.values():
            future.add_done_callback(lambda _, target=path: self._discard(target))

    def offer(self, *, finished=None, plans=None):
        """切点已算好且本条各路均编码完毕才提交，最多占用两路。"""
        with self.lock:
            if self.stop.is_set():
                return
            if finished is not None:
                self.finished.add(finished)
            if plans:
                self.plans = plans
            if len(self.finished) < len(self.files) or not self.plans or self.entries:
                return
            plans, self.plans = self.plans, []
            pool = ThreadPoolExecutor(max_workers=len(plans), thread_name_prefix="next-encode")
            try:
                for info, seg, ext, settings in plans:
                    key = self._key(info, seg, ext, settings)
                    if key in self.entries:
                        continue
                    folder = tempfile.mkdtemp(prefix=".next-", dir=os.path.join(self.root, DIR_RECORD))
                    path = os.path.join(folder, "video." + ext)
                    position = [0.0]
                    try:
                        future = pool.submit(self._encode, key, info, seg, path, position)
                    except Exception:
                        self._discard(path)
                        raise
                    self.entries[key] = future, path, position
            finally:
                pool.shutdown(wait=False)

    def _encode(self, key, info, seg, path, position):
        if self.stop.is_set():
            return False
        rc, _ = run_ffmpeg(
            [*key[2], path], cancel=self.stop, kind="gpu", tag="下一条预编码",
            hard_timeout=seg.dur * 20 + 300, io_paths=(info.path, path),
            on_progress=lambda t: position.__setitem__(0, t))
        return rc == 0 and os.path.getsize(path) > 0

    def claim(self, info, seg, ext, settings, output, progress):
        """只有源文件版本和完整编码命令一致时才接收；不覆盖已有输出。"""
        try:
            key = self._key(info, seg, ext, settings)
        except (OSError, ValueError, KeyError):
            return False
        with self.lock:
            entry = self.entries.pop(key, None)
        if entry is None:
            return False
        future, path, position = entry
        try:
            while not future.done():
                if self.stop.wait(0.2):
                    return False
                progress(position[0])
            if (not future.result() or self.stop.is_set() or os.path.exists(output)
                    or self._key(info, seg, ext, settings) != key):
                return False
            os.rename(path, output)
            return True
        except Exception:
            return False
        finally:
            future.add_done_callback(lambda _: self._discard(path))


class JobWorker(QThread):
    encoder_detected = pyqtSignal(object)
    log_signal = pyqtSignal(str, str)            # level, message
    file_started = pyqtSignal(int, str)          # row, path
    task_started = pyqtSignal(int, int)          # task row (0-based), task count
    task_finished = pyqtSignal(int, str)         # 任务行，completed / failed / stopped
    probe_done = pyqtSignal(int, dict)           # row, info
    plan_ready = pyqtSignal(int, list, dict)     # row, segments, stats
    seg_started = pyqtSignal(int, int, str)      # row, seg_idx, name
    seg_done = pyqtSignal(int, int, dict)        # row, seg_idx, row_dict
    segment_issue = pyqtSignal(str, int, str, str, bool, float)  # 素材、段号、原因、目录、待调整、原片位置
    segment_activity = pyqtSignal()               # 分段 FFmpeg 仍在正常输出，供阶段看门狗续期
    camera_progress = pyqtSignal(int, int, float, float)  # 任务、镜头、编码比例、抽帧比例（负值表示无需抽帧）
    seg_progress = pyqtSignal(int, int, int)     # row, 已完成段数, 总段数
    frames_done = pyqtSignal(int, int, list)     # row, seg_idx, [paths]
    file_done = pyqtSignal(int, bool, str)       # row, ok, message
    overall = pyqtSignal(int, int, float)        # 已完成文件, 总文件, 当前文件进度 0..1
    task_profile = pyqtSignal(int, dict)         # 任务行, 阶段耗时/镜像数/内容秒数
    preplan_progress = pyqtSignal(int, int, str) # 当前预规划文件, 文件总数, 说明
    finished_all = pyqtSignal(bool, str)

    @property
    def _phase_stats(self) -> dict[str, float]:
        return getattr(self._file_state, "phase_stats", {})

    @_phase_stats.setter
    def _phase_stats(self, value: dict[str, float]) -> None:
        self._file_state.phase_stats = value

    @property
    def _clock_errors(self) -> list[dict]:
        return getattr(self._file_state, "clock_errors", [])

    @_clock_errors.setter
    def _clock_errors(self, value: list[dict]) -> None:
        self._file_state.clock_errors = value

    @property
    def _cam_name(self) -> str:
        return getattr(self._file_state, "cam_name", "")

    @_cam_name.setter
    def _cam_name(self, value: str) -> None:
        self._file_state.cam_name = value

    @property
    def _cam_tag(self) -> str:
        return getattr(self._file_state, "cam_tag", "")

    @_cam_tag.setter
    def _cam_tag(self, value: str) -> None:
        self._file_state.cam_tag = value

    @property
    def _last_extract_timings(self) -> dict[str, float]:
        return getattr(self._file_state, "last_extract_timings", {})

    @_last_extract_timings.setter
    def _last_extract_timings(self, value: dict[str, float]) -> None:
        self._file_state.last_extract_timings = value

    @property
    def _thread_budget_hint(self) -> int:
        return int(getattr(self._file_state, "thread_budget_hint", 0) or 0)

    @_thread_budget_hint.setter
    def _thread_budget_hint(self, value: int) -> None:
        self._file_state.thread_budget_hint = int(value)

    def __init__(self, files: list[str], settings: Settings, output_root: str,
                 task: str = "both", batch_dir: str = "", master: str = "",
                 parent=None, jobs: list[dict] | None = None,
                 job_dirs: list[str] | None = None,
                 frames_output_root: str = "",
                 volume_cap: int | None = None,
                 queued_next_job: dict | None = None):
        super().__init__(parent)
        self._file_state = threading.local()
        self._cut_pool = None
        self._verify_slots = threading.BoundedSemaphore(max(1, min(3, (os.cpu_count() or 4) // 4)))
        self.files = list(files)
        self.settings = settings
        self.output_root = output_root
        self.task = task                          # segment | frames | both
        self.batch_dir = batch_dir                # 任务文件夹的父目录（输出根），空则用 output_root
        self.master = master or ""                # 没有 jobs 时的主镜头（兼容旧调用）
        self.jobs = list(jobs or [])              # [{ranges, master, label}, ...]
        self._scan_findings = {}
        self._queued_next_job = dict(queued_next_job) if queued_next_job else None
        self.ahead_in: EncodeAhead | None = None
        self.ahead_out: EncodeAhead | None = None
        self.job_dirs = list(job_dirs or [])      # 兼容旧参数：主目录版不再按任务分目录
        self.frames_output_root = frames_output_root.strip()
        self.volume_cap = volume_cap
        self._runtime_lock = threading.Lock()
        self._runtime_changed = threading.Event()
        self._pending_detail_settings: dict | None = None
        self.scan_priority_hold = threading.Event()
        self.scan_priority_waiting = threading.Event()
        self._priority_lock = threading.Lock()
        self._output_threads = set()
        self._parked_threads = set()
        self._runtime_concurrency = max(
            1, min(4, int(volume_cap or self.settings.concurrency or 1)))
        self._master: dict | None = None          # 当前任务主镜头算出的切分基准
        self._camera_timing_start = 0.0
        self._master_basis_time: float | None = None
        self._job_dir = ""                        # 当前主目录（所有任务共用）
        self._job_meta = {"idx": 1, "label": "", "master": ""}   # 当前任务（映射记录用）
        self._map_rows: list[dict] = []           # 内置时间 ↔ 本镜头 PTS 的映射记录（全批次累积）
        self._tags: dict[str, str] = {}           # 图片名前缀 → 源文件路径（重名时加后缀）
        self._task_name = ""                      # 当前动作名，含主轨内的同名编号
        self._rec_name = ""                       # _记录 里的任务文件夹名
        self._storage_name = ""                   # 视频和抽帧目录共用的落盘名
        self._job_identity = ""                   # 任务编号+名称+时间段+主镜头+源文件签名
        self._cam_name = ""                       # 旧图片名前缀，补抽时兼容续号
        self._cam_tag = ""                        # 当前镜头文件夹名（左置/右对应）
        self._used_task_dirs: set[str] = set()     # 本次运行已占用的记录目录（防重名互覆）
        self._used_seg_names: dict[str, set[str]] = {}   # 段目录 → 已占用段名（同名动作第 2 条起加 _2）
        self._planned_tasks: dict[int, tuple[str, str, str]] = {}
        self._phase_stats: dict[str, float] = {}
        self._endpoint_probes: OrderedDict[str, object] = OrderedDict()
        self._source_media_cache: OrderedDict[str, tuple] = OrderedDict()
        self._clock_cache: OrderedDict[tuple[str, bool], tuple[object, bool]] = OrderedDict()
        self._landing_cache: OrderedDict[tuple[str, float], float | None] = OrderedDict()
        self._landing_store = LandingCache()
        self._low_spec = resolve_low_spec(
            self.settings.performance_mode,
            disk_paths=[*self.files, self.batch_dir or self.output_root])
        self._source_cache_limit = 16 if self._low_spec else 64
        self._probe_cache_limit = 8 if self._low_spec else 16
        self._cancel = threading.Event()
        self._pause = threading.Event()
        self._pause.set()                        # set 表示允许继续
        self._lock = threading.Lock()
        self._segment_activity_lock = threading.Lock()
        self._media_seconds = 0.0
        self._sample_started = time.monotonic()
        self._segment_activity_at = 0.0
        self._progress_job = -1
        self._stats_lock = threading.Lock()
        self._verify_lock = threading.Lock()
        self._master_plan_ready = threading.Event()
        self._master_verify_ready = threading.Event()
        self._parallel_followers = False
        self._warm_lock = threading.Lock()
        self._warm_inflight: dict[tuple[str, object], Future] = {}
        self._warm_stop = threading.Event()
        self._warm_thread: threading.Thread | None = None
        self._warm_seen: set[tuple[str, float]] = set()
        self._warm_next_job: dict | None = None
        self._phase_profile = detect_phase_profile(
            encoder=self.settings.hardware_encoder or "cpu",
            gpu_sessions=self.settings.gpu_sessions or 0,
            io_bound=self.settings.precision_mode == "copy",
            source_paths=self.files,
            output_paths=[self.batch_dir or self.output_root])
        self.current_proc = None
        self._dynamic_load_level = 0
        self._dynamic_load_changed_at = 0.0
        self._base_limit = 1
        self._cpu_count = os.cpu_count() or 4
        self.rescued_total = 0                   # 兜底取到的张数（全批次）
        self.failed_frames = 0                   # 三层重试 + 兜底后仍失败的张数
        self._clock_errors: list[dict] = []
        self._last_extract_timings: dict[str, float] = {}

    # ---------- 控制 ----------
    def sample_throughput(self):
        """每秒处理的视频秒数，排除不同镜头的绝对时间戳起点。"""
        with self._segment_activity_lock:
            now = time.monotonic()
            elapsed = now - self._sample_started
            if elapsed < 2:
                return None
            rate = self._media_seconds / elapsed
            self._media_seconds = 0.0
            self._sample_started = now
            return rate or None

    def _emit_segment_activity(self, _seconds: float | None = None) -> None:
        """把 FFmpeg 实际进度低频转成阶段心跳，避免正常长段被看门狗误杀。"""
        now = time.monotonic()
        with self._segment_activity_lock:
            if now - self._segment_activity_at < 0.75:
                return
            self._segment_activity_at = now
        self.segment_activity.emit()

    def pause(self) -> None:
        self._pause.clear()
        count = suspend_all(output_only=True)
        self.log_signal.emit(
            "info", f"已暂停：{count} 个当前进程已立即挂起，继续时从原位置接着跑")

    def resume(self) -> None:
        count = resume_all(output_only=True)
        self._pause.set()
        self.log_signal.emit("info", f"已继续：恢复 {count} 个进程")

    def cancel(self, *, force_cleanup: bool = True) -> None:
        self._cancel.set()
        for ahead in (self.ahead_in, self.ahead_out):
            if ahead:
                ahead.cancel()
        self._pause.set()
        resume_all(output_only=True)
        self.log_signal.emit("warn", "正在停止，等待当前 ffmpeg 退出…")
        # 切套后不能再全局强杀，否则可能误停下一套刚启动的进程。
        if force_cleanup:
            threading.Thread(target=self._force_stop, daemon=True).start()

    def _force_stop(self, grace: float = 6.0) -> None:
        """先给 6 秒体面退出，还不走就强杀 —— 免得「停止」按下去半天没反应，
        也免得关了程序还有 ffmpeg 赖在后台占着输出文件。

        强杀后再补一轮：取消瞬间可能正好有抽帧线程刚登记新进程，第一轮快照
        抓不到它；现在取消事件已传到抽帧和 ffmpeg，补这一轮只为兜底。
        """
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if not live_pids():
                return
            time.sleep(0.3)
        n = kill_all(output_only=True)
        if n:
            self.log_signal.emit("warn", f"已强制结束 {n} 个未响应的 ffmpeg 进程")
        time.sleep(0.4)
        rest = kill_all(output_only=True)
        if rest:
            self.log_signal.emit("warn", f"补杀 {rest} 个刚启动的 ffmpeg 进程")

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def _wait_if_paused(self, stop: threading.Event | None = None) -> bool:
        while not self._pause.wait(timeout=0.2):
            if self.cancelled or (stop is not None and stop.is_set()):
                return False
        return not (self.cancelled or (stop is not None and stop.is_set()))

    def _task_identity(self, no: int, name: str, ranges_text: str,
                       master: str) -> str:
        """生成跨重启稳定的任务身份，用于区分同名但不是同一批次的视频。"""
        return task_identity(self.files, no, name, ranges_text, master)

    @staticmethod
    def _existing_state_identities(root: str, name: str) -> tuple[bool, bool]:
        """返回(目录或视频已占用, 找到同身份状态)。"""
        record_root = os.path.join(root, DIR_RECORD)
        occupied = False
        matching = False
        try:
            cameras = os.listdir(record_root)
        except OSError:
            cameras = []
        for camera in cameras:
            meta = os.path.join(record_root, camera, name, "state.json")
            if not os.path.exists(meta):
                continue
            occupied = True
            try:
                with open(meta, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                continue
            if data.get("job_identity"):
                matching = True
                return occupied, matching
        if occupied:
            return True, False
        lowered = name.lower()
        try:
            directions = os.listdir(root)
        except OSError:
            return False, False
        for direction in directions:
            base = os.path.join(root, direction)
            if direction in (DIR_RECORD, DIR_PENDING) or not os.path.isdir(base):
                continue
            try:
                cameras = os.listdir(base)
            except OSError:
                continue
            for camera in cameras:
                folder = os.path.join(base, camera)
                if not os.path.isdir(folder):
                    continue
                try:
                    names = os.listdir(folder)
                except OSError:
                    continue
                if any(os.path.splitext(n)[0].lower() == lowered for n in names):
                    return True, False
        return False, False

    def _claim_task_storage_name(self, root: str, base: str,
                                 identity: str) -> str:
        """编号在整批预检时统一分配，单条重试沿用已保存的名称。"""
        used_key = os.path.normcase(os.path.abspath(root))
        self._used_task_dirs.add(f"{used_key}|{base.lower()}")
        return base

    @staticmethod
    def _state_identity_matches(root: str, name: str, identity: str) -> bool:
        record_root = os.path.join(root, DIR_RECORD)
        try:
            cameras = os.listdir(record_root)
        except OSError:
            return False
        found = False
        for camera in cameras:
            meta = os.path.join(record_root, camera, name, "state.json")
            if not os.path.isfile(meta):
                continue
            try:
                with open(meta, "r", encoding="utf-8") as f:
                    if json.load(f).get("job_identity") == identity:
                        found = True
                    else:
                        return False
            except (OSError, ValueError):
                return False
        return found

    def _preflight_batch(self, jobs: list[dict]) -> bool:
        """开跑前集中检查素材、区间和输出身份，避免跑到中途才发现问题。"""
        errors: list[str] = []
        warnings: list[str] = []
        if not self.files:
            errors.append("输入队列为空")
        source_info = {}
        for source in self.files:
            if not os.path.isfile(source):
                errors.append(f"素材不存在：{source}")
            elif not os.access(source, os.R_OK):
                errors.append(f"素材不可读：{source}")
            else:
                try:
                    source_info[source] = probe_media(source)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"素材探测失败：{source}（{exc}）")

        planned: dict[int, tuple[str, str, str]] = {}
        names = Counter()
        total_span = 0.0
        ranges_all: list[tuple[float, float, int]] = []
        numbered = numbered_task_names(jobs)
        for index, job in enumerate(jobs, 1):
            no = int(job.get("no") or index)
            ranges_text = str(job.get("ranges") or "")
            ranges_input = ranges_text or self.settings.custom_ranges
            selection = marked_master_range(job)
            try:
                ranges = job_clock_ranges(job, ranges_input)
            except ValueError as exc:
                errors.append(f"任务 {no:02d} 时间段无效：{exc}")
                continue
            if not ranges:
                errors.append(f"任务 {no:02d} 没有有效时间段")
                continue
            for start, end in ([selection[1]] if selection else ranges):
                if end <= start:
                    errors.append(
                        f"任务 {no:02d} 终点不大于起点：{format_clock(start)}"
                        f"-{format_clock(end)}")
                total_span += max(0.0, end - start)
                if not selection:
                    ranges_all.append((start, end, no))
            master = str(job.get("master") or "")
            if master and not any(
                    os.path.normcase(os.path.abspath(master))
                    == os.path.normcase(os.path.abspath(p)) for p in self.files):
                warnings.append(f"任务 {no:02d} 的主镜头不在输入队列，已按自动处理")
            base = numbered[index - 1] or task_storage_name(job, no, ranges_input)
            names[(master, job.get("name") or base)] += 1
            identity = self._task_identity(no, base, ranges_input, master)
            planned[id(job)] = (
                base, self._claim_task_storage_name(
                    self.batch_dir, base, identity), identity)
            # 已有时钟缓存时提前验证每个目标区间能否在四路素材中定位。
            for source, info in source_info.items():
                if selection:
                    if (os.path.normcase(os.path.abspath(source)) == os.path.normcase(os.path.abspath(selection[0]))
                            and selection[1][1] > info.duration + 1e-3):
                        errors.append(f"任务 {no:02d} 的主镜头选区超出视频范围")
                    continue
                anchor = load_cached_clock(source)
                if anchor is None or not anchor.ok:
                    continue
                mapped, _notes, _day0, _pairs = clock_ranges_to_pts(
                    ranges, anchor, info.duration, info.fps_float)
                if not mapped:
                    message = f"任务 {no:02d} 在 {camera_tag(source)} 镜头中没有可用的画面区间"
                    if master and os.path.normcase(os.path.abspath(source)) != os.path.normcase(
                            os.path.abspath(master)):
                        warnings.append(message + "，该跟随镜头将单独检查")
                    else:
                        errors.append(message)

        ordered = sorted(ranges_all)
        for left, right in zip(ordered, ordered[1:]):
            if right[0] < left[1] - 1e-6:
                warnings.append(
                    f"任务 {left[2]:02d} 与 {right[2]:02d} 的时间段重叠")
        for message in warnings[:20]:
            self.log_signal.emit("warn", "预检：" + message)
        if len(warnings) > 20:
            self.log_signal.emit(
                "warn", f"预检：其余 {len(warnings) - 20} 条提醒已省略")
        if errors:
            for message in errors[:30]:
                self.log_signal.emit("error", "预检失败：" + message)
            if len(errors) > 30:
                self.log_signal.emit(
                    "error", f"预检失败：其余 {len(errors) - 30} 条已省略")
            return False

        self._planned_tasks = planned
        duplicate_groups = sum(1 for count in names.values() if count > 1)
        self.log_signal.emit(
            "ok",
            f"预检通过：{len(jobs)} 条任务 × {len(self.files)} 路 = "
            f"{len(jobs) * len(self.files)} 个输出｜"
            f"内容总时长 {total_span:.1f}s｜"
            f"同名组 {duplicate_groups}｜已分配唯一落盘名")
        return True

    # ---------- 主流程 ----------
    def run(self) -> None:
        manual = self.settings.performance_mode == "custom"
        try:
            with volume_cap_override(self._runtime_concurrency if manual else None, owner=self):
                self._run()
        finally:
            if self.ahead_in:
                self.ahead_in.cancel()

    def set_runtime_concurrency(self, value: int) -> None:
        """运行中修改目标；新增线程在后续提交点逐步补入。"""
        target = max(1, min(4, int(value)))
        with self._runtime_lock:
            changed = target != self._runtime_concurrency
            self._runtime_concurrency = target
            if changed:
                GATE.set_job_limit(1 if self._dynamic_load_level else target)
        update_volume_cap_override(target, owner=self, step_seconds=0)
        if changed:
            self._runtime_changed.set()
            self.log_signal.emit("info", f"分段并发运行中调整：目标 {target} 路")

    def queue_detail_settings(self, changes: dict) -> None:
        """四路同一任务使用同一份输出参数，在下一条任务启动前更新。"""
        with self._runtime_lock:
            self._pending_detail_settings = {**(self._pending_detail_settings or {}), **changes}

    def performance_pending(self) -> bool:
        with self._runtime_lock:
            return "performance_mode" in (self._pending_detail_settings or {})

    def _take_detail_settings(self) -> bool:
        with self._runtime_lock:
            changes = self._pending_detail_settings
            self._pending_detail_settings = None
        if not changes:
            return False
        self.settings = replace(self.settings, **changes)
        return True

    def _sync_priority_waiting(self):
        # 只有全部镜头、切段和预取线程都已收尾，才能交出共享额度。
        if (self.scan_priority_hold.is_set() and self._parked_threads
                and self._output_threads <= self._parked_threads):
            self.scan_priority_waiting.set()
        else:
            self.scan_priority_waiting.clear()

    @contextmanager
    def _output_participant(self):
        ident = threading.get_ident()
        with self._priority_lock:
            self._output_threads.add(ident)
        try:
            yield self._yield_to_priority_scan()
        finally:
            with self._priority_lock:
                self._output_threads.discard(ident)
                self._sync_priority_waiting()

    def _yield_to_priority_scan(self) -> bool:
        if not self.scan_priority_hold.is_set():
            return not self.cancelled
        ident = threading.get_ident()
        with self._priority_lock:
            self._parked_threads.add(ident)
            self._sync_priority_waiting()
        while True:
            with self._priority_lock:
                if not self.scan_priority_hold.is_set() or self.cancelled:
                    self._parked_threads.discard(ident)
                    self._sync_priority_waiting()
                    return not self.cancelled
            self._cancel.wait(0.05)

    def _calibrate_encoder(self):
        s = self.settings
        if s.precision_mode == "copy" or self.task == "frames":
            return
        if s.performance_mode != "auto" and s.hardware_encoder != "auto":
            return
        source = self.files[0] if self.files else ""
        if not os.path.isfile(source):
            return
        try:
            codec = benchmark_auto_encoder(
                s, source, cancel=self._cancel, persist=False,
                on_progress=lambda i, n, name, state, elapsed: self.log_signal.emit(
                    "info", f"编码检测 {i}/{n} {name} {'测速中' if state == 'start' else state}"))
        except Exception as exc:
            self.log_signal.emit("warn", f"编码测速失败，使用保守并发：{exc}")
            s.encoder_trials = {}
            if s.hardware_encoder == "auto":
                s.auto_encoder_choice = "cpu"
            return
        if self.cancelled:
            return
        result = measured(s, codec)
        if not result and s.performance_mode == "auto":
            s.concurrency = self._runtime_concurrency = 1
            self.log_signal.emit("info", "当前编码器没有本机并发记录，暂用 1 路，可手动重新检测")
        if result and s.performance_mode == "auto":
            self._runtime_concurrency = s.concurrency = result["workers"]
            s.gpu_sessions = 0 if codec == "cpu" else result["workers"]
        self.encoder_detected.emit(replace(s))

    def _run(self) -> None:  # noqa: C901
        ok_count, fail_count = 0, 0
        active_task = None
        resource_sampler = None
        try:
            # 不再建「批次_时间戳」这层：任务文件夹直接挂在输出根下，
            # 一条任务 = 一个能独立拷走的文件夹（视频/图片/清单/logs 全在里面）。
            if not self.batch_dir:
                self.batch_dir = self.output_root
            # 全局进程闸门：切段与抽帧共用一套并发上限。以前是切段自己开 N 路、
            # 抽帧再开 4 路，两层叠加后机械盘被打满，界面跟着一起卡。
            cpu = os.cpu_count() or 4
            io_bound = self.settings.precision_mode == "copy"
            # 按编码方式算本批额度：CPU 编码看核数，硬件编码看 GPU 会话。
            encoder = self.settings.hardware_encoder or "cpu"
            self._phase_profile = detect_phase_profile(
                encoder="cpu" if encoder in ("", "auto") else encoder,
                gpu_sessions=self.settings.gpu_sessions or 0,
                io_bound=io_bound, source_paths=self.files,
                output_paths=[self.batch_dir or self.output_root],
                logical_cores=cpu)
            GATE.set_probe_cap(min(4, self._phase_profile.follower_workers))
            initial_job_limit = (
                self._runtime_concurrency
                if self.settings.performance_mode == "custom"
                else self._phase_profile.segment_workers)
            GATE.set_job_limit(initial_job_limit)
            base_limit = GATE.heavy_capacity
            self._base_limit = base_limit
            self._cpu_count = cpu
            STALLS.take()                     # 清掉上轮的看门狗记录
            self.log_signal.emit(
                "info", f"分段/抽帧准备 · 并发上限 {base_limit} 路")
            if self.task == "frames":
                self._run_frames_only()
                return
            prep_started = time.monotonic()
            jobs = self.jobs or [{"ranges": "", "master": self.master, "label": ""}]
            if not self._preflight_batch(jobs):
                self.finished_all.emit(False, "批次预检未通过，未启动处理")
                return
            preflight_done = time.monotonic()
            if not self._quick_range_check(jobs):
                self.finished_all.emit(False, "时间段与所有素材画面时间范围均不相交")
                return
            range_check_done = time.monotonic()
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
            self._calibrate_encoder()
            if self.cancelled:
                self.finished_all.emit(False, "已停止")
                return
            encoder = selected_encoder(self.settings)
            configured_gpu = int(self.settings.gpu_sessions or 0)
            GATE.set_gpu_sessions(
                configured_gpu or (1 if encoder in ("h264_qsv", "h264_mf") else 2))
            if configured_gpu:
                self.log_signal.emit("info", f"GPU 编码并发上限：{configured_gpu} 路")
            # 自动测速后按最终编码器重算分段阶段。
            self._phase_profile = detect_phase_profile(
                encoder=encoder, gpu_sessions=GATE.gpu_sessions,
                io_bound=io_bound, source_paths=self.files,
                output_paths=[self.batch_dir or self.output_root],
                logical_cores=cpu)
            if self.settings.performance_mode == "auto":
                self._phase_profile = tuned_phase(self._phase_profile, self.settings)
            GATE.set_probe_cap(min(4, self._phase_profile.follower_workers))
            final_job_limit = (
                self._runtime_concurrency
                if self.settings.performance_mode == "custom"
                else self._phase_profile.segment_workers)
            GATE.set_job_limit(final_job_limit)
            # 检测结果通过排队信号同步到 UI，旧的瞬时额度不能固化为整批上限。
            base_limit = final_job_limit
            self._base_limit = base_limit
            self.log_signal.emit(
                "info", f"分段编码 {encoder} · 并发上限 {base_limit} 路")
            master_prep_started = time.monotonic()
            self._prepare_first_master(jobs[0] if jobs else {})
            self.log_signal.emit(
                "info", f"分段启动耗时：预检 {preflight_done - prep_started:.2f}s"
                f"｜范围核对 {range_check_done - preflight_done:.2f}s"
                f"｜输出与编码准备 {master_prep_started - range_check_done:.2f}s"
                f"｜主镜头预规划 {time.monotonic() - master_prep_started:.2f}s")
            total = max(1, len(jobs) * len(self.files))
            done = 0
            run_id = time.strftime("%Y%m%d_%H%M%S")
            self.log_signal.emit(
                "info", f"运行 {run_id}｜主目录 {self.batch_dir}｜{len(jobs)} 条任务"
                        f"（视频/照片按镜头直接铺在主目录里）")
            held_count = 0
            for ji, job in enumerate(jobs, 1):
                if not self._yield_to_priority_scan():
                    break
                if self._take_detail_settings():
                    self._calibrate_encoder()
                    encoder = selected_encoder(self.settings)
                    GATE.set_gpu_sessions(self.settings.gpu_sessions or (
                        1 if encoder in ("h264_qsv", "h264_mf") else 2))
                    self._phase_profile = detect_phase_profile(
                        encoder=encoder, gpu_sessions=GATE.gpu_sessions,
                        io_bound=io_bound, source_paths=self.files,
                        output_paths=[self.batch_dir or self.output_root],
                        logical_cores=cpu)
                    if self.settings.performance_mode == "auto":
                        self._phase_profile = tuned_phase(self._phase_profile, self.settings)
                    GATE.set_probe_cap(min(4, self._phase_profile.follower_workers))
                    if self.settings.performance_mode == "auto":
                        GATE.set_job_limit(self._phase_profile.segment_workers)
                    base_limit = (self._runtime_concurrency if self.settings.performance_mode == "custom"
                                  else self._phase_profile.segment_workers)
                    self._base_limit = base_limit
                    self.log_signal.emit("info", "已应用新的详细设置，本任务四路使用同一套参数")
                active_task = ji - 1
                self._progress_job = active_task
                self.task_started.emit(active_task, len(jobs))
                if self.settings.anomaly_policy in ("hold", "skip"):
                    self._scan_findings = saved_findings(self.batch_dir, self.files)
                    if self.settings.anomaly_policy == "hold":
                        hit = serious_overlap(job, self._scan_findings)
                        if hit:
                            held_count += 1
                            done += len(self.files)
                            self.log_signal.emit("warn", f"任务 {ji} 暂缓：{hit}。复核后可单独开始。")
                            self.task_finished.emit(active_task, "held")
                            active_task = None
                            continue
                self._apply_dynamic_load(cpu, base_limit)
                # 每条任务都重新定基准：主镜头和时间段都可能换成另一组
                self._master = None
                self._tags.clear()
                self._master_selection = marked_master_range(job)
                master = job.get("master") or (self._master_selection[0] if self._master_selection else "")
                ranges_text = job.get("ranges") or ""
                label = job.get("label") or self._range_label(ranges_text)
                no = int(job.get("no") or ji)
                jname = (job.get("name") or "").strip()
                # 没填名称才退回「任务01_时间起__时间止」
                base = clean_component(jname, 40)
                if not base:
                    fallback = clean_component(
                        (label or "").replace("→", "__").replace(" ", ""), 34)
                    base = f"任务{no:02d}" + (f"_{fallback}" if fallback else "")
                planned = self._planned_tasks.get(id(job))
                if planned is None:
                    identity = self._task_identity(no, base, ranges_text, master)
                    rec = self._claim_task_storage_name(
                        self.batch_dir, base, identity)
                else:
                    base, rec, identity = planned
                self._task_name = base
                self._rec_name = rec
                self._storage_name = rec
                self._job_identity = identity
                self._job_dir = self.batch_dir
                self._job_meta = {
                    "idx": no, "no": no, "name": self._task_name, "label": label,
                    "master": camera_tag(master) if master else "自动",
                    "storage_name": rec, "identity": identity,
                }
                self.log_signal.emit(
                    "info", f"任务 {no:02d}/{len(jobs)}「{base}」：{label or '按设置'}"
                            f"｜主镜头 {camera_tag(master) if master else '自动（各镜头各读自己的画面时间）'}"
                            f"｜动作文件夹 {rec}")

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
                task_started_at = time.monotonic()
                resource_sampler = _ResourceSampler().start()
                task_map_start = len(self._map_rows)
                task_ok_count = 0
                task_frame_failures_before = self.failed_frames
                task_phases: dict[str, float] = {}
                next_job = jobs[ji] if ji < len(jobs) else self._queued_next_job
                file_result = self._process_camera_files(
                    order, job_dir=self._job_dir, ranges_text=ranges_text,
                    master=master, lens_master=lens_master,
                    cpu=cpu, base_limit=base_limit, total=total,
                    done_start=done,
                    on_followers_started=(
                        lambda next_job=next_job: self._start_next_master_prefetch(next_job)))
                done = file_result["done"]
                ok_count += file_result["ok"]
                fail_count += file_result["fail"]
                task_ok_count += file_result["ok"]
                for name, seconds in file_result["phases"].items():
                    task_phases[name] = task_phases.get(name, 0.0) + float(seconds)
                if file_result["master_failed"]:
                    self.log_signal.emit(
                        "warn", "主镜头未建立时间基准，已跳过本任务的跟随镜头")
                task_rows = self._map_rows[task_map_start:]
                task_videos = len(task_rows)
                task_images = sum(int(r.get("extracted") or 0)
                                  for r in task_rows)
                task_elapsed = time.monotonic() - task_started_at
                resources = resource_sampler.stop()
                resource_sampler = None
                task_ok = (task_ok_count == len(order)
                           and self.failed_frames == task_frame_failures_before)
                outcome = "completed" if task_ok else ("stopped" if self.cancelled else "failed")
                self.task_finished.emit(active_task, outcome)
                active_task = None
                disk_free = free_gb(self.batch_dir)
                try:
                    spans = [self._master_selection[1]] if self._master_selection else job_clock_ranges(job)
                    task_span = sum(max(0.0, b - a) for a, b in spans)
                except (TypeError, ValueError):
                    task_span = 0.0
                self.task_profile.emit(ji - 1, {
                    "elapsed": task_elapsed,
                    "phases": task_phases,
                    "files": len(order),
                    "span": task_span,
                })
                self.log_signal.emit(
                    "ok" if task_ok else "warn",
                    f"任务耗时 {task_elapsed:.1f}s：#{no:02d}「{base}」"
                    f"｜{task_ok_count}/{len(order)} 个镜头"
                    f"｜视频 {task_videos}｜图片 {task_images}"
                    f"｜{label or '按设置'}"
                    f"｜进程CPU 均 {resources['cpu_avg']:.0f}%"
                    f"/峰 {resources['cpu_peak']:.0f}%"
                    f"｜内存峰 {resources['memory_peak_mb']:.0f}MB"
                    + (f"｜系统可用内存 {resources['available_min_gb']:.1f}GB"
                       if resources["available_min_gb"] > 0 else "")
                    + (f"｜输出盘剩余 {disk_free:.1f}GB" if disk_free >= 0 else ""))
            # 映射记录在整批结束后统一生成，避免每条任务重复重写 CSV/XLSX。
            self._join_endpoint_warm(stop=True)
            self._release_batch_caches()
            self._landing_store.flush()
            self._landing_store.close()
            set_encode_thread_cap(None)
            self._write_mapping(self.batch_dir)
            msg = f"完成 {ok_count} 个文件" + (f" · 失败 {fail_count} 个" if fail_count else "")
            if held_count:
                msg += f" · 异常暂缓 {held_count} 条"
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
            self.finished_all.emit(
                fail_count == 0 and not self.failed_frames and not self.cancelled, msg)
        except Exception as exc:  # noqa: BLE001
            self.log_signal.emit("error", traceback.format_exc())
            if active_task is not None:
                self.task_finished.emit(active_task, "stopped" if self.cancelled else "failed")
            try:
                if resource_sampler is not None:
                    resource_sampler.stop()
                self._join_endpoint_warm(stop=True)
                self._release_batch_caches()
                self._landing_store.flush()
                self._landing_store.close()
            except Exception as cleanup_exc:  # noqa: BLE001
                self.log_signal.emit("error", f"清理批次资源失败：{cleanup_exc}")
            finally:
                set_encode_thread_cap(None)
                self.finished_all.emit(False, f"任务异常：{exc}")

    def _release_batch_caches(self) -> None:
        """释放只在一批任务内复用的媒体、时钟和端点探针缓存。"""
        self._source_media_cache.clear()
        self._clock_cache.clear()
        self._endpoint_probes.clear()
        self._landing_cache.clear()
        self._warm_seen.clear()

    def _apply_dynamic_load(self, cpu: int, base_limit: int,
                            thread_budget: int | None = None) -> None:
        """按磁盘和内存限制后续进程，保留多编码器共享的线程预算。"""
        available = _available_memory_gb()
        if available <= 0:
            level = self._dynamic_load_level
        else:
            level = 2 if available < 1.5 else (1 if available < 2.5 else 0)
        # 降载立即生效；恢复（level 变小）加 20 秒冷却，避免内存抖动时反复升降。
        now = time.monotonic()
        if level != self._dynamic_load_level:
            if level < self._dynamic_load_level and now - self._dynamic_load_changed_at < 20.0:
                level = self._dynamic_load_level
            else:
                self._dynamic_load_changed_at = now
        memory_cap = 1 if level == 2 else (min(2, max(1, cpu // 2)) if level == 1 else None)
        if memory_cap is not None:
            thread_budget = min(thread_budget or memory_cap, memory_cap)
        set_encode_thread_cap(thread_budget)
        with self._runtime_lock:
            previous_level = self._dynamic_load_level
            self._dynamic_load_level = level
            limit = (self._runtime_concurrency
                     if self.settings.performance_mode == "custom" else base_limit)
            GATE.set_job_limit(1 if level else limit)
        if level != previous_level:
            if level == 2:
                self.log_signal.emit(
                    "warn", f"动态降载：可用内存 {available:.1f}GB，"
                            "后续编码改为单进程单线程")
            elif level == 1:
                self.log_signal.emit(
                    "warn", f"动态降载：可用内存 {available:.1f}GB，"
                            "后续编码限制为单进程")
            else:
                self.log_signal.emit(
                    "info", f"动态降载恢复：可用内存 {available:.1f}GB")

    def _source_media(self, path: str):
        """同源多任务只探测一次媒体信息和关键帧。"""
        key = os.path.normcase(os.path.abspath(path))

        def load():
            info = probe_media(path)
            keys = (list_keyframes(path, info.fps_float)
                    if self.task != "frames" else [])
            kstats = keyframe_stats(keys)
            info_dict = info.to_dict()
            info_dict["keyframe"] = kstats
            return info, keys, info_dict, kstats

        value, _reused = self._warm_cached(
            self._source_media_cache, ("media", key), key, load, self._source_cache_limit)
        return value

    def _clock_for(self, path: str, info, s: Settings):
        """同一批任务复用本镜头的 OSD 锚点，避免重复解析和重复扫描。"""
        scan = bool(getattr(s, "scan_jumps", True))
        key = (os.path.normcase(os.path.abspath(path)), scan)
        cached, reused = self._warm_cached(
            self._clock_cache, ("clock", key), key,
            lambda: (read_clock(path, info.duration, scan=scan,
                                peers=tuple(getattr(self, "files", ()))), False),
            self._source_cache_limit)
        return cached[0], reused

    def _warm_cached(self, cache, request_key: tuple[str, object], cache_key,
                     load, max_entries: int):
        """共享锁只保护缓存和在途登记，相同请求共享一次计算。"""
        with self._warm_lock:
            if cache_key in cache:
                if hasattr(cache, "move_to_end"):
                    cache.move_to_end(cache_key)
                return cache[cache_key], True
            request = self._warm_inflight.get(request_key)
            owns_request = request is None
            if owns_request:
                request = self._warm_inflight[request_key] = Future()
        if not owns_request:
            return request.result(), True
        try:
            value = load()
            with self._warm_lock:
                self._cache_put(cache, cache_key, value, max_entries)
            request.set_result(value)
            return value, False
        except BaseException as exc:
            request.set_exception(exc)
            raise
        finally:
            with self._warm_lock:
                self._warm_inflight.pop(request_key)

    @staticmethod
    def _cache_put(cache: OrderedDict, key, value, limit: int) -> None:
        cache[key] = value
        if hasattr(cache, "move_to_end"):
            cache.move_to_end(key)
        while len(cache) > max(1, limit):
            if hasattr(cache, "move_to_end"):
                cache.popitem(last=False)
            else:
                cache.pop(next(iter(cache)))

    def _find_cached_endpoint(self, path: str, target: float, guess: float,
                              duration: float, fps: float,
                              probe=None) -> float | None:
        key = (os.path.normcase(os.path.abspath(path)), round(float(target), 6))

        def load():
            persisted = self._landing_store.get(path, target)
            if persisted is not None:
                return persisted
            use_probe = probe
            if probe is not None and threading.current_thread() is self._warm_thread:
                def interruptible(pts):
                    if self.cancelled or self._warm_stop.is_set():
                        raise CancelledError()
                    return probe(pts)

                interruptible._real_endpoint_probe = getattr(
                    probe, "_real_endpoint_probe", False)
                use_probe = interruptible
            landed = find_pts_for_epoch(
                path, target, guess, duration, fps, probe=use_probe)
            self._landing_store.put(path, target, landed)
            return landed

        value, _reused = self._warm_cached(
            self._landing_cache, ("endpoint", key), key, load, 10000)
        return value

    def _quick_range_check(self, jobs: list[dict]) -> bool:
        """只读首帧 OSD 快速判断范围；明显无交集时不做全片扫描。"""
        if not jobs or not self.files:
            return False
        valid_jobs = {index for index, job in enumerate(jobs) if marked_master_range(job)}
        readable_anchors = 0
        self.log_signal.emit("info", "快速范围预检：读取素材首帧画面时间…")
        for file_idx, path in enumerate(self.files, 1):
            self.preplan_progress.emit(file_idx, len(self.files), "快速范围预检")
            try:
                info = probe_media(path)
                anchor = read_clock(path, info.duration, scan=False)
                if not anchor.ok:
                    self.log_signal.emit(
                        "warn", f"快速范围预检：{os.path.basename(path)} "
                                f"读不到画面时间，后续按现有规则处理")
                    continue
                readable_anchors += 1
                for job_idx, job in enumerate(jobs):
                    try:
                        pairs = parse_clock_ranges(job.get("ranges") or "")
                    except (TypeError, ValueError):
                        continue
                    ranges, _notes, _day0, _fixed = clock_ranges_to_pts(
                        pairs, anchor, info.duration, info.fps_float)
                    if ranges:
                        valid_jobs.add(job_idx)
                self.log_signal.emit(
                    "info", f"快速范围预检 {file_idx}/{len(self.files)}："
                            f"{os.path.basename(path)} 画面 "
                            f"{anchor.osd_text_at(0)} → {anchor.osd_text_at(info.duration)}")
            except Exception as exc:  # noqa: BLE001
                self.log_signal.emit(
                    "warn", f"快速范围预检失败：{os.path.basename(path)}｜{exc}")
        if readable_anchors == 0:
            self.log_signal.emit(
                "warn", "快速范围预检无法读取任何素材 OSD，交给正式处理逐文件判定")
            return True
        invalid = [i for i in range(len(jobs)) if i not in valid_jobs]
        if invalid:
            for i in invalid[:20]:
                job = jobs[i]
                self.log_signal.emit(
                    "error", f"任务 {int(job.get('no') or i + 1):02d} 的时间段 "
                            f"{job.get('ranges') or ''} 与所有素材均不相交")
            if len(invalid) > 20:
                self.log_signal.emit(
                    "error", f"其余 {len(invalid) - 20} 条任务同样无有效时间段")
            return len(invalid) < len(jobs)
        self.log_signal.emit("ok", "快速范围预检通过")
        return True

    def _warm_batch_endpoints(self, jobs: list[dict]) -> None:
        """兼容旧调用：只准备首条主镜头，不再把整批一次预取完。"""
        if self.cancelled or not jobs or not self.files:
            return
        self.log_signal.emit("info", "主镜头预规划：首条同步准备，后续任务滚动预取…")
        self.preplan_progress.emit(1, len(jobs), "端点预规划")
        self._prepare_first_master(jobs[0])

    def _warm_remaining_jobs(self, jobs: list[dict]) -> None:
        """兼容旧调用：按顺序准备各主镜头；正式流程只提前一条。"""
        for job in jobs:
            if self.cancelled or self._warm_stop.is_set():
                return
            self._warm_master_job(job)

    def _prepare_first_master(self, job: dict) -> int:
        if not job:
            return 0
        started = time.monotonic()
        requests = self._warm_master_job(job)
        self.log_signal.emit(
            "info", f"首条主镜头预规划完成：{requests} 个端点｜"
                    f"{time.monotonic() - started:.1f}s")
        return requests

    def _start_next_master_prefetch(self, job: dict | None) -> None:
        """当前主镜头定好基准后，滚动准备同套下一条任务。"""
        if not job or self.cancelled or self._warm_stop.is_set() or self.scan_priority_hold.is_set():
            return
        if self._phase_profile.prefetch_lookahead <= 0:
            return
        thread = self._warm_thread
        if thread is not None and thread.is_alive():
            return
        self._warm_next_job = job

        def _run() -> None:
            started = time.monotonic()
            no = int(job.get("no") or 0)
            label = f"任务 {no:02d} " if no else ""
            self.log_signal.emit("info", f"后台预取{label}主镜头端点…")
            if self.ahead_out and not self.ahead_out.stop.is_set():
                try:
                    self._prepare_next_encode(job)
                except Exception as exc:
                    self.log_signal.emit("warn", f"提前规划未完成，下一条正常处理：{exc}")
                return
            requests = self._warm_master_job(job)
            if self.cancelled or self._warm_stop.is_set():
                return
            self.log_signal.emit(
                "info", f"{label}主镜头预取完成：{requests} 个端点｜"
                      f"{time.monotonic() - started:.1f}s")

        def warm_if_allowed():
            with self._output_participant() as ready:
                if ready and not self._warm_stop.is_set():
                    _run()

        self._warm_thread = threading.Thread(
            target=warm_if_allowed, name="sentinel-next-master-prefetch", daemon=True)
        self._warm_thread.start()

    def _prepare_next_encode(self, job):
        """按正式规划规则核对所有镜头，不接触当前任务的主镜头状态和输出目录。"""
        ahead = self.ahead_out
        s = self.settings
        selection = marked_master_range(job)
        master = job.get("master") or (selection[0] if selection else "")
        if not master or master not in self.files or len(job_clock_ranges(job)) != 1:
            self._warm_one_job(job)
            return
        def interrupted():
            return (self.cancelled or self._warm_stop.is_set() or ahead.stop.is_set()
                    or self.scan_priority_hold.is_set() or not self._pause.is_set())
        if interrupted():
            return
        info, keys, *_ = self._source_media(master)
        segs, _, anchor, day, pairs, precision, _ = self._plan_primary(
            master, info, keys, selection, job.get("ranges"), master)
        if interrupted() or not anchor or len(segs) != 1 or len(pairs) != 1 or precision != "encode":
            return
        seg = replace(segs[0], ts_offset=pairs[0][0], ts_end=pairs[0][1], bound_photos=True)
        gaps = read_join_gaps(master)
        followers = []
        fitted, times = self._fit_master_ranges(
            master, info, [seg], {seg.idx: pairs[0]}, day, gaps, aligned_out=followers)
        seg = fitted[0]
        pair = times[seg.idx]
        wall = day + pair[0], day + pair[1]
        if (interrupted() or len(followers) != len(self.files) - 1
                or overlaps_filled_gap(gaps, seg.start, seg.end, wall)):
            return
        planned = [(info, seg), *followers]
        lanes = min(2, self._runtime_concurrency - 1, GATE.gpu_sessions, GATE.heavy_capacity - 1)
        if (interrupted() or lanes < 1 or self._dynamic_load_level
                or selected_encoder(s) != "h264_nvenc" or self.performance_pending()):
            return
        need = sum(self._need_gb(media, [part]) for media, part in planned)
        if free_gb(self.batch_dir) < need + 2:
            return
        ahead.offer(plans=[(media, part, container_for(media.path, s.container_mode), replace(s))
                           for media, part in planned[:lanes]])
        self.log_signal.emit("info", f"下一条已核对 {len(planned)} 路切点，预编码上限 {lanes} 路")

    def _warm_master_job(self, job: dict) -> int:
        """准备一条任务的主镜头；不遍历另外三路，避免和当前编码抢资源。"""
        if marked_master_range(job):
            return 0
        master = str(job.get("master") or "")
        if not master:
            return 0
        path = next((item for item in self.files
                     if os.path.normcase(os.path.abspath(item))
                     == os.path.normcase(os.path.abspath(master))), "")
        if not path:
            return 0
        requests = 0
        try:
            info, _keys, _info_dict, _kstats = self._source_media(path)
            anchor, _reused = self._clock_for(path, info, self.settings)
            if not anchor.ok:
                return 0
            fps = info.fps_float or 25.0
            probe = self._probe_for(path, info, fps)
            if probe is None:
                return 0
            targets: dict[float, float] = {}
            for begin, end in parse_clock_ranges(job.get("ranges") or ""):
                got, _notes, day0, fixed_pairs = clock_ranges_to_pts(
                    [(begin, end)], anchor, info.duration, fps)
                if not got:
                    continue
                pair = (fixed_pairs or [(begin, end)])[0]
                targets[round(day0 + float(pair[0]), 6)] = float(got[0][0])
                targets[round(day0 + float(pair[1]), 6)] = float(got[0][1])
            for target, guess in sorted(targets.items()):
                if self.cancelled or self._warm_stop.is_set():
                    return requests
                key = (os.path.normcase(os.path.abspath(path)),
                       round(float(target), 6))
                if key in self._warm_seen:
                    continue
                self._find_cached_endpoint(
                    path, target, guess, info.duration, fps, probe=probe)
                self._warm_seen.add(key)
                requests += 1
        except CancelledError:
            return requests
        except Exception as exc:  # noqa: BLE001
            self.log_signal.emit(
                "warn", f"下一条主镜头预取失败，正式开始时重试："
                        f"{os.path.basename(path)}｜{exc}")
        return requests

    def _warm_one_job(self, job: dict) -> int:
        if marked_master_range(job):
            return 0
        requests = 0
        for path in self.files:
            if self.cancelled or self._warm_stop.is_set():
                return requests
            try:
                info, _keys, _info_dict, _kstats = self._source_media(path)
                anchor, _reused = self._clock_for(path, info, self.settings)
                if not anchor.ok:
                    continue
                fps = info.fps_float or 25.0
                probe = self._probe_for(path, info, fps)
                if probe is None:
                    continue
                targets: dict[float, float] = {}
                for begin, end in parse_clock_ranges(job.get("ranges") or ""):
                    got, _notes, day0, fixed_pairs = clock_ranges_to_pts(
                        [(begin, end)], anchor, info.duration, fps)
                    if not got:
                        continue
                    pair = (fixed_pairs or [(begin, end)])[0]
                    targets[round(day0 + float(pair[0]), 6)] = float(got[0][0])
                    targets[round(day0 + float(pair[1]), 6)] = float(got[0][1])
                for target, guess in sorted(targets.items()):
                    if self.cancelled or self._warm_stop.is_set():
                        return requests
                    key = (os.path.normcase(os.path.abspath(path)),
                           round(float(target), 6))
                    if key in self._warm_seen:
                        continue
                    self._find_cached_endpoint(
                        path, target, guess, info.duration, fps, probe=probe)
                    self._warm_seen.add(key)
                    requests += 1
            except CancelledError:
                return requests
            except Exception as exc:  # noqa: BLE001
                self.log_signal.emit(
                    "warn", f"端点预取失败，后续按单点重试："
                            f"{os.path.basename(path)}｜{exc}")
        return requests

    def _join_endpoint_warm(self, *, stop: bool = False) -> None:
        if stop:
            self._warm_stop.set()
        thread = self._warm_thread
        if thread is not None:
            thread.join()

    def _manifest_frame_jobs(self) -> list[tuple[int, str, str, dict]]:
        """从已有清单收集单独抽帧任务，不重新推算或创建切段目录。"""
        from .verify import manifest_dirs

        dirs: list[str] = []
        seen_dirs: set[str] = set()
        for folder in self.job_dirs or [self.batch_dir]:
            if not folder or not os.path.isdir(folder):
                continue
            for meta_dir in manifest_dirs(folder):
                key = os.path.normcase(os.path.abspath(meta_dir))
                if key in seen_dirs:
                    continue
                seen_dirs.add(key)
                dirs.append(meta_dir)

        wanted = {
            os.path.normcase(os.path.abspath(p))
            for p in self.files if p
        }
        jobs: list[tuple[int, str, str, dict]] = []
        for meta_dir in dirs:
            descriptor = read_descriptor(meta_dir)
            if descriptor:
                formal = str(descriptor.get("formal_meta") or "")
                if descriptor.get("kind") != "frame_extract":
                    continue
                if os.path.normcase(os.path.abspath(formal)) in seen_dirs:
                    continue
            payload = load_payload(meta_dir)
            if not payload or not payload.get("segments"):
                continue
            path = str((payload.get("media") or {}).get("path") or "")
            if not path or not os.path.isfile(path):
                self.log_signal.emit(
                    "error", f"清单对应的源视频不存在：{path or meta_dir}")
                continue
            key = os.path.normcase(os.path.abspath(path))
            if wanted and key not in wanted:
                continue
            jobs.append((len(jobs), path, meta_dir, payload))
        return jobs

    def _run_frames_only(self) -> None:
        """复用清单里的段文件补抽帧；清单存在哪里就从哪里读，不按任务名猜。"""
        try:
            jobs = self._manifest_frame_jobs()
            if not jobs:
                msg = ("没有找到可复用的分段清单。请选择包含 manifest.json 的任务目录"
                       "或输出根目录（旧结构和新结构都支持）")
                self.log_signal.emit("error", msg)
                self.finished_all.emit(False, msg)
                return

            self.files = list(dict.fromkeys(path for _row, path, _meta, _data in jobs))
            self.log_signal.emit(
                "info", f"只抽帧：发现 {len(jobs)} 个镜头清单，不重新切段")
            ok_count, fail_count = 0, 0
            for i, (row, path, meta_dir, payload) in enumerate(jobs):
                if not self._yield_to_priority_scan():
                    break
                self._take_detail_settings()
                self.overall.emit(i, len(jobs), 0.0)
                try:
                    ok = self._process_manifest_frames(row, path, meta_dir, payload)
                    if ok:
                        ok_count += 1
                    else:
                        fail_count += 1
                except Exception as exc:  # noqa: BLE001
                    fail_count += 1
                    msg = str(exc)
                    self.log_signal.emit(
                        "error", f"{os.path.basename(path)}：{msg}")
                    self.file_done.emit(row, False, msg)
                self.overall.emit(i + 1, len(jobs), 1.0)

            msg = f"只抽帧完成 {ok_count} 个文件" + (
                f" · 失败 {fail_count} 个" if fail_count else "")
            self.finished_all.emit(fail_count == 0 and not self.cancelled, msg)
        except Exception as exc:  # noqa: BLE001
            self.log_signal.emit("error", traceback.format_exc())
            self.finished_all.emit(False, f"只抽帧任务异常：{exc}")

    @staticmethod
    def _manifest_frames_dir(root: str, meta_dir: str, row: SegmentRow,
                             source_path: str) -> str:
        """推导清单对应的图片目录：优先用清单记录，其次按段文件位置反查。"""
        recorded = str(getattr(row, "frames_dir", "") or "")
        if recorded:
            return recorded if os.path.isabs(recorded) else os.path.join(root, recorded)

        if row.rel_path:
            video = row.rel_path if os.path.isabs(row.rel_path) else os.path.join(
                root, row.rel_path)
            action = os.path.splitext(os.path.basename(video))[0]
            return os.path.join(os.path.dirname(video), action)

        camera = camera_short(source_path)
        for name in (DIR_IMAGE, DIR_FRAMES):
            base = os.path.join(root, name, camera)
            if os.path.isdir(base):
                return base
        return os.path.join(root, DIR_IMAGE, camera)

    @staticmethod
    def _link_or_copy(src: str, dst: str) -> None:
        """独立抽帧输出保留旧结构：视频优先硬链接，跨盘或失败再复制。"""
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.exists(dst):
            if os.path.getsize(dst) != os.path.getsize(src):
                raise RuntimeError(f"抽帧输出文件已存在且大小不同：{dst}")
            return
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)

    def _manifest_prefix(self, meta_dir: str, frames_dir: str, seg_idx: int,
                         fallback: str) -> str:
        """已有图片若使用旧名称，沿用现有前缀，避免补抽时生成第二套文件名。"""
        names = self._index_names(meta_dir, frames_dir, seg_idx)
        for name in names:
            stem = os.path.splitext(name)[0]
            m = re.match(r"^(.*)_\d{4}(?:_\d{2}-\d{2}-\d{2}-\d{3})?$", stem)
            if m and m.group(1):
                return m.group(1)
        return fallback

    def _process_manifest_frames(self, row: int, path: str, meta_dir: str,
                                 payload: dict, *, only_segment: int | None = None) -> bool:
        """按一份 manifest 补抽一个镜头，保持原段号、帧数和主镜头时间码。"""
        descriptor = read_descriptor(meta_dir)
        if descriptor:
            if descriptor.get("kind") != "frame_extract":
                raise RuntimeError("该段的视频需重新分段，不能通过补抽图片修复")
            if descriptor.get("status") != "needs_adjustment":
                raise RuntimeError("该待调整段已处理，请选择正式清单")
            formal_meta = str(descriptor.get("formal_meta") or "")
            formal_payload = load_payload(formal_meta) if formal_meta else None
            if formal_payload is None:
                raise RuntimeError("找不到该段所属的正式清单")
            return self._process_manifest_frames(
                row, path, formal_meta, formal_payload,
                only_segment=int(descriptor["segment"]))
        rows = rows_from_payload(payload)
        segs = segments_from_payload(payload)
        if not rows or not segs:
            raise RuntimeError(f"清单没有有效段记录：{meta_dir}")

        self.file_started.emit(row, path)
        self.log_signal.emit("info", f"只抽帧：{path}")
        info = probe_media(path)
        by_idx = {seg.idx: seg for seg in segs}
        root = str(payload.get("root") or "")
        if not root:
            parts = os.path.normpath(meta_dir).split(os.sep)
            root = os.sep.join(parts[:-3]) if "_记录" in parts[:-1] else os.path.dirname(
                os.path.dirname(meta_dir))
        source_root = os.path.abspath(root)
        if self.settings.anomaly_policy == "skip":
            self._scan_findings = saved_findings(source_root, [path])
        root = (os.path.abspath(self.frames_output_root)
                if self.frames_output_root else source_root)
        same_output = os.path.normcase(root) == os.path.normcase(source_root)
        self._job_dir = root
        self._task_name = os.path.basename(os.path.normpath(meta_dir))
        self._rec_name = self._task_name
        self._storage_name = self._task_name
        self._job_identity = ""
        self._cam_tag = os.path.basename(os.path.dirname(os.path.normpath(meta_dir)))
        self._job_meta = {
            "idx": 0, "no": 0, "name": self._task_name,
            "label": "", "master": "已记录",
        }
        retries = frame_retry_records(source_root, meta_dir)
        selected = [r for r in rows if only_segment is None or r.seg_index == only_segment]
        if not selected:
            raise RuntimeError(f"正式清单没有段 {only_segment:04d}")

        if same_output:
            image_dir = ""
            video_dir = ""
            meta_out = meta_dir
            logs_dir = os.path.join(meta_dir, "logs")
        else:
            task_out = os.path.join(
                root, clean_component(self._task_name, 40))
            lens_out = os.path.join(
                task_out, clean_component(
                    f"{self._task_name}_{camera_short(path)}", 60))
            video_dir = os.path.join(lens_out, DIR_VIDEO)
            image_dir = os.path.join(lens_out, DIR_IMAGE)
            meta_out = lens_out
            logs_dir = os.path.join(meta_out, "logs")
            os.makedirs(video_dir, exist_ok=True)
            os.makedirs(image_dir, exist_ok=True)
            os.makedirs(logs_dir, exist_ok=True)

        # 先按上一轮结果判断哪些段真的需要重抽。已完成的段保留原进度；
        # 之前失败但已有部分图片的段必须强制重抽，不能因旧 state 再次跳过。
        arg = sampling_arg(self.settings)
        wanted_by_idx: dict[int, int] = {}
        force_retry: set[int] = set()
        for r in selected:
            seg = by_idx.get(r.seg_index)
            if seg is None:
                continue
            want = sampling.expected_count(
                self.settings.sampling_mode, arg, self._sampling_span(seg), r.frames,
                info.fps_float, self.settings.skip_first_frame)
            wanted_by_idx[r.seg_index] = want
            if (r.status not in ("done", "skipped") or r.frames_extracted != want
                    or r.seg_index in retries):
                force_retry.add(r.seg_index)

        grouped: dict[str, list[SegmentRow]] = {}
        fixed: list[int] = []
        self.seg_progress.emit(row, 0, len(selected))
        for i, r in enumerate(selected, start=1):
            if not self._yield_to_priority_scan():
                break
            seg = by_idx.get(r.seg_index)
            retry = retries.get(r.seg_index)
            formal_path = os.path.join(source_root, r.rel_path) if r.rel_path else ""
            source_video = formal_path
            if retry is not None and not os.path.isfile(source_video):
                folder, data = retry
                candidate = os.path.abspath(os.path.join(descriptor_base(folder), str(data.get("pending_file") or "")))
                if (os.path.normcase(os.path.commonpath((candidate, source_root)))
                        == os.path.normcase(source_root) and os.path.isfile(candidate)):
                    source_video = candidate
            if retry and retry[1].get("kind") != "frame_extract":
                r.status = "failed"
                r.error = str(retry[1].get("reason") or "请重新分段并验收")
                self.seg_progress.emit(row, i, len(selected))
                continue
            if seg is None:
                r.status = "failed"
                r.error = "清单里缺少对应段落"
                self.seg_progress.emit(row, i, len(selected))
                continue
            if not source_video or not os.path.isfile(source_video):
                r.status = "failed"
                r.error = r.error or "分段视频缺失，请重新分段"
                self.seg_progress.emit(row, i, len(selected))
                continue
            r.status = "done" if r.status != "skipped" else "skipped"
            r.error = ""
            if same_output:
                frames_dir = self._manifest_frames_dir(root, meta_dir, r, path)
            else:
                dst_video = os.path.join(video_dir, os.path.basename(r.rel_path))
                self._link_or_copy(source_video, dst_video)
                r.rel_path = os.path.relpath(dst_video, root)
                frames_dir = image_dir
            os.makedirs(frames_dir, exist_ok=True)
            fallback = clean_component(
                f"{self._task_name}_{camera_short(path)}", 60)
            self._cam_name = self._manifest_prefix(
                meta_out, frames_dir, r.seg_index, fallback)
            rel_path = r.rel_path
            if same_output and source_video != formal_path:
                r.rel_path = os.path.relpath(source_video, root)
            try:
                self._extract_one(
                    row, info, seg, r, frames_dir, root, meta_out, logs_dir,
                    force=r.seg_index in force_retry)
            finally:
                r.rel_path = rel_path
            r.ts_end, r.sample_span = seg.ts_end, seg.sample_span
            want = wanted_by_idx[r.seg_index] - len(r.excluded_samples)
            if r.frames_extracted != want or self.cancelled:
                r.status = "failed"
                r.error = ("已停止" if self.cancelled else
                           f"抽帧 {r.frames_extracted} 张，应为 {want} 张")
            elif retry is not None and same_output:
                if source_video != formal_path:
                    if os.path.exists(formal_path):
                        raise RuntimeError(f"正式段已存在，不能覆盖：{formal_path}")
                    os.rename(source_video, formal_path)
                fixed.append(r.seg_index)
            grouped.setdefault(frames_dir, []).append(r)
            self.seg_progress.emit(row, i, len(selected))

        if same_output:
            update_frames(meta_dir, rows)
        else:
            written_rows = selected
            if only_segment is not None:
                previous = load_payload(meta_out) or {}
                previous_media = previous.get("media") or {}
                if (previous_media.get("path")
                        and os.path.normcase(os.path.abspath(previous_media["path"]))
                        == os.path.normcase(os.path.abspath(path))):
                    by_number = {r.seg_index: r for r in rows_from_payload(previous)}
                    by_number.update({r.seg_index: r for r in selected})
                    written_rows = sorted(by_number.values(), key=lambda r: r.seg_index)
            write_manifest(
                meta_out, written_rows, payload.get("params") or {},
                payload.get("media") or info.to_dict(),
                PlanStats(mode="encode", policy="frame", targets=len(written_rows)),
                payload.get("keyframe_stats") or {}, root=root)
            try:
                remember_frame_export(meta_dir, meta_out)
            except OSError as exc:
                self.log_signal.emit("warn", f"外部抽帧产物未能写入原清单的关联记录：{exc}")
        for frames_dir, group in grouped.items():
            if only_segment is not None:
                candidates = rows if same_output else written_rows
                group = [r for r in candidates
                         if self._manifest_frames_dir(root, meta_out, r, path) == frames_dir]
            self._write_frames_index_all(frames_dir, meta_out, group)
        self._write_range_report(meta_out, rows, path, info, self.settings)
        if fixed:
            mark_frame_fixed(source_root, meta_dir, fixed)
        ok = not self.cancelled and all(r.status in ("done", "skipped") for r in selected)
        if ok:
            self.file_done.emit(row, True, root)
            self.log_signal.emit("ok", f"只抽帧完成：{meta_out}")
        else:
            failed = [r for r in selected if r.status not in ("done", "skipped")]
            detail = "；".join(
                f"段 {r.seg_index:04d} {r.error or r.status}" for r in failed[:4])
            msg = "抽帧张数不一致" + (f"：{detail}" if detail else "")
            self.file_done.emit(row, False, msg)
            self.log_signal.emit("error", f"{os.path.basename(path)}：{msg}")
        return ok

    # ---------- 任务目录 / 映射记录 ----------
    def _seg_name_for(self, seg_dir: str, action: str, ext: str) -> str:
        """段名直接使用任务名；名称冲突由用户自行避免。"""
        return build_seg_name(action, None, ext)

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
            with self._lock:
                rows = sorted(
                    (dict(row) for row in self._map_rows),
                    key=lambda row: (
                        int(row.get("task") or 0),
                        str(row.get("camera") or ""),
                        int(row.get("idx") or 0),
                        str(row.get("source") or ""),
                    ))
            files = write_mapping_report(rec, rows)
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
        action = self._storage_name or self._task_name or "任务"
        dir_name = base_dir
        cam_name = clean_component(f"{action}_{tag}", 60)
        self._tags[cam_name] = path
        self._cam_name = cam_name          # 旧图片名前缀（动作名_镜头）
        self._cam_tag = dir_name           # 镜头文件夹名（前置主镜头/前置左对应）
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

    def _write_pending_short(self, row: int, path: str, info, ctx: dict,
                             exc: FollowerShortageError, s: Settings,
                             total: int = 1, *, notify: bool = True) -> str:
        """把不足帧的跟随镜头写到带待调整标记的目录分支。"""
        action = self._storage_name or self._task_name or "任务"
        camera = camera_short(path)
        root = ctx["task"]
        folder = meta_dir = ctx["meta"]
        image_dir = ctx.get("image") or os.path.join(ctx["video"], action)
        descriptor = os.path.join(folder, f"段{exc.segment_index:04d}_待调整.json")
        logs = os.path.join(meta_dir, "logs")
        os.makedirs(logs, exist_ok=True)

        ext = container_for(path, s.container_mode)
        formal_name = task_segment_name(action, ext, exc.segment_index, total)
        formal_path = os.path.join(ctx["video"], formal_name)
        target = formal_path
        pending_rel = os.path.relpath(target, folder)
        cut_ok = True
        cut_error = ""
        pending_row = None
        if exc.segment is not None and not os.path.exists(target):
            os.makedirs(os.path.dirname(target), exist_ok=True)
            rc, err = run_segment(
                info, exc.segment, target, ext, s, absolute_ts=True,
                precision="encode", cancel=self._cancel,
                log_path=os.path.join(logs, f"seg_{exc.segment.idx:04d}_ffmpeg.log"),
                tag=f"待调整-段{exc.segment.idx:04d}")
            cut_ok = rc == 0 and os.path.isfile(target)
            if not cut_ok:
                cut_error = tail_error(err)
            else:
                duration = exc.segment.frames / max(1e-6, info.fps_float)
                pending_row = SegmentRow(
                    plan_id=build_plan_id(params_fingerprint(s), path),
                    source_file=os.path.basename(path),
                    source_duration=info.duration,
                    source_fps=f"{info.fps.numerator}/{info.fps.denominator}",
                    seg_index=exc.segment.idx,
                    target_start=exc.pair[0],
                    target_end=exc.pair[1],
                    actual_start=exc.segment.start,
                    actual_end=exc.segment.start + duration,
                    duration=duration,
                    frames=exc.segment.frames,
                    rel_path=os.path.relpath(target, ctx["task"]),
                    frames_dir=os.path.relpath(image_dir, ctx["task"]),
                    mode="encode",
                    policy="frame",
                    verify_ok=1,
                    status="done",
                    clock_start=clock_stamp(
                        self._master.get("day0", 0.0), exc.pair[0])
                        if self._master else "",
                    clock_end=clock_stamp(
                        self._master.get("day0", 0.0), exc.pair[1])
                        if self._master else "",
                    ts_offset=exc.pair[0],
                    pts_start=exc.segment.start,
                )
                self._cam_name = clean_component(
                    f"{action}_{camera_short(path)}", 60)
                if s.extract_frames:
                    self._extract_one(
                        row, info, exc.segment, pending_row, image_dir,
                        ctx["task"], meta_dir, logs, force=True,
                        photo_prefix=f"段{exc.segment_index:04d}_{action}" if total > 1 else "")
                arg = sampling_arg(s)
                want = sampling.expected_count(
                    s.sampling_mode, arg, duration, pending_row.frames,
                    info.fps_float, s.skip_first_frame)
                pending_row.status = "failed"
                pending_row.error = (
                    f"{exc.reason}；完整流程已生成，待人工挑选回迁")
        data = {
            "version": 1,
            "status": "needs_adjustment",
            "in_place": True,
            "root": ctx["task"],
            "source": path,
            "master": self._master.get("path", "") if self._master else "",
            "task_no": int(self._job_meta.get("no") or 1),
            "task_name": self._task_name or action,
            "storage_name": action,
            "task_identity": self._job_identity,
            "record_name": self._rec_name or action,
            "camera": ctx["tag"],
            "segment": exc.segment_index,
            "source_fps": f"{info.fps.numerator}/{info.fps.denominator}",
            "source_duration": info.duration,
            "start_pts": exc.start_pts,
            "start_seconds": exc.pair[0],
            "end_seconds": exc.pair[1],
            "clock_start": clock_stamp(
                self._master.get("day0", 0.0) if self._master else 0.0,
                exc.pair[0]),
            "clock_end": clock_stamp(
                self._master.get("day0", 0.0) if self._master else 0.0,
                exc.pair[1]),
            "master_clock_start": self._hms(exc.pair[0]),
            "master_clock_end": self._hms(exc.pair[1]),
            "expected_last_clock": self._hms(max(exc.pair[0], exc.pair[1] - 1.0)),
            "required_frames": exc.required,
            "available_frames": exc.available,
            "missing_frames": max(0, exc.required - exc.available),
            "pending_file": pending_rel,
            "pending_video": pending_rel,
            "pending_images": os.path.relpath(image_dir, folder),
            "pending_manifest": "manifest.json",
            "formal_meta": ctx["meta"],
            "formal_file": formal_path,
            "plan_id": build_plan_id(params_fingerprint(s), path),
            "params": asdict(s),
            "media": info.to_dict(),
            "reason": exc.reason,
            "cut_ok": cut_ok,
            "cut_error": cut_error,
            "frames_done": pending_row is not None and pending_row.frames_extracted > 0,
            "images_expected": want if pending_row is not None else 0,
            "images_actual": pending_row.frames_extracted
            if pending_row is not None else 0,
        }
        with open(descriptor, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        with open(os.path.join(folder, f"段{exc.segment_index:04d}_待调整.csv"), "w",
                  encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["段号", "主镜头画面起", "主镜头画面止", "要求帧数",
                        "当前帧数", "缺口帧数", "待调整文件", "正式目标", "原因"])
            w.writerow([
                data["segment"], data["master_clock_start"],
                data["master_clock_end"], exc.required, exc.available,
                data["missing_frames"], pending_rel, data["formal_file"],
                exc.reason,
            ])
        with open(os.path.join(folder, f"段{exc.segment_index:04d}_待调整.txt"), "w", encoding="utf-8") as f:
            f.write(
                "该镜头时长不足，未进入正式输出；原目录中已执行"
                "切段、抽帧、清单与报表流程。\n"
                f"主镜头时间：{data['master_clock_start']} → "
                f"{data['master_clock_end']}\n"
                f"需要 {exc.required} 帧，当前可切 {exc.available} 帧，"
                f"缺 {data['missing_frames']} 帧。\n"
                f"视频：{pending_rel}\n"
                f"图片：{data['pending_images']}\\（{data['images_actual']} 张，"
                f"按可用段预计 {data['images_expected']} 张）\n"
                "请在原目录核对后复验或重新处理该任务。\n")

        msg = f"时长不足，已放待调整：{folder}"
        start = exc.segment.start if exc.segment is not None else exc.start_pts
        self.segment_issue.emit(path, exc.segment_index, exc.reason, descriptor, True, start)
        if notify:
            self.file_done.emit(row, False, msg)
        self.log_signal.emit("error", f"{os.path.basename(path)}：{exc.reason}")
        self.log_signal.emit("warn", msg)
        return folder

    def _write_frame_pending(self, path: str, r: SegmentRow, seg: Segment,
                             want: int, meta_dir: str, frames_root: str,
                             root: str, total: int = 1, *, payload: dict | None = None,
                             video_error: bool = False) -> str:
        """把抽帧或输出验收异常的产物移到带待调整标记的目录分支。"""
        action = self._storage_name or self._task_name or "任务"
        cam = self._cam_tag or camera_short(path)
        folder = meta_dir
        image_dir = frames_root
        descriptor = os.path.join(folder, f"段{r.seg_index:04d}_待调整.json")
        os.makedirs(folder, exist_ok=True)
        reason = r.error or "抽帧失败或数量不符合预期"
        formal_video = os.path.join(root, r.rel_path) if r.rel_path else ""
        pending_video = formal_video if os.path.isfile(formal_video) else ""
        moved_images = [name for name in self._index_names(meta_dir, frames_root, r.seg_index)
                        if os.path.basename(name) == name
                        and os.path.isfile(os.path.join(frames_root, name))]
        data = {
            "version": 1,
            "kind": "video_verify" if video_error else "frame_extract",
            "status": "needs_adjustment",
            "in_place": True,
            "root": root,
            "source": path,
            "task_no": int(self._job_meta.get("no") or 1),
            "task_name": self._task_name or action,
            "storage_name": action,
            "task_identity": self._job_identity,
            "record_name": self._rec_name or action,
            "camera": cam,
            "master": self._job_meta.get("master", ""),
            "job_label": self._job_meta.get("label", ""),
            "segment": r.seg_index,
            "segment_frames": r.frames,
            "expected_images": int(want),
            "actual_images": int(r.frames_extracted),
            "reason": reason,
            "formal_meta": meta_dir,
            "formal_file": formal_video,
            "pending_file": os.path.relpath(pending_video, folder)
            if pending_video else "",
            "pending_video": os.path.relpath(pending_video, folder)
            if pending_video else "",
            "pending_images": os.path.relpath(image_dir, folder),
            "pending_manifest": "manifest.json",
            "segment_file": pending_video,
            "frames_dir": image_dir,
            "moved_images": moved_images,
        }
        with open(descriptor, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        self.log_signal.emit("warn", f"段 {r.seg_index:04d} 已加入待调整：{folder}")
        self.segment_issue.emit(path, r.seg_index, reason, descriptor, True, seg.start)
        return folder

    def _process_camera_files(self, order: list[tuple[int, str]], *, job_dir: str,
                              ranges_text: str, master: str, lens_master: str,
                              cpu: int, base_limit: int, total: int,
                              done_start: int,
                              on_followers_started=None) -> dict:
        """主镜头先规划；其余对应镜头随后在总媒体额度内并行。"""
        self._camera_timing_start = time.monotonic()
        self._master_basis_time = None
        state_lock = threading.Lock()
        state = {
            "done": int(done_start),
            "ok": 0,
            "fail": 0,
            "phases": {},
            "master_failed": False,
        }

        def run_one(row: int, path: str, thread_budget: int) -> bool:
            with self._output_participant() as ready:
                return ready and process_camera(row, path, thread_budget)

        def process_camera(row: int, path: str, thread_budget: int) -> bool:
            if self.cancelled:
                return False
            self._thread_budget_hint = max(1, min(32, int(thread_budget)))
            self._apply_dynamic_load(cpu, base_limit)
            with state_lock:
                done_now = state["done"]
            self.overall.emit(done_now, total, 0.0)
            file_started_at = time.monotonic()
            file_ok = False
            try:
                file_ok = self._process_file(
                    row, path, job_dir=job_dir, ranges_text=ranges_text,
                    master=master, lens_master=lens_master)
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)
                if _is_disk_full(msg) and "磁盘" not in msg:
                    msg = f"磁盘已满，写入失败：{msg}。请更换输出目录或清理磁盘后重跑"
                self.log_signal.emit("error", f"{os.path.basename(path)}：{msg}")
                if not _is_disk_full(msg) and not isinstance(exc, OsdUnreadableError):
                    self.log_signal.emit("error", traceback.format_exc(limit=3))
                self.file_done.emit(row, False, msg)
            finally:
                if (master and os.path.normcase(os.path.abspath(path))
                        == os.path.normcase(os.path.abspath(master))):
                    self._master_plan_ready.set()
                    self._master_verify_ready.set()
            file_elapsed = time.monotonic() - file_started_at
            with state_lock:
                if file_ok:
                    state["ok"] += 1
                else:
                    state["fail"] += 1
                for name, seconds in self._phase_stats.items():
                    state["phases"][name] = (
                        float(state["phases"].get(name, 0.0)) + float(seconds))
                state["done"] += 1
                done_now = state["done"]
            self.log_signal.emit(
                "info", f"文件耗时 {file_elapsed:.1f}s：{os.path.basename(path)}")
            self.overall.emit(done_now, total, 1.0)
            return file_ok

        items = list(order)
        if not items:
            return state
        can_parallel = bool(
            master and len(items) > 1
            and os.path.normcase(os.path.abspath(items[0][1]))
            == os.path.normcase(os.path.abspath(master)))
        if not can_parallel:
            for row, path in items:
                if self.cancelled:
                    break
                run_one(row, path, self._phase_profile.main_encoder_threads)
            return state

        main_row, main_path = items[0]
        followers = items[1:]
        self._master_plan_ready.clear()
        self._master_verify_ready.clear()
        self._parallel_followers = True
        parallel_threads = max(
            2, min(self._phase_profile.follower_encoder_threads,
                   cpu // max(2, len(items))))
        pool = ThreadPoolExecutor(max_workers=max(2, len(items)))
        self._cut_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="shared-cut")
        try:
            main_future = pool.submit(run_one, main_row, main_path, parallel_threads)
            while not self._master_plan_ready.wait(timeout=0.2):
                if self.cancelled or main_future.done():
                    break
            if self._master is None and main_future.done():
                main_ok = main_future.result()
            else:
                main_ok = True
            if not main_ok and self._master is None:
                with state_lock:
                    state["master_failed"] = bool(
                        self.settings.time_base == "clock"
                        and self.settings.segment_mode == "ranges")
                return state
            if not followers or self.cancelled:
                main_future.result()
                return state
            self.log_signal.emit(
                "info",
                f"主镜头规划完成，四路立即并行处理"
                f"（每路 {parallel_threads} 线程，总媒体额度 {base_limit} 路）")
            if callable(on_followers_started):
                on_followers_started()
            futures = [
                pool.submit(run_one, row, path, parallel_threads)
                for row, path in followers
            ]
            for future in [main_future, *futures]:
                try:
                    future.result()
                except Exception as exc:  # noqa: BLE001
                    self.log_signal.emit("error", f"并行镜头调度异常：{exc}")
        finally:
            self._parallel_followers = False
            self._master_plan_ready.set()
            self._master_verify_ready.set()
            pool.shutdown(wait=True, cancel_futures=self.cancelled)
            self._cut_pool.shutdown(wait=True, cancel_futures=True)
            self._cut_pool = None
        return state

    def _plan_primary(self, path, info, keys, selection, ranges_text, master):
        s = self.settings
        clock_anchor, clock_day0, clock_pairs = None, 0.0, []
        precision = s.precision_mode
        if s.time_base == "clock":
            clock_anchor, precision = self._resolve_clock(path, info, s)
            if selection:
                picked_source, (start, end), pair, clock_day0 = selection
                fps = info.fps_float or 30.0
                probe = self._probe_for(path, info, fps)
                if os.path.normcase(os.path.abspath(path)) != os.path.normcase(os.path.abspath(picked_source)):
                    chosen = []
                    for seconds, guess in zip(pair, (start, end)):
                        target = clock_day0 + seconds
                        estimate = clock_anchor.pts_near_epoch(target, guess, info.duration)
                        chosen.append(find_pts_for_epoch(path, target, estimate,
                                                         info.duration, fps, probe=probe))
                    start, end = chosen
                if start is None or end is None or not 0 <= start < end <= info.duration + 1e-3:
                    raise RuntimeError("主镜头无法保留所选真实区间，请在主轨重新选段")
                if callable(probe):
                    checked = []
                    for point, original in zip((start, end), pair):
                        point = round(point * fps) / fps
                        actual_pts, epoch = probe(point)
                        checked.append(round(epoch - clock_day0) if epoch is not None
                                       and abs(actual_pts - point) <= 0.5 / fps + 1e-5 else original)
                    pair = tuple(checked)
                ranges, clock_pairs = [(start, end)], [pair]
                requested_segments = 1
                precision = "encode"
            else:
                ranges_osd = parse_clock_ranges(ranges_text or s.custom_ranges)
                requested_segments = len(ranges_osd)
                # 文本时间段按整秒落点。手选跳变段直接保留实际选区。
                ranges, notes, clock_day0, clock_pairs = clock_ranges_to_pts(
                    ranges_osd, clock_anchor, info.duration, info.fps_float)
                for note in notes:
                    level = "warn" if ("跳过" in note or "收拢" in note or "重叠" in note) else "info"
                    self.log_signal.emit(level, note)
                if not ranges:
                    raise RuntimeError("时间段全部落在视频画面时间范围之外，请核对输入时间")
            # 录像机中途对时（OSD 跳时）或码流丢帧时，线性锚点会整体偏掉：
            # 在画面里逐帧找「目标秒」的真实位置，再切
            # 选中主镜头时必须逐帧落点：主镜头是四路的唯一时间基准。
            # 自动模式仍可由用户关闭落点以换取速度。
            if not selection and (s.land_frames or master or getattr(clock_anchor, "assisted", False)
                                  or getattr(clock_anchor, "scan_blind_ranges", ())):
                ranges, _n, clock_pairs = self._land_ranges(
                    path, info, clock_anchor, clock_day0, ranges, clock_pairs, "")
        else:
            ranges = parse_ranges(ranges_text or s.custom_ranges)
            requested_segments = len(ranges)
        segs, stats = plan_ranges(ranges, keys, info.duration, info.fps_float,
                                  s.snap_policy, precision)
        if selection:
            segs = [replace(seg, sample_span=seg.dur) for seg in segs]
        return segs, stats, clock_anchor, clock_day0, clock_pairs, precision, requested_segments

    def _process_file(self, row: int, path: str, job_dir: str = "",
                      ranges_text: str = "", master: str = "",
                      lens_master: str = "") -> bool:
        s = self.settings
        file_started_at = time.monotonic()
        self._phase_stats = {}
        self._clock_errors = []
        self.file_started.emit(row, path)
        self.log_signal.emit("info", f"开始处理：{path}")

        probe_started_at = time.monotonic()
        info, keys, info_dict, kstats = self._source_media(path)
        source_fps = info.fps
        self._phase_stats["探测"] = time.monotonic() - probe_started_at
        self.probe_done.emit(row, info_dict)
        self.log_signal.emit(
            "info",
            f"时长 {info.duration:.1f}s｜{info.width}×{info.height}｜{info.fps_float:.3f}fps"
            + (f"｜关键帧 {kstats['count']} 个（GOP 中位 {kstats['median_gop']}s，最大 {kstats['max_gop']}s）"
               if keys else ""))

        planning_started_at = time.monotonic()
        fp = params_fingerprint(s)
        root = job_dir or self.batch_dir          # 主目录：所有镜头/动作都铺在它下面
        ctx = self._camera_dirs(path, root, lens_master)
        job_dir = root
        prev_state = None
        if self.task == "frames":
            return self._process_frames_only(row, path, info, job_dir, ctx)

        clock_anchor = None
        clock_day0 = 0.0
        clock_pairs: list[tuple[float, float]] = []
        precision = s.precision_mode
        requested_segments = 0
        is_master = bool(master) and os.path.normcase(path) == os.path.normcase(master)
        selection = getattr(self, "_master_selection", None) if is_master else None
        follow = (self._master is not None and not is_master
                  and s.segment_mode == "ranges" and s.time_base == "clock")
        shortages: list[FollowerShortageError] = []
        join_gaps = read_join_gaps(path)

        if follow:
            segs, stats, clock_day0, clock_pairs, precision = self._follow_master(
                self._master, info, path, s, shortages=shortages)
            references = self._master.get("verified_outputs", {})
            segs = [replace(seg, photo_limit=references[seg.idx]["photos"])
                    if seg.idx in references else seg for seg in segs]
            total = len(self._master["ranges"])
            for exc in shortages:
                if not self.cancelled:
                    segment = exc.segment
                    if (exc.segment_index in self._master.get("skip_filled", ())
                            or overlaps_filled_gap(
                                join_gaps, segment.start if segment else exc.start_pts,
                                segment.end if segment else exc.start_pts,
                                (clock_day0 + exc.pair[0], clock_day0 + exc.pair[1]))):
                        self.log_signal.emit("warn", f"段 {exc.segment_index:04d} 缺画面，跳过切分")
                        continue
                    self._write_pending_short(row, path, info, ctx, exc, s, total,
                                              notify=False)
            # 跟随镜头只按自己的 OSD 定位源起点；实际输出统一按主镜头
            # 帧率和总帧数 CFR 重编码，后续校验、抽帧也共用该口径。
            info = replace(info, fps=Fraction(self._master["fps"]))
        elif s.segment_mode == "ranges":
            (segs, stats, clock_anchor, clock_day0, clock_pairs, precision,
             requested_segments) = self._plan_primary(path, info, keys, selection, ranges_text, master)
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
            segs = [replace(seg, ts_offset=pair[0], ts_end=pair[1], bound_photos=bool(master))
                    for seg, pair in zip(segs, clock_pairs)]
            clock_sec = {seg.idx: pair for seg, pair in zip(segs, clock_pairs)}
        elif clock_anchor is not None:
            segs = [replace(seg, ts_offset=round(
                clock_anchor.osd_epoch_at(seg.start) - clock_day0))
                for seg in segs]

        if not segs and not shortages:
            raise RuntimeError("没有可切分的段，请检查时间段/段长设置")
        if requested_segments > 1 and len(segs) != requested_segments:
            raise RuntimeError("有区间未能定位或切出完整段，请调整区间后重试；未写入本镜头")
        if is_master and len(clock_sec) == len(segs) and clock_sec:
            segs, clock_sec = self._fit_master_ranges(path, info, segs, clock_sec, clock_day0, join_gaps)
        skip_filled = set()
        for seg in segs:
            pair = clock_sec.get(seg.idx)
            if pair is None and seg.ts_offset >= 0 and seg.ts_end >= 0:
                pair = (seg.ts_offset, seg.ts_end)
            wall = (clock_day0 + pair[0], clock_day0 + pair[1]) if pair else None
            if overlaps_filled_gap(join_gaps, seg.start, seg.end, wall):
                skip_filled.add(seg.idx)
        if follow:
            skip_filled.update(self._master.get("skip_filled", ()))
        landing_ready_at = time.monotonic()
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
                "sample_spans": [seg.sample_span for seg in segs],
                "fps": info.fps,
                "skip_filled": skip_filled,
                "pairs": [clock_sec.get(seg.idx,
                                        (seg.ts_offset, seg.ts_offset + seg.dur))
                          for seg in segs],
            }
            self._master_basis_time = time.monotonic()
            self._master_plan_ready.set()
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
        if master and clock_sec:
            cut_signature = [(seg.idx, round(seg.start, 6), round(seg.end, 6),
                              seg.frames, seg.photo_limit) for seg in segs]
            fp = hashlib.sha256(repr((fp, cut_signature)).encode("utf-8")).hexdigest()[:12]
        plan_id = (prev_state or {}).get("plan_id") or build_plan_id(fp, path)
        seg_dir = ctx["video"]        # <主目录>\<方向>\<镜头文件夹>\
        frames_root = ctx["image"]    # …\镜头文件夹\<动作名>\（图片平铺在这）
        meta_dir = ctx["meta"]        # <主目录>\_记录\<镜头文件夹>\<动作名>\
        log_dir = ctx["logs"]
        action = self._storage_name or self._task_name or camera_short(path)
        total = len(segs) + len(shortages)
        names = [task_segment_name(action, ext, seg.idx, total) for seg in segs]
        if len({os.path.normcase(name) for name in names}) != len(names):
            raise RuntimeError("段编号重复，无法安全写入输出")
        prior = load_payload(meta_dir) or {}
        prior_identity = (prior.get("params") or {}).get("task_identity")
        if prior_identity and prior_identity != self._job_identity:
            raise RuntimeError(f"该镜头已有同名任务，请更换任务名：{action}")
        recorded_paths = {
            os.path.normcase(os.path.abspath(os.path.join(job_dir, old.rel_path)))
            for old in rows_from_payload(prior) if old.rel_path
        }
        # 重拍覆盖：登记里没有的同名旧分段（登记目录丢失或被清理）不再拦截，
        # 新分段写完后整体替换旧文件；旧照片和旧索引在下方随重置一并清除。
        stale = [name for name in names
                 if os.path.exists(os.path.join(seg_dir, name))
                 and os.path.normcase(os.path.abspath(os.path.join(seg_dir, name)))
                 not in recorded_paths]
        if stale:
            self.log_signal.emit(
                "warn", f"发现 {len(stale)} 个未登记的同名旧分段，重拍时覆盖：{stale[0]}")
        if s.extract_frames and self.task != "segment":
            os.makedirs(frames_root, exist_ok=True)
            check_writable(frames_root, "抽帧目录")

        state = RunState(meta_dir)
        state_reset = False
        try:
            st = os.stat(path)
            state_reset = state.reset_if_changed(
                plan_id, fp, path, st.st_size, st.st_mtime,
                job_identity=self._job_identity)
        except OSError:
            pass
        if stale:
            # 旧分段不在登记里，旧照片同样不可信，按新一轮重抽处理。
            state_reset = True
        if state_reset and s.extract_frames and self.task != "segment":
            self._purge_task_frames(frames_root, ext)

        self.plan_ready.emit(row, segs, {**asdict(stats), "ext": ext, "job_dir": job_dir,
                                         "meta_dir": meta_dir, "camera": ctx["tag"],
                                         "clock_errors": list(self._clock_errors),
                                         "clock": clock_anchor.to_dict() if clock_anchor else {}})
        self._phase_stats["规划/落点"] = time.monotonic() - planning_started_at
        self.log_signal.emit(
            "info", f"规划 {len(segs)} 段｜模式 {stats.mode}｜最大吸附偏差 {stats.max_dev:.3f}s")

        rows: list[SegmentRow] = []
        pending: list[tuple] = []
        for i, (seg, name) in enumerate(zip(segs, names)):
            out_path = os.path.join(seg_dir, name)
            r = SegmentRow(
                plan_id=plan_id,
                source_file=os.path.basename(path),
                source_duration=round(info.duration, 3),
                source_fps=f"{source_fps.numerator}/{source_fps.denominator}",
                seg_index=seg.idx,
                target_start=round(seg.target_start, 3),
                actual_start=round(seg.start, 3),
                actual_end=round(seg.end, 3),
                duration=round(seg.dur, 3),
                frames=seg.frames,
                snap_dev=round(seg.snap_dev, 3),
                rel_path=os.path.relpath(out_path, job_dir),
                frames_dir=os.path.relpath(frames_root, job_dir),
                mode=stats.mode,
                policy=stats.policy,
                ts_offset=round(seg.ts_base, 3) if seg.ts_offset >= 0 else -1.0,
                ts_end=seg.ts_end, sample_span=seg.sample_span,
                pts_start=(round(seg.ts_base, 3) if seg.ts_offset >= 0
                           else round(seg.start, 3)) if s.keep_pts else 0.0,
            )
            fallback_end = segs[i + 1].target_start if i + 1 < len(segs) else info.duration
            r.target_end = round(seg.target_end or fallback_end, 3)
            if seg.idx in clock_sec:
                sb, sf = clock_sec[seg.idx]
                r.clock_start = clock_stamp(clock_day0, sb)
                r.clock_end = clock_stamp(clock_day0, sf)
            elif clock_anchor is not None:
                r.clock_start = clock_anchor.osd_text_at(seg.start)
                r.clock_end = clock_anchor.osd_text_at(seg.end)

            if seg.idx in skip_filled:
                r.status = "failed"
                r.error = "区间与已确认的缺画面重叠，跳过切分和抽帧"
                self.log_signal.emit("warn", f"段 {seg.idx:04d}：{r.error}")
            elif state.is_seg_done(
                    seg.idx, out_path, expected_plan_id=plan_id,
                    job_identity=self._job_identity):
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
        timing_origin = self._camera_timing_start or file_started_at
        basis_at = self._master_basis_time if follow or is_master else None
        basis = f"+{basis_at - timing_origin:.2f}s" if basis_at is not None else "无主镜头基准"
        landing = f"+{landing_ready_at - timing_origin:.2f}s"
        timing_prefix = f"镜头启动计时 {ctx['tag']}｜主镜头基准 {basis}｜落点 {landing}"

        def log_first_launch(requested_at: float, launched_at: float) -> None:
            self.log_signal.emit(
                "info", f"{timing_prefix}｜申请 +{requested_at - timing_origin:.2f}s"
                f"｜FFmpeg 启动 +{launched_at - timing_origin:.2f}s"
                f"｜申请到启动 {launched_at - requested_at:.2f}s")

        if not pending:
            self.log_signal.emit("info", f"{timing_prefix}｜无待编码分段")
        self._run_pipeline(row, info, rows, pending, {seg.idx: seg for seg in segs},
                           log_dir, precision, meta_dir, frames_root, job_dir,
                           ctx["logs"], do_frames, self._phase_stats,
                           on_first_launch=log_first_launch)
        if self.cancelled:
            self.file_done.emit(row, False, "已停止")
            self.log_signal.emit("warn", f"{os.path.basename(path)}：已停止")
            return False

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

        osd_failed: set[int] = set()
        osd_started_at = time.monotonic()
        aligned = bool(master and self._master is not None and clock_sec)
        if follow and self._parallel_followers:
            while not self._master_verify_ready.wait(timeout=0.2):
                if not self._yield_to_priority_scan():
                    self.file_done.emit(row, False, "已停止")
                    return False
        if aligned or self._should_verify_output_osd():
            with self._verify_lock:
                master_outputs = (self._master.setdefault("verified_outputs", {})
                                  if aligned else None)
            # 主镜头已发布基准，跟随镜头只读。OCR 不占用偏移集合的锁。
            while not self._verify_slots.acquire(timeout=0.1):
                if not self._yield_to_priority_scan():
                    return False
            try:
                osd_failed = self._verify_output_rows(
                    rows, job_dir, master_outputs=master_outputs,
                    follow=follow, meta_dir=meta_dir,
                    start_only=not s.strict_end_osd)
            finally:
                self._verify_slots.release()
        if is_master:
            self._master_verify_ready.set()
        self._phase_stats["OSD验收"] = time.monotonic() - osd_started_at

        report_started_at = time.monotonic()
        params = asdict(s)
        params.update({
            "task_no": int(self._job_meta.get("no") or 0),
            "task_name": self._task_name,
            "storage_name": self._storage_name,
            "task_identity": self._job_identity,
        })
        payload = {"params": params, "media": info_dict}
        file_ok = all(r.status in ("done", "skipped") for r in rows)
        if do_frames:
            arg = sampling_arg(s)
            seg_map = {seg.idx: seg for seg in segs}
            for r in rows:
                seg = seg_map.get(r.seg_index)
                if self.cancelled or seg is None:
                    continue
                want = seg.photo_limit if seg.photo_limit >= 0 else sampling.expected_count(
                    s.sampling_mode, arg, self._sampling_span(seg),
                    r.frames, info.fps_float, s.skip_first_frame)
                want -= len(r.excluded_samples)
                r.frames_expected = want
                if r.seg_index in osd_failed:
                    file_ok = False
                    self._write_frame_pending(
                        path, r, seg, want, meta_dir, frames_root, job_dir, total,
                        payload=payload, video_error=True)
                elif (r.frames_extracted != want
                      and os.path.isfile(os.path.join(job_dir, r.rel_path))
                      and (r.status in ("done", "skipped") or r.error.startswith("抽帧"))):
                    r.status = "failed"
                    r.error = f"抽帧 {r.frames_extracted} 张，应为 {want} 张"
                    file_ok = False
                    self._write_frame_pending(
                        path, r, seg, want, meta_dir, frames_root, job_dir, total,
                        payload=payload)
        else:
            for r in rows:
                if self.cancelled or r.seg_index not in osd_failed:
                    continue
                seg = next((item for item in segs if item.idx == r.seg_index), None)
                if seg is not None:
                    file_ok = False
                    self._write_frame_pending(
                        path, r, seg, 0, meta_dir, frames_root, job_dir, total,
                        payload=payload, video_error=True)
        for exc in shortages:
            idx = exc.segment_index
            rows.append(SegmentRow(
                plan_id=plan_id, source_file=os.path.basename(path), seg_index=idx,
                target_start=exc.pair[0], target_end=exc.pair[1], frames=exc.required,
                rel_path=os.path.relpath(os.path.join(
                    seg_dir, task_segment_name(action, ext, idx, total)), job_dir),
                status="failed", error=exc.reason,
                clock_start=clock_stamp(clock_day0, exc.pair[0]),
                clock_end=clock_stamp(clock_day0, exc.pair[1])))
        rows.sort(key=lambda item: item.seg_index)
        file_ok = file_ok and not shortages
        write_manifest(meta_dir, rows, params, info_dict, stats, kstats, root=job_dir)
        resolve_in_place(meta_dir, self._job_identity, rows)
        self._write_range_report(meta_dir, rows, path, info, s)
        self._write_frames_index_all(frames_root, meta_dir, rows)
        self._record_mapping(rows, path)
        self._phase_stats["报表"] = time.monotonic() - report_started_at
        elapsed = time.monotonic() - file_started_at
        phase = "｜".join(
            f"{name} {seconds:.1f}s"
            for name, seconds in self._phase_stats.items())
        if self._phase_stats.get("规划/落点", 0.0) >= 25.0:
            self.log_signal.emit(
                "warn",
                f"性能异常：端点规划耗时 {self._phase_stats['规划/落点']:.1f}s"
                f"（预算 25s）：{os.path.basename(path)}")
        self.log_signal.emit(
            "info", f"阶段耗时 {phase}｜总计 {elapsed:.1f}s："
                    f"{os.path.basename(path)}")
        if file_ok:
            self.file_done.emit(row, True, job_dir)
            self.log_signal.emit("ok", f"完成：{job_dir}")
        else:
            failed = [r for r in rows if r.status not in ("done", "skipped")]
            for entry in failed:
                if entry.status != "cancelled":
                    self.segment_issue.emit(path, entry.seg_index, entry.error or "输出校验未通过",
                                            job_dir, False, entry.actual_start)
            detail = "；".join(
                f"段 {r.seg_index:04d} {r.error or r.status}" for r in failed[:4])
            msg = "有段失败或抽帧张数不一致" + (f"：{detail}" if detail else "")
            self.file_done.emit(row, False, msg)
            self.log_signal.emit("error", f"{os.path.basename(path)}：{msg}")
        return file_ok

    @staticmethod
    def _osd_offset_seconds(master_last: str, actual_last: str) -> int | None:
        try:
            master = _dt.datetime.strptime(master_last, "%Y-%m-%d %H:%M:%S")
            actual = _dt.datetime.strptime(actual_last, "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            return None
        return int(round((actual - master).total_seconds()))

    def _verify_output_rows(self, rows: list[SegmentRow],
                            job_dir: str, *, master_outputs: dict | None = None,
                            follow: bool = False, meta_dir: str = "",
                            start_only: bool = False) -> set[int]:
        """逐段核验正式视频首末 OSD；返回验收失败段号。"""
        failed: set[int] = set()
        for r in rows:
            if not self._yield_to_priority_scan():
                break
            if (r.status not in ("done", "skipped")
                    or not r.clock_start or not r.clock_end):
                continue
            video = os.path.join(job_dir, r.rel_path)
            if not os.path.isfile(video):
                r.status = "failed"
                r.error = "正式视频缺失，OSD 验收失败"
                failed.add(r.seg_index)
                continue
            reference = master_outputs.get(r.seg_index) if follow and master_outputs is not None else None
            master_last = reference["actual_last"] if reference else ""
            def verify(candidate):
                return verify_output_osd(
                    candidate, r.clock_start, r.clock_end,
                    start_only=start_only, master_last=master_last,
                    duration=r.duration,
                    fps=(float(self._master.get("fps", 30.0))
                         if self._master else None))

            checked = verify(video)
            if (checked["ok"] and reference and not start_only
                    and int(checked["duration"]) != int(reference["duration"])):
                try:
                    adjusted = retime_segment(video, checked["duration"], reference["duration"],
                                              verify, self._cancel)
                except (OSError, RuntimeError, ValueError) as exc:
                    adjusted = None
                    self.log_signal.emit("warn", f"段 {r.seg_index:04d} 微调成品时长失败：{exc}")
                if adjusted is not None:
                    checked = adjusted
                    update_row_from_file(r, video)
                    r.verify_ok, r.error = 1, ""
                    if meta_dir:
                        RunState(meta_dir).mark_seg(r.seg_index, status="done", size=r.size_bytes,
                            rel_path=r.rel_path, duration=round(checked["duration"], 3),
                            packets=r.packets, verify_ok=1, error="")
                    self.log_signal.emit("info", f"段 {r.seg_index:04d} 已微调，成品为 {int(checked['duration'])} 秒")
            offset_mismatch = None
            if (checked["ok"] and reference and master_last and not start_only
                    and checked.get("actual_last") and self._master is not None):
                offset = self._osd_offset_seconds(master_last, checked["actual_last"])
                if offset is not None:
                    # 每路各自允许 ±1 秒，但三路不能同时出现 +1 和 -1：
                    # 只要求"已见偏移"的极差 ≤1（0/+1 或 0/-1 的任意组合都通过）。
                    # 主轨不登记偏移，由第一路跟随机位写入，后两路按跨度判断。
                    with self._verify_lock:
                        offsets = self._master.setdefault("end_offsets", {})
                        seen = offsets.setdefault(r.seg_index, set())
                        trial = {*seen, offset}
                        if max(trial) - min(trial) > 1:
                            offset_mismatch = (sorted(seen), offset)
                            checked["ok"] = False
                        else:
                            seen.add(offset)
            if not checked["ok"]:
                last_rule = (f"主镜头末帧 {master_last}（允许差 1 秒）" if master_last else
                             f"期望 {checked['expected_last']} 或终点边界 "
                             f"{checked.get('boundary_last', r.clock_end)}")
                if offset_mismatch is not None:
                    used = "/".join(f"{value:+d}" for value in offset_mismatch[0])
                    last_rule += (f"；本段已有 {used} 秒，"
                                  f"本路为 {offset_mismatch[1]:+d} 秒")
                r.error = (
                    f"OSD验收失败：实际首帧 {checked['actual_start'] or '不可读'}，"
                    f"期望 {checked['expected_start']}"
                    f"；实际末帧 {checked['actual_last'] or '不可读'}，"
                    f"{last_rule}")
            elif follow and reference is None:
                r.error = "主镜头对应段未通过验收，无法核对成品视频时长"
            elif reference and int(r.frames) != int(reference.get("frames", r.frames)):
                r.error = (f"成品视频帧数 {int(r.frames)}，"
                           f"主镜头 {int(reference.get('frames', r.frames))}")
            elif (reference and r.packets >= 0
                  and int(reference.get("packets", r.packets)) >= 0
                  and abs(int(r.packets) - int(reference.get("packets", r.packets))) > 0):
                r.error = (f"成品视频包数 {int(r.packets)}，"
                           f"主镜头 {int(reference['packets'])}")
            elif (reference and abs(float(checked["duration"])
                                    - float(reference["duration"]))
                  > 1.0 / max(1.0, float(
                      self._master.get("fps", 30.0) if self._master else 30.0)) + 0.01):
                r.error = (f"成品视频时长 {checked['duration']:.3f} 秒，"
                           f"主镜头 {reference['duration']:.3f} 秒")
            else:
                if "duration" in checked:
                    r.duration = round(checked["duration"], 3)
                if master_outputs is not None and not follow:
                    master_outputs[r.seg_index] = {
                        **checked, "photos": r.frames_extracted,
                        "frames": int(r.frames), "packets": int(r.packets)}
                continue
            r.status = "failed"
            failed.add(r.seg_index)
            self.log_signal.emit(
                "error", f"段 {r.seg_index:04d} {r.error}")
        return failed

    def _should_verify_output_osd(self) -> bool:
        """输出段首末 OSD 全量校验；不按低配跳过，也不抽样。"""
        return bool(self.settings.verify_after and self.task != "frames")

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
                       shortages: list[FollowerShortageError] | None = None,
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
            anchor, reused = self._clock_for(path, info, s)
            if anchor.ok:
                if not reused:
                    self.log_signal.emit(
                        "info", f"{tag} 画面时间 {anchor.osd_text_at(0)} → "
                                f"{anchor.osd_text_at(info.duration)}（{anchor.message}）")
            else:
                self.log_signal.emit(
                    "warn", f"{tag} 读不到画面时间（{anchor.message}），"
                            f"不能安全映射主镜头选区，将隔离到 _待调整")
                for idx, ((p0_m, _end), frames_m, pair) in enumerate(
                        zip(mst["ranges"], mst["frames"], mst["pairs"]), 1):
                    master_fps = float(mst.get("fps") or 30.0)
                    target_duration = frames_m / max(1e-6, master_fps)
                    available_seconds = max(0.0, float(info.duration) - p0_m)
                    usable_seconds = min(target_duration, available_seconds)
                    usable = max(
                        0, int(usable_seconds * max(1e-6, info.fps_float)))
                    partial = (
                        Segment(
                            idx=idx, start=p0_m, end=p0_m + usable_seconds,
                            target_start=p0_m,
                            target_end=p0_m + usable_seconds,
                            frames=usable, ts_offset=pair[0], ts_end=pair[1])
                        if usable > 0 else None)
                    reason = (
                        f"{tag} 画面时间不可读（{anchor.message}），"
                        f"无法确认主镜头起止画面在本轨道的位置；"
                        f"已隔离到 _待调整并保留可切内容供人工校正")
                    shortage = FollowerShortageError(
                        partial, frames_m, usable, pair, reason, p0_m, segment_index=idx)
                    if shortages is None:
                        raise shortage
                    shortages.append(shortage)
                if shortages:
                    return [], PlanStats(mode="encode", policy="frame"), mst["day0"], [], "encode"
        return self._segs_following(mst, info, anchor, camera_tag(path),
                                    bool(s.time_base == "clock"), path=path,
                                    shortages=shortages,
                                    allow_end_drift=True)

    def _probe_for(self, path: str, info, fps: float):
        """同一批任务复用端点 OCR 探针，相邻目标不会重复抽同一帧。"""
        key = os.path.normcase(os.path.abspath(path))
        try:
            probe, _reused = self._warm_cached(
                self._endpoint_probes, ("probe", key), key,
                lambda: _frame_probe(path, _Ocr(), 1.0 / max(1e-6, fps), info.duration),
                self._probe_cache_limit)
        except RuntimeError:
            return None
        return probe

    def _fit_master_ranges(self, path: str, info, segments: list[Segment],
                           clock_sec: dict, day0: float, master_gaps, *, aligned_out=None) -> tuple[list[Segment], dict]:
        """正式写盘前，先按原范围核对四路，必要时试统一提前 1 秒和 2 秒。"""
        s = self.settings
        fps = info.fps_float
        if fps <= 0:
            return segments, clock_sec
        followers = []
        for source in self.files:
            if os.path.normcase(source) == os.path.normcase(path):
                continue
            try:
                media, _, _, _ = self._source_media(source)
                followers.append((source, media, read_join_gaps(source)))
            except (OSError, RuntimeError) as exc:
                self.log_signal.emit("warn", f"无法预核对 {camera_tag(source)}：{exc}")
                return segments, clock_sec
        if not followers:
            return segments, clock_sec

        def fits(seg: Segment, pair: tuple[float, float]) -> bool:
            wall = day0 + pair[0], day0 + pair[1]
            if overlaps_filled_gap(master_gaps, seg.start, seg.end, wall):
                return False
            if s.extract_frames and self.task != "segment":
                offsets = sampling.build_offsets(
                    s.sampling_mode, sampling_arg(s), self._sampling_span(seg),
                    seg.frames, fps, s.skip_first_frame)
                if (offsets and offsets[-1][1] >= seg.dur - 1e-6
                        and not clock_sampling(seg, s.sampling_mode, sampling_arg(s), fps)):
                    return False
            reference = {"tag": camera_tag(path), "day0": day0, "fps": info.fps,
                         "ranges": [(seg.start, seg.end)], "frames": [seg.frames], "pairs": [pair],
                         "sample_spans": [seg.sample_span]}
            checked = []
            for source, media, gaps in followers:
                if self.cancelled or (aligned_out is not None and (
                        self._warm_stop.is_set() or self.ahead_out.stop.is_set()
                        or self.scan_priority_hold.is_set() or not self._pause.is_set())):
                    return False
                shortages = []
                aligned, *_ = self._follow_master(reference, media, source, s, shortages=shortages)
                if shortages or not aligned:
                    return False
                follower = aligned[0]
                if overlaps_filled_gap(gaps, follower.start, follower.end, wall):
                    return False
                if aligned_out is not None:
                    checked.append((replace(media, fps=info.fps), follower))
            if aligned_out is not None:
                aligned_out.extend(checked)
            return True

        fitted = []
        pairs = dict(clock_sec)
        for seg in segments:
            start, end = pairs[seg.idx]
            if not self.cancelled and not fits(seg, (start, end)):
                for seconds in (1, 2):
                    if self.cancelled or seg.dur <= seconds or (not seg.sample_span and end - seconds <= start):
                        break
                    probe = self._probe_for(path, info, fps)
                    if seg.sample_span:
                        terminal = seg.end - seconds
                        landed_epoch = probe(terminal)[1] if callable(probe) else None
                        if landed_epoch is None:
                            continue
                        new_end = round(landed_epoch - day0)
                    else:
                        new_end = end - seconds
                        terminal = self._find_cached_endpoint(
                            path, day0 + new_end, seg.end - seconds, info.duration, fps, probe=probe)
                    if terminal is None:
                        continue
                    frames = round(terminal * fps) - round(seg.start * fps)
                    if not 0 < frames < seg.frames:
                        continue
                    pair = start, new_end
                    candidate = replace(seg, frames=frames, target_end=terminal,
                                        end=seg.start + frames / fps, ts_end=pair[1],
                                        sample_span=frames / fps if seg.sample_span else 0.0)
                    if fits(candidate, pair):
                        seg = candidate
                        pairs[seg.idx] = pair
                        self.log_signal.emit("info", f"段 {seg.idx:04d} 四路统一提前 {seconds} 秒结束")
                        break
            fitted.append(seg)
        return fitted, pairs

    def _segs_following(self, mst: dict, info, anchor, tag: str = "",
                        use_clock: bool = True, path: str = "",
                        shortages: list[FollowerShortageError] | None = None,
                        allow_end_drift: bool = False,
                        ) -> tuple[list[Segment], PlanStats, float,
                                   list[tuple[float, float]], str]:
        """按主镜头的内置时间区间，在 (本镜头 + 本镜头锚点) 上重算切点。

        anchor 为空或不 ok 时退回照抄主镜头的 PTS。
        返回 (段列表, 统计, 当天零点, 各段内置秒区间, 精度)。
        """
        fps = info.fps_float or 25.0
        try:
            master_fps = float(mst.get("fps") or 30.0)
        except (TypeError, ValueError):
            master_fps = 30.0
        if master_fps <= 0:
            master_fps = 30.0
        probe_getter = getattr(self, "_probe_for", None)
        probe = (probe_getter(path, info, fps)
                 if path and callable(probe_getter) else None)
        stats = PlanStats(mode="encode", policy="frame", targets=len(mst["ranges"]))
        segs: list[Segment] = []
        pairs: list[tuple[float, float]] = []
        day0 = mst["day0"]
        has_clock = use_clock and anchor is not None and getattr(anchor, "ok", False)
        sample_spans = mst.get("sample_spans") or [0.0] * len(mst["ranges"])

        for idx, ((p0_m, _p1_m), frames_m, pair) in enumerate(
                zip(mst["ranges"], mst["frames"], mst["pairs"]), start=1):
            want_b, want_e = float(pair[0]), float(pair[1])
            physical_span = sample_spans[idx - 1]
            label = (f"段 {idx}：内置时间 "
                     f"{clock_stamp(day0, want_b, False)} → {clock_stamp(day0, want_e, False)}")
            p0, frames = p0_m, frames_m
            if has_clock:
                got, notes, _own_day0, _own = (clock_ranges_to_pts(
                    [(want_b, want_e)], anchor, info.duration, fps) if not physical_span else ([], [], 0, []))
                for note in notes:
                    level = "warn" if ("跳过" in note or "收拢" in note) else "info"
                    self.log_signal.emit(level, f"{tag}：{note}")
                if physical_span:
                    near = getattr(anchor, "pts_near_epoch", None)
                    p0 = (near(day0 + want_b, p0_m, info.duration) if callable(near)
                          else min(max(0.0, p0_m), info.duration))
                elif not got:
                    stats.warnings.append(
                        f"{label} 未能定位到本镜头画面，已回退到主镜头 PTS")
                    self.log_signal.emit(
                        "warn", f"{tag}：{label} 未能定位，已回退主镜头 PTS")
                else:
                    p0 = got[0][0]
                # 帧数一律照抄主镜头：四路同一段必须同样长；跨时钟跳变时主镜头
                # 已经按真实内容算过，跟随镜头不再各自重算，免得四路长短不一
                frames = frames_m
                # 跟随模式本身只在已选主镜头时进入，起点必须逐帧定位；
                # 不能因为界面关闭了自动模式的落点选项而退回近似切点。
                if path:
                    finder = None if physical_span else getattr(self, "_find_cached_endpoint", None)
                    landed = (finder(path, day0 + want_b, p0, info.duration,
                                     fps, probe=probe)
                              if callable(finder) else
                              find_pts_for_epoch(
                                  path, day0 + want_b, p0, info.duration,
                                  fps, probe=probe))
                    if landed is not None:
                        if abs(landed - p0) >= 0.2:
                            self.log_signal.emit(
                                "info", f"{tag} 落点校正 {landed - p0:+.2f}s："
                                        f"段 {idx} 画面 {clock_stamp(day0, want_b, False)}")
                        p0 = landed
                    else:
                        reason = (
                            f"{tag} 无法在画面中逐帧定位 {label} 的起点；"
                            f"为避免剪错位置，已隔离到 _待调整")
                        usable_seconds = min(
                            frames_m / max(1e-6, master_fps),
                            max(0.0, float(info.duration) - p0_m))
                        usable = max(
                            0, int(usable_seconds * max(1e-6, fps)))
                        partial = (
                            Segment(
                                idx=idx, start=p0_m,
                                end=p0_m + usable_seconds,
                                target_start=p0_m,
                                target_end=p0_m + usable_seconds,
                                frames=usable, ts_offset=pair[0],
                                ts_end=pair[1])
                            if usable > 0 else None)
                        self.log_signal.emit("warn", reason)
                        shortage = FollowerShortageError(
                            partial, frames_m, usable, pair, reason, p0_m, segment_index=idx)
                        if shortages is None:
                            raise shortage
                        shortages.append(shortage)
                        continue
            # 输出帧数和时长只服从主镜头。跟随镜头的帧率只用于定位源画面，
            # 后面统一用主镜头 CFR 重编码，因此不能再用本镜头终点改帧数。
            target_duration = frames / master_fps
            target_end = p0 + target_duration
            source_end = None
            if has_clock and path:
                finder = None if physical_span else getattr(self, "_find_cached_endpoint", None)
                end_guess = target_end
                near = getattr(anchor, "pts_near_epoch", None)
                if physical_span and callable(near):
                    end_guess = near(day0 + want_e, target_end, info.duration)
                landed_end = (finder(path, day0 + want_e, target_end,
                                     info.duration, fps, probe=probe)
                              if callable(finder) else
                              find_pts_for_epoch(
                                  path, day0 + want_e, end_guess,
                                  info.duration, fps, probe=probe))
                if physical_span and callable(probe) and target_end <= info.duration:
                    _, epoch = probe(max(p0, target_end - 1.0 / master_fps))
                    # 终点水印可在本秒的中间回拨。优先核对实际等长切口的末帧。
                    if epoch is not None and -2.0 <= epoch - day0 - want_e <= 1.0:
                        landed_end = target_end
                if landed_end is not None and landed_end > p0 + 1e-6:
                    source_end = landed_end
                elif landed_end is None or physical_span:
                    reason = (
                        f"{tag} 无法在画面中逐帧定位 {label} 的终点；"
                        f"为避免剪错位置，已隔离到 _待调整")
                    usable_seconds = min(
                        target_duration,
                        max(0.0, float(info.duration) - p0))
                    usable = max(0, int(usable_seconds * fps))
                    partial = (
                        Segment(
                            idx=idx, start=p0, end=p0 + usable_seconds,
                            target_start=p0, target_end=p0 + usable_seconds,
                            frames=usable, ts_offset=pair[0],
                            ts_end=pair[1])
                        if usable > 0 else None)
                    self.log_signal.emit("warn", reason)
                    shortage = FollowerShortageError(
                        partial, frames, usable, pair, reason, p0, segment_index=idx)
                    if shortages is None:
                        raise shortage
                    shortages.append(shortage)
                    continue

            available_seconds = max(0.0, float(info.duration) - p0)
            if source_end is not None:
                available_seconds = min(
                    available_seconds, max(0.0, source_end - p0))
                if allow_end_drift and available_seconds + 0.5 / fps < target_duration:
                    later_end = (finder(path, day0 + want_e + 1.0, target_end,
                                        info.duration, fps, probe=probe)
                                 if callable(finder) else
                                 find_pts_for_epoch(path, day0 + want_e + 1.0, target_end,
                                                    info.duration, fps, probe=probe))
                    if later_end is not None and later_end > source_end:
                        available_seconds = min(info.duration - p0, later_end - p0)
            tolerance = (0.5 / master_fps if allow_end_drift else
                         max(1.0 / master_fps, 1.0 / max(1e-6, fps)) * 1.25)
            available = max(0, int(available_seconds * fps + 1e-6))
            if (p0 >= info.duration - 1e-3
                    or available_seconds + tolerance < target_duration):
                usable_seconds = min(target_duration, available_seconds)
                usable = min(frames, max(
                    0, int(round(usable_seconds * fps))))
                partial = None
                if usable > 0:
                    partial = Segment(
                        idx=idx, start=p0,
                        end=p0 + min(usable_seconds, usable / fps),
                        target_start=p0,
                        target_end=p0 + min(usable_seconds, usable / fps),
                        frames=usable, ts_offset=pair[0], ts_end=pair[1])
                reason = (
                    f"{label} 按主镜头需要 {frames} 帧 / {target_duration:.3f}s，"
                    f"但本镜头仅能提供 {available} 帧 / {available_seconds:.3f}s"
                    f"（缺口 {max(0, frames - available)} 帧，"
                    f"片长 {info.duration:.3f}s）")
                shortage = FollowerShortageError(
                    partial, frames, available, pair, reason, p0, segment_index=idx)
                if shortages is None:
                    raise shortage
                shortages.append(shortage)
                continue
            segs.append(Segment(
                idx=idx, start=p0, end=target_end,
                target_start=p0, target_end=target_end, frames=frames,
                ts_offset=pair[0] if has_clock else -1,
                ts_end=pair[1] if has_clock else -1, sample_span=physical_span))
            pairs.append((want_b, want_e))

        if len(segs) + len(shortages or []) != len(mst["ranges"]):
            raise RuntimeError(
                f"{tag}：只生成 {len(segs)} 段，主镜头为 {len(mst['ranges'])} 段")
        if not segs and not shortages:
            raise RuntimeError("主镜头的内置时间全部落在本镜头画面时间之外，无法跟随切分")
        if has_clock:
            self.log_signal.emit(
                "info", f"{tag} 已按自己的画面时间对齐主镜头的内置时间："
                        f"输出统一 {master_fps:.3f}fps｜"
                        + "｜".join(f"段 {x.idx:04d} {x.frames} 帧" for x in segs))
        return segs, stats, day0, pairs, "encode"

    def _land_ranges(self, path: str, info, anchor, day0: float,
                     ranges: list[tuple[float, float]],
                     pairs: list[tuple[float, float]], tag: str = "",
                     ) -> tuple[list[tuple[float, float]], int,
                                list[tuple[float, float]]]:
        """按画面时间逐帧校正切点。

        主镜头是唯一时间基准：起点和终点都在画面里定位「首个画面时间 ≥ 目标秒」
        的真实帧，再按两个实际帧号之差确定本段总帧数。这样录像机缓慢漂移和
        中途跳时都不会让标称秒数与实际画面端点错开。
        """
        if not ranges or anchor is None or not getattr(anchor, "ok", False):
            return ranges, 0, list(pairs)
        fps = info.fps_float or 25.0
        probe_getter = getattr(self, "_probe_for", None)
        probe = probe_getter(path, info, fps) if callable(probe_getter) else None
        head = anchor.osd_epoch_at(0.0)
        out: list[tuple[float, float]] = []
        used_pairs: list[tuple[float, float]] = []
        fixed = 0
        self._clock_errors = []
        join_gaps = read_join_gaps(path)
        for (p0, p1), (sb, sf) in zip(ranges, pairs):
            target_s = day0 + sb
            target_e = day0 + sf
            if overlaps_filled_gap(join_gaps, p0, p1, (target_s, target_e)):
                # 保留段编号，交由写盘前的检查标记为跳过。
                out.append((p0, p1))
                used_pairs.append((sb, sf))
                continue
            if target_s < head - 1.0 / fps:
                landed = 0.0
            else:
                finder = getattr(self, "_find_cached_endpoint", None)
                landed = (finder(path, target_s, p0, info.duration, fps,
                                 probe=probe)
                          if callable(finder) else
                          find_pts_for_epoch(
                              path, target_s, p0, info.duration, fps,
                              probe=probe))
            if landed is None:
                reason = (
                    f"OSD_UNREADABLE｜段 {clock_stamp(day0, sb, False)}-"
                    f"{clock_stamp(day0, sf, False)} 曝光过重或无法识别，已跳过该段")
                self._clock_errors.append({
                    "start": float(p0), "end": float(p1), "reason": reason,
                })
                self.log_signal.emit("warn", reason)
                continue
            # 输入终点被 clock_ranges_to_pts 收拢到片尾时，片尾通常没有
            # “等于 T1”的完整一帧可显示。这里直接把终点锚到 duration，
            # 不能再做 OCR，否则合法片尾会被误判成 OSD 不可读。
            if p1 >= info.duration - 1.5 / fps:
                landed_e = info.duration
            else:
                finder = getattr(self, "_find_cached_endpoint", None)
                landed_e = (finder(path, target_e, p1, info.duration, fps,
                                   probe=probe)
                            if callable(finder) else
                            find_pts_for_epoch(
                                path, target_e, p1, info.duration, fps,
                                probe=probe))
            if landed_e is None:
                reason = (
                    f"OSD_UNREADABLE｜段 {clock_stamp(day0, sb, False)}-"
                    f"{clock_stamp(day0, sf, False)} 终点无法识别，已跳过该段")
                self._clock_errors.append({
                    "start": float(p0), "end": float(p1), "reason": reason,
                })
                self.log_signal.emit("warn", reason)
                continue
            end = min(info.duration, landed_e)
            if end - landed <= 1.0 / fps:
                reason = (
                    f"OSD_UNREADABLE｜段 {clock_stamp(day0, sb, False)}-"
                    f"{clock_stamp(day0, sf, False)} 落点后不足一帧，已跳过该段")
                self._clock_errors.append({
                    "start": float(p0), "end": float(p1), "reason": reason,
                })
                self.log_signal.emit("warn", reason)
                continue
            delta = landed - p0
            if getattr(anchor, "jumps", None) and anchor.jump_crossing(p0, p1):
                self.log_signal.emit(
                    "warn", f"{tag}段 {clock_stamp(day0, sb, False)}-"
                            f"{clock_stamp(day0, sf, False)} 跨过时钟跳变："
                            f"标称 {sf - sb:.1f}s，实际只有 {end - landed:.1f}s 画面"
                            f"（其余时间被跳过，录像里没有）")
            out.append((landed, end))
            used_pairs.append((sb, sf))
            if abs(delta) >= 0.2:
                fixed += 1
                self.log_signal.emit(
                    "info", f"{tag}落点校正 {delta:+.2f}s：{clock_stamp(day0, sb, False)} "
                            f"→ 第 {int(round(landed * fps))} 帧")
            end_delta = end - p1
            if abs(end_delta) >= 0.2:
                fixed += 1
                self.log_signal.emit(
                    "info", f"{tag}终点校正 {end_delta:+.2f}s："
                            f"{clock_stamp(day0, sf, False)} "
                            f"→ 第 {int(round(end * fps))} 帧")
        if fixed:
            self.log_signal.emit(
                "ok", f"{tag}已按主镜头画面时间校正 {fixed} 个端点"
                      "（抵消缓慢漂移、时钟跳变与丢帧）")
        return out, fixed, used_pairs

    @staticmethod
    def _sampling_span(seg) -> float:
        """时间型抽帧按内置时间段计数；无 OSD 时退回本轨实际段长。"""
        if getattr(seg, "sample_span", 0.0) > 0:
            return seg.sample_span
        try:
            start = float(getattr(seg, "ts_offset", -1.0))
            end = float(getattr(seg, "ts_end", -1.0))
        except (TypeError, ValueError):
            start = end = -1.0
        if start >= 0.0 and end > start:
            return end - start
        return max(0.0, float(getattr(seg, "dur", 0.0) or 0.0))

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
                    s.sampling_mode, arg, self._sampling_span(seg), seg.frames,
                    info.fps_float,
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
        anchor, reused = self._clock_for(path, info, s)
        if not anchor.ok:
            raise OsdUnreadableError(
                f"OSD_UNREADABLE｜画面时间不可读：{anchor.message}。"
                "已标记并跳过当前文件，继续处理其他镜头。")
        if getattr(anchor, "scan_blind_ranges", ()):
            self.log_signal.emit("warn", f"{os.path.basename(path)} 时钟盲区（秒）"
                                 f"{anchor.scan_blind_ranges[:5]}，继续核对分段首尾")
        if not reused:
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
                             ctx: dict) -> bool:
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
        arg = sampling_arg(self.settings)
        for r in rows:
            seg = by_idx.get(r.seg_index)
            if seg is not None:
                want = sampling.expected_count(
                    self.settings.sampling_mode, arg, self._sampling_span(seg), r.frames,
                    info.fps_float, self.settings.skip_first_frame)
                want -= len(r.excluded_samples)
                if r.frames_extracted != want:
                    r.status = "failed"
                    r.error = f"抽帧 {r.frames_extracted} 张，应为 {want} 张"
        ok = all(r.status in ("done", "skipped") for r in rows)
        if ok:
            self.file_done.emit(row, True, job_dir)
            self.log_signal.emit("ok", f"抽帧完成：{job_dir}")
        else:
            failed = [r for r in rows if r.status not in ("done", "skipped")]
            detail = "；".join(
                f"段 {r.seg_index:04d} {r.error or r.status}" for r in failed[:4])
            msg = "抽帧张数不一致" + (f"：{detail}" if detail else "")
            self.file_done.emit(row, False, msg)
            self.log_signal.emit("error", f"{os.path.basename(path)}：{msg}")
        return ok

    def _run_pipeline(self, row: int, info, rows: list[SegmentRow], pending: list,
                      by_idx: dict, log_dir: str, precision: str, meta_dir: str,
                      frames_root: str, job_dir: str, frames_log_dir: str,
                      do_frames: bool, phase_stats: dict[str, float] | None = None,
                      *, on_first_launch=None
                      ) -> None:
        """新任务按完成顺序消费，编号及清单仍按原段序，旧图续跑按段序。"""
        if not pending and not do_frames:
            return
        s = self.settings
        # 卷吞吐配额已在 ffmpeg_bin 里申请；这里不再按 USB/盘型二次压成 1 路。
        custom = s.performance_mode == "custom"
        disk_limit = 4 if custom else self._base_limit
        current_limit = GATE.heavy_capacity
        with self._runtime_lock:
            runtime_target = self._runtime_concurrency
        configured_workers = (
            self._phase_profile.segment_workers
            if getattr(s, "performance_mode", "auto") == "auto"
            else runtime_target)
        phase_cap = (
            self._phase_profile.segment_workers
            if getattr(s, "performance_mode", "auto") == "auto"
            else 4)
        workers = max(1, min(
            configured_workers, phase_cap,
            4, disk_limit, current_limit))
        if workers > 1:
            self.log_signal.emit(
                "info", f"输入和输出均为快盘，允许 {workers} 个分段并行重编码")
        trial = measured(s, "cpu") if not custom and selected_encoder(s) == "cpu" else {}
        if trial and precision != "copy":
            thread_budget = trial["threads"]
        elif precision == "copy":
            thread_budget = None
        else:
            hint = self._thread_budget_hint
            if hint and len(pending) <= 1:
                thread_budget = min(
                    self._phase_profile.main_encoder_threads, hint)
            else:
                thread_budget = max(
                    2, min(self._phase_profile.follower_encoder_threads,
                           self._cpu_count // max(1, workers)))
        # 阶段档位是当前阶段允许同时运行的媒体进程总数；抽帧窗口可以预排，
        # 但真正进入 ffmpeg 时也要服从同一个上限，不能再额外多开一路。
        pipeline_limit = min(disk_limit, phase_cap)
        window = [workers + int(do_frames)]
        pipeline_stop = threading.Event()
        launch_lock = threading.Lock()
        first_launch_seen = False

        # 同镜头的多段可并发、乱序完成，按每段时长累计增量，重试不重复计入。
        progress_job = self._progress_job
        durations = {r.seg_index: max(0.001, r.duration) for r in rows}
        span = sum(durations.values()) or 1.0
        pending_ids = {item[0].idx for item in pending}
        encoded = {idx: float(idx not in pending_ids) for idx in durations}
        extracted = dict.fromkeys(durations, 0.0)
        totals = [sum(durations[i] * v for i, v in encoded.items()), 0.0]
        progress_lock = threading.Lock()

        def report(idx, fraction, stage=0):
            values = extracted if stage else encoded
            with progress_lock:
                value = min(1.0, max(0.0, fraction))
                if value <= values[idx]:
                    return
                totals[stage] += durations[idx] * (value - values[idx])
                values[idx] = value
                self.camera_progress.emit(progress_job, row, totals[0] / span,
                                          totals[1] / span if do_frames else -1.0)

        def _phase_add(name: str, seconds: float) -> None:
            if phase_stats is None:
                return
            with self._lock:
                phase_stats[name] = phase_stats.get(name, 0.0) + max(0.0, seconds)

        def _cut(item):
            with self._output_participant() as ready:
                if not ready:
                    item[3].status = "cancelled"
                    return item[3]
                return _cut_started(item)

        def _cut_started(item):
            seg, out_path, name, r = item
            try:
                if not self._wait_if_paused(pipeline_stop):
                    r.status = "cancelled"
                    return r
                self.seg_started.emit(row, seg.idx, name)
                log_path = os.path.join(log_dir, f"seg_{seg.idx:04d}_ffmpeg.log")
                ext = os.path.splitext(out_path)[1].lstrip(".")
                rc, err = 0, ""
                self._apply_dynamic_load(
                    self._cpu_count, pipeline_limit, thread_budget)
                encode_started_at = time.monotonic()

                def on_process(_pid: int) -> None:
                    nonlocal first_launch_seen
                    launched_at = time.monotonic()
                    with launch_lock:
                        if first_launch_seen:
                            return
                        first_launch_seen = True
                    if on_first_launch is not None:
                        on_first_launch(requested_at, launched_at)

                last_position = None

                def progress(seconds):
                    nonlocal last_position
                    if last_position is not None and 0 < seconds - last_position <= seg.dur:
                        with self._segment_activity_lock:
                            self._media_seconds += seconds - last_position
                    last_position = seconds
                    self._emit_segment_activity(seconds)
                    position = seconds - seg.ts_base if s.keep_pts and seconds >= seg.ts_base else seconds
                    report(seg.idx, position / max(0.001, seg.dur))

                hard_scale = 1.0
                reused = (precision == "encode" and self.ahead_in is not None
                          and self.ahead_in.claim(info, seg, ext, s, out_path, progress))
                if reused:
                    self.log_signal.emit("info", f"{os.path.basename(info.path)} 已接收预编码视频，继续校验")
                for attempt in (() if reused else (1, 2)):
                    requested_at = time.monotonic()
                    rc, err = run_segment(
                        info, seg, out_path, ext, s,
                        absolute_ts=s.keep_pts, cancel=self._cancel, log_path=log_path,
                        precision=precision, tag=f"段{seg.idx:04d}",
                        on_progress=progress,
                        on_process=on_process if on_first_launch is not None else None,
                        hard_scale=hard_scale,
                    )
                    if (rc in (-3, -4) and not self.cancelled
                            and not pipeline_stop.is_set() and attempt == 1):
                        # 卡死原样重试；超时则放宽时间上限再试，避免长段被硬上限误杀
                        if rc == -4:
                            hard_scale = 2.0
                        self.log_signal.emit(
                            "warn", f"段 {seg.idx:04d} "
                                    f"{'卡住不动' if rc == -3 else '超过时间上限'}，"
                                    f"看门狗已终止该进程，"
                                    f"{'放宽上限后重试一次' if rc == -4 else '重试一次'}…")
                        continue
                    break
                _phase_add("切段编码", time.monotonic() - encode_started_at)
                if rc in (-3, -4):
                    r.status = "failed"
                    r.error = ("该段连续两次卡住被看门狗终止，"
                               "请检查源文件是否损坏、磁盘是否掉速后重跑"
                               if rc == -3 else
                               "该段连续两次超过时间上限，请检查源文件、磁盘或编码器设置")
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
                report(seg.idx, 1.0)
                if (self.ahead_out and len(rows) == 1 and not self.cancelled
                        and not self.scan_priority_hold.is_set() and self._pause.is_set()):
                    try:
                        self.ahead_out.offer(finished=row)
                    except Exception as exc:
                        self.log_signal.emit("warn", f"预编码未启动，下一条正常处理：{exc}")
                update_row_from_file(r, out_path)
                r.status = "done"
                # 校验首帧 PTS 要按实际写入的时间轴：keep_pts=True 时是画面时间当天秒，
                # False 时段文件从 0 开始（兼容性最好）
                expect_pts = (seg.ts_base if seg.ts_offset >= 0 else seg.start) \
                    if s.keep_pts else 0.0
                verify_started_at = time.monotonic()
                check = verify_segment(out_path, expect_pts, seg.dur, info.fps_float,
                                       absolute_ts=s.keep_pts) if s.verify_after else {
                    "ok": True, "packets": -1, "notes": ""}
                _phase_add("段校验", time.monotonic() - verify_started_at)
                r.packets = check.get("packets", -1)
                r.verify_ok = int(bool(check.get("ok")))
                if check.get("notes"):
                    r.error = check["notes"]
                with self._lock:
                    state = RunState(meta_dir) if meta_dir else RunState(
                        os.path.dirname(os.path.dirname(out_path)))
                    state.mark_seg(seg.idx, status="done", size=r.size_bytes, rel_path=r.rel_path,
                                   duration=r.duration, packets=r.packets,
                                   verify_ok=r.verify_ok, error=r.error)
                return r
            except Exception as exc:  # noqa: BLE001
                r.status = "failed"
                r.error = f"{type(exc).__name__}: {exc}"
                return r

        total_segs = max(1, len(rows))
        done_segs = 0
        self.camera_progress.emit(progress_job, row, totals[0] / span, 0.0 if do_frames else -1.0)
        self.seg_progress.emit(row, 0, total_segs)

        pool = self._cut_pool or ThreadPoolExecutor(max_workers=4)
        queue = deque(sorted(pending, key=lambda item: item[0].idx))
        order = sorted(rows, key=lambda item: item.seg_index)
        arg = sampling_arg(s) if do_frames else 0.0
        fresh = len(pending) == len(rows) and (
            not do_frames or not os.path.isdir(frames_root)
            or not any(name.lower().endswith((".jpg", ".jpeg", ".png"))
                       for name in os.listdir(frames_root)))
        starts = {}
        plan = RunState(meta_dir) if meta_dir and do_frames else None
        if do_frames and (fresh or (plan and plan.data.get("reserved_frames"))):
            cursor = 0
            for entry in order:
                segment = by_idx[entry.seg_index]
                offsets = _offsets(s.sampling_mode, arg, segment, info.fps_float,
                                   s.skip_first_frame, self._sampling_span(segment))
                starts[entry.seg_index] = cursor
                if offsets:
                    cursor = (cursor or offsets[0][0] - 1) + len(offsets)
            # 中途退出时后段可能先落盘，续跑按同一份编号表填空，不追到末尾。
            allocation = [s.sampling_mode, arg, s.skip_first_frame, s.image_format,
                          [list(pair) for pair in starts.items()], cursor]
            if plan and fresh:
                plan.data["reserved_frames"] = allocation
                plan.save()
            elif plan and plan.data.get("reserved_frames") != allocation:
                starts.clear()
        inflight: dict[int, Future] = {}
        previous_job_limit = GATE.job_limit

        def _submit_more() -> None:
            with self._runtime_lock:
                target = self._runtime_concurrency
            live_workers = max(1, min(
                target, phase_cap, 4, disk_limit, GATE.heavy_capacity))
            window[0] = live_workers + int(do_frames)
            while queue and len(inflight) < window[0] and not self.cancelled:
                item = queue.popleft()
                inflight[item[0].idx] = pool.submit(_cut, item)

        try:
            self._apply_dynamic_load(self._cpu_count, pipeline_limit, thread_budget)
            _submit_more()
            for r in order:
                if not self._yield_to_priority_scan() or not self._wait_if_paused():
                    break
                if fresh:
                    while inflight and not self.cancelled:
                        if not self._yield_to_priority_scan():
                            break
                        ready, _ = wait(inflight.values(), timeout=0.2, return_when=FIRST_COMPLETED)
                        if ready:
                            r = next(f.result() for f in inflight.values() if f in ready)
                            break
                        _submit_more()
                    if self.cancelled:
                        break
                seg_index = r.seg_index
                future = inflight.get(seg_index)
                if future is not None:
                    while not self.cancelled:
                        try:
                            r = future.result(timeout=0.2)
                            break
                        except TimeoutError:
                            if not self._yield_to_priority_scan():
                                break
                            if self._runtime_changed.is_set():
                                self._runtime_changed.clear()
                                _submit_more()
                            pass
                    if not self._wait_if_paused():
                        break
                self._after_segment(row, r)
                if not self._yield_to_priority_scan():
                    break
                if (do_frames and not self.cancelled
                        and r.status in ("done", "skipped")):
                    seg = by_idx.get(seg_index)
                    if seg is not None:
                        frames_started_at = time.monotonic()
                        self._file_state.reserved_start = starts.get(seg_index)
                        self._file_state.frame_progress = lambda f, idx=seg_index: report(idx, f, 1)
                        try:
                            self._extract_one(row, info, seg, r, frames_root, job_dir,
                                              meta_dir, frames_log_dir)
                        finally:
                            self._file_state.reserved_start = None
                            self._file_state.frame_progress = None
                        report(seg_index, 1.0, 1)
                        _phase_add("抽帧", time.monotonic() - frames_started_at)
                        for name, seconds in self._last_extract_timings.items():
                            _phase_add(f"抽帧-{name}", seconds)
                        # 张数按「段内帧数」算，同一段在任何镜头上都应当是同一张数
                        want = seg.photo_limit if seg.photo_limit >= 0 else sampling.expected_count(
                            s.sampling_mode, arg, self._sampling_span(seg),
                            r.frames,
                            info.fps_float,
                            s.skip_first_frame)
                        want -= len(r.excluded_samples)
                        if r.frames_extracted != want:
                            r.status = "failed"
                            r.error = (f"抽帧 {r.frames_extracted} 张，"
                                       f"按主镜头段帧数应为 {want} 张")
                            self.log_signal.emit(
                                "error", f"段 {r.seg_index:04d} {r.error}"
                                         f"（差 {r.frames_extracted - want}）")
                if inflight.pop(seg_index, None) is not None:
                    _submit_more()
                done_segs += 1
                self.seg_progress.emit(row, done_segs, total_segs)
        finally:
            pipeline_stop.set()
            if pool is self._cut_pool:
                for future in inflight.values():
                    future.cancel()
                for future in inflight.values():
                    if not future.cancelled():
                        future.result()
            else:
                pool.shutdown(wait=True, cancel_futures=True)
            with self._runtime_lock:
                limit = self._base_limit if pool is self._cut_pool else previous_job_limit
                if self._dynamic_load_level:
                    limit = 1
                if custom:
                    limit = 1 if self._dynamic_load_level else self._runtime_concurrency
                GATE.set_job_limit(limit)
            set_encode_thread_cap(None)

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
    def _purge_task_frames(frames_dir: str, ext: str) -> None:
        """同一任务参数或源文件变化时，清掉本任务旧图，避免与新一轮混在一起。"""
        if not os.path.isdir(frames_dir):
            return
        image_exts = {".jpg", ".jpeg", ".png"}
        for name in os.listdir(frames_dir):
            low = name.lower()
            path = os.path.join(frames_dir, name)
            if not os.path.isfile(path):
                continue
            if (os.path.splitext(low)[1] in image_exts
                    or low.startswith("_index")
                    or low.startswith("_failures")
                    or low.startswith("_dense_")):
                try:
                    os.remove(path)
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
        return frame_index_names(meta_dir, frames_dir, seg_idx) or []

    def _extract_one(self, row: int, info, seg, r: SegmentRow,
                     frames_root: str, task_dir: str, meta_dir: str = "",
                     log_dir: str = "", force: bool = False, photo_prefix: str = "") -> None:
        if not self._yield_to_priority_scan():
            return
        s = self.settings
        self._last_extract_timings = {}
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
        prefix = build_frame_prefix(photo_prefix or self._task_name or self._storage_name or "任务")
        arg = sampling_arg(s)
        ext = "." + (s.image_format or "jpg")
        prefer_segment = s.frames_from_segment(standalone=self.task == "frames")
        # 换个模式 / 参数 / 格式就得重抽，但只认「上次也是同一套口径」的完成记录
        mode_key = (f"{s.sampling_mode}:{arg:g}:{ext}:"
                    f"{'segment' if prefer_segment else 'source'}")
        want = seg.photo_limit if seg.photo_limit >= 0 else sampling.expected_count(
            s.sampling_mode, arg, self._sampling_span(seg), r.frames,
            info.fps_float, s.skip_first_frame)
        by_clock = clock_sampling(seg, s.sampling_mode, arg, info.fps_float)
        if by_clock:
            mode_key = "osd1:" + mode_key
        r.excluded_samples = []
        if s.anomaly_policy == "skip" and info.path in self._scan_findings:
            events = self._scan_findings[info.path][2]
            pairs = _offsets(s.sampling_mode, arg, seg, info.fps_float,
                             s.skip_first_frame, self._sampling_span(seg))
            r.excluded_samples = excluded_samples(events, pairs, seg.start, info.fps_float)
            if r.excluded_samples:
                want -= len(r.excluded_samples)
                mode_key += ":skip:" + hashlib.sha256(json.dumps(r.excluded_samples).encode()).hexdigest()
                self.log_signal.emit("warn", f"段 {seg.idx:04d} 按异常策略跳过 {len(r.excluded_samples)} 张，原因见清单")
        r.frames_expected = want
        try:
            prev = RunState(meta_dir).data.get("frames", {}).get(str(seg.idx), {})
            if (not force and prev.get("status") == "done"
                    and prev.get("mode") == mode_key):
                names = self._index_names(meta_dir, frames_dir, seg.idx)
                if (len(names) == want
                        and all(os.path.isfile(os.path.join(frames_dir, n))
                                for n in names)):
                    self._purge_stale_frames(frames_dir, ext, prefix)
                    self.frames_done.emit(row, seg.idx,
                                          [os.path.join(frames_dir, n) for n in names])
                    r.frames_extracted = len(names)
                    r.frames_dir = os.path.relpath(frames_dir, task_dir)
                    self.log_signal.emit("info", f"段 {seg.idx:04d} 抽帧已存在，跳过")
                    return

            r.frames_extracted = 0
            segment_source = seg_path if prefer_segment else ""
            source_label = "分段视频优先" if segment_source else "原视频"
            seq_start = getattr(self._file_state, "reserved_start", None)
            if seq_start is None:
                seq_start = max(self._next_seq(frames_dir, prefix, ext),
                                self._next_seq(frames_dir, self._cam_name, ext)
                                if self._cam_name else 0)
            if by_clock and getattr(self._file_state, "reserved_start", None) is None:
                # 旧版少抽后原位补抽，仅复用本段索引声明的号码，不能占用相邻段。
                names = self._index_names(meta_dir, frames_dir, seg.idx)
                pattern = re.compile(rf"{re.escape(prefix)}_(\d+){re.escape(ext)}")
                numbers = [int(m[1]) for name in names if (m := pattern.fullmatch(name))]
                if numbers and len(numbers) == len(names):
                    base = min(numbers)-1-int(s.skip_first_frame)
                    if base >= 0 and all(
                            n in numbers or not os.path.exists(os.path.join(frames_dir, f"{prefix}_{n:04d}{ext}"))
                            for n in range(base+1, base+want+1+int(s.skip_first_frame))):
                        seq_start = base
            # 仅切换来源时复用本段的原编号，避免同一段追加一套同样张数的图片。
            previous_mode = str(prev.get("mode") or "")
            if (getattr(self._file_state, "reserved_start", None) is None
                    and previous_mode != mode_key
                    and previous_mode.rsplit(":", 1)[0] == mode_key.rsplit(":", 1)[0]):
                names = self._index_names(meta_dir, frames_dir, seg.idx)
                pattern = re.compile(rf"{re.escape(prefix)}_(\d+){re.escape(ext)}")
                matches = [pattern.fullmatch(name) for name in names]
                if matches and len(matches) == want and all(matches):
                    numbers = [int(match[1]) for match in matches]
                    if numbers == list(range(numbers[0], numbers[0] + want)):
                        seq_start = numbers[0] - 1

            def _extract(preferred_segment: str):
                return extract_segment(
                    info.path, seg, frames_dir, s.frame_interval,
                    pct_to_qv(s.quality_pct),
                    info.width, info.height, s.scale_long, s.skip_first_frame,
                    s.base_wallclock, prefix=prefix,
                    cancel=self._cancel,
                    sampling_duration=self._sampling_span(seg),
                    log_path=os.path.join(frame_log_dir, f"seg_{seg.idx:04d}_frames.log"),
                    fps=info.fps_float, mode=s.sampling_mode, quantity=arg,
                    ext=ext, retries=s.frame_retries,
                    dense_threshold=s.dense_threshold,
                    index_name=f"_index_seg{seg.idx:04d}.csv",
                    failures_name=f"_failures_seg{seg.idx:04d}.csv",
                    index_dir=meta_dir,
                    workers=max(1, min(4, GATE.heavy_capacity)),
                    seq_start=seq_start,
                    on_note=lambda msg: self.log_signal.emit("info", msg),
                    segment_source=preferred_segment,
                    excluded=r.excluded_samples,
                    on_progress=getattr(self._file_state, "frame_progress", None),
                )

            try:
                res = _extract(segment_source)
            except Exception as exc:
                if not segment_source or self.cancelled:
                    raise
                self.log_signal.emit(
                    "warn", f"段 {seg.idx:04d} 从分段视频抽帧失败，"
                            f"自动回读原视频：{exc}")
                source_label = "原视频（分段取帧异常）"
                res = _extract("")
            self.log_signal.emit(
                "info", f"段 {seg.idx:04d} 抽帧来源：{source_label}")
            self._last_extract_timings = dict(res.timings or {})
            if res.timings:
                detail = "｜".join(f"{k} {v:.1f}s" for k, v in res.timings.items())
                self.log_signal.emit(
                    "info", f"段 {seg.idx:04d} 抽帧阶段：{detail}")
            status = "partial" if res.failures else "done"
            if res:
                r.frames_extracted = len(res)
                r.frames_dir = os.path.relpath(frames_dir, task_dir)
                self._purge_stale_frames(frames_dir, ext, prefix)
                self.frames_done.emit(row, seg.idx, [p for p, _ in res.items])
                self.log_signal.emit("info", f"段 {seg.idx:04d} 抽帧 {len(res)} 张"
                                              f"{'（密集）' if res.strategy == 'dense' else ''}")
            if res.rescued:
                with self._stats_lock:
                    self.rescued_total += len(res.rescued)
                pts = "、".join(f"#{r2['idx']}（{r2['note']}）" for r2 in res.rescued[:6])
                more = "…" if len(res.rescued) > 6 else ""
                self.log_signal.emit(
                    "warn", f"段 {seg.idx:04d} 有 {len(res.rescued)} 张是兜底取到的："
                            f"{pts}{more}；明细见 _记录\\_index_seg{seg.idx:04d}.csv 的「备注」列")
            if res.failures:
                with self._stats_lock:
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
