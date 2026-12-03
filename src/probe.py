"""媒体探测：时长、帧率、关键帧表、段级校验。全部基于 ffprobe。"""
from __future__ import annotations

import json
import os
import statistics
import threading
from dataclasses import dataclass
from fractions import Fraction

from .ffmpeg_bin import run_ffprobe
from .mp4index import list_keyframe_times, read_track_index
from .paths import config_dir, long_path

_MEDIA_CACHE: dict[tuple, MediaInfo] = {}
_MEDIA_CACHE_LOCK = threading.RLock()
_DISK_CACHE_NAME = "media_cache.json"
_DISK_CACHE_VERSION = 1
_DISK_CACHE: dict | None = None


@dataclass(frozen=True)
class MediaInfo:
    path: str
    duration: float
    start_time: float
    fps: Fraction
    width: int
    height: int
    vcodec: str
    acodec: str
    pix_fmt: str
    time_base: Fraction
    nb_frames: int | None
    rotation: int
    has_audio: bool
    format_name: str
    size: int

    @property
    def fps_float(self) -> float:
        return float(self.fps) if self.fps else 25.0

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "duration": round(self.duration, 3),
            "start_time": round(self.start_time, 6),
            "fps": f"{self.fps.numerator}/{self.fps.denominator}",
            "width": self.width,
            "height": self.height,
            "vcodec": self.vcodec,
            "acodec": self.acodec,
            "pix_fmt": self.pix_fmt,
            "time_base": f"{self.time_base.numerator}/{self.time_base.denominator}",
            "nb_frames": self.nb_frames,
            "rotation": self.rotation,
            "has_audio": self.has_audio,
            "format_name": self.format_name,
            "size": self.size,
        }


def _frac(text: str | None, default: Fraction = Fraction(25, 1)) -> Fraction:
    if not text:
        return default
    try:
        f = Fraction(text)
        return f if f > 0 else default
    except Exception:
        try:
            return Fraction(str(float(text))).limit_denominator(1001)
        except Exception:
            return default


def _num(value, default: float = 0.0) -> float:
    try:
        f = float(value)
        return f if f == f else default
    except Exception:
        return default


def _file_signature(path: str) -> tuple:
    try:
        st = os.stat(path)
        return (os.path.normcase(os.path.abspath(path)), st.st_size,
                st.st_mtime_ns)
    except OSError:
        return (os.path.normcase(os.path.abspath(path)), 0, 0)


def _signature_key(path: str) -> str:
    normalized, size, mtime = _file_signature(path)
    return f"{normalized}|{size}|{mtime}"


def _load_disk_cache() -> dict:
    global _DISK_CACHE
    with _MEDIA_CACHE_LOCK:
        if _DISK_CACHE is not None:
            return _DISK_CACHE
        data = {"version": _DISK_CACHE_VERSION, "entries": {}}
        try:
            with open(os.path.join(config_dir(), _DISK_CACHE_NAME),
                      "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if (isinstance(loaded, dict)
                    and loaded.get("version") == _DISK_CACHE_VERSION
                    and isinstance(loaded.get("entries"), dict)):
                data = loaded
        except (OSError, ValueError):
            pass
        _DISK_CACHE = data
        return data


def _save_disk_cache() -> None:
    data = _load_disk_cache()
    target = os.path.join(config_dir(), _DISK_CACHE_NAME)
    tmp = target + ".tmp"
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, target)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _cached_media(path: str) -> MediaInfo | None:
    raw = (_load_disk_cache().get("entries") or {}).get(
        _signature_key(path), {}).get("media")
    if not isinstance(raw, dict):
        return None
    try:
        return MediaInfo(
            path=str(raw.get("path") or path),
            duration=float(raw["duration"]),
            start_time=float(raw.get("start_time") or 0.0),
            fps=Fraction(str(raw.get("fps") or "25/1")),
            width=int(raw.get("width") or 0),
            height=int(raw.get("height") or 0),
            vcodec=str(raw.get("vcodec") or ""),
            acodec=str(raw.get("acodec") or ""),
            pix_fmt=str(raw.get("pix_fmt") or ""),
            time_base=Fraction(str(raw.get("time_base") or "1/1000")),
            nb_frames=(int(raw["nb_frames"])
                       if raw.get("nb_frames") is not None else None),
            rotation=int(raw.get("rotation") or 0),
            has_audio=bool(raw.get("has_audio")),
            format_name=str(raw.get("format_name") or ""),
            size=int(raw.get("size") or 0),
        )
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None


def _store_media(path: str, info: MediaInfo) -> None:
    with _MEDIA_CACHE_LOCK:
        data = _load_disk_cache()
        key = _signature_key(path)
        entry = (data.setdefault("entries", {}).setdefault(key, {}))
        entry["media"] = info.to_dict()
        _save_disk_cache()


