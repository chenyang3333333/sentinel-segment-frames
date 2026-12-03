"""逐帧预览：只解码原片附近的小窗口，保留真实的显示时间戳。"""
from __future__ import annotations

import re
import subprocess
import threading
import time
from bisect import bisect_right
from dataclasses import dataclass

from .clock import _split_frame_pipe
from .ffmpeg_bin import _BELOW_NORMAL, _CREATE_NO_WINDOW, ffmpeg_path
from .paths import long_path

_WINDOW_FRAMES = 32
_FRAME_RE = re.compile(r"\bn:\s*\d+\s+pts:\s*(-?\d+)\s+pts_time:")


@dataclass(frozen=True)
class FrameWindow:
    start: float
    pts: tuple[float, ...]
    images: tuple[bytes, ...]
    at_end: bool

    def target(self, position: float, steps: int) -> int | None:
        if not self.pts or (position > self.pts[-1] + 1e-6 and not self.at_end):
            return None
        current = bisect_right(self.pts, position + 1e-6) - 1
        if current < 0 and self.start > 0:
            return None
        target = current + steps
        if target < 0:
            return 0 if self.start == 0 else None
        if target >= len(self.pts):
            return len(self.pts) - 1 if self.at_end else None
        return target


def _read_window(path: str, start: float, height: int,
                 cancel: threading.Event) -> FrameWindow | None:
    width = 640 if height <= 360 else 960
    cmd = [
        ffmpeg_path(), "-hide_banner", "-nostdin", "-v", "info",
        "-ss", f"{start:.6f}", "-threads", "1", "-i", long_path(path),
        "-map", "0:v:0", "-an", "-sn", "-dn", "-copyts", "-start_at_zero",
        "-filter_threads", "1",
        "-vf", (f"scale=w='min(iw,{width})':h='min(ih,{height})':"
                "force_original_aspect_ratio=decrease:flags=fast_bilinear,settb=AVTB,showinfo"),
        "-frames:v", str(_WINDOW_FRAMES), "-fps_mode", "passthrough",
        "-c:v", "png", "-threads", "1", "-compression_level", "1", "-f", "image2pipe", "-",
    ]
    deadline = time.monotonic() + 8
    try:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=_CREATE_NO_WINDOW | _BELOW_NORMAL) as proc:
            while True:
                if cancel.is_set() or time.monotonic() >= deadline:
                    proc.kill()
                    proc.communicate()
                    return None
                try:
                    raw, diagnostic = proc.communicate(timeout=0.15)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if proc.returncode != 0:
                return None
    except OSError:
        return None
    text = diagnostic.decode("utf-8", "replace")
    pts = tuple(int(value) / 1_000_000.0 for value in _FRAME_RE.findall(text))
    _, images = _split_frame_pipe(raw, text)
    if len(pts) < len(images) or not images:
        return None
    # FFmpeg 达到输出帧数上限时，滤镜可能已记录下一帧的时间戳。
    return FrameWindow(start, pts[:len(images)], tuple(images), len(images) < _WINDOW_FRAMES)


def load_frame_window(path: str, position: float, steps: int, fps: float,
                      height: int, cancel: threading.Event) -> FrameWindow | None:
    """找出覆盖当前帧和目标帧的窗口，变帧率的稀疏区间允许向前扩窗。"""
    back = max(0.12, min(1.0, 8.0 / max(1.0, fps)))
    tried: set[float] = set()
    for _ in range(5):
        if cancel.is_set():
            break
        start = round(max(0.0, position - back), 6)
        if start in tried:
            break
        tried.add(start)
        window = _read_window(path, start, height, cancel)
        if window is not None:
            if window.target(position, steps) is not None:
                return window
            if not window.at_end and window.pts[-1] <= position:
                back *= 0.35
                continue
        back *= 4.0
    return None
