"""预览代理：给界面预览转一份低分辨率小文件，切段/抽帧仍然只用原片。

为什么需要它：4K/2K 的监控素材直接丢给播放器解码，seek 和倍速都会卡在解码这一环，
跟界面代码写得快不快没关系。预览只是看画面找切点，不需要原画质，所以按用户选的
高度转一份 540p/720p/1080p 的代理，解码压力立刻降一个数量级。

代理放在 cache\\preview\\ 下，文件名带上源文件的修改时间与大小：
源文件换了（重命名、重拷、重新录制）就自动作废、重新生成。
代理只用于预览播放——切段、抽帧、读画面时钟一律用原片，导出的产物不受影响。
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import threading

from .ffmpeg_bin import _BELOW_NORMAL, ffmpeg_path
from .paths import cache_dir as app_cache_dir, long_path

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
# 预览档位：0 = 原画。数字是「短边目标高度」，ffmpeg 按比例缩放，不放大
QUALITY_CHOICES = (("原画（最清晰，吃配置）", 0),
                   ("1080p（推荐）", 1080),
                   ("720p（更流畅）", 720),
                   ("540p（最流畅）", 540))
_MIN_SRC_HEIGHT = 240          # 源本身就比目标矮时不转，直接播原片
_MAX_CACHE_BYTES = 4 * 1024 ** 3


def _cache_limit() -> int:
    try:
        gib = float(os.environ.get("SENTINEL_PREVIEW_CACHE_GB", "4"))
    except ValueError:
        gib = 4.0
    return max(256 * 1024 ** 2, int(gib * 1024 ** 3))


def _migrate_old_cache(target: str) -> None:
    root = app_cache_dir()
    old = os.path.join(os.path.dirname(root), "config", "preview_cache")
    if not os.path.isdir(old):
        return
    for name in os.listdir(old):
        source = os.path.join(old, name)
        destination = os.path.join(target, name)
        if not os.path.isfile(source) or os.path.exists(destination):
            continue
        try:
            os.replace(source, destination)
        except OSError:
            pass
    try:
        os.rmdir(old)
    except OSError:
        pass


def _prune_cache(target: str) -> None:
    try:
        files = [os.path.join(target, name) for name in os.listdir(target)
                 if name.endswith(".mp4")]
        rows = [(os.path.getmtime(path), os.path.getsize(path), path)
                for path in files if os.path.isfile(path)]
    except OSError:
        return
    total = sum(row[1] for row in rows)
    limit = _cache_limit()
    if total <= limit:
        return
    for _mtime, size, path in sorted(rows):
        try:
            os.remove(path)
            total -= size
        except OSError:
            continue
        if total <= limit:
            break


def cache_dir() -> str:
    d = os.path.join(app_cache_dir(), "preview")
    os.makedirs(d, exist_ok=True)
    _migrate_old_cache(d)
    _prune_cache(d)
    return d


def proxy_path(src: str, height: int) -> str:
    """代理文件路径：同一源 + 同一档位 → 同一个文件，可反复复用。"""
    st = os.stat(src)
    key = f"{os.path.abspath(src)}|{int(st.st_mtime)}|{st.st_size}|{int(height)}"
    tag = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    stem = os.path.splitext(os.path.basename(src))[0][:24] or "video"
    return os.path.join(cache_dir(), f"{stem}_{int(height)}p_{tag}.mp4")


def ready(src: str, height: int) -> str:
    """已经有可用的代理就返回路径，否则返回空串。"""
    if height <= 0 or not src or not os.path.isfile(src):
        return ""
    try:
        path = proxy_path(src, height)
    except OSError:
        return ""
    return path if os.path.isfile(path) and os.path.getsize(path) > 0 else ""


def build(src: str, height: int, cancel: threading.Event | None = None,
          *, low_spec: bool = False) -> str:
    """转一份代理；失败返回空串（调用方退回原画，不影响使用）。"""
    if height <= 0:
        return src
    out = proxy_path(src, height)
    tmp = out + ".part.mp4"
    decode_limit = ["-threads", "2", "-filter_threads", "1"] if low_spec else []
    encode_limit = ["-threads", "2"] if low_spec else []
    cmd = [
        ffmpeg_path(), "-y", "-hide_banner", "-loglevel", "error",
        *decode_limit, "-i", long_path(src),
        # 只缩不放：源比目标矮时 min() 会用源高度，不会把画面拉大
        "-vf", f"scale=-2:'min(ih,{int(height)})':flags=fast_bilinear",
        "-c:v", "libx264", *encode_limit, "-preset", "veryfast", "-crf", "26",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k",
        "-sn", "-dn",
        "-movflags", "+faststart",
        "-f", "mp4", long_path(tmp),
    ]
    try:
        os.makedirs(os.path.dirname(out), exist_ok=True)
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              creationflags=_CREATE_NO_WINDOW | (_BELOW_NORMAL if low_spec else 0),
                              timeout=1800)
        if cancel is not None and cancel.is_set():
            proc = None
        if proc is not None and proc.returncode != 0:
            raise RuntimeError(proc.stderr.decode("utf-8", "ignore")[-300:])
        os.replace(tmp, out)
        _prune_cache(os.path.dirname(out))
        return out
    except Exception:  # noqa: BLE001
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return ""


def clear_cache() -> int:
    """清掉所有代理（换素材/省空间时用）。返回删掉的文件数。"""
    n = 0
    try:
        for name in os.listdir(cache_dir()):
            if not name.endswith(".mp4"):
                continue
            try:
                os.remove(os.path.join(cache_dir(), name))
                n += 1
            except OSError:
                pass
    except OSError:
        pass
    return n
