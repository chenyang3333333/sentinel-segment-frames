"""画面内置时间（OSD 烧录时码）的识别与锚定。

监控 / 行车记录仪通常把日期时间烧在画面角上，这是唯一可信的真实时间来源
（文件的 PTS 只是容器时间轴，跟墙钟没有直接关系）。本模块负责：

    1. 从视频开头连续解码若干帧，OCR 读出画面上的「YYYY-MM-DD HH:MM:SS」；
    2. 找到 OSD 秒数真正跳变的那一帧，从而把「画面时间」与「视频 PTS」
       锚定到 1 帧精度（OSD 只显示到秒，直接拿首帧相减会有 ±1s 误差）；
    3. 在视频中段、尾段抽样交叉校验，发现中途跳变就报告。

锚定后：   画面时间(epoch) = PTS + offset
反向映射： 目标 PTS = 目标画面时间 - offset

识别结果按「路径 + 大小 + 修改时间」缓存，重复选同一个视频不再重算。
"""
from __future__ import annotations

import bisect
import datetime as _dt
import gc
import hashlib
import json
import math
import os
import re
import subprocess
import threading
from contextlib import nullcontext
from collections import OrderedDict, deque
from dataclasses import asdict, dataclass, field

from .ffmpeg_bin import ffmpeg_path, media_process, run_media
from .paths import config_dir, long_path
from .proc_guard import GATE

_CACHE_NAME = "clock_cache.json"
_SCAN_VERSION = 4

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_PTS_RE = re.compile(r"pts_time:\s*(-?[\d.]+)")
_MIN_OSD_CONFIDENCE = 0.55

# 常见的 OCR 误识替换：下划线/全角/中文标点 → 标准符号
_FIX = {
    "：": ":", "；": ":", ";": ":", "，": ",", "。": ".", "．": ".",
    "—": "-", "–": "-", "－": "-", "＿": "_", "｜": "|",
    "／": "/", "　": " ",
}
_DT_RE = re.compile(r"(\d{4})\s*[-_/.]\s*(\d{1,2})\s*[-_/.]\s*(\d{1,2})")
_HMS_RE = re.compile(r"(\d{1,2})\s*:\s*(\d{1,2})(?:\s*:\s*(\d{1,2}))?")


