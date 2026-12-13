"""ffmpeg / ffprobe 的定位与调用封装。

定位优先级：打包内 third_party\ffmpeg → 项目 third_party\ffmpeg → 本机开发环境 → PATH。
所有子进程都带 CREATE_NO_WINDOW，避免每次调用闪过黑窗。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar

from .paths import app_dir, long_path, resource_dir
from .proc_guard import (DEFAULT_HARD_SECONDS, DEFAULT_STALL_SECONDS, GATE, STALLS,
                         acquire_volumes, attach_media_process, register,
                         is_paused, pid_is_suspended, release_volumes, unregister,
                         wait_for_memory)

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
# 子进程一律降到「低于正常」优先级：切段/抽帧都是长跑，别跟界面抢 CPU，
# 否则多开几路时鼠标都在飘。
_BELOW_NORMAL = 0x00004000 if os.name == "nt" else 0
_CACHE: dict[str, str | None] = {}
_PREVIEW_COMMANDS: ContextVar[bool] = ContextVar("preview_media_commands", default=False)
_VOLUME_OVERRIDE_LOCK = threading.Lock()
_VOLUME_OVERRIDE_OWNERS: dict[int, tuple[int, float, float, int]] = {}


def _active_volume_cap(explicit: int | None) -> int | None:
    if explicit is not None:
        return max(1, min(6, int(explicit)))
    with _VOLUME_OVERRIDE_LOCK:
        values = [
            min(target, start_at + (
                int(max(0.0, time.monotonic() - begun) / step)
                if step > 0 else target - start_at))
            for target, begun, step, start_at in _VOLUME_OVERRIDE_OWNERS.values()
        ]
    return max(values) if values else None


def _owner_volume_cap(entry: tuple[int, float, float, int]) -> int:
    target, begun, step, start_at = entry
    return min(target, start_at + (
        int(max(0.0, time.monotonic() - begun) / step)
        if step > 0 else target - start_at))


@contextmanager
def volume_cap_override(cap: int | None, *, owner=None,
                        start_at: int | None = None, step_seconds: float = 8.0):
    """让页面任务的子进程共享该任务的卷并发覆盖值。"""
    if cap is None or int(cap) <= 0:
        yield
        return
    token = id(owner) if owner is not None else id(object())
    target = max(1, min(6, int(cap)))
    initial = target if start_at is None else max(1, min(target, int(start_at)))
    with _VOLUME_OVERRIDE_LOCK:
        _VOLUME_OVERRIDE_OWNERS[token] = (
            target,
            time.monotonic(),
            max(0.0, float(step_seconds)),
            initial,
        )
    try:
        yield
    finally:
        with _VOLUME_OVERRIDE_LOCK:
            _VOLUME_OVERRIDE_OWNERS.pop(token, None)


def update_volume_cap_override(cap: int, *, owner=None,
                               step_seconds: float = 8.0) -> None:
    """运行中修改目标：增加时逐级放开，减少时立即停止新增。"""
    token = id(owner) if owner is not None else id(object())
    target = max(1, min(6, int(cap)))
    with _VOLUME_OVERRIDE_LOCK:
        previous = _VOLUME_OVERRIDE_OWNERS.get(token)
        current = _owner_volume_cap(previous) if previous is not None else target
        start = target if target <= current else current
        _VOLUME_OVERRIDE_OWNERS[token] = (
            target, time.monotonic(), max(0.0, float(step_seconds)), start)


def _first_existing(paths) -> str | None:
    for p in paths:
        if p and os.path.isfile(p):
            return p
    return None


def _locate(name: str) -> str | None:
    if name in _CACHE:
        return _CACHE[name]
    exe = f"{name}.exe" if os.name == "nt" else name
    found = _first_existing([
        os.path.join(resource_dir(), "third_party", "ffmpeg", exe),
        os.path.join(app_dir(), "third_party", "ffmpeg", exe),
        os.path.join(r"D:\开发环境\ffmpeg\bin", exe),
    ])
    if not found:
        found = shutil.which(exe) or shutil.which(name)
    _CACHE[name] = found
    return found


def ffmpeg_path() -> str:
    p = _locate("ffmpeg")
    if not p:
        raise FileNotFoundError("未找到 ffmpeg，请把 ffmpeg.exe 放到 third_party\\ffmpeg\\ 下")
    return p


def ffprobe_path() -> str:
    p = _locate("ffprobe")
    if not p:
        raise FileNotFoundError("未找到 ffprobe，请把 ffprobe.exe 放到 third_party\\ffmpeg\\ 下")
    return p


def _tool_version(path: str) -> str:
    name = os.path.basename(path)
    timeout_seconds = 15
    try:
        result = subprocess.run(
            [path, "-hide_banner", "-version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=_CREATE_NO_WINDOW | _BELOW_NORMAL,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{name} 版本探测超过 {timeout_seconds} 秒") from exc
    if result.returncode:
        detail = result.stderr.strip()[:200]
        raise RuntimeError(f"{name} 版本探测退出码 {result.returncode} {detail}".rstrip())
    lines = result.stdout.strip().splitlines()
    if not lines:
        raise RuntimeError(f"{name} 未返回版本信息")
    return lines[0]


def ffmpeg_version() -> str:
    return _tool_version(ffmpeg_path())


def ffprobe_version() -> str:
    return _tool_version(ffprobe_path())


def _stop(proc: subprocess.Popen, wait: float = 6.0) -> None:
    """先好好说话（terminate），不听再动手（kill）。"""
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=wait)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    except Exception:  # noqa: BLE001
        pass


@contextmanager
def preview_media_commands():
    """由当前镜头的探测任务使用；同线程内的 ffprobe 走前台槽位。"""
    token = _PREVIEW_COMMANDS.set(True)
    try:
        yield
    finally:
        _PREVIEW_COMMANDS.reset(token)


def _looks_like_path(value: str) -> bool:
    if not isinstance(value, str) or value in ("-", "pipe:", "pipe:1", "pipe:2"):
        return False
    if value.startswith(("lavfi", "color=", "testsrc", "movie=", "null")):
        return False
    drive, _tail = os.path.splitdrive(value)
    return bool(drive) or value.startswith("\\\\")


def _guess_io_paths(cmd: list[str]) -> tuple[str, ...]:
    """从 ffmpeg/ffprobe 参数里认出输入和输出路径，给按卷配额用。

    认不出（lavfi、管道输出）就返回空，不影响命令本身。
    """
    values: list[str] = []
    for i, arg in enumerate(cmd):
        if arg == "-i" and i + 1 < len(cmd):
            values.append(cmd[i + 1])
    if cmd:
        values.append(cmd[-1])
    paths: list[str] = []
    for value in values:
        if not _looks_like_path(value):
            continue
        path = os.path.dirname(value) if "%" in value else value
        if path and os.path.normcase(path) not in {os.path.normcase(p) for p in paths}:
            paths.append(path)
    return tuple(paths)


@contextmanager
def media_process(cmd: list[str], *, foreground: bool = False,
                  cancel: threading.Event | None = None, kind: str = "heavy",
                  io_paths: tuple[str, ...] | None = None,
                  volume_cap: int | None = None,
                  **options):
    """在共享预算内启动并回收一个 ffmpeg 或 ffprobe。

    前台进程同样计入总预算并加入 CPU 作业对象；预览期间由闸门预留的槽位
    保证它不必排长队，而不是像旧逻辑那样在总额度之外额外加 1。
    后台进程还要按卷实测吞吐拿 IO 配额，快盘自动分配到 4 路。
    """
    foreground = foreground or _PREVIEW_COMMANDS.get()
    if cancel is not None and cancel.is_set():
        raise InterruptedError("媒体操作已取消")
    admitted = False
    volume_keys: list[str] = []
    proc = None
    try:
        if not foreground:
            if kind in ("encode", "gpu") and not wait_for_memory(cancel=cancel):
                raise InterruptedError("媒体操作已取消")
            if kind != "probe":
                keys = acquire_volumes(
                    io_paths if io_paths is not None else _guess_io_paths(cmd),
                    cancel, _active_volume_cap(volume_cap))
                if keys is None:
                    raise InterruptedError("媒体操作已取消")
                volume_keys = keys
        admitted = GATE.acquire(cancel, foreground=foreground, kind=kind)
        if not admitted:
            raise InterruptedError("媒体操作已取消")
        flags = _CREATE_NO_WINDOW | (0 if foreground else _BELOW_NORMAL)
        options["creationflags"] = options.get("creationflags", 0) | flags
        proc = subprocess.Popen(cmd, **options)
        attach_media_process(proc)
        register(proc.pid, os.path.basename(cmd[0]), cancel_with_output=False)
        yield proc
    finally:
        try:
            if proc is not None:
                _stop(proc)
                unregister(proc.pid)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
        finally:
            release_volumes(volume_keys)
            if admitted:
                GATE.release(foreground=foreground, kind=kind)


def run_media(cmd: list[str], *, timeout: float, foreground: bool = False,
              cancel: threading.Event | None = None, capture_output: bool = False,
              kind: str = "heavy", io_paths: tuple[str, ...] | None = None,
              volume_cap: int | None = None,
              **options) -> subprocess.CompletedProcess:
    """同步媒体命令，超时从实际启动开始计时。"""
    if capture_output:
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with media_process(cmd, foreground=foreground, cancel=cancel, kind=kind,
                       io_paths=io_paths, volume_cap=volume_cap, **options) as proc:
        if cancel is None:
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                exc.stdout, exc.stderr = proc.communicate()
                raise
            return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
        # 带取消时轮询，预览代理这类长命令才能真正被“任务开始/关闭”打断。
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                out, err = proc.communicate()
                raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err)
            try:
                out, err = proc.communicate(timeout=min(0.25, remaining))
                break
            except subprocess.TimeoutExpired:
                if cancel.is_set():
                    proc.kill()
                    proc.communicate()
                    raise InterruptedError("媒体操作已取消")
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def supervise(proc: subprocess.Popen, beat: list[float],
              cancel: threading.Event | None, stall: float, hard: float,
              started: float, tag: str = "",
              on_stall: Callable[[str], None] | None = None) -> int | None:
    """盯着一个跑起来的进程，返回 None 表示它自己正常结束了。

    判据只有两条：
      · stall 秒内没有任何输出（beat 不刷新）→ 进程活着但不干活，掐掉，返回 -3
      · 总耗时超过 hard 秒                    → 慢到没意义，掐掉，返回 -4
    ffmpeg 带 -progress pipe:1 时每 0.5s 必有一行，所以 beat 停住就是真卡了。
    """
    paused_at = 0.0
    while True:
        if proc.poll() is not None:
            return None
        if cancel is not None and cancel.is_set():
            _stop(proc)
            return -2
        now = time.monotonic()
        if is_paused() or pid_is_suspended(proc.pid):
            if paused_at <= 0.0:
                paused_at = now
            time.sleep(0.2)
            continue
        if paused_at > 0.0:
            # 进程挂起期间没有进度输出，恢复后把这段时间从心跳和硬上限中扣除。
            paused_seconds = now - paused_at
            beat[0] += paused_seconds
            started += paused_seconds
            paused_at = 0.0
        idle = now - beat[0]
        if stall and idle > stall:
            _stop(proc)
            STALLS.add(tag or "ffmpeg", proc.pid, idle, True)
            if on_stall:
                on_stall("\n[看门狗] %.0fs 无进度输出，已终止 pid=%d（%s）\n"
                         % (idle, proc.pid, tag))
            return -3
        if hard and now - started > hard:
            _stop(proc)
            if on_stall:
                on_stall("\n[看门狗] 超过硬上限 %.0fs，已终止 pid=%d（%s）\n"
                         % (hard, proc.pid, tag))
            return -4
        time.sleep(0.2)


def run_ffmpeg(
    args: list[str],
    on_progress: Callable[[float], None] | None = None,
    on_process: Callable[[int], None] | None = None,
    cancel: threading.Event | None = None,
    log_path: str | None = None,
    stall_timeout: float | None = None,
    hard_timeout: float | None = None,
    tag: str = "",
    kind: str = "encode",
    io_paths: tuple[str, ...] | None = None,
    volume_cap: int | None = None,
    benchmark_gate=None,
) -> tuple[int, str]:
    """执行 ffmpeg，带看门狗，返回 (退出码, stderr 全文)。

    退出码：0 成功｜-2 用户取消｜-3 卡死被看门狗掐掉｜-4 超过硬上限被掐掉。
    调用方据此决定重试还是报错：卡死通常重跑一次就好（磁盘临时卡顿、句柄抢占）。

    看门狗靠 -progress pipe:1 的心跳：ffmpeg 正常干活时每 0.5s 输出一组
    key=value，超过 stall_timeout 一行都没有，就当它卡住了。这里没有用
    「等 stdout 迭代结束」的写法，否则识别不出「进程活着但不干活」。
    """
    stall = DEFAULT_STALL_SECONDS if stall_timeout is None else stall_timeout
    hard = DEFAULT_HARD_SECONDS if hard_timeout is None else hard_timeout
    cmd = [ffmpeg_path(), "-hide_banner", "-nostdin", "-y",
           "-progress", "pipe:1", "-nostats", *args]

    if cancel is not None and cancel.is_set():
        return -2, ""

    # 全局闸门：切段、抽帧、扫描和预览共用一套预算，排队时也认取消
    gate = benchmark_gate if benchmark_gate is not None else GATE
    admitted = False

    volume_keys: list[str] = []
    err_lines: list[str] = []
    proc = None
    code: int | None = None
    try:
        if kind in ("encode", "gpu") and not wait_for_memory(cancel=cancel):
            return -2, ""
        if kind != "probe":
            keys = acquire_volumes(
                io_paths if io_paths is not None else _guess_io_paths(cmd),
                cancel, _active_volume_cap(volume_cap))
            if keys is None:
                return -2, ""
            volume_keys = keys
        admitted = gate.acquire(cancel, kind=kind)
        if not admitted:
            return -2, ""
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=_CREATE_NO_WINDOW | _BELOW_NORMAL,
        )
        attach_media_process(proc)
        register(proc.pid, tag or (args[-1] if args else "ffmpeg"))
        if on_process is not None:
            on_process(proc.pid)
        beat = [time.monotonic()]

        def _read_progress() -> None:
            """只做两件事：刷新心跳、把已处理秒数报给界面。"""
            try:
                for raw_line in proc.stdout:  # type: ignore[union-attr]
                    beat[0] = time.monotonic()
                    line = raw_line.strip()
                    if on_progress and line.startswith("out_time_us="):
                        raw = line.split("=", 1)[1]
                        try:
                            if raw not in ("N/A", ""):
                                on_progress(int(raw) / 1_000_000.0)
                        except ValueError:
                            pass
            except Exception:  # noqa: BLE001
                pass

        def _drain_stderr() -> None:
            try:
                for line in proc.stderr:  # type: ignore[union-attr]
                    err_lines.append(line)
            except Exception:  # noqa: BLE001
                pass

        reader = threading.Thread(target=_read_progress, daemon=True)
        drain = threading.Thread(target=_drain_stderr, daemon=True)
        reader.start()
        drain.start()

        started = time.monotonic()
        code = supervise(proc, beat, cancel, stall, hard, started, tag,
                         on_stall=err_lines.append)

        if code is None:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        reader.join(timeout=2)
        drain.join(timeout=2)
    finally:
        try:
            if proc is not None:
                _stop(proc)
                unregister(proc.pid)
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
        finally:
            release_volumes(volume_keys)
            if admitted:
                gate.release(kind=kind)

    stderr_text = "".join(err_lines)
    if log_path:
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"\n===== {' '.join(cmd)}\n")
                f.write(stderr_text)
        except Exception:  # noqa: BLE001
            pass
    if code is not None:
        return code, stderr_text
    return (proc.returncode if proc is not None else -1), stderr_text


def run_ffprobe(args: list[str], timeout: float = 120.0) -> tuple[int, str, str]:
    cmd = [ffprobe_path(), "-hide_banner", *args]
    try:
        cp = run_media(
            cmd,
            foreground=threading.current_thread() is threading.main_thread(),
            capture_output=True,
            kind="probe",
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW | _BELOW_NORMAL,
        )
        return cp.returncode, cp.stdout, cp.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "ffprobe 超时"
    except Exception as exc:  # noqa: BLE001
        return -1, "", str(exc)


def describe_path(path: str) -> str:
    return long_path(path)
