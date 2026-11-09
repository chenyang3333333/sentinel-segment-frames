"""ffmpeg / ffprobe 的定位与调用封装。

定位优先级：打包内 third_party\ffmpeg → 项目 third_party\ffmpeg → 本机开发环境 → PATH。
所有子进程都带 CREATE_NO_WINDOW，避免每次调用闪过黑窗。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
from collections.abc import Callable

from .paths import app_dir, long_path, resource_dir

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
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


def ffmpeg_version() -> str:
    try:
        out = subprocess.run(
            [ffmpeg_path(), "-hide_banner", "-version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=_CREATE_NO_WINDOW,
        ).stdout
        return out.splitlines()[0].strip() if out else "unknown"
    except Exception:
        return "unknown"


def run_ffmpeg(
    args: list[str],
    on_progress: Callable[[float], None] | None = None,
    cancel: threading.Event | None = None,
    log_path: str | None = None,
) -> tuple[int, str]:
    """执行 ffmpeg，解析 -progress 输出回报已处理秒数，返回 (退出码, stderr 全文)。"""
    cmd = [ffmpeg_path(), "-hide_banner", "-nostdin", "-y", *args]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=_CREATE_NO_WINDOW,
    )
    err_lines: list[str] = []

    def _drain_stderr() -> None:
        try:
            for line in proc.stderr:  # type: ignore[union-attr]
                err_lines.append(line)
        except Exception:
            pass

    drain = threading.Thread(target=_drain_stderr, daemon=True)
    drain.start()

    cancelled = False
    try:
        for line in proc.stdout:  # type: ignore[union-attr]
            if cancel is not None and cancel.is_set():
                cancelled = True
                proc.terminate()
                break
            line = line.strip()
            if on_progress and line.startswith("out_time_us="):
                raw = line.split("=", 1)[1]
                try:
                    if raw not in ("N/A", ""):
                        on_progress(int(raw) / 1_000_000.0)
                except ValueError:
                    pass
    except Exception:
        pass
    finally:
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        drain.join(timeout=2)

    stderr_text = "".join(err_lines)
    if log_path:
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"\n===== {' '.join(cmd)}\n")
                f.write(stderr_text)
        except Exception:
            pass
    if cancelled:
        return -2, stderr_text
    return proc.returncode, stderr_text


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
            creationflags=_CREATE_NO_WINDOW,
        )
        return cp.returncode, cp.stdout, cp.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "ffprobe 超时"
    except Exception as exc:  # noqa: BLE001
        return -1, "", str(exc)


def describe_path(path: str) -> str:
    return long_path(path)