@dataclass
class ClockAnchor:
    """画面时间与视频 PTS 的锚定关系。"""
    ok: bool = False
    offset: float = 0.0                 # epoch 秒：画面时间 - PTS
    first_osd: str = ""                 # 首帧 OSD 原文，如 2026-11-08 18:03:13
    first_pts: float = 0.0
    jump_pts: float = 0.0               # OSD 秒跳变那一帧的 PTS
    jump_error: float = 0.0             # 锚定误差上限（秒）
    message: str = ""
    samples: list = field(default_factory=list)   # [(pts, 预测, 实测, 是否一致)]
    jumps: list = field(default_factory=list)     # [[跳变帧pts, 跳变后offset], ...] 升序
    scanned: bool = False               # jumps 是否来自全片扫描（否则只有首段锚点）
    scan_version: int = 0
    fine_scanned: bool = False
    scan_blind_ranges: list = field(default_factory=list)
    assisted: bool = False

    # ---------- 换算 ----------
    def _parsed(self) -> tuple:
        """把 jumps 预解析成浮点数组并缓存，供二分查找使用。

        jumps 只会整体赋值、不会原地修改，所以按列表身份和长度做缓存键；
        缓存放普通实例属性，不进入 to_dict 的存盘内容。
        """
        jumps = self.jumps
        key = (id(jumps), len(jumps), self.offset)
        cache = self.__dict__.get("_parsed_cache")
        if cache is not None and cache[0] == key:
            return cache[1]
        pts_list: list = []
        off_list: list = []
        big_list: list = []
        before_list: list = []
        running = self.offset
        for item in jumps:
            try:
                p, o = float(item[0]), float(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            big = bool(item[2]) if len(item) > 2 else False
            before = running
            if big and len(item) > 3:
                try:
                    before = float(item[3])
                except (TypeError, ValueError):
                    before = running
            pts_list.append(p)
            off_list.append(o)
            big_list.append(big)
            before_list.append(before)
            running = o
        parsed = (pts_list, off_list, big_list, before_list)
        self.__dict__["_parsed_cache"] = (key, parsed)
        return parsed

    def offset_at(self, pts: float) -> float:
        """该 PTS 处的「画面时间 - PTS」偏移量。

        录像机中途对时会瞬间拨动 OSD，跳变后整段偏移量都会变，所以不能只有
        一个全局 offset。缓慢漂移在相邻采样点之间线性插值；突变点保持硬切换，
        不跨跳变插值。
        """
        pts_at, off_at, big_at, before_at = self._parsed()
        if not pts_at:
            return self.offset
        # 与原逐项判断 pts < p - 1e-6 等价：pts >= p - 1e-6 即视为已过该跳变。
        passed = bisect.bisect_right(pts_at, pts + 1e-6)
        off = off_at[passed - 1] if passed else self.offset
        if passed >= len(pts_at):
            return off
        p = pts_at[passed]
        prev_pts = pts_at[passed - 1] if passed else 0.0
        if p <= prev_pts + 1e-9:
            return off
        target = before_at[passed] if big_at[passed] else off_at[passed]
        ratio = max(0.0, min(1.0, (pts - prev_pts) / (p - prev_pts)))
        return off + (target - off) * ratio

    def osd_epoch_at(self, pts: float) -> float:
        return self.offset_at(pts) + pts

    def osd_text_at(self, pts: float, with_date: bool = True) -> str:
        try:
            value = _dt.datetime.fromtimestamp(self.osd_epoch_at(pts))
        except (OverflowError, OSError, ValueError):
            return "--:--:--"
        return value.strftime("%Y-%m-%d %H:%M:%S" if with_date else "%H:%M:%S")

    def pts_of_epoch(self, epoch: float) -> float:
        """画面时间 → PTS。跨跳变时按分段偏移量换算。

        注意「空洞」：时钟前跳过去的那段时间，画面上从来没出现过，反查时会在两段
        偏移之间反复横跳（不收敛）。这时取跳变后的第一帧——语义上就是「该时间点
        之后最近的一帧画面」，也正是用户想看的画面。
        """
        if epoch < self.offset:                 # 早于画面首帧
            return epoch - self.offset
        guess = epoch - self.offset
        for _ in range(12):
            if guess < 0:
                break
            new = epoch - self.offset_at(guess)
            if abs(new - guess) < 1e-6:
                return new
            guess = new
        prev_off = self.offset
        for item in self.jumps:                 # 落在被跳过的空洞里
            try:
                p, off = float(item[0]), float(item[1])
                big = bool(item[2]) if len(item) > 2 else False
            except (TypeError, ValueError, IndexError):
                continue
            before = prev_off
            if big and len(item) > 3:
                try:
                    before = float(item[3])
                except (TypeError, ValueError):
                    before = prev_off
            prev_off = off
            if big and before + p + 1e-6 < epoch < off + p - 1e-6:
                return p
        return max(0.0, epoch - self.offset_at(max(0.0, guess)))

    def pts_near_epoch(self, epoch: float, guess: float, duration: float) -> float:
        """回拨让同一画面时间出现多次时，选最接近当前播放位置的一次。"""
        key = (id(self.jumps), len(self.jumps), self.offset)
        cache = self.__dict__.get("_jump_events_cache")
        if cache is None or cache[0] != key:
            cache = (key, self._build_jump_events())
            self.__dict__["_jump_events_cache"] = cache
        events = cache[1]
        cuts = [event["pts"] for event in events
                if 0 < event["pts"] < duration]
        if not cuts:
            return self.pts_of_epoch(epoch)
        matches = []
        boundaries = [0.0, *cuts, duration + 1e-5]
        for left, right in zip(boundaries, boundaries[1:]):
            lo, hi = left, right - 1e-5
            if not self.osd_epoch_at(lo) <= epoch <= self.osd_epoch_at(hi):
                continue
            while hi - lo > 1e-5:
                mid = (lo + hi) / 2.0
                if self.osd_epoch_at(mid) < epoch:
                    lo = mid
                else:
                    hi = mid
            matches.append(hi)
        return min(matches, key=lambda pts: abs(pts - guess)) if matches else self.pts_of_epoch(epoch)

    def jump_events(self) -> list[dict]:
        """把 jumps 表整理成界面 / 日志可直接用的「画面时钟跳变」事件（只留突变）。

        每条：{pts, delta, forward, before, after}
          pts      码流里跳变那一帧的 PTS
          delta    OSD 一次跳过/回拨多少秒（正=前跳，负=回退）
          before   跳变前的画面时间（跳变前后同一 pts 上的 OSD）
          after    跳变后的画面时间

        缓慢漂移（每 200 秒零点几秒）不返回：换算时已逐点修正，画到轨道上只是噪点。
        """
        key = (id(self.jumps), len(self.jumps), self.offset)
        cache = self.__dict__.get("_jump_events_cache")
        if cache is None or cache[0] != key:
            cache = (key, self._build_jump_events())
            self.__dict__["_jump_events_cache"] = cache
        # 返回副本，避免调用方改动事件字典后污染缓存。
        return [dict(event) for event in cache[1]]

    def _build_jump_events(self) -> list[dict]:
        events: list[dict] = []
        prev_off = self.offset
        for item in self.jumps:
            try:
                p, off = float(item[0]), float(item[1])
                big = bool(item[2]) if len(item) > 2 else False
            except (TypeError, ValueError, IndexError):
                continue
            before = prev_off
            if len(item) > 3:                       # 扫描时记下的「跳变前」精确偏移
                try:
                    before = float(item[3])
                except (TypeError, ValueError):
                    before = prev_off
            prev_off = off
            if not big:
                continue
            before_ep = before + p
            after_ep = off + p
            # 跳变量按「画面时间的整秒差」算：OSD 只显示到秒，用户看到的跳变
            # 就是 18:18:15 → 18:19:29（74 秒），不能显示成 73 秒。
            delta = float(math.floor(after_ep) - math.floor(before_ep))
            events.append({
                "pts": p,
                "delta": delta,
                "forward": delta >= 0,
                "before": _epoch_text(before_ep),
                "after": _epoch_text(after_ep),
            })
            if len(item) > 4:
                events[-1]["missing"] = item[4]
        return events

    def missing_time_events(self) -> list[dict]:
        """界面只显示跳过画面时间的前跳，回拨仍参与时间映射。"""
        return [{**event, "delta": event.get("missing", event["delta"])}
                for event in self.jump_events()
                if event.get("missing", event["delta"]) > 0]

    def relative_drift_events(self, master: "ClockAnchor",
                              threshold: float = 0.8) -> list[dict]:
        """相对主镜头累计出超过阈值的慢漂移，返回首次越界位置。"""
        if (not self.ok or not master.ok or not self.samples
                or threshold <= 0):
            return []
        base = self.offset_at(0.0) - master.offset_at(0.0)
        points = sorted({
            round(float(item[0]), 3)
            for item in self.samples
            if item and isinstance(item[0], (int, float))
        })
        events: list[dict] = []
        active = False
        for pts in points:
            delta = (self.offset_at(pts) - master.offset_at(pts)) - base
            if not active and abs(delta) >= threshold:
                events.append({
                    "pts": pts,
                    "delta": delta,
                    "threshold": threshold,
                    "before": _epoch_text(base + master.offset_at(pts) + pts),
                    "after": _epoch_text(self.offset_at(pts) + pts),
                })
                active = True
            elif active and abs(delta) < threshold * 0.5:
                active = False
        return events

    def slow_drift_events(self, threshold: float = 0.8) -> list[dict]:
        """单轨累计 OSD 漂移：跨过硬跳变后建立新基线，不与其它轨道比较。"""
        if not self.ok or not self.samples or threshold <= 0:
            return []
        points = sorted({
            round(float(item[0]), 3)
            for item in self.samples
            if item and isinstance(item[0], (int, float))
        })
        big_jumps = []
        for jump in self.jumps:
            try:
                pts = float(jump[0])
                big = bool(jump[2]) if len(jump) > 2 else False
            except (TypeError, ValueError, IndexError):
                continue
            if big:
                big_jumps.append(pts)
        events: list[dict] = []
        base_pts, base_off = 0.0, self.offset_at(0.0)
        active = False
        for pts in points:
            for jump_pts in big_jumps:
                if base_pts < jump_pts <= pts:
                    base_pts = jump_pts
                    base_off = self.offset_at(jump_pts)
                    active = False
            delta = self.offset_at(pts) - base_off
            if not active and abs(delta) >= threshold:
                events.append({
                    "pts": pts,
                    "delta": delta,
                    "threshold": threshold,
                    "before": _epoch_text(base_off + base_pts),
                    "after": _epoch_text(self.offset_at(pts) + pts),
                })
                active = True
            elif active and abs(delta) < threshold * 0.5:
                active = False
        return events

    def jump_crossing(self, p0: float, p1: float) -> bool:
        """[p0, p1] 之间是否有**突变式**跳变（决定段长要不要按真实内容修正）。

        缓慢漂移（每 200 秒零点几秒）不算：那种误差在落点校正里自然被吸收，如果
        也拿来修正段长，只会让段长随噪声抖一两秒。
        """
        for item in self.jumps:
            try:
                p = float(item[0])
                big = bool(item[2]) if len(item) > 2 else False
            except (TypeError, ValueError, IndexError):
                continue
            if big and p0 + 1e-6 < p <= p1 + 1e-6:
                return True
        return False

    def frame_of_epoch(self, epoch: float, fps: float) -> int:
        """画面时间（epoch 秒）→ 该视频里的帧序号。

        以「OSD 秒跳变帧」为基准换算：基准帧的画面时间正好是整数秒，所以任意
        整秒与它的差都是 fps 的整数倍，round 不会产生浮点累积误差，也不会因为
        各镜头 offset 的细微差别而各自偏一帧。未捕获秒跳变时退回 offset 换算。
        """
        if fps <= 0:
            return -1
        if not self.jumps and self.jump_pts > 0:
            base_frame = int(round(self.jump_pts * fps))
            base_epoch = self.osd_epoch_at(self.jump_pts)   # 恰好是整秒
            return base_frame + int(round((epoch - base_epoch) * fps))
        return int(round(self.pts_of_epoch(epoch) * fps))

    def osd_range_text(self, duration: float) -> str:
        if not self.ok:
            return ""
        return f"{self.osd_text_at(0)} → {self.osd_text_at(duration)}"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ClockAnchor":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in (data or {}).items() if k in known})


# ---------------------------------------------------------------- OCR 引擎
_ocr_lock = threading.Lock()
# 每个扫描线程一个引擎实例；时钟扫描与码流扫描共用 4 路阶段预算。
_infer_lock = threading.Lock()
_anchor_memory: dict[str, dict] = {}
_anchor_memory_lock = threading.Lock()
_anchor_disk_lock = threading.Lock()
_ocr_engine = None
_ocr_failed = False
_engine_local = threading.local()
_engine_generation = 0


def ocr_available() -> bool:
    global _ocr_failed
    if _ocr_engine is not None:
        return True
    if _ocr_failed:
        return False
    try:
        import rapidocr_onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


def _engine_bundle():
    """当前线程的 (引擎, 推理锁)；不同时钟扫描线程各自一个引擎。"""
    global _ocr_engine, _ocr_failed
    bundle = getattr(_engine_local, "bundle", None)
    if (bundle is not None
            and getattr(_engine_local, "generation", -1) == _engine_generation):
        return bundle
    kind = ("prefetch"
            if threading.current_thread().name.startswith("sentinel-next-master-prefetch")
            else "heavy")
    slot = (nullcontext() if threading.current_thread() is threading.main_thread()
            else GATE.slot(kind))
    with slot, _ocr_lock:
        try:
            from rapidocr_onnxruntime import RapidOCR
            engine = RapidOCR(intra_op_num_threads=1, inter_op_num_threads=1)
        except Exception as exc:  # noqa: BLE001
            _ocr_failed = True
            raise RuntimeError(f"OCR 引擎不可用：{exc}") from exc
        _ocr_engine = engine
    bundle = (engine, threading.Lock())
    _engine_local.bundle = bundle
    _engine_local.generation = _engine_generation
    return bundle


def _engine():
    """懒加载 RapidOCR（首次约 1.5s），失败只记一次。"""
    return _engine_bundle()[0]


def release_ocr() -> bool:
    """空闲时卸载 OCR 模型；下次扫描会按需重新加载。"""
    global _ocr_engine, _engine_generation
    with _ocr_lock:
        released = _ocr_engine is not None
        _engine_generation += 1
        _ocr_engine = None
        _engine_local.bundle = None
        _engine_local.generation = _engine_generation
    gc.collect()
    return released


def _normalize(text: str) -> str:
    out = str(text or "")
    for src, dst in _FIX.items():
        out = out.replace(src, dst)
    return out.replace("_", "-").strip()


def parse_osd_text(text: str) -> "_dt.datetime | None":
    """从 OCR 文本里抽出日期时间。允许日期与时间之间没有空格。"""
    s = _normalize(text)
    m = _DT_RE.search(s)
    if not m:
        return None
    try:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    except ValueError:
        return None
    rest = s[m.end():]
    hms = _HMS_RE.search(rest)
    if not hms or hms.group(3) is None:
        # 设备时码恒为「时:分:秒」。缺秒多半是秒前的冒号被识别丢，
        # 此时按 :00 解析会凭空早几十秒，把落点搜索整体带偏，必须视为识别失败。
        return None
    try:
        hour, minute = int(hms.group(1)), int(hms.group(2))
        second = int(hms.group(3)) if hms.group(3) else 0
    except ValueError:
        return None
    if not (1970 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31
            and 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    try:
        return _dt.datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None


def _decode(png: bytes):
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    if not png:
        return None
    return cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR)


class _Ocr:
    """一个视频对应一个实例：第一次全图检测定位时码框，之后只在框内做识别。

    实测定位一次约 0.4s，框内纯识别 12~30ms，比反复全图检测快 50 倍。
    """

    def __init__(self) -> None:
        self.engine, self._infer_lock = _engine_bundle()
        self.roi: tuple[int, int, int, int] | None = None   # x0, y0, x1, y1（原图坐标）
        self.size: tuple[int, int] | None = None
        self._roi_cache: OrderedDict[bytes, tuple[str, float | None]] = OrderedDict()

    # ---- 内部 ----
    @staticmethod
    def _first_text_score(result) -> tuple[str, float | None]:
        """兼容两种返回：检测模式 [[box, text, score], ...]，纯识别 [(text, score), ...]。"""
        if not result:
            return "", None
        item = result[0]
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            if isinstance(item[0], (list, tuple)):
                text = str(item[1])
                score = item[2] if len(item) > 2 else None
            else:
                text = str(item[0])
                score = item[1]
            try:
                return text, float(score) if score is not None else None
            except (TypeError, ValueError):
                return text, None
        return "", None

    @classmethod
    def _first_text(cls, result) -> str:
        return cls._first_text_score(result)[0]

    def _detect(self, img) -> "tuple[int, int, int, int] | None":
        """定位时码框。先看画面上方（时码最常见的位置），找不到再退回全图。

        有些录像是把小字时码烧在画面中部或下方，只扫顶部会整段读不到时间；
        全图检测慢一倍多，但只在顶部失败时才走，正常素材不受影响。
        """
        import cv2
        h, w = img.shape[:2]
        for band in (max(80, int(h * 0.22)), 0):
            top = img[:band, :] if band else img
            scale = min(1.0, 1024.0 / max(1, w))
            probe = (cv2.resize(top, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
                     if scale < 1.0 else top)
            try:
                with getattr(self, "_infer_lock", _infer_lock):
                    result, _ = self.engine(probe)
            except Exception:  # noqa: BLE001
                continue
            for item in result or []:
                box, text = item[0], item[1]
                if parse_osd_text(text) is None:
                    continue
                xs = [float(p[0]) / scale for p in box]
                ys = [float(p[1]) / scale for p in box]
                pad = 6
                return (max(0, int(min(xs)) - pad), max(0, int(min(ys)) - pad),
                        min(w, int(max(xs)) + pad), min(h, int(max(ys)) + pad))
        return None

    def _rec_in_roi_scored(self, img) -> tuple[str, float | None]:
        import cv2
        import numpy as np
        x0, y0, x1, y1 = self.roi  # type: ignore[misc]
        sub = img[y0:y1, x0:x1]
        if sub.size == 0:
            return "", None
        digest = hashlib.blake2b(sub.tobytes(), digest_size=16).digest()
        cached = self._roi_cache.get(digest)
        if cached is not None:
            self._roi_cache.move_to_end(digest)
            return cached
        scale = 48.0 / max(1, sub.shape[0])
        sub = cv2.resize(sub, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        candidates = [sub]
        # 逆光/太阳直射会让时码局部过曝；只在原图识别失败时尝试增强，
        # 正常帧仍然只跑一次，不拖慢常规扫描。
        gray = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
        candidates.append(cv2.cvtColor(clahe, cv2.COLOR_GRAY2BGR))
        for gamma in (0.65, 1.6):
            lut = np.array([((i / 255.0) ** gamma) * 255 for i in range(256)],
                           dtype=np.uint8)
            candidates.append(cv2.cvtColor(cv2.LUT(gray, lut), cv2.COLOR_GRAY2BGR))
        _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        candidates.append(cv2.cvtColor(otsu, cv2.COLOR_GRAY2BGR))
        candidates.append(cv2.cvtColor(255 - otsu, cv2.COLOR_GRAY2BGR))
        best_text, best_score = "", None
        for image in candidates:
            try:
                with getattr(self, "_infer_lock", _infer_lock):
                    result, _ = self.engine(image, use_det=False, use_cls=False,
                                            use_rec=True)
            except Exception:  # noqa: BLE001
                continue
            text, score = self._first_text_score(result)
            if parse_osd_text(text) is not None:
                if (parse_osd_text(best_text) is None or best_score is None
                        or (score is not None and score > best_score)):
                    best_text, best_score = text, score
                if score is None or score >= 0.80:
                    break
            elif not best_text:
                best_text, best_score = text, score
        self._roi_cache[digest] = (best_text, best_score)
        self._roi_cache.move_to_end(digest)
        while len(self._roi_cache) > 512:
            self._roi_cache.popitem(last=False)
        return best_text, best_score

    def _rec_in_roi(self, img) -> str:
        return self._rec_in_roi_scored(img)[0]

    # ---- 对外 ----
    def read_scored(self, png: bytes) -> "tuple[_dt.datetime | None, float | None]":
        # 识别在媒体子进程之外执行，与它们使用相同的后台槽位。
        kind = ("prefetch"
                if threading.current_thread().name.startswith("sentinel-next-master-prefetch")
                else "heavy")
        slot = (nullcontext() if threading.current_thread() is threading.main_thread()
                else GATE.slot(kind))
        with slot:
            return self._read_scored(png)

    def _read_scored(self, png: bytes) -> "tuple[_dt.datetime | None, float | None]":
        img = _decode(png)
        if img is None:
            return None, None
        shape = img.shape[:2]
        if self.roi is not None and self.size == shape:
            text, score = self._rec_in_roi_scored(img)
            value = parse_osd_text(text)
            if value is not None:
                return value, score
            self.roi = None                       # 位置失效，退回全图重新定位
        roi = self._detect(img)
        if roi is None:
            return None, None
        self.roi, self.size = roi, shape
        text, score = self._rec_in_roi_scored(img)
        value = parse_osd_text(text)
        if value is None:                          # 识别失败时用检测结果兜底
            try:
                with getattr(self, "_infer_lock", _infer_lock):
                    result, _ = self.engine(
                        img[: max(80, int(shape[0] * 0.22)), :])
            except Exception:  # noqa: BLE001
                return None, None
            for item in result or []:
                text, score = self._first_text_score([item])
                value = parse_osd_text(text)
                if value is not None:
                    return value, score
            return None, None
        return value, score

    def read(self, png: bytes) -> "_dt.datetime | None":
        return self.read_scored(png)[0]


# ---------------------------------------------------------------- 解码取帧
def _run_frame_pipe(cmd: list[str], timeout: float) -> tuple[list[float], list[bytes]]:
    """执行输出 PNG 管道的 ffmpeg，返回与 showinfo 一一对应的帧。"""
    try:
        cp = run_media(cmd, capture_output=True, timeout=timeout, kind="scan")
    except subprocess.TimeoutExpired:
        return [], []
    data = cp.stdout or b""
    stderr_text = (cp.stderr or b"").decode("utf-8", "replace")
    return _split_frame_pipe(data, stderr_text)


def _split_frame_pipe(data: bytes, stderr_text: str) -> tuple[list[float], list[bytes]]:
    pts = [float(v) for v in _PTS_RE.findall(stderr_text)]
    frames: list[bytes] = []
    pos = 0
    while True:
        start = data.find(_PNG_SIG, pos)
        if start < 0:
            break
        end = data.find(_PNG_SIG, start + len(_PNG_SIG))
        chunk = data[start:end] if end > 0 else data[start:]
        frames.append(chunk)
        if end < 0:
            break
        pos = end

    n = min(len(frames), len(pts))
    return pts[:n], frames[:n]


def _run_frame_pipe_progress(cmd: list[str], timeout: float, duration: float,
                             on_progress=None
                             ) -> tuple[list[float], list[bytes]]:
    """边顺序解码边报告 out_time；超时或尾部报错时保留已解出的完整帧。"""
    try:
        with media_process(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           kind="scan") as cp:
            out_chunks: list[bytes] = []
            err_chunks: list[bytes] = []
            timed_out = False

            def _read_out() -> None:
                while True:
                    chunk = cp.stdout.read(65536) if cp.stdout is not None else b""
                    if not chunk:
                        break
                    out_chunks.append(chunk)

            def _read_err() -> None:
                while True:
                    line = cp.stderr.readline() if cp.stderr is not None else b""
                    if not line:
                        break
                    err_chunks.append(line)
                    text = line.decode("utf-8", "replace").strip()
                    if duration <= 0:
                        continue
                    seconds: float | None = None
                    if text.startswith("out_time_us="):
                        raw = text.split("=", 1)[1]
                        if raw not in ("N/A", ""):
                            try:
                                seconds = int(raw) / 1_000_000.0
                            except ValueError:
                                seconds = None
                    elif text.startswith("out_time="):
                        value = text.split("=", 1)[1]
                        try:
                            h, m, s = value.split(":")
                            seconds = int(h) * 3600 + int(m) * 60 + float(s)
                        except (TypeError, ValueError):
                            seconds = None
                    if seconds is not None and on_progress is not None:
                        try:
                            on_progress(max(0.0, min(0.99, seconds / duration)))
                        except InterruptedError:
                            cp.kill()
                            return
                        except Exception:  # noqa: BLE001
                            pass

            out_thread = threading.Thread(target=_read_out, daemon=True)
            err_thread = threading.Thread(target=_read_err, daemon=True)
            out_thread.start()
            err_thread.start()
            try:
                cp.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                cp.kill()
                cp.wait()
            finally:
                out_thread.join(timeout=2.0)
                err_thread.join(timeout=2.0)
                try:
                    if cp.stdout is not None:
                        cp.stdout.close()
                    if cp.stderr is not None:
                        cp.stderr.close()
                except OSError:
                    pass
            data = b"".join(out_chunks)
            stderr_text = b"".join(err_chunks).decode("utf-8", "replace")
            pts, frames = _split_frame_pipe(data, stderr_text)
            if (timed_out or cp.returncode != 0) and not frames:
                return [], []
            return pts, frames
    except OSError:
        return [], []


def grab_head_frames(path: str, count: int = 48,
                     timeout: float = 120.0) -> tuple[list[float], list[bytes]]:
    """一次调用解出前 count 帧，返回 ([pts_time], [png_bytes])。

    用 image2pipe + showinfo，帧序与 pts 一一对应（-fps_mode passthrough 不做重采样）。
    """
    cmd = [
        ffmpeg_path(), "-hide_banner", "-nostdin", "-v", "info",
        "-i", long_path(path),
        "-frames:v", str(max(1, count)),
        "-vf", "showinfo",
        "-fps_mode", "passthrough",
        "-f", "image2pipe", "-vcodec", "png", "-",
    ]
    return _run_frame_pipe(cmd, timeout)


def grab_frames_window(path: str, start: float, span: float,
                       timeout: float = 60.0,
                       fps: float = 0.0) -> tuple[list[float], list[bytes]]:
    """一次连续解码 [start, start+span]，保留原 PTS 与逐帧 PNG。"""
    if span <= 0:
        return [], []
    vf = "scale='min(960,iw)':-2:flags=fast_bilinear,format=gray"
    if fps > 0:
        vf += f",fps={fps:.3f}"
    vf += ",showinfo"
    cmd = [
        ffmpeg_path(), "-hide_banner", "-nostdin", "-v", "info",
        "-ss", f"{max(0.0, start):.3f}", "-i", long_path(path),
        "-copyts", "-to", f"{max(0.0, start) + span:.3f}",
        "-vf", vf,
        "-fps_mode", "passthrough",
        "-f", "image2pipe", "-vcodec", "png", "-",
    ]
    return _run_frame_pipe(cmd, timeout)


def grab_frame_at(path: str, seconds: float, timeout: float = 60.0) -> tuple[float, bytes]:
    """抽取指定时间附近的一帧，返回 (精确 pts, png)。用于交叉校验。"""
    cmd = [
        ffmpeg_path(), "-hide_banner", "-nostdin", "-v", "info",
        "-ss", f"{max(0.0, seconds):.3f}", "-i", long_path(path),
        "-copyts", "-frames:v", "1",
        "-vf", "showinfo",
        "-fps_mode", "passthrough",
        "-f", "image2pipe", "-vcodec", "png", "-",
    ]
    cp = run_media(cmd, capture_output=True, timeout=timeout, kind="scan")
    pts = [float(v) for v in _PTS_RE.findall(cp.stderr.decode("utf-8", "replace"))]
    data = cp.stdout or b""
    start = data.find(_PNG_SIG)
    return (pts[0] if pts else seconds), (data[start:] if start >= 0 else b"")


def read_clock_boundaries(path: str, duration: float,
                          timeout: float = 60.0) -> tuple[float, float, str]:
    """快速读取一段视频的首尾画面时间，不扫全片。

    合并只需要起点和终点来做排序与重叠裁剪。命中完整时钟缓存时直接使用；
    否则只解码开头少量帧和片尾附近的一帧；失败时由调用方回退到完整 clock 扫描。
    返回 (首帧 epoch, 尾帧 epoch, 错误说明)；成功时错误为空。
    """
    if duration <= 0 or not ocr_available():
        return 0.0, 0.0, "时长无效或 OCR 不可用"
    cached = load_cached_clock(path)
    if cached is not None:
        try:
            return (cached.osd_epoch_at(0.0),
                    cached.osd_epoch_at(max(0.0, duration)), "")
        except (OSError, OverflowError, ValueError):
            pass
    cached_boundary = _cached_anchor_data(_boundary_cache_key(path))
    if isinstance(cached_boundary, dict) and cached_boundary.get("boundary"):
        try:
            return (float(cached_boundary["start"]),
                    float(cached_boundary["end"]), "")
        except (KeyError, TypeError, ValueError):
            pass
    try:
        reader = _Ocr()
    except RuntimeError as exc:
        return 0.0, 0.0, str(exc)
    first = None
    for seconds in (0.0, 0.2, 0.8):
        try:
            _pts, frame = grab_frame_at(path, seconds, timeout=timeout)
            first = reader.read(frame)
        except Exception:  # noqa: BLE001
            first = None
        if first is not None:
            break
    if first is None:
        # 极少数首秒画面还没有 OSD，才回退到连续多帧。
        try:
            _pts, frames = grab_head_frames(path, 12, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            return 0.0, 0.0, f"解码首帧失败：{exc}"
        for frame in frames[:12]:
            first = reader.read(frame)
            if first is not None:
                break
    if first is None:
        return 0.0, 0.0, "首帧未识别到画面时间"
    last = None
    for offset in (0.25, 1.0, 2.0):
        try:
            _pts, frame = grab_frame_at(
                path, max(0.0, duration - offset), timeout=timeout)
            last = reader.read(frame)
        except Exception:  # noqa: BLE001
            last = None
        if last is not None:
            break
    if last is None:
        return 0.0, 0.0, "尾帧未识别到画面时间"
    start, end = first.timestamp(), last.timestamp()
    if end < start:
        return 0.0, 0.0, "尾帧画面时间早于首帧"
    _save_boundary_cache(path, start, end)
    return start, end, ""


def grab_clock_samples(path: str, duration: float, interval: float = 90.0,
                       timeout: float = 0.0, on_progress=None, *, fine: bool = False
                       ) -> tuple[list[float], list[bytes]]:
    """一次顺序解码，只保留约 interval 秒一个的关键帧。

    机械盘上逐点 `-ss` 会造成几十次随机寻道，是长片时钟扫描的主要耗时。
    这里顺序读取并按关键帧抽样，通常每个文件只需一遍 I/O。
    """
    if duration <= 0:
        return [], []
    interval = max(4.0 if fine else 15.0, float(interval))
    limit = timeout if timeout > 0 else max(240.0, min(1200.0, duration * 0.20))
    expr = (
        f"select=isnan(prev_selected_t)+gte(t-prev_selected_t\\,{interval - 0.5:.3f}),"
        "scale=min(960\\,iw):-2:flags=fast_bilinear,format=gray,showinfo"
    )
    cmd = [
        ffmpeg_path(), "-hide_banner", "-nostdin", "-v", "info",
        *([] if fine else ["-skip_frame", "nokey"]), "-i", long_path(path),
        "-vf", expr, "-fps_mode", "passthrough",
        "-progress", "pipe:2", "-stats_period", "0.5",
        "-f", "image2pipe", "-vcodec", "png", "-",
    ]
    return _run_frame_pipe_progress(cmd, limit, duration, on_progress)


# ---------------------------------------------------------------- 锚定
def _scan_for_jump(ocr: "_Ocr", pts: list[float], frames: list[bytes],
                   base_dt: "_dt.datetime") -> tuple[int, int] | None:
    """逐帧找 OSD 秒数跳变的位置，返回 (最后一帧旧值下标, 第一帧新值下标)。

    单帧纯识别只要 10~30ms，逐帧扫一整个窗口也比二分 + 反复全图检测更快更稳。
    """
    known: dict[int, "_dt.datetime | None"] = {0: base_dt}

    def _at(i: int) -> "_dt.datetime | None":
        if i not in known:
            known[i] = ocr.read(frames[i])
        return known[i]

    for idx in range(1, len(frames)):
        value = _at(idx)
        if value is not None and value != base_dt:
            lo = idx - 1
            while lo > 0 and _at(lo) != base_dt:
                lo -= 1
            return lo, idx
    return None


# ---------------------------------------------------------------- 全片跳变扫描
def _epoch_text(epoch: float) -> str:
    try:
        return _dt.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return "--:--:--"


def _bisect_jump(path: str, reader, lo: float, hi: float, off: float,
                 delta: float, frame: float, *, quantized: bool = False,
                 stop_span: float = 0.0
                 ) -> "tuple[float, float] | None":
    """在 (lo, hi) 内二分定位一次 OSD 跳变，返回 (跳变后第一帧 pts, 跳变后 offset)。

    lo 一侧画面时间与 `off` 吻合，hi 一侧偏出 `delta`；用「偏差是否超过一半」
    作为二分判据（跳变可正可负，符号跟着 delta 走）。
    """
    cache: dict[float, "tuple[float, float] | None"] = {}
    window_frames: list[tuple[float, bytes]] | None = None

    def _window_at(t: float):
        nonlocal window_frames
        if not path or window_frames is None:
            return None
        for p_item, png in window_frames:
            if p_item + 1e-4 >= t:
                return p_item, png
        return window_frames[-1] if window_frames else None

    def residual_at(t: float):
        key = round(t, 3)
        if key in cache:
            return cache[key]
        got_win = _window_at(t)
        if got_win is not None:
            p, png = got_win
        else:
            try:
                p, png = grab_frame_at(path, t)
            except Exception:  # noqa: BLE001
                cache[key] = None
                return None
        value = reader.read(png) if png else None
        predicted = math.floor(off + p + 0.0001) if quantized else off + p
        val = None if value is None else (p, value.timestamp() - predicted)
        cache[key] = val
        return val

    half = delta / 2.0
    left, right = float(lo), float(hi)
    limit = stop_span if stop_span > 0 else frame * 1.5
    for _ in range(64):
        if right - left <= limit:
            break
        if path and window_frames is None and right - left <= 4.0 and limit < 1.0:
            try:
                w_pts, w_pngs = grab_frames_window(
                    path, max(0.0, left - frame), (right - left) + frame * 3.0)
                if w_pts and w_pngs:
                    window_frames = list(zip(w_pts, w_pngs))
            except Exception:  # noqa: BLE001
                window_frames = None
        mid = (left + right) / 2.0
        got = residual_at(mid)
        if got is None:                      # 偶发识别失败：挪两帧再试
            got = residual_at(min(hi, mid + frame * 2.0))
            if got is None:
                break
        p_mid, r_mid = got
        crossed = (r_mid > half) if delta > 0 else (r_mid < half)
        if crossed:
            right = min(right, p_mid)
        else:
            left = max(left, p_mid)

    got = residual_at(right) or residual_at(min(hi, right + frame))
    if got is None:
        return None
    p_new, r_new = got
    if abs(r_new - delta) > abs(delta) * 0.5 + 2.0:
        return None                          # 没收敛（区间里可能有多次跳变）
    return p_new, off + r_new


def _confirm_small_step(path, reader, read_at, guess, duration):
    """在候选跳点前后短窗多次读秒，排除整秒量化和缓慢漂移。"""
    start, end = max(0.0, guess - 3.0), min(duration, guess + 3.0)
    points = []
    if path:
        try:
            pts, images = grab_frames_window(path, start, end - start, fps=6.0)
        except (OSError, subprocess.SubprocessError, RuntimeError):
            pts, images = [], []
        last = -math.inf
        for stamp, image in zip(pts, images):
            if stamp - last < 0.14:
                continue
            value = reader.read(image)
            if value is not None:
                points.append((stamp, value.timestamp()))
                last = stamp
    else:
        for index in range(int((end - start) / 0.21)):
            value = read_at(start + index * 0.21, precise=True)
            if value is not None:
                points.append(value)

    def phase(samples):
        offsets = [epoch - stamp for stamp, epoch in samples]
        if len(offsets) < 3 or max(offsets) - min(offsets) > 1.1:
            return None
        return (max(offsets) + min(offsets) + 1.0) / 2

    before = phase([(p, e) for p, e in points if p < guess - 0.9])
    after = phase([(p, e) for p, e in points if p > guess + 0.9])
    if before is None or after is None:
        return None
    step = round(after - before)
    if not step or abs(after - before - step) > 0.35:
        return None
    # 从两端都能稳定解释的读数中定位分界。单帧误读不能单独成为跳点。
    scores = [(int(math.floor(before + p + 0.0001) != e),
               int(math.floor(after + p + 0.0001) != e)) for p, e in points]
    mismatches = sum(right for _, right in scores)
    best = (mismatches, math.inf, math.inf)
    for index, (left, right) in enumerate(scores[:-1], 1):
        mismatches += left - right
        position = points[index][0]
        if abs(position - guess) <= 1.3:
            best = min(best, (mismatches, abs(position - guess), position))
    if not math.isfinite(best[2]):
        return None
    position = guess if abs(step) >= 2 and abs(best[2] - guess) <= 0.25 else best[2]
    missing = 0
    if step > 0:
        gaps = [(abs(p1 - position), p0, p1)
                for (p0, e0), (p1, e1) in zip(points, points[1:])
                if abs(p1 - position) <= 0.45 and 0 < p1 - p0 <= 0.48
                and 1 < e1 - e0 <= step + 1]
        if gaps:
            _, lo, hi = min(gaps)
            if path:
                try:
                    fine_pts, fine_imgs = grab_frames_window(
                        path, max(0.0, lo - 0.05), (hi - lo) + 0.10)
                except (OSError, subprocess.SubprocessError, RuntimeError):
                    fine_pts, fine_imgs = [], []
                fine = [(p, value.timestamp()) for p, image in zip(fine_pts, fine_imgs)
                        if lo <= p <= hi and (value := reader.read(image)) is not None]
            else:
                fine = [got for index in range(math.ceil((hi - lo) * 30) + 1)
                        if (got := read_at(min(hi, lo + index / 30), precise=True)) is not None]
            for (p0, e0), (p1, e1) in zip(fine, fine[1:]):
                if 0 < p1 - p0 <= 0.07 and 1 < e1 - e0 <= step + 1:
                    position = p1
                    missing = int(e1 - e0 - 1)
                    break
    return position, before, before + step, missing


def _clock_scan_steps(duration: float, fine: bool) -> int:
    return max(6, min(1200 if fine else 240,
                      int(math.ceil(duration / (5.0 if fine else 45.0))) + 1))


def scan_clock_jumps(path: str, duration: float, anchor: ClockAnchor,
                     reader=None, steps: int = 0, tol: float = 2.5,
                     jump_min: float = 5.0, on_sample=None, on_decode=None,
                     *, fine: bool = False,
                     ) -> "tuple[list, list]":
    """全片采样，找出所有 OSD 跳变点（录像机中途对时）。

    为什么不能只抽两三个点：跳变可能有好几处，落在没采样的区间就完全看不见，
    后面按单一直线换算会整段偏掉几分钟。

    返回 (jumps, samples)：
      jumps   [[跳变帧 pts, 跳变后 offset], ...] 升序，可直接喂给 ClockAnchor
      samples [[pts, 该点应有画面时间, 实测画面时间, 是否吻合], ...]

    大幅跳变直接定位，小幅跳变先二分找到候选，再用短窗多点确认。
    """
    if duration <= 4.0 or steps < 0:
        return [], []
    if reader is None:
        try:
            reader = _Ocr()
        except RuntimeError:
            return [], []

    # 每 ~45 秒一个采样点，6~240 个：兼顾长片覆盖率与"先跳后回"漏检风险。
    n = steps or _clock_scan_steps(duration, fine)
    interval = duration / max(1, n)
    frame = 1.0 / 30.0
    sample_pts: list[float] = []
    sample_pngs: list[bytes] = []
    if path:
        try:
            sample_pts, sample_pngs = grab_clock_samples(
                path, duration, interval=interval,
                on_progress=on_decode, fine=fine)
        except Exception:  # noqa: BLE001
            sample_pts, sample_pngs = [], []

    max_sample_dist = max(1.0 if fine else 5.0, interval * 0.75)

    def sample_is_supported(p, value):
        if value is None:
            return False
        if anchor.assisted and abs(value.timestamp() - p - off) >= jump_min:
            check = getattr(reader, "confirm", None)
            if check is not None:
                return check(p, value.timestamp())
        return True

    def read_at(t: float, *, precise: bool = False):
        if sample_pngs and not precise:
            best = min(range(len(sample_pts)),
                       key=lambda i: abs(sample_pts[i] - t))
            if abs(sample_pts[best] - t) <= max_sample_dist:
                for idx in (best, best - 1, best + 1):
                    if (0 <= idx < len(sample_pngs)
                            and abs(sample_pts[idx] - t) <= max_sample_dist):
                        value = reader.read(sample_pngs[idx])
                        if sample_is_supported(sample_pts[idx], value):
                            return sample_pts[idx], value.timestamp()
        # OCR 偶尔认空一帧（运动模糊/遮挡），±0.5s、±1.5s 补抽，避免直接跳过采样点
        tried: list[float] = []
        offsets = (0.0, -0.5, 0.5, -1.5, 1.5, -3.0, 3.0, -5.0, 5.0)
        for delta_t in (offsets[:2] if anchor.assisted else offsets):
            tt = min(max(0.0, t + delta_t), max(0.0, duration - 0.05))
            if any(abs(tt - prev) < 0.05 for prev in tried):
                continue
            tried.append(tt)
            try:
                p, png = grab_frame_at(path, tt)
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError("校验画面时间时解码超时") from exc
            except Exception:  # noqa: BLE001
                continue
            value = reader.read(png) if png else None
            if sample_is_supported(p, value):
                return p, value.timestamp()
        return None

    def locate_steps(lo, hi, before, residual, depth=0):
        found = _bisect_jump(path, reader, lo, hi, before, residual, frame)
        if not found:
            return []
        pos, after = found
        earlier = []
        if depth < 3 and pos - lo > 2.0:
            left = read_at(pos - 1.0, precise=True)
            if left is not None:
                lp, ep = left
                delta = ep - lp - before
                if lo < lp < pos and abs(delta) >= jump_min:
                    earlier = locate_steps(lo, lp, before, delta, depth + 1)
        return [*earlier, (pos, after)]

    jumps: list = []
    samples: list = []
    off = anchor.offset
    last_pts = anchor.first_pts if anchor.assisted else 0.0
    rejected_q_residual: float | None = None
    schedule = deque((i, min(max(1.0, duration - 0.3), duration * i / n), False, None)
                     for i in range(1, n + 1))
    while schedule:
        i, t, refined, saved = schedule.popleft()
        if t <= last_pts + 0.5:
            continue
        if on_sample is not None and not refined:
            try:
                on_sample(i, n)
            except InterruptedError:
                raise
            except Exception:  # noqa: BLE001
                on_sample = None
        got = saved if saved is not None else read_at(t, precise=refined and i == 0)
        if not refined and not fine and not steps:
            end = got[0] if got else t
            deviation = abs(got[1] - (off + end)) if got else None
            if (end - last_pts > 9.0 and not (anchor.assisted and deviation is None)
                    and (deviation is None or 1.1 <= deviation < jump_min)):
                count = min(8, math.ceil((end - last_pts) / 5.0))
                schedule.appendleft((i, t, True, got))
                for part in reversed(range(1, count)):
                    sample_at = last_pts + (end - last_pts) * part / count
                    schedule.appendleft((0, sample_at, True, None))
                continue
        if got is None:
            continue
        p, ep = got
        if p <= last_pts + 0.05:
            continue
        anchor_pts, big = p, 0
        missing = None
        pre_off = off                           # 跳变前偏移量，界面要显示「跳了多少秒」
        residual = ep - (off + p)
        quantized = ep - math.floor(off + p + 0.0001)
        same_phase_bias = (
            abs(quantized) == 1
            and rejected_q_residual is not None
            and abs(residual - rejected_q_residual) <= 0.06
        )
        if (quantized and abs(residual) < jump_min and p - last_pts > 2.0
                and not same_phase_bias):
            # 后续由 _confirm_small_step 在 ±3s 窗口内精确定位，二分停在 1.5s 即可
            found = _bisect_jump(path, reader, last_pts, p, off, quantized, frame,
                                 quantized=True, stop_span=1.5)
            if found:
                confirmed = _confirm_small_step(path, reader, read_at, found[0], duration)
                if confirmed and last_pts < confirmed[0] <= p:
                    anchor_pts, pre_off, off, missing = confirmed
                    big = 1
                    rejected_q_residual = None
                else:
                    rejected_q_residual = residual if abs(quantized) == 1 else None
            else:
                rejected_q_residual = residual if abs(quantized) == 1 else None
        elif not quantized:
            rejected_q_residual = None
        search_start = anchor_pts if big else last_pts
        for _attempt in range(3):
            residual = ep - (off + p)
            if abs(residual) < jump_min:
                break
            located = locate_steps(search_start, p, off, residual)
            if not located:
                break
            for pos, offset in located:
                if big:
                    step = [round(anchor_pts, 3), round(off, 3), 1, round(pre_off, 3)]
                    jumps.append(step if missing is None else [*step, missing])
                pre_off = off
                anchor_pts, off = pos, offset
                big = 1
                missing = None
                rejected_q_residual = None
            search_start = anchor_pts
            big = 1
        if not big and abs(residual) >= 1.1:
            # OSD 只有整秒精度，采样点落在秒中间时天然有 -1~0 秒残差。
            # 不足 1.1 秒不能拿来改偏移，否则短片片尾会被误判成时钟漂移。
            off = ep - p                      # 缓慢漂移：按采样点跟进偏移
            rejected_q_residual = None
        step = [round(anchor_pts, 3), round(off, 3), big, round(pre_off, 3)]
        jumps.append(step if missing is None else [*step, missing])
        samples.append([round(p, 3), _epoch_text(off + p), _epoch_text(ep),
                        int(abs(ep - (off + p)) <= tol)])
        last_pts = p
    return jumps, samples


def read_clock(path: str, duration: float = 0.0, use_cache: bool = True,
               scan: bool = True, force: bool = False, on_progress=None, *,
               fine: bool = False, persist: bool = True, peers=()) -> ClockAnchor:
    """读画面内置时间并锚定到 PTS。失败返回 ok=False 的锚点，不抛异常。

    scan=True 时会全片采样，把录像机对时造成的 OSD 跳变全部找出来，存进
    anchor.jumps；换算时按跳变分段取偏移量，跳几次都不会整体偏掉。

    force=True 时忽略缓存重新读 + 重扫（界面上「重扫时钟」用），扫完仍会
    把新结果写回缓存。
    """
    if not ocr_available():
        return ClockAnchor(ok=False, message="未安装 OCR 组件，无法读取画面时间")

    key = _cache_key(path)
    if use_cache and not force:
        cached = _cached_anchor_data(key)
        if cached:
            anchor = ClockAnchor.from_dict(cached)
            if anchor.ok and (not scan or (anchor.scanned and anchor.scan_version == _SCAN_VERSION
                                          and (not fine or anchor.fine_scanned))):
                return ClockAnchor.from_dict(anchor.to_dict())

    def _say(text: str) -> None:
        if on_progress is not None:
            try:
                on_progress(text)
            except InterruptedError:
                raise
            except Exception:  # noqa: BLE001
                pass

    _say("正在解码首帧…")
    try:
        pts, frames = grab_head_frames(path, 48)
    except Exception as exc:  # noqa: BLE001
        return ClockAnchor(ok=False, message=f"解码首帧失败：{exc}")
    if not frames:
        return ClockAnchor(ok=False, message="未能解出画面帧")

    try:
        reader = _Ocr()
    except RuntimeError as exc:
        return ClockAnchor(ok=False, message=str(exc))

    _say("正在识别画面时间…")
    base = None
    base_idx = -1
    for i in range(min(len(frames), 12)):
        base = reader.read(frames[i])
        if base is not None:
            base_idx = i
            break
    recovery = jump = None
    if base is None and scan and duration > 4:
        from .glare import recover_clock
        _say("片头时间不全，正在交叉校准…")
        recovery = recover_clock(path, duration, pts, frames, peers, _say)
    if base is None and recovery is None:
        return ClockAnchor(ok=False, message="画面里未识别到时间水印，无法确认起始时间")

    if recovery:
        anchor, reader = recovery
    else:
        first_pts = pts[base_idx] if base_idx < len(pts) else 0.0
        anchor = ClockAnchor(ok=True, first_osd=base.strftime("%Y-%m-%d %H:%M:%S"),
                             first_pts=first_pts)
        jump = _scan_for_jump(reader, pts[base_idx:], frames[base_idx:], base)
    if not recovery and jump is None:
        # 窗口内没抓到秒跳变：退化为按首帧锚定，误差最多 1 秒
        anchor.offset = base.timestamp() - first_pts
        anchor.jump_error = 1.0
        anchor.message = "未捕获秒跳变，锚定精度约 1 秒"
    elif not recovery:
        lo, hi = jump
        p_old = pts[base_idx + lo]
        p_new = pts[base_idx + hi]
        boundary = base + _dt.timedelta(seconds=1)
        anchor.offset = boundary.timestamp() - p_new
        anchor.jump_pts = p_new
        anchor.jump_error = max(0.0, p_new - p_old)
        anchor.message = f"锚定于 {anchor.osd_text_at(p_new)}，误差 ±{anchor.jump_error * 1000:.0f}ms"

    if duration > 4.0 and scan:
        _say("正在扫描全片时钟…")
        jumps, samples = scan_clock_jumps(
            path, duration, anchor, reader=reader, fine=fine,
            on_sample=lambda i, n: _say(
                f"正在校验全片时钟 {65 + int(34 * i / max(1, n))}%（{i}/{n}）"),
            on_decode=lambda value: _say(
                f"正在顺序扫描全片时钟 {5 + int(value * 60)}%"))
        anchor.jumps = jumps
        points = [anchor.first_pts if anchor.assisted else 0.0,
                  *(float(sample[0]) for sample in samples), duration]
        interval = duration / _clock_scan_steps(duration, fine)
        anchor.scan_blind_ranges.extend([round(a, 2), round(b, 2)] for a, b in zip(points, points[1:])
                                        if b - a > max(5.0, interval * 2.5))
        anchor.scanned = bool(samples) and not anchor.scan_blind_ranges
        anchor.fine_scanned = fine and anchor.scanned
        anchor.scan_version = _SCAN_VERSION
        anchor.samples = samples
        n_missing = len(anchor.missing_time_events())
        n_rollback = sum(ev["delta"] < 0 for ev in anchor.jump_events())
        mode = "精扫跳时" if fine else "快扫跳时"
        anchor.message += f"｜{mode} {len(samples)} 个采样点，缺时 {n_missing} 处，回拨 {n_rollback} 处"
        if not anchor.scanned:
            anchor.message += f"，无法确认 {len(anchor.scan_blind_ranges)} 段（秒）{anchor.scan_blind_ranges[:5]}"
    elif duration > 1.0:
        for ratio in (0.45, 0.85):
            t = max(1.0, min(duration - 0.5, duration * ratio))
            try:
                p, png = grab_frame_at(path, t)
                real = reader.read(png)
            except Exception:  # noqa: BLE001
                continue
            if real is None:
                continue
            predicted = anchor.osd_text_at(p)
            diff = abs((real.timestamp() - anchor.osd_epoch_at(p)))
            anchor.samples.append([round(p, 3), predicted, real.strftime("%Y-%m-%d %H:%M:%S"),
                                   int(diff <= 1.01)])
            if diff > 1.01:
                anchor.message += f"｜注意：{predicted} 处画面显示 {real.strftime('%H:%M:%S')}，时钟可能有跳变"

    # 有对不上的采样点也照常缓存：这些恰恰是带跳变的片子，最需要缓存——
    # 不然每次点它都要全片重扫一遍（采样对不上只是提示「可能有跳变」，不是读失败）
    # 预览可以读缓存，但不能用临时锚点覆盖并发完成的全片扫描。
    if persist and use_cache and anchor.ok and (not scan or duration <= 4.0 or anchor.scanned):
        _save_cache(key, anchor)
    _say("读取完成")
    return anchor


def clock_ranges_to_pts(ranges: list[tuple[float, float]], anchor: ClockAnchor,
                        duration: float, fps: float = 0.0,
                        ) -> tuple[list[tuple[float, float]], list[str], float,
                                   list[tuple[float, float]]]:
    """把用户输入的「画面时间」区间校准到内置时间，再映射成视频 PTS 区间。

    两条硬规则：

    1. **秒级四舍五入**：OSD 只有秒精度，用户看画面抄下来的时间也可能带小数或
       偏半秒，起点/终点统一 round 到最近的整秒，四个镜头用同一套秒数。
    2. **帧数固定**：段内帧数 n = round((止 - 起) × fps)，由秒数算出后不再随
       各镜头各自的时间基准漂移；起点用「秒跳变帧」换算成帧序号，因此同一段在
       四个镜头上帧数完全相同，不会有的多有的少。

    返回 (PTS 区间列表, 提示信息, 当天零点 epoch, 校准后的秒级区间列表)。
    后两项一一对应，用来给段文件/报表打「画面时间」时戳，避免再用 PTS 反推
    （反推会带上不到一帧的锚定残差，四个镜头会各自差几毫秒）。
    超出视频范围的区间会被裁剪并提示；完全落在范围外的直接丢弃。
    """
    notes: list[str] = []
    pairs: list[tuple[float, float]] = []
    if not anchor.ok or not ranges:
        return [], notes, 0.0, pairs

    start_epoch = anchor.osd_epoch_at(0.0)
    try:
        base_day = _dt.datetime.fromtimestamp(start_epoch).date()
    except (OverflowError, OSError, ValueError):
        return [], ["画面时间超出可处理范围"], 0.0, pairs
    day0 = _dt.datetime.combine(base_day, _dt.time()).timestamp()

    out: list[tuple[float, float]] = []
    for begin, finish in ranges:
        sb, sf = float(round(begin)), float(round(finish))
        if abs(sb - begin) > 1e-6 or abs(sf - finish) > 1e-6:
            notes.append(f"按内置时间校准：{_hms_frac(begin)}-{_hms_frac(finish)}"
                         f" → {_hms(sb)}-{_hms(sf)}")
        if sf - sb < 1.0:
            notes.append(f"{_hms(sb)}-{_hms(sf)} 四舍五入到整秒后不足 1 秒，已跳过")
            continue

        if fps > 0:
            frames = int(round((sf - sb) * fps))
        else:
            frames = int(round(sf - sb))
        if frames < 1:
            notes.append(f"{_hms(sb)}-{_hms(sf)} 算不出有效帧数，已跳过")
            continue

        ea = day0 + sb
        # 视频跨零点时，用户填的 00:0x 会比视频起点「早一天」，这里补正
        if ea < start_epoch - 43200.0:
            ea += 86400.0
            sb += 86400.0
            sf += 86400.0

        if fps > 0:
            p0 = anchor.frame_of_epoch(ea, fps) / fps
            p1 = p0 + frames / fps
            # 段内跨过 OSD 跳变：时钟被拨过去的那段时间在码流里不存在，秒数差
            # 不等于真实内容长度。终点按分段换算取真实位置，帧数随之变化；四路
            # 镜头的跳变是同一个时间源，修正后仍等长。
            if anchor.jumps and anchor.jump_crossing(p0, p1):
                real_end = anchor.pts_of_epoch(day0 + sf)
                fixed = int(round((real_end - p0) * fps))
                if fixed > 0:
                    p1 = p0 + fixed / fps
        else:
            p0 = anchor.pts_of_epoch(ea)
            p1 = p0 + float(frames)

        if p1 <= 0.0 or p0 >= duration:
            notes.append(f"{_hms(sb)}-{_hms(sf)} 不在视频画面时间范围内，已跳过")
            continue
        if p0 < 0.0:
            notes.append(f"{_hms(sb)} 早于画面首帧，起点已对齐到画面开头")
            p0 = 0.0
            sb = float(round(anchor.osd_epoch_at(0.0) - day0))
        if p1 > duration:
            notes.append(f"{_hms(sf)} 晚于画面末帧，终点已收拢到视频结尾（该段帧数会少于标称）")
            p1 = duration
            sf = float(round(anchor.osd_epoch_at(p1) - day0))
        if p1 - p0 <= 1e-3:
            notes.append(f"{_hms(sb)}-{_hms(sf)} 落在视频两端之外，已跳过")
            continue
        if any(p0 < b and p1 > a for a, b in getattr(anchor, "scan_blind_ranges", ())):
            notes.append(f"{_hms(sb)}-{_hms(sf)} 存在时钟识别盲区，按首尾画面时间核对")
        out.append((p0, p1))
        pairs.append((sb, sf))

    if not out:
        return [], notes, day0, []

    # 排序会打乱与 pairs 的对应关系，这里按 PTS 一起排
    order = sorted(range(len(out)), key=lambda i: out[i])
    out = [out[i] for i in order]
    pairs = [pairs[i] for i in order]
    for (s1, e1), (s2, _e2) in zip(out, out[1:]):
        if s2 < e1 - 1e-6:
            notes.append("时间段在映射后出现重叠，已按输入顺序处理")
            break
    return out, notes, day0, pairs


def find_pts_for_epoch(path: str, target: float, guess: float, duration: float,
                       fps: float, probe=None, max_span: float = 900.0,
                       ) -> float | None:
    """在视频里定位「画面时间首次 >= target」的那一帧，返回其 PTS（帧对齐）。

    为什么不能只靠线性锚点：录像机中途对时会让 OSD 时间瞬间跳几十秒到几分钟，
    码流丢帧也会让相邻两帧的 OSD 差出好几秒。单一 offset 换算在跳变之后会整体
    偏掉，切出来的段起止就「不准」。

    做法：以线性估算值 guess 为中心向两侧翻倍扩张，找到「画面时间小于目标」和
    「不小于目标」的包围区间，再二分收敛到单帧。OSD 在两次跳变之间单调递增，
    因此二分成立；正向跳变仍是单调的，不会破坏搜索。

    probe(pts) -> epoch|None 可注入，便于单测；默认走 ffmpeg 抽帧 + OCR。
    """
    if fps <= 0 or duration <= 0:
        return None
    frame = 1.0 / fps
    guess = min(max(0.0, guess), duration)
    last_pts = max(0.0, duration - frame)

    injected_probe = (probe is not None
                      and not getattr(probe, "_real_endpoint_probe", False))
    if probe is None:
        try:
            reader = _Ocr()
        except RuntimeError:
            return None
        probe = _frame_probe(path, reader, frame, duration)

    def ask(x: float) -> tuple[float, float | None]:
        """返回 (实际抽到的那一帧的 pts, 该帧画面时间)。"""
        value = probe(x)
        if isinstance(value, (tuple, list)) and len(value) == 2:
            return float(value[0]), value[1]
        return x, value

    # 常见情况下锚点估算已经落在目标秒的第一帧附近。先检查当前帧和相邻帧，
    # 能直接证明“前一帧早于目标、当前帧达到目标”就返回，省掉完整二分。
    r_guess, o_guess = ask(guess)
    if o_guess is not None:
        if o_guess >= target:
            if r_guess <= 1e-6:
                return r_guess
            r_prev, o_prev = ask(max(0.0, r_guess - frame))
            if o_prev is not None and o_prev < target:
                return r_guess
        else:
            r_next, o_next = ask(min(last_pts, r_guess + frame))
            if o_next is not None and o_next >= target:
                return r_next

    # 真实探针返回实际帧 PTS，锚点估算通常已在半秒内，可先用窄窗口；
    # 注入探针可能只返回连续估算值，保留 1 秒窗口以确保二分收敛精度。
    radius = 1.0 if injected_probe else 0.5
    lo = max(0.0, guess - radius)
    hi = min(last_pts, guess + radius)
    r_lo, o_lo = ask(lo)
    r_hi, o_hi = ask(hi)
    if o_lo is None or o_hi is None:
        return None

    # 向左扩张：直到区间左端画面时间早于目标（或已到片头）
    step = radius
    moved = 0.0
    while o_lo >= target and lo > 0.0 and moved < max_span:
        lo = max(0.0, lo - step)
        r_lo, o_lo = ask(lo)
        if o_lo is None:
            return None
        moved += step
        step = min(step * 2.0, 120.0)
    # 向右扩张：直到区间右端画面时间不早于目标（或已到片尾）
    step = radius
    while o_hi < target and hi < last_pts and moved < max_span:
        hi = min(last_pts, hi + step)
        r_hi, o_hi = ask(hi)
        if o_hi is None:
            return None
        moved += step
        step = min(step * 2.0, 120.0)

    if o_lo >= target:
        return 0.0                      # 片头第一帧就已经晚于目标
    if o_hi < target:
        return None                     # 目标晚于整段视频的画面时间

    # 二分：保持 ask(lo).osd < target <= ask(hi).osd，最后返回 hi 那一侧的真实帧
    for _ in range(80):
        if hi - lo <= frame * 0.005:
            break
        mid = (lo + hi) / 2.0
        r_mid, v_mid = ask(mid)
        if v_mid is None:               # 偶发识别失败：往右挪两帧再试一次
            mid = min(hi, mid + frame * 2.0)
            r_mid, v_mid = ask(mid)
            if v_mid is None:
                break
        if v_mid >= target:
            hi, r_hi = mid, r_mid
        else:
            lo, r_lo = mid, r_mid
    return r_hi


def _frame_probe(path: str, reader: "_Ocr", frame_seconds: float = 1.0 / 30.0,
                 duration: float = 0.0, *, nearby: bool = True):
    """抽帧 + 识别 OSD 的探针，返回 (真实帧 pts, 画面时间)，同一位置只算一次。

    曝光过重时单帧 OCR 可能偶发失败，向左右各复查两帧；返回的始终是实际抽到
    的那一帧 PTS，不做插值或估算。真实视频优先一次连续解码约 2 秒窗口，
    同一端点定位中的相邻询问复用 PNG，避免每次启动一个 ffmpeg。
    """
    cache: dict[float, tuple[float, float | None]] = {}
    frame_cache: dict[float, tuple[float, float | None]] = {}
    windows: OrderedDict[int, tuple[float, float, list[tuple[float, bytes]]]] = (
        OrderedDict())
    frame_seconds = max(1e-6, float(frame_seconds))
    last_pts = max(0.0, float(duration) - frame_seconds) if duration > 0 else None
    window_frames = min(72, max(16, int(round(2.0 / frame_seconds))))
    window_span = window_frames * frame_seconds

    def direct_frame(pts: float) -> tuple[float, bytes]:
        return grab_frame_at(path, pts)

    def load_window(pts: float) -> tuple[float, float, list[tuple[float, bytes]]]:
        if not path:
            return pts, pts, []
        for key, item in windows.items():
            lo, hi, _frames = item
            if lo - frame_seconds <= pts <= hi + frame_seconds:
                windows.move_to_end(key)
                return item
        lo = max(0.0, pts - window_span / 2.0)
        if duration > 0:
            lo = min(lo, max(0.0, float(duration) - window_span))
        hi = lo + window_span
        try:
            pts_list, png_list = grab_frames_window(path, lo, window_span)
        except Exception:  # noqa: BLE001
            pts_list, png_list = [], []
        frames = sorted(
            ((float(p), png) for p, png in zip(pts_list, png_list)),
            key=lambda item: item[0],
        )
        item = (lo, hi, frames)
        windows[round(pts, 3)] = item
        while len(windows) > 3:
            windows.popitem(last=False)
        return item

    def read_frame(real: float, png: bytes) -> tuple[float, float | None]:
        key = round(real, 6)
        if key in frame_cache:
            return frame_cache[key]
        scored = getattr(reader, "read_scored", None)
        if callable(scored):
            value, confidence = scored(png)
        else:
            value, confidence = reader.read(png), None
        epoch = (value.timestamp() if value is not None
                 and (confidence is None or confidence >= _MIN_OSD_CONFIDENCE)
                 else None)
        result = (real, epoch)
        frame_cache[key] = result
        frame_cache[round(real, 3)] = result
        return result

    def read_at(pts: float) -> tuple[float, float | None]:
        key = round(pts, 3)
        if key in frame_cache:
            return frame_cache[key]
        _lo, _hi, frames = load_window(pts)
        for real, png in frames:
            if real + 1e-4 >= pts:
                return read_frame(real, png)
        try:
            real, png = direct_frame(pts)
        except Exception:  # noqa: BLE001
            frame_cache[key] = (pts, None)
            return frame_cache[key]
        if not png:
            frame_cache[key] = (pts, None)
            return frame_cache[key]
        return read_frame(real, png)

    def raw(pts: float) -> tuple[float, float | None]:
        first = read_at(pts)
        if first[1] is not None or not nearby:
            return first
        for step in (-1.0, 1.0, -2.0, 2.0):
            near = pts + step * frame_seconds
            if last_pts is not None:
                near = min(last_pts, max(0.0, near))
            real, epoch = read_at(near)
            if epoch is not None:
                return real, epoch
        return first[0], None

    probe_lock = threading.Lock()

    def probe(pts: float) -> tuple[float, float | None]:
        key = round(pts, 3)
        # 窗口和帧缓存只在本探针内串行，其他源文件仍可继续。
        with probe_lock:
            if key not in cache:
                cache[key] = raw(pts)
            return cache[key]

    probe._real_endpoint_probe = True  # type: ignore[attr-defined]
    return probe


def clock_stamp(day0: float, seconds: float, with_date: bool = True) -> str:
    """当天秒数 → `YYYY-MM-DD HH:MM:SS`（报表 / 日志用，永远按内置时间口径）。"""
    try:
        value = _dt.datetime.fromtimestamp(day0 + seconds)
    except (OverflowError, OSError, ValueError):
        return "--:--:--"
    return value.strftime("%Y-%m-%d %H:%M:%S" if with_date else "%H:%M:%S")


def _hms(seconds: float) -> str:
    total = int(round(seconds)) % 86400
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def _hms_frac(seconds: float) -> str:
    """带毫秒的时:分:秒，用来显示用户原始输入，让校准前后能看出差别。"""
    total = max(0.0, seconds) % 86400
    h = int(total // 3600)
    m = int((total % 3600) // 60)
    return f"{h:02d}:{m:02d}:{total % 60:06.3f}"


# ---------------------------------------------------------------- 缓存
def _cache_key(path: str) -> str:
    try:
        st = os.stat(path)
        return f"{os.path.normcase(os.path.abspath(path))}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        return os.path.normcase(os.path.abspath(path))


def _cache_path() -> str:
    return os.path.join(config_dir(), _CACHE_NAME)


def _load_cache() -> dict:
    try:
        with open(_cache_path(), "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _cached_anchor_data(key: str) -> dict | None:
    """进程内只解析一次；仍按路径+大小+mtime 的文件键失效。"""
    memory_key = os.path.normcase(os.path.abspath(_cache_path())) + "|" + key
    with _anchor_memory_lock:
        cached = _anchor_memory.get(memory_key)
    if isinstance(cached, dict):
        return cached
    data = _load_cache().get(key)
    if not isinstance(data, dict):
        return None
    with _anchor_memory_lock:
        _anchor_memory[memory_key] = data
    return data


def _save_cache(key: str, anchor: ClockAnchor) -> None:
    payload = anchor.to_dict()
    memory_key = os.path.normcase(os.path.abspath(_cache_path())) + "|" + key
    with _anchor_memory_lock:
        _anchor_memory[memory_key] = payload
    with _anchor_disk_lock:
        try:
            data = _load_cache()
            data[key] = payload
            os.makedirs(config_dir(), exist_ok=True)
            path = _cache_path()
            temp = path + ".tmp"
            with open(temp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(temp, path)
        except OSError:
            pass


def _boundary_cache_key(path: str) -> str:
    return "boundary|" + _cache_key(path)


def _save_boundary_cache(path: str, start: float, end: float) -> None:
    key = _boundary_cache_key(path)
    payload = {"boundary": True, "start": float(start), "end": float(end)}
    memory_key = os.path.normcase(os.path.abspath(_cache_path())) + "|" + key
    with _anchor_memory_lock:
        _anchor_memory[memory_key] = payload
    with _anchor_disk_lock:
        try:
            data = _load_cache()
            data[key] = payload
            os.makedirs(config_dir(), exist_ok=True)
            target = _cache_path()
            temp = target + ".tmp"
            with open(temp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(temp, target)
        except OSError:
            pass


def load_cached_clock(path: str) -> ClockAnchor | None:
    """只读已有缓存；未命中直接返回 None，不触发 OCR。"""
    data = _cached_anchor_data(_cache_key(path))
    if not isinstance(data, dict):
        return None
    anchor = ClockAnchor.from_dict(data)
    return anchor if anchor.ok else None


def clear_cache() -> None:
    with _anchor_memory_lock:
        _anchor_memory.clear()
    try:
        os.remove(_cache_path())
    except OSError:
        pass
