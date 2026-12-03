"""进程闸门与看门狗：管住同时跑的 ffmpeg，盯住卡死的子进程。

三件事：

    gate     全局令牌，切段与抽帧共用一套上限。以前切段自己开 N 路、抽帧再开
             4 路，两层线程池叠起来能把机械盘打满，UI 跟着一起卡。
    watchdog 子进程超过 stall_timeout 没有进度输出就判定卡死，terminate 后
             再 kill，返回专门的状态码让上层重试，而不是整个任务挂在那里。
    registry 记下所有活着的 pid，取消 / 退出时统一清理，不留孤儿进程占着
             输出文件锁。
"""
from __future__ import annotations

import atexit
import ctypes
import os
import threading
import time

# 卡死判定：这么久没有任何进度输出就动手（ffmpeg 带 -progress pipe:1 时
# 每 0.5s 必出一行，所以这个阈值足够宽松，不会误杀慢机器上的大文件 seek）。
DEFAULT_STALL_SECONDS = 45.0
# 兜底硬上限：一直有输出但慢到离谱（坏盘重试、SMART 告警）也给它掐了。
DEFAULT_HARD_SECONDS = 30 * 60.0

_LIVE: dict[int, tuple[str, float]] = {}       # pid → (任务标签, 启动时间)
_LIVE_LOCK = threading.Lock()
_THREAD_CAP: int | None = None
_THREAD_CAP_LOCK = threading.Lock()


class _Gate:
    """统计正在运行的进程，降限时只暂停新的放行。"""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._limit = 4
        self._active = 0
        self.peak = 0                           # 观测用：跑到过的最大并发

    def set_limit(self, n: int) -> None:
        n = max(1, int(n))
        with self._condition:
            if n == self._limit:
                return
            self._limit = n
            self._condition.notify_all()

    @property
    def limit(self) -> int:
        with self._condition:
            return self._limit

    def acquire(self, cancel=None) -> bool:
        """拿一个槽位。给了 cancel 就边排队边看取消 —— 用户点停的时候
        不能让线程卡在排队上等前面那些 ffmpeg 跑完。"""
        with self._condition:
            while True:
                if cancel is not None and cancel.is_set():
                    return False
                if self._active < self._limit:
                    self._active += 1
                    self.peak = max(self.peak, self._active)
                    return True
                self._condition.wait(timeout=0.2 if cancel is not None else None)

    def release(self) -> None:
        with self._condition:
            if not self._active:
                raise RuntimeError("释放进程槽位时没有运行中的进程")
            self._active -= 1
            self._condition.notify_all()

    class _Ctx:
        def __init__(self, gate: "_Gate") -> None:
            self._g = gate

        def __enter__(self) -> None:
            self._g.acquire()

        def __exit__(self, *exc) -> None:
            self._g.release()

    def slot(self) -> "_Gate._Ctx":
        return _Gate._Ctx(self)


GATE = _Gate()


def auto_limit(cpu: int | None = None, io_bound: bool = True) -> int:
    """按机器定并发：无损切段是纯 IO，抽帧是 IO + 少量解码。

    机械盘上开太多只会互相拖慢；给个 2~6 的区间，取核数的一半，
    SSD/多核机器上往上取。
    """
    cpu = cpu or (os.cpu_count() or 4)
    if io_bound:
        return max(2, min(6, cpu // 2 or 2))
    return max(1, min(4, cpu // 2 or 1))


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
    with _THREAD_CAP_LOCK:
        cap = _THREAD_CAP
    if cap and value:
        return max(1, min(value, cap))
    return cap or value


def set_encode_thread_cap(value: int | None) -> None:
    """运行中降载：限制后续 x264 进程线程数，None 恢复自动策略。"""
    global _THREAD_CAP
    with _THREAD_CAP_LOCK:
        _THREAD_CAP = None if value is None else max(1, min(64, int(value)))


_SYSTEM_INFO_LOCK = threading.Lock()
_TOTAL_MEMORY_GB = 0.0
_DISK_SLOW_CACHE: dict[str, bool | None] = {}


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


def _drive_root(path: str) -> str:
    drive, _tail = os.path.splitdrive(os.path.abspath(path or "."))
    if not drive:
        return ""
    return drive.rstrip("\\/") + "\\"


def disk_is_slow(path: str, *, unknown_is_slow: bool = False) -> bool:
    """识别慢盘；需要保守判断时，把未能识别的磁盘视作慢盘。"""
    if os.name != "nt" or not path:
        return unknown_is_slow
    root = _drive_root(path)
    if not root:
        return unknown_is_slow
    with _SYSTEM_INFO_LOCK:
        if root in _DISK_SLOW_CACHE:
            cached = _DISK_SLOW_CACHE[root]
            return unknown_is_slow if cached is None else cached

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
    with _SYSTEM_INFO_LOCK:
        _DISK_SLOW_CACHE[root] = slow
    return unknown_is_slow if slow is None else slow


def resolve_low_spec(mode: str = "auto", cpu: int | None = None,
                     memory_gb: float | None = None,
                     disk_slow: bool | None = None,
                     disk_paths: list[str] | tuple[str, ...] | None = None) -> bool:
    """自动按 CPU、内存和磁盘类型判定；手动模式直接覆盖自动结果。"""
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
def register(pid: int, tag: str = "") -> None:
    with _LIVE_LOCK:
        _LIVE[pid] = (tag or "ffmpeg", time.time())


def unregister(pid: int) -> None:
    with _LIVE_LOCK:
        _LIVE.pop(pid, None)


def live_pids() -> list[tuple[int, str, float]]:
    """还活着的子进程（pid, 标签, 跑了多久秒）。"""
    now = time.time()
    with _LIVE_LOCK:
        return [(pid, tag, now - t0) for pid, (tag, t0) in _LIVE.items()]


def _kill_pid(pid: int) -> None:
    if os.name == "nt":
        try:
            import subprocess

            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=8,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:  # noqa: BLE001
            pass
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def kill_all() -> int:
    """把所有还挂着的子进程干掉（程序退出 / 强制取消时用），返回杀掉的个数。"""
    rows = live_pids()
    for pid, _, _ in rows:
        _kill_pid(pid)
    with _LIVE_LOCK:
        _LIVE.clear()
    return len(rows)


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
