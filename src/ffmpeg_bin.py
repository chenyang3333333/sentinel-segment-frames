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

from .paths import app_dir, long_path, resource_dir
from .proc_guard import (DEFAULT_HARD_SECONDS, DEFAULT_STALL_SECONDS, GATE, STALLS,
                         register, unregister)

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
# 子进程一律降到「低于正常」优先级：切段/抽帧都是长跑，别跟界面抢 CPU，
# 否则多开几路时鼠标都在飘。
_BELOW_NORMAL = 0x00004000 if os.name == "nt" else 0
_CACHE: dict[str, str | None] = {}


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
    while True:
        if proc.poll() is not None:
            return None
        if cancel is not None and cancel.is_set():
            _stop(proc)
            return -2
        now = time.monotonic()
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
    cancel: threading.Event | None = None,
    log_path: str | None = None,
    stall_timeout: float | None = None,
    hard_timeout: float | None = None,
    tag: str = "",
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

    # 全局闸门：切段与抽帧共用一套并发上限，排队时也认取消
    if not GATE.acquire(cancel):
        return -2, ""

    err_lines: list[str] = []
    proc = None
    code: int | None = None
    try:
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
        register(proc.pid, tag or (args[-1] if args else "ffmpeg"))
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
        if proc is not None:
            unregister(proc.pid)
        GATE.release()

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
        cp = subprocess.run(
            cmd,
            capture_output=True,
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