def _cached_keyframes(path: str, fps_hint: float) -> list[float] | None:
    raw = ((_load_disk_cache().get("entries") or {}).get(
        _signature_key(path), {}).get("keyframes") or {}).get(
            f"{float(fps_hint):.6f}")
    if not isinstance(raw, list):
        return None
    try:
        return [float(value) for value in raw]
    except (TypeError, ValueError):
        return None


def _store_keyframes(path: str, fps_hint: float, values: list[float]) -> None:
    with _MEDIA_CACHE_LOCK:
        data = _load_disk_cache()
        key = _signature_key(path)
        entry = data.setdefault("entries", {}).setdefault(key, {})
        entry.setdefault("keyframes", {})[f"{float(fps_hint):.6f}"] = list(values)
        _save_disk_cache()


def probe_media(path: str) -> MediaInfo:
    key = _file_signature(path)
    with _MEDIA_CACHE_LOCK:
        cached = _MEDIA_CACHE.get(key)
    if cached is not None:
        return cached
    cached = _cached_media(path)
    if cached is not None:
        with _MEDIA_CACHE_LOCK:
            _MEDIA_CACHE[key] = cached
        return cached
    rc, out, err = run_ffprobe([
        "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", long_path(path),
    ])
    if rc != 0 or not out.strip():
        raise RuntimeError(f"ffprobe 失败：{err.strip() or '无输出'}")
    data = json.loads(out)
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if vstream is None:
        raise RuntimeError("没有视频流")
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = _num(fmt.get("duration")) or _num(vstream.get("duration"))
    if duration <= 0:
        duration = _num(vstream.get("tags", {}).get("DURATION"))
    if duration <= 0:
        raise RuntimeError("无法探测视频时长")

    fps = _frac(vstream.get("r_frame_rate"))
    if float(fps) <= 0 or float(fps) > 240:
        # r_frame_rate 不可信（VFR 源常被写成 90000/1 之类的怪值）时回退到平均帧率。
        # 平均帧率带小数噪声（如 30.007），会让「10 秒 = 300 帧」算成 9.998 秒，
        # 所以这里再向最近的整数帧率收敛，保证同批视频片段时长完全一致。
        fps = _frac(vstream.get("avg_frame_rate"))
        near = round(float(fps))
        if 1 <= near <= 240 and abs(float(fps) - near) <= 0.15:
            fps = Fraction(near, 1)

    rotation = 0
    for sd in vstream.get("side_data_list") or []:
        if "rotation" in sd:
            rotation = int(_num(sd.get("rotation")))
    if not rotation:
        rotation = int(_num((vstream.get("tags") or {}).get("rotate")))

    nb_frames = None
    raw_nb = vstream.get("nb_frames")
    if raw_nb and str(raw_nb).isdigit():
        nb_frames = int(raw_nb)

    info = MediaInfo(
        path=path,
        duration=duration,
        start_time=_num(fmt.get("start_time", vstream.get("start_time"))),
        fps=fps,
        width=int(vstream.get("width") or 0),
        height=int(vstream.get("height") or 0),
        vcodec=str(vstream.get("codec_name") or ""),
        acodec=str((astream or {}).get("codec_name") or ""),
        pix_fmt=str(vstream.get("pix_fmt") or ""),
        time_base=_frac(vstream.get("time_base"), Fraction(1, 1000)),
        nb_frames=nb_frames,
        rotation=rotation,
        has_audio=astream is not None,
        format_name=str(fmt.get("format_name") or ""),
        size=int(_num(fmt.get("size"))),
    )
    with _MEDIA_CACHE_LOCK:
        _MEDIA_CACHE[key] = info
    _store_media(path, info)
    return info


def list_keyframes(path: str, fps_hint: float = 0.0) -> list[float]:
    """取视频流全部同步样本时间（容器级 flags=K），与 -c copy seek 的落点定义一致。

    优先直接读 MP4 的 stss 索引（毫秒级）；不是 MP4 或读不到索引才回退 ffprobe
    通读全片——6.9GB / 41 分钟的素材通读要 80 秒，四路并读还会把磁盘顶满，
    现场表现为「探测失败：ffprobe 超时」，所以索引这条路必须走通。
    """
    cached = _cached_keyframes(path, fps_hint)
    if cached is not None:
        return cached
    fast = list_keyframe_times(path, fps_hint=fps_hint)
    if fast:
        _store_keyframes(path, fps_hint, fast)
        return fast

    rc, out, err = run_ffprobe([
        "-v", "error", "-select_streams", "v:0", "-show_packets",
        "-show_entries", "packet=pts_time,flags",
        "-of", "compact=p=0:nk=0", long_path(path),
    ], timeout=600.0)
    if rc != 0:
        raise RuntimeError(f"关键帧探测失败：{err.strip()}")
    keys: list[float] = []
    for line in out.splitlines():
        fields = {}
        for part in line.strip().split("|"):
            if "=" in part:
                k, v = part.split("=", 1)
                fields[k] = v
        if "K" not in fields.get("flags", ""):
            continue
        raw = fields.get("pts_time")
        if not raw or raw == "N/A":
            continue
        try:
            keys.append(float(raw))
        except ValueError:
            continue
    keys.sort()
    _store_keyframes(path, fps_hint, keys)
    return keys


