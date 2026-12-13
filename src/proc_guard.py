"""进程闸门与看门狗：管住同时跑的 ffmpeg，盯住卡死的子进程。

三件事：

    gate     统一限制媒体计算；逐帧预览和当前素材探测有单独的前台槽。
    watchdog 子进程超过 stall_timeout 没有进度输出就判定卡死，terminate 后
             再 kill，返回专门的状态码让上层重试，而不是整个任务挂在那里。
    registry 记下所有活着的 pid，取消 / 退出时统一清理，不留孤儿进程占着
             输出文件锁。
"""
from __future__ import annotations

import atexit
import ctypes
import os
import signal
import threading
import time
from collections import deque

# 卡死判定：这么久没有任何进度输出就动手（ffmpeg 带 -progress pipe:1 时
# 每 0.5s 必出一行，所以这个阈值足够宽松，不会误杀慢机器上的大文件 seek）。
DEFAULT_STALL_SECONDS = 45.0
# 兜底硬上限：一直有输出但慢到离谱（坏盘重试、SMART 告警）也给它掐了。
DEFAULT_HARD_SECONDS = 30 * 60.0
# 重任务启动前至少保留的可用内存；低于它就等一会儿，不让编码和 OCR 一起挤爆。
MEMORY_ADMIT_GB = 0.7


def _env_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(low, min(high, int(raw)))
    except ValueError:
        return default


# 硬件编码器会话数：消费级 NVENC 常见 2~3 路，默认留 2 路，可用环境变量覆盖。
GPU_SESSIONS = _env_int("SENTINEL_GPU_SESSIONS", 2, 1, 4)
# 排队优先级：数字越小越优先；低优先级等久了会逐级提升，避免饿死。
KIND_PRIORITY = {"encode": 1, "extract": 1, "gpu": 1, "heavy": 1,
                 "scan": 2, "prefetch": 3, "probe": 4}
PRIORITY_FOREGROUND = 0
PRIORITY_AGING_SECONDS = 30.0


class _Waiter:
    __slots__ = ("priority", "seq", "kind", "foreground", "event",
                 "admitted", "cancelled", "enqueued")

    def __init__(self, priority: int, seq: int, kind: str, foreground: bool) -> None:
        self.priority = priority
        self.seq = seq
        self.kind = kind
        self.foreground = foreground
        self.event = threading.Event()
        self.admitted = False
        self.cancelled = False
        self.enqueued = time.monotonic()

_LIVE: dict[int, tuple[str, float, bool]] = {}   # pid → (标签, 启动时间, 随输出取消)
_LIVE_LOCK = threading.Lock()
_PAUSED = threading.Event()
_PAUSE_LOCK = threading.Lock()
_SUSPENDED: set[int] = set()
_THREAD_BUDGET = threading.local()


