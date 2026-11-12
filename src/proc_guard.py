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


class _Gate:
    """全局并发令牌。limit 变了立刻生效（多出来的线程排队等）。"""

    def __init__(self) -> None:
        self._sem = threading.BoundedSemaphore(4)
        self._limit = 4
        self._lock = threading.Lock()
        self.peak = 0                           # 观测用：跑到过的最大并发

    def set_limit(self, n: int) -> None:
        n = max(1, int(n))
        with self._lock:
            if n == self._limit:
                return
            self._limit = n
            self._sem = threading.BoundedSemaphore(n)
            self.peak = 0

    @property
    def limit(self) -> int:
        return self._limit

    def acquire(self, cancel=None) -> bool:
        """拿一个槽位。给了 cancel 就边排队边看取消 —— 用户点停的时候
        不能让线程卡在排队上等前面那些 ffmpeg 跑完。"""
        if cancel is None:
            while not self._sem.acquire(timeout=0.5):
                pass
            return True
        while not self._sem.acquire(timeout=0.5):
            if cancel.is_set():
                return False
        return True

    def release(self) -> None:
        try:
            self._sem.release()
        except ValueError:                       # 多放了，忽略
            pass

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