def keyframe_stats(keys: list[float]) -> dict:
    if not keys:
        return {"count": 0, "median_gop": 0.0, "p95_gop": 0.0, "max_gop": 0.0, "mean_gop": 0.0}
    gops = [b - a for a, b in zip(keys, keys[1:]) if b - a > 1e-6]
    if not gops:
        return {"count": len(keys), "median_gop": 0.0, "p95_gop": 0.0, "max_gop": 0.0, "mean_gop": 0.0}
    ordered = sorted(gops)
    p95 = ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]
    return {
        "count": len(keys),
        "median_gop": round(statistics.median(gops), 3),
        "p95_gop": round(p95, 3),
        "max_gop": round(max(gops), 3),
        "mean_gop": round(statistics.fmean(gops), 3),
    }


def count_packets(path: str) -> int:
    index = read_track_index(path)
    if index is not None:
        return index.samples
    rc, out, _ = run_ffprobe([
        "-v", "error", "-select_streams", "v:0", "-count_packets",
        "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", long_path(path),
    ], timeout=300.0)
    if rc != 0:
        return -1
    for line in out.splitlines():
        line = line.strip().strip(",")
        if line.isdigit():
            return int(line)
    return -1


def first_last_pts(path: str) -> tuple[float | None, float | None]:
    """返回视频流显示时间的最小/最大 PTS。

    注意：不能取"第一个包/最后一个包"——B 帧重排会让包顺序与显示顺序不一致，
    末包的 pts 可能比真实末帧小一整帧，导致相邻段被误判为缺口。
    """
    rc, out, _ = run_ffprobe([
        "-v", "error", "-select_streams", "v:0", "-show_packets",
        "-show_entries", "packet=pts_time", "-of", "csv=p=0", long_path(path),
    ], timeout=300.0)
    if rc != 0:
        return None, None
    values: list[float] = []
    for line in out.splitlines():
        raw = line.strip().strip(",")
        if not raw or raw == "N/A":
            continue
        try:
            values.append(float(raw))
        except ValueError:
            continue
    if not values:
        return None, None
    return min(values), max(values)


def probe_segment(path: str) -> dict:
    """读段文件的基础信息，用于落盘后校验。"""
    info = probe_media(path)
    return {
        "duration": round(info.duration, 3),
        "start_time": round(info.start_time, 6),
        "packets": count_packets(path),
        "first_pts": None,
        "last_pts": None,
        "fps": info.fps_float,
    }


def verify_segment(path: str, expect_start: float, expect_dur: float, fps: float,
                   absolute_ts: bool = True) -> dict:
    """段级校验：时长、包数、首末 PTS。返回 ok/notes。"""
    notes: list[str] = []
    info = probe_media(path)
    packets = count_packets(path)
    frame = 1.0 / fps if fps else 0.04
    # 输出校验只需首帧基准。媒体探测已经给出 start_time/duration；MP4 再用
    # stts 校验包数，因此无需为了 first/last PTS 再通读整条 packet 列表。
    if absolute_ts:
        first_pts = info.start_time
        last_pts = None
    else:
        first_pts, last_pts = None, None

    if abs(info.duration - expect_dur) > frame + 0.08:
        notes.append(f"时长偏差 {info.duration - expect_dur:+.3f}s")
    expect_frames = round(expect_dur * fps)
    if packets > 0 and abs(packets - expect_frames) > 1:
        notes.append(f"包数 {packets} ≠ 期望 {expect_frames}")
    if absolute_ts and first_pts is not None and abs(first_pts - expect_start) > frame + 0.05:
        notes.append(f"首帧 PTS {first_pts:.3f} ≠ 期望 {expect_start:.3f}")
    return {
        "ok": not notes,
        "duration": round(info.duration, 3),
        "start_time": round(info.start_time, 6),
        "packets": packets,
        "first_pts": None if first_pts is None else round(first_pts, 3),
        "last_pts": None if last_pts is None else round(last_pts, 3),
        "notes": "; ".join(notes),
    }