class _Gate:
    """媒体计算预算：总进程数 + 前台预留 + 轻任务分池。

    总预算来自策略额度。预览/定位期间预留 1 个槽给前台；前台请求计入总数，
    因此不会再出现「后台满额时前台再额外加 1」的超发。额度为 1 的低配机保留
    「前台 +1」例外（前台进程已纳入同一 CPU 作业对象，不会无限叠加）。
    扫描、探测属于轻任务，各有独立上限，避免重编码把槽位全占满。
    """

    LIGHT_KINDS = ("scan", "probe")
    PROBE_CAP = 1

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._limit = 4
        self._active = 0
        self._foreground = 0
        self._reserve = 0                        # 预览期间给前台预留 1 个槽
        self._kinds: dict[str, int] = {}         # 后台租约按类型计数
        self._waiters: list[_Waiter] = []        # 排队中的请求，按优先级 + 序号调度
        self._next_seq = 0
        self._wait_samples: deque[float] = deque(maxlen=200)
        self._job_limit: int | None = None       # 当前批次的作业额度，只压重任务
        self._policy_limit: int | None = None
        self._adaptive_heavy_limit: int | None = None
        self._adaptive_light_limit: int | None = None
        self._gpu_sessions = GPU_SESSIONS         # 硬件编码并发；按设备在运行时调整
        self._probe_cap = self.PROBE_CAP
        self.peak = 0                            # 观测用：跑到过的最大并发（含前台）

    def set_limit(self, n: int) -> None:
        n = max(1, int(n))
        with self._condition:
            if n == self._limit:
                return
            self._limit = n
            self._dispatch_locked()

    @property
    def limit(self) -> int:
        with self._condition:
            return self._limit

    def set_policy_limit(self, n: int | None) -> None:
        with self._condition:
            if n != self._policy_limit:
                self._policy_limit = n
                self._dispatch_locked()

    def set_job_limit(self, n: int | None) -> None:
        """当前批次的作业额度，只压重任务，不改全局策略。

        worker 以前直接 set_limit() 改全局，扫描和代理也会跟着被压；
        拆开后，动态降载只影响切段/抽帧/合并，扫描与探测仍按策略额度走。
        """
        value = None if n is None else max(1, int(n))
        with self._condition:
            if value != self._job_limit:
                self._job_limit = value
                self._dispatch_locked()

    def set_gpu_sessions(self, n: int) -> None:
        """按硬件编码器/显卡类型调整 GPU 并发；排队中的 GPU 请求要重新调度。"""
        value = max(1, min(4, int(n)))
        with self._condition:
            if value != self._gpu_sessions:
                self._gpu_sessions = value
                self._dispatch_locked()

    def set_adaptive_limits(self, heavy: int | None, light: int | None) -> None:
        """运行期浮动额度；只收缩准入，不终止已在运行的进程。"""
        heavy_value = None if heavy is None else max(1, min(4, int(heavy)))
        light_value = None if light is None else max(1, min(4, int(light)))
        with self._condition:
            if (heavy_value != self._adaptive_heavy_limit
                    or light_value != self._adaptive_light_limit):
                self._adaptive_heavy_limit = heavy_value
                self._adaptive_light_limit = light_value
                self._dispatch_locked()

    def set_probe_cap(self, n: int) -> None:
        """轻量探测并发；合并前可临时放宽，编码阶段恢复保守值。"""
        value = max(1, min(16, int(n)))
        with self._condition:
            if value != self._probe_cap:
                self._probe_cap = value
                self._dispatch_locked()

    @property
    def gpu_sessions(self) -> int:
        with self._condition:
            return self._gpu_sessions

    @property
    def job_limit(self) -> int | None:
        with self._condition:
            return self._job_limit

    @property
    def heavy_capacity(self) -> int:
        """重任务当前可用额度（已扣前台预留和作业额度）。"""
        with self._condition:
            return self._heavy_capacity()

    def _heavy_capacity(self) -> int:
        cap = self._background_cap()
        if self._job_limit:
            cap = min(cap, self._job_limit)
        if self._adaptive_heavy_limit:
            cap = min(cap, self._adaptive_heavy_limit)
        return cap

    def set_foreground_reserve(self, reserved: bool) -> None:
        """预览期间给前台留 1 个槽；停止预览后回收成后台额度。"""
        with self._condition:
            value = 1 if reserved else 0
            if value != self._reserve:
                self._reserve = value
                self._dispatch_locked()

    @property
    def effective_limit(self) -> int:
        with self._condition:
            return self._effective_limit()

    def _effective_limit(self) -> int:
        return min(self._limit, self._policy_limit or self._limit)

    def _background_cap(self) -> int:
        """后台可用额度：总预算扣掉前台预留，至少留 1 路。"""
        return max(1, self._effective_limit() - self._reserve)

    def _kind_cap(self, kind: str, cap: int) -> int:
        if kind == "probe":
            return min(self._probe_cap, cap)
        # 扫描是主业务，允许用满后台额度；它仍按“轻任务”优先级排队，
        # 重编码排队时会让出 1 个槽，但不再固定只给一半（8 核上会退化成 1 路）。
        return cap

    def _take(self, kind: str) -> None:
        self._active += 1
        self._kinds[kind] = self._kinds.get(kind, 0) + 1
        self.peak = max(self.peak, self._active + self._foreground)

    @staticmethod
    def _priority_for(kind: str, foreground: bool) -> int:
        return PRIORITY_FOREGROUND if foreground else KIND_PRIORITY.get(kind, 1)

    @staticmethod
    def _effective_priority(waiter: _Waiter, now: float) -> int:
        if waiter.foreground:
            return PRIORITY_FOREGROUND
        # 等得越久优先级越高；最多提到和重任务同级，不抢前台。
        boost = int(max(0.0, now - waiter.enqueued) // PRIORITY_AGING_SECONDS)
        return max(1, waiter.priority - boost)

    def _light_waiting_locked(self) -> bool:
        return any(not w.cancelled and not w.foreground and w.kind in self.LIGHT_KINDS
                   for w in self._waiters)

    def _admissible_locked(self, waiter: _Waiter) -> bool:
        limit = self._effective_limit()
        if waiter.foreground:
            return self._foreground == 0 and (
                self._active + self._foreground < limit or limit <= 1)
        cap = self._background_cap()
        if waiter.kind in self.LIGHT_KINDS:
            light_cap = (min(cap, self._adaptive_light_limit)
                         if self._adaptive_light_limit else cap)
            return (self._active < light_cap
                    and self._kinds.get(waiter.kind, 0)
                    < self._kind_cap(waiter.kind, light_cap))
        if waiter.kind == "gpu" and self._kinds.get("gpu", 0) >= self._gpu_sessions:
            return False
        heavy_cap = self._heavy_capacity()
        if self._light_waiting_locked():
            heavy_cap = max(1, heavy_cap - 1)
        return self._active < heavy_cap

    def _dispatch_locked(self) -> None:
        """按优先级 + 先来后到挑下一个能放行的请求。"""
        while True:
            now = time.monotonic()
            best: _Waiter | None = None
            best_key: tuple[int, int] | None = None
            for waiter in self._waiters:
                if waiter.admitted or waiter.cancelled:
                    continue
                if not self._admissible_locked(waiter):
                    continue
                key = (self._effective_priority(waiter, now), waiter.seq)
                if best_key is None or key < best_key:
                    best, best_key = waiter, key
            if best is None:
                return
            self._admit_locked(best)

    def _admit_locked(self, waiter: _Waiter) -> None:
        waiter.admitted = True
        if waiter.foreground:
            self._foreground += 1
            self.peak = max(self.peak, self._active + self._foreground)
        else:
            self._take(waiter.kind)
        self._wait_samples.append(max(0.0, time.monotonic() - waiter.enqueued))
        try:
            self._waiters.remove(waiter)
        except ValueError:
            pass
        waiter.event.set()

    def _release_locked(self, *, foreground: bool, kind: str) -> None:
        if foreground:
            if not self._foreground:
                raise RuntimeError("没有运行中的前台进程")
            self._foreground -= 1
        else:
            if not self._active:
                raise RuntimeError("没有运行中的后台进程")
            self._active -= 1
            left = self._kinds.get(kind, 0) - 1
            if left > 0:
                self._kinds[kind] = left
            else:
                self._kinds.pop(kind, None)

    def acquire(self, cancel=None, *, foreground: bool = False,
                kind: str = "heavy") -> bool:
        """拿一个槽位。给了 cancel 就边排队边看取消 —— 用户点停的时候
        不能让线程卡在排队上等前面那些 ffmpeg 跑完。

        排队按优先级（前台 > 输出 > 扫描 > 探测）和先来后到调度；低优先级
        等满 30 秒提升一级，避免长编码一直占着位置把扫描饿死。
        """
        if cancel is not None and cancel.is_set():
            return False
        with self._condition:
            self._next_seq += 1
            waiter = _Waiter(self._priority_for(kind, foreground),
                             self._next_seq, kind, foreground)
            self._waiters.append(waiter)
            self._dispatch_locked()
        while True:
            if waiter.event.wait(timeout=0.2):
                break
            if cancel is not None and cancel.is_set():
                with self._condition:
                    waiter.cancelled = True
                    try:
                        self._waiters.remove(waiter)
                    except ValueError:
                        pass
                    if waiter.admitted:
                        self._release_locked(foreground=foreground, kind=kind)
                    self._dispatch_locked()
                return False
        with self._condition:
            if cancel is not None and cancel.is_set():
                self._release_locked(foreground=foreground, kind=kind)
                self._dispatch_locked()
                return False
        return True

    def release(self, *, foreground: bool = False, kind: str = "heavy") -> None:
        with self._condition:
            self._release_locked(foreground=foreground, kind=kind)
            self._dispatch_locked()

    def stats(self) -> dict:
        """当前额度占用，供界面和日志展示。"""
        with self._condition:
            samples = sorted(self._wait_samples)
            if samples:
                index = min(len(samples) - 1, int(round(0.95 * (len(samples) - 1))))
                wait_p95 = samples[index]
                wait_max = samples[-1]
            else:
                wait_p95 = wait_max = 0.0
            waiting = [w for w in self._waiters if not w.admitted and not w.cancelled]
            return {"limit": self._effective_limit(), "background_cap": self._background_cap(),
                    "heavy_cap": self._heavy_capacity(), "job_limit": self._job_limit,
                    "active": self._active, "foreground": self._foreground,
                    "reserve": self._reserve, "kinds": dict(self._kinds),
                    "waiting": len(waiting),
                    "waiting_light": sum(1 for w in waiting if w.kind in self.LIGHT_KINDS),
                    "wait_p95": round(wait_p95, 2), "wait_max": round(wait_max, 2),
                    "peak": self.peak}

    class _Ctx:
        def __init__(self, gate: "_Gate", kind: str) -> None:
            self._g = gate
            self._kind = kind

        def __enter__(self) -> None:
            if not self._g.acquire(kind=self._kind):
                raise InterruptedError("媒体操作已取消")

        def __exit__(self, *exc) -> None:
            self._g.release(kind=self._kind)

    def slot(self, kind: str = "heavy") -> "_Gate._Ctx":
        return _Gate._Ctx(self, kind)


GATE = _Gate()


# ---------------------------------------------------------------- 按卷 IO 配额
_VOLUME_LOCK = threading.Lock()
_VOLUME_CAPS: dict[str, int] = {}


def _volume_root(path: str) -> str:
    drive, _tail = os.path.splitdrive(os.path.abspath(path))
    if not drive:
        return ""
    return drive.rstrip("\\/") + "\\"


def _volume_key(path: str) -> str:
    drive, _tail = os.path.splitdrive(os.path.abspath(path))
    return drive.upper()


_VOLUME_KIND_CACHE: dict[str, str] = {}
_VOLUME_CAP_BY_KIND = {
    "nvme": 4, "sata_ssd": 3, "hdd": 1,
    "usb": 1, "network": 2, "unknown": 2,
}


def disk_kind(path: str) -> str:
    """返回 nvme / sata_ssd / hdd / usb / network / unknown，供并发分档。"""
    if os.name != "nt" or not path:
        return "unknown"
    key = _volume_key(path)
    if not key:
        return "unknown"
    with _VOLUME_LOCK:
        cached = _VOLUME_KIND_CACHE.get(key)
    if cached:
        return cached
    kind = "unknown"
    try:
        k32 = ctypes.windll.kernel32
        drive_type = int(k32.GetDriveTypeW(ctypes.c_wchar_p(_volume_root(path))))
        if drive_type == 4:
            kind = "network"
        elif drive_type == 2:
            kind = "usb"
        elif drive_type == 3:
            bus = _storage_bus_type(_volume_root(path))
            if bus == 17:                     # BusTypeNvme
                kind = "nvme"
            elif bus in (7, 12, 13):          # USB / SD / MMC
                kind = "usb"
            else:
                slow = disk_is_slow(path)
                if slow is not None:
                    kind = "hdd" if slow else "sata_ssd"
    except Exception:  # noqa: BLE001
        kind = "unknown"
    with _VOLUME_LOCK:
        _VOLUME_KIND_CACHE[key] = kind
    return kind


_THROUGHPUT_CAP = ((180.0, 4), (70.0, 3), (30.0, 2))    # 顺序读 MB/s 下限 → 并发路数
_THROUGHPUT_SAMPLE = 8 * 1024 * 1024                    # 每次最多读 8MB
_THROUGHPUT_BUDGET = 1.0                                # 单个采样最多 1 秒
_THROUGHPUT_CACHE_MAX = 800.0                           # 超过这个数多半命中系统缓存
_SLOW_DISK_MBPS = 70.0                                  # 低于这个吞吐按慢盘处理
_THROUGHPUT_CACHE: dict[str, float] = {}


def _throughput_probe_file(path: str) -> str:
    """找一个能代表该卷的真实文件来测读速：优先传入的文件。"""
    try:
        if os.path.isfile(path):
            return path
        folder = path if os.path.isdir(path) else os.path.dirname(path)
        if not folder or not os.path.isdir(folder):
            folder = _volume_root(path)
        if not folder or not os.path.isdir(folder):
            return ""
        best, best_size = "", 0
        with os.scandir(folder) as entries:
            for entry in entries:
                if not entry.is_file(follow_symlinks=False):
                    continue
                size = entry.stat(follow_symlinks=False).st_size
                if size > best_size:
                    best, best_size = entry.path, size
        return best if best_size >= (1 << 20) else ""
    except OSError:
        return ""


def _win_unbuffered_mbps(path: str) -> float:
    """Windows 下绕过系统缓存直接读盘，避免刚读过的文件测出上千 MB/s。"""
    if os.name != "nt":
        return 0.0
    try:
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel32.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                           wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        seek_ex = kernel32.SetFilePointerEx
        seek_ex.argtypes = [wintypes.HANDLE, ctypes.c_longlong,
                            ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD]
        seek_ex.restype = wintypes.BOOL
        read_file = kernel32.ReadFile
        read_file.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                              ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        read_file.restype = wintypes.BOOL
        close = kernel32.CloseHandle
        size = os.path.getsize(path)
        align = 4096
        want = min(_THROUGHPUT_SAMPLE, size) & ~(align - 1)
        if want < (1 << 20):
            return 0.0
        handle = create(path, 0x80000000, 0x1, None, 3,
                        0x20000000 | 0x08000000, None)      # NO_BUFFERING | SEQUENTIAL
        if not handle or handle == wintypes.HANDLE(-1).value:
            return 0.0
        try:
            start = (size - want) & ~(align - 1)
            if not seek_ex(handle, start, None, 0):
                return 0.0
            buffer = ctypes.create_string_buffer(want + align)
            address = ctypes.addressof(buffer)
            base = address + (align - address % align) % align
            block = 1 << 20
            read = wintypes.DWORD(0)
            started = time.perf_counter()
            deadline = started + _THROUGHPUT_BUDGET
            total = 0
            while total < want and time.perf_counter() < deadline:
                each = min(block, want - total)
                if not read_file(handle, ctypes.c_void_p(base), each,
                                 ctypes.byref(read), None):
                    break
                if read.value <= 0:
                    break
                total += int(read.value)
            elapsed = time.perf_counter() - started
            if total <= 0 or elapsed <= 0:
                return 0.0
            return total / elapsed / (1024 * 1024)
        finally:
            close(handle)
    except (OSError, AttributeError, ValueError):
        return 0.0


def _timed_read_mbps(path: str) -> float:
    """顺序读一段算 MB/s；带时间预算，读不满也按实际读到量折算。"""
    direct = _win_unbuffered_mbps(path)
    if direct > 0:
        return direct
    try:
        size = os.path.getsize(path)
    except OSError:
        return 0.0
    if size < (1 << 20):
        return 0.0
    want = min(_THROUGHPUT_SAMPLE, max(1 << 20, size - (1 << 20)))
    chunk = 1 << 20
    best = 0.0
    for offset in (max(0, size - want - chunk), max(0, size // 2)):
        try:
            with open(path, "rb") as handle:
                handle.seek(offset)
                started = time.perf_counter()
                deadline = started + _THROUGHPUT_BUDGET
                read_bytes = 0
                while read_bytes < want and time.perf_counter() < deadline:
                    data = handle.read(min(chunk, want - read_bytes))
                    if not data:
                        break
                    read_bytes += len(data)
                elapsed = time.perf_counter() - started
        except OSError:
            continue
        if elapsed > 0.0 and read_bytes:
            best = max(best, read_bytes / elapsed / (1024 * 1024))
    return best


def measure_volume_mbps(path: str) -> float:
    """实测该卷的顺序读吞吐（MB/s），每个卷只测一次；测不出返回 0。"""
    key = _volume_key(path)
    if not key:
        return 0.0
    with _VOLUME_LOCK:
        cached = _THROUGHPUT_CACHE.get(key)
    if cached is not None:
        return cached
    sample = _throughput_probe_file(path)
    mbps = _timed_read_mbps(sample) if sample else 0.0
    with _VOLUME_LOCK:
        _THROUGHPUT_CACHE[key] = mbps
    return mbps


def cap_for_mbps(mbps: float) -> int:
    """按实测吞吐分路：≥180 → 4 路，≥70 → 3 路，≥30 → 2 路，其余 1 路。"""
    if mbps <= 0:
        return 0
    for limit, cap in _THROUGHPUT_CAP:
        if mbps >= limit:
            return cap
    return 1


def volume_cap(path: str) -> int:
    """同一卷允许几个后台媒体进程同时读写。

    先实测该卷的顺序读吞吐再分路（USB 3.0 硬盘常被盘型误判成 1 路）：
    ≥180 MB/s → 4、≥70 → 3、≥30 → 2、更慢 → 1。
    测不出或明显命中系统缓存时，退回按盘型分档（NVMe 4、SATA SSD 3、
    机械盘/USB 1、网络盘 2、无法识别 2）。前台预览不走这个配额。
    """
    key = _volume_key(path)
    if not key:
        return 1
    with _VOLUME_LOCK:
        cached = _VOLUME_CAPS.get(key)
    if cached is not None:
        return cached
    mbps = measure_volume_mbps(path)
    cap = 0 if mbps >= _THROUGHPUT_CACHE_MAX else cap_for_mbps(mbps)
    if not cap:
        cap = _VOLUME_CAP_BY_KIND.get(disk_kind(path), 2)
    with _VOLUME_LOCK:
        _VOLUME_CAPS[key] = cap
    return cap


def clear_volume_throughput_cache(paths=()) -> None:
    """清除卷吞吐缓存；空闲阶段重新测盘，避免忙时低值永久生效。"""
    keys = {_volume_key(path) for path in (paths or ()) if path}
    keys.discard("")
    with _VOLUME_LOCK:
        if not keys:
            _THROUGHPUT_CACHE.clear()
            _VOLUME_CAPS.clear()
            _DISK_SLOW_CACHE.clear()
            return
        for key in keys:
            _THROUGHPUT_CACHE.pop(key, None)
            _VOLUME_CAPS.pop(key, None)
            _DISK_SLOW_CACHE.pop(key, None)


def _disk_key(path: str) -> str:
    """本地同盘分区共享配额，网络盘或设备查询失败时回退到卷。"""
    key = _volume_key(path)
    if os.name != "nt" or len(key) != 2:
        return key
    root = _drive_root(path).upper()
    _storage_bus_type(root)
    with _SYSTEM_INFO_LOCK:
        return _DISK_IDS.get(root, key)


class _VolumeBudget:
    """一次拿齐所有相关磁盘的额度，等待期间不占有其他磁盘。"""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._counts: dict[str, int] = {}

    def acquire(self, paths, cancel=None, cap_override: int | None = None) -> list[str] | None:
        entries: dict[str, int] = {}
        for path in paths:
            if not path:
                continue
            key = _disk_key(path)
            if key:
                cap = volume_cap(path)
                if cap_override is not None:
                    cap = max(cap, max(1, min(4, int(cap_override))))
                entries[key] = min(entries.get(key, cap), cap)
        with self._condition:
            while any(self._counts.get(k, 0) >= cap for k, cap in entries.items()):
                if cancel is not None and cancel.is_set():
                    return None
                self._condition.wait(timeout=0.2)
            if cancel is not None and cancel.is_set():
                return None
            for key in entries:
                self._counts[key] = self._counts.get(key, 0) + 1
        return sorted(entries)

    def _release_locked(self, keys: list[str]) -> None:
        for key in keys:
            left = self._counts.get(key, 0) - 1
            if left > 0:
                self._counts[key] = left
            else:
                self._counts.pop(key, None)
        if keys:
            self._condition.notify_all()

    def release(self, keys: list[str]) -> None:
        if not keys:
            return
        with self._condition:
            self._release_locked(keys)


_VOLUMES = _VolumeBudget()


def acquire_volumes(paths, cancel=None, cap_override: int | None = None) -> list[str] | None:
    return _VOLUMES.acquire(paths, cancel, cap_override)


def release_volumes(keys: list[str]) -> None:
    _VOLUMES.release(keys)


def wait_for_memory(*, minimum_gb: float = MEMORY_ADMIT_GB, timeout: float = 30.0,
                    cancel=None) -> bool:
    """重任务启动前的内存准入：低于阈值先等，超时仍放行，避免排队卡死。"""
    if minimum_gb <= 0:
        return True
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        available = available_memory_gb()
        if available <= 0 or available >= minimum_gb:
            return True
        if cancel is not None and cancel.is_set():
            return False
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.5)


class _WindowsCpuBudget:
    """同一程序的后台媒体子进程共享一个 Windows CPU 硬上限。

    作业对象用 Global 命名：同机多个 Portable 实例（不同用户会话）也能共享
    同一份额度，而不是各自 80% 叠加。没有创建全局对象的权限时退回匿名作业，
    行为与原来一致。
    """

    _JOB_NAME = r"Global\SentinelSegmentFrames_Media"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rate = 8000
        self._job = None
        self._available = os.name == "nt"

    def _apply(self) -> bool:
        # JobObjectCpuRateControlInformation；启用硬上限，单位为万分之一。
        info = (ctypes.c_uint32 * 2)(0x01 | 0x04, self._rate)
        return bool(self._kernel.SetInformationJobObject(
            self._job, 15, ctypes.byref(info), ctypes.sizeof(info)))

    def set_percent(self, value: int) -> None:
        with self._lock:
            rate = value * 100
            if rate == self._rate:
                return
            self._rate = rate
            if self._job:
                self._apply()

    def add(self, process_handle: int | None) -> None:
        if not process_handle or not self._available:
            return
        with self._lock:
            if not self._available:
                return
            if self._job is None:
                self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                self._kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
                self._kernel.CreateJobObjectW.restype = ctypes.c_void_p
                self._kernel.OpenJobObjectW.argtypes = [
                    ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
                self._kernel.OpenJobObjectW.restype = ctypes.c_void_p
                self._kernel.SetInformationJobObject.argtypes = [
                    ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
                self._kernel.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                self._kernel.CloseHandle.argtypes = [ctypes.c_void_p]
                created = False
                job = self._kernel.CreateJobObjectW(None, self._JOB_NAME)
                if job:
                    created = True
                elif ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
                    job = self._kernel.OpenJobObjectW(0x0007, False, self._JOB_NAME)
                if not job:
                    # 没有全局对象权限：退回进程内匿名作业，行为与旧版一致。
                    job = self._kernel.CreateJobObjectW(None, None)
                    created = bool(job)
                self._job = job
                if not self._job or (created and not self._apply()):
                    if self._job:
                        self._kernel.CloseHandle(self._job)
                        self._job = None
                    self._available = False
                    return
            # 已退出的短命探测进程和禁止嵌套作业的主机均依靠共享槽位降载。
            self._kernel.AssignProcessToJobObject(self._job, process_handle)


_CPU_BUDGET = _WindowsCpuBudget()


def compute_slots(*, cores: int | None = None, encoder: str = "cpu",
                  gpu_sessions: int = 0, io_bound: bool = False) -> int:
    """按互斥阶段计算媒体并发目标。

    合并、扫描、分段抽帧不会同时运行，每个阶段都可以独占机器预算。
    8 核及以上直接给 4 路；CPU 编码时由每路编码线程再均分核数。
    实际 GPU 会话不足时仍由 GATE 的 GPU 会话限制兜底。
    """
    cores = cores or os.cpu_count() or 4
    if cores >= 8:
        target = 4
    elif cores >= 6:
        target = 3
    elif cores >= 4:
        target = 2
    else:
        target = 1
    if io_bound or encoder == "cpu":
        return target
    sessions = max(1, min(4, int(gpu_sessions or GPU_SESSIONS)))
    return max(1, min(target, sessions + (1 if cores >= 8 else 0)))


def set_resource_policy(*, preview: bool, constrained: bool, cpu: int | None = None,
                        reserve: bool | None = None, encoder: str = "cpu",
                        gpu_sessions: int = 0, io_bound: bool = False,
                        slots: int | None = None) -> None:
    """空闲给系统留 20%，预览/交互时留 30%，后台并发按编码方式分配。

    reserve 只在真正需要前台媒体槽位时（拖动/逐帧/探测）为 True；
    单纯播放预览由 Qt 解码，不占后台额度。
    constrained 只用于内存告急等紧急降载，不再因为"自动判定低配"就把并发锁成 1。
    """
    cpu = cpu or os.cpu_count() or 4
    percent = 70 if preview else 80
    target = 1 if constrained else (
        max(1, int(slots)) if slots is not None else compute_slots(
            cores=cpu, encoder=encoder, gpu_sessions=gpu_sessions,
            io_bound=io_bound))
    GATE.set_policy_limit(target)
    GATE.set_foreground_reserve(preview if reserve is None else reserve)
    _CPU_BUDGET.set_percent(percent)


def attach_media_process(proc) -> None:
    """把本程序创建的所有媒体子进程纳入限额，前台预览与探测也不例外。"""
    if os.name == "nt":
        _CPU_BUDGET.add(getattr(proc, "_handle", None))


def auto_limit(cpu: int | None = None, io_bound: bool = True) -> int:
    """兼容旧调用：按机器核数返回 1～4 路目标。"""
    cpu = cpu or (os.cpu_count() or 4)
    return compute_slots(cores=cpu, io_bound=io_bound)


def encode_threads(cpu: int | None = None) -> int:
    """重编码线程上限：低配机留出核心给界面和磁盘响应，0 表示交给 x264 自动。"""
    env = os.environ.get("SENTINEL_X264_THREADS", "").strip()
    cpu = cpu or (os.cpu_count() or 4)
    if env.isdigit():
        value = min(64, int(env))
    elif cpu <= 2:
        value = 1
    elif cpu <= 4:
        value = 3
    elif cpu <= 8:
        value = 4
    else:
        value = 0
    cap = getattr(_THREAD_BUDGET, "cap", None)
    if cap and value:
        return max(1, min(value, cap))
    return cap or value


def set_encode_thread_cap(value: int | None) -> None:
    """运行中降载：限制后续 x264 进程线程数，None 恢复自动策略。"""
    _THREAD_BUDGET.cap = None if value is None else max(1, min(64, int(value)))


_SYSTEM_INFO_LOCK = threading.Lock()
_TOTAL_MEMORY_GB = 0.0
_DISK_SLOW_CACHE: dict[str, bool | None] = {}
_DISK_BUS_CACHE: dict[str, int | None] = {}
_DISK_IDS: dict[str, str] = {}


def total_memory_gb() -> float:
    """系统物理内存总量；读取失败返回 0，不因探测失败误判低配。"""
    global _TOTAL_MEMORY_GB
    with _SYSTEM_INFO_LOCK:
        if _TOTAL_MEMORY_GB > 0:
            return _TOTAL_MEMORY_GB
    value = 0.0
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        try:
            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                value = status.ullTotalPhys / (1024 ** 3)
        except Exception:  # noqa: BLE001
            value = 0.0
    with _SYSTEM_INFO_LOCK:
        _TOTAL_MEMORY_GB = value
    return value


def available_memory_gb() -> float:
    if os.name != "nt":
        return 0.0

    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    try:
        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.ullAvailPhys / (1024 ** 3)
    except Exception:  # noqa: BLE001
        pass
    return 0.0

def _drive_root(path: str) -> str:
    drive, _tail = os.path.splitdrive(os.path.abspath(path or "."))
    if not drive:
        return ""
    return drive.rstrip("\\/") + "\\"


def _storage_bus_type(root: str) -> int | None:
    """查询卷所在磁盘的总线类型；USB/SD 卡即使显示为固定盘也要按慢盘处理。"""
    if os.name != "nt" or not root:
        return None
    root = _drive_root(root)
    if not root:
        return None
    with _SYSTEM_INFO_LOCK:
        if root in _DISK_BUS_CACHE:
            return _DISK_BUS_CACHE[root]
    bus = None
    try:
        k32 = ctypes.windll.kernel32
        class StorageQuery(ctypes.Structure):
            _fields_ = [("PropertyId", ctypes.c_ulong),
                        ("QueryType", ctypes.c_ulong),
                        ("AdditionalParameters", ctypes.c_ubyte * 1)]

        create_file = k32.CreateFileW
        create_file.restype = ctypes.c_void_p
        create_file.argtypes = [
            ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]
        close_handle = k32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        device_io = k32.DeviceIoControl
        device_io.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
            ctypes.c_void_p]
        device = root.replace("\\", "")
        handle = create_file(
            ctypes.c_wchar_p(f"\\\\.\\{device}"), 0, 7, None, 3, 0, None)
        invalid = ctypes.c_void_p(-1).value
        if handle not in (None, invalid):
            try:
                query = StorageQuery()
                query.PropertyId = 0       # StorageDeviceProperty
                query.QueryType = 0
                buffer = ctypes.create_string_buffer(1024)
                returned = ctypes.c_ulong(0)
                # IOCTL_STORAGE_GET_DEVICE_NUMBER，仅查询设备号，不读取磁盘内容。
                identity = (ctypes.c_ulong * 3)()
                if (device_io(handle, 0x002D1080, None, 0, ctypes.byref(identity),
                              ctypes.sizeof(identity), ctypes.byref(returned), None)
                        and returned.value >= 12 and identity[0] == 7
                        and identity[1] != 0xFFFFFFFF):
                    with _SYSTEM_INFO_LOCK:
                        _DISK_IDS[root.upper()] = f"disk:{identity[1]}"
                ok = device_io(
                    handle, 0x002D1400, ctypes.byref(query),
                    ctypes.sizeof(query), ctypes.cast(buffer, ctypes.c_void_p),
                    ctypes.sizeof(buffer), ctypes.byref(returned), None)
                if ok and returned.value >= 32:
                    # STORAGE_DEVICE_DESCRIPTOR: BusType 在偏移 28。
                    bus = ctypes.c_int.from_buffer(buffer, 28).value
            finally:
                close_handle(handle)
    except Exception:  # noqa: BLE001
        bus = None
    with _SYSTEM_INFO_LOCK:
        _DISK_BUS_CACHE[root] = bus
    return bus


def _slow_by_disk_type(root: str) -> bool | None:
    """按盘型和总线判慢盘；后面作为测不出吞吐时的回退。"""
    slow = None
    try:
        k32 = ctypes.windll.kernel32
        drive_type = int(k32.GetDriveTypeW(ctypes.c_wchar_p(root)))
        if drive_type in (1, 2, 4):          # 无根目录 / 可移动 / 网络
            slow = True
        elif drive_type == 3:
            class StoragePropertyQuery(ctypes.Structure):
                _fields_ = [
                    ("PropertyId", ctypes.c_int),
                    ("QueryType", ctypes.c_int),
                    ("AdditionalParameters", ctypes.c_ubyte * 1),
                ]

            class SeekPenaltyDescriptor(ctypes.Structure):
                _fields_ = [
                    ("Version", ctypes.c_ulong),
                    ("Size", ctypes.c_ulong),
                    ("IncursSeekPenalty", ctypes.c_bool),
                ]

            device = root.replace("\\", "")       # E:\ -> \\.\E:
            create_file = k32.CreateFileW
            create_file.restype = ctypes.c_void_p
            create_file.argtypes = [
                ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                ctypes.c_void_p,
            ]
            close_handle = k32.CloseHandle
            close_handle.argtypes = [ctypes.c_void_p]
            device_io = k32.DeviceIoControl
            device_io.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
                ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
            ]
            handle = create_file(
                ctypes.c_wchar_p(f"\\\\.\\{device}"), 0, 7, None, 3, 0, None)
            invalid = ctypes.c_void_p(-1).value
            if handle not in (None, invalid):
                try:
                    query = StoragePropertyQuery()
                    query.PropertyId = 7          # StorageDeviceSeekPenaltyProperty
                    query.QueryType = 0
                    answer = SeekPenaltyDescriptor()
                    returned = ctypes.c_ulong(0)
                    ok = device_io(
                        handle, 0x002D1400,
                        ctypes.byref(query), ctypes.sizeof(query),
                        ctypes.byref(answer), ctypes.sizeof(answer),
                        ctypes.byref(returned), None)
                    if ok:
                        slow = bool(answer.IncursSeekPenalty)
                finally:
                    close_handle(handle)
    except Exception:  # noqa: BLE001
        slow = None
    if slow is not True:
        bus = _storage_bus_type(root)
        if bus in (7, 12, 13):              # USB / SD / MMC，即便报告为固定盘
            slow = True
    return slow


def disk_is_slow(path: str, *, unknown_is_slow: bool = False) -> bool:
    """识别慢盘：先看实测顺序读吞吐，测不出才退回盘型/总线判定。

    USB 3.0 硬盘实测能跑 200MB/s 以上，不该按"USB = 慢盘"把线程和缓存压到低配。
    实测低于 70MB/s 才视为慢盘；卷配额本身负责 1～4 路分档。
    需要保守判断时，把未能识别的磁盘视作慢盘。
    """
    if os.name != "nt" or not path:
        return unknown_is_slow
    root = _drive_root(path)
    if not root:
        return unknown_is_slow
    with _SYSTEM_INFO_LOCK:
        if root in _DISK_SLOW_CACHE:
            cached = _DISK_SLOW_CACHE[root]
            return unknown_is_slow if cached is None else cached
    mbps = measure_volume_mbps(path)
    if 0 < mbps < _THROUGHPUT_CACHE_MAX:
        slow = mbps < _SLOW_DISK_MBPS
    else:
        slow = _slow_by_disk_type(root)
    with _SYSTEM_INFO_LOCK:
        _DISK_SLOW_CACHE[root] = slow
    return unknown_is_slow if slow is None else slow


def resolve_low_spec(mode: str = "auto", cpu: int | None = None,
                     memory_gb: float | None = None,
                     disk_slow: bool | None = None,
                     disk_paths: list[str] | tuple[str, ...] | None = None) -> bool:
    """自动按 CPU、内存和磁盘类型判定；自定义模式不强制低配。

    低配现在只影响预览降载和缓存上限，不再锁并发；
    「自定义」完全按用户设置跑，判定结果只用于统计。
    """
    if mode == "custom":
        return False
    if mode == "low":
        return True
    if mode == "standard":
        return False
    cpu = cpu or (os.cpu_count() or 4)
    memory_gb = total_memory_gb() if memory_gb is None else float(memory_gb)
    if disk_slow is None:
        disk_slow = any(disk_is_slow(path) for path in (disk_paths or ()) if path)
    return (cpu <= 4
            or (0 < memory_gb <= 8.5)
            or bool(disk_slow))


def set_limit(n: int) -> None:
    GATE.set_limit(n)


def limit() -> int:
    return GATE.limit


# ---------------------------------------------------------------- 子进程登记
def register(pid: int, tag: str = "", *, cancel_with_output: bool = True) -> None:
    with _LIVE_LOCK:
        _LIVE[pid] = (tag or "ffmpeg", time.time(), cancel_with_output)
    if _PAUSED.is_set() and cancel_with_output:
        _suspend_pid(pid)


def unregister(pid: int) -> None:
    with _LIVE_LOCK:
        _LIVE.pop(pid, None)
    with _PAUSE_LOCK:
        _SUSPENDED.discard(pid)


def live_pids() -> list[tuple[int, str, float]]:
    """还活着的子进程（pid, 标签, 跑了多久秒）。"""
    now = time.time()
    with _LIVE_LOCK:
        return [(pid, tag, now - t0) for pid, (tag, t0, _) in _LIVE.items()]


def _kill_pid(pid: int) -> None:
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
        if handle:
            try:
                kernel.TerminateProcess(handle, 1)
            finally:
                kernel.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def _set_process_suspended(pid: int, suspended: bool) -> bool:
    """暂停或恢复一个仍在运行的子进程。"""
    if os.name != "nt":
        try:
            os.kill(pid, signal.SIGSTOP if suspended else signal.SIGCONT)
            return True
        except OSError:
            return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    ntdll = ctypes.WinDLL("ntdll")
    fn = ntdll.NtSuspendProcess if suspended else ntdll.NtResumeProcess
    fn.argtypes = [ctypes.c_void_p]
    fn.restype = ctypes.c_long
    handle = kernel.OpenProcess(0x0800, False, pid)  # PROCESS_SUSPEND_RESUME
    if not handle:
        return False
    try:
        return fn(handle) == 0
    finally:
        kernel.CloseHandle(handle)


def _suspend_pid(pid: int) -> bool:
    with _PAUSE_LOCK:
        if pid in _SUSPENDED:
            return False
        if not _set_process_suspended(pid, True):
            return False
        _SUSPENDED.add(pid)
        return True


def _resume_pid(pid: int) -> bool:
    with _PAUSE_LOCK:
        if pid not in _SUSPENDED:
            return False
        if not _set_process_suspended(pid, False):
            return False
        _SUSPENDED.discard(pid)
        return True


def suspend_pid(pid: int) -> bool:
    """挂起指定媒体进程；供单路合并动态降并发使用。"""
    return _suspend_pid(int(pid))


def resume_pid(pid: int) -> bool:
    """恢复指定媒体进程；已经在运行或已退出时返回 False。"""
    return _resume_pid(int(pid))


def pid_is_suspended(pid: int) -> bool:
    with _PAUSE_LOCK:
        return int(pid) in _SUSPENDED


def is_paused() -> bool:
    return _PAUSED.is_set()


def suspend_all(*, output_only: bool = False) -> int:
    """立即挂起当前媒体进程，保留进程现场供继续时恢复。"""
    _PAUSED.set()
    with _LIVE_LOCK:
        pids = [pid for pid, (_, _, output) in _LIVE.items() if output or not output_only]
    return sum(1 for pid in pids if _suspend_pid(pid))


def resume_all(*, output_only: bool = False) -> int:
    """恢复由 suspend_all 挂起的进程。"""
    _PAUSED.clear()
    with _PAUSE_LOCK:
        pids = list(_SUSPENDED)
    resumed = 0
    for pid in pids:
        with _LIVE_LOCK:
            output = _LIVE.get(pid, ("", 0.0, True))[2]
        if output_only and not output:
            continue
        resumed += int(_resume_pid(pid))
    return resumed


def kill_all(*, output_only: bool = False) -> int:
    """取消输出时保留独立预览与探测，退出时清理本程序的全部媒体子进程。"""
    with _LIVE_LOCK:
        pids = [pid for pid, (_, _, output) in _LIVE.items() if output or not output_only]
    for pid in pids:
        _kill_pid(pid)
        unregister(pid)
    return len(pids)


atexit.register(kill_all)


# ---------------------------------------------------------------- 卡死记录
class StallLog:
    """把卡死事件攒起来，跑完在日志里一次性摊开，便于事后定位是哪个段。"""

    def __init__(self) -> None:
        self._items: list[dict] = []
        self._lock = threading.Lock()

    def add(self, tag: str, pid: int, waited: float, killed: bool) -> None:
        with self._lock:
            self._items.append({"tag": tag, "pid": pid,
                                "waited": round(waited, 1), "killed": killed})

    def take(self) -> list[dict]:
        with self._lock:
            items, self._items = self._items, []
            return items

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


STALLS = StallLog()
