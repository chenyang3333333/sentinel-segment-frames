"""切点规划：纯算法，不依赖 Qt、不读文件，可独立单测。

核心不变式：
    segs[0].start == 0
    segs[-1].end == duration
    segs[i].end == segs[i+1].start   （同一个边界值，不是近似）
因此相邻段结构上不可能重叠或留缝。
"""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field

from .timecode import parse_cut_lines, parse_timecode


@dataclass(frozen=True)
class Segment:
    idx: int
    start: float
    end: float
    target_start: float
    frames: int
    ext: str = ""
    target_end: float = 0.0
    ts_offset: float = -1.0      # 段文件时间戳基准；<0 表示沿用 start（视频内相对时间）
    ts_end: float = -1.0         # 段名用的标称画面终点；<0 表示按 ts_base+dur 推算
    bound_photos: bool = False   # 主镜头同步任务只在成品的实际片长内抽帧
    photo_limit: int = -1        # 跟随镜头以主镜头实际抽帧张数为上限
    sample_span: float = 0.0    # 跨时钟跳变的手选段按实际画面时长抽帧

    @property
    def dur(self) -> float:
        return self.end - self.start

    @property
    def ts_base(self) -> float:
        """段文件起始时间戳：按画面时间切分时用画面时间，保证播放器时间轴与画面一致。"""
        return self.start if self.ts_offset < 0 else self.ts_offset

    @property
    def snap_dev(self) -> float:
        """实际起点减目标切点，负值表示提前。"""
        return self.start - self.target_start


@dataclass
class PlanStats:
    mode: str = "copy"
    policy: str = "floor"
    targets: int = 0
    collapsed: int = 0
    tail_dropped: int = 0
    max_dev: float = 0.0
    mean_abs_dev: float = 0.0
    gop_max: float = 0.0
    warnings: list[str] = field(default_factory=list)


def resolve_targets(mode: str, duration: float, seg_length: float,
                    cuts_text: str = "", fps: float = 25.0) -> list[float]:
    """把用户输入翻译成目标切点列表（不含 0 与 duration，升序）。"""
    frame = 1.0 / fps if fps else 0.04
    raw: list[float] = []
    if mode == "custom":
        raw = parse_cut_lines(cuts_text)
    else:
        if seg_length <= frame:
            return []
        t = seg_length
        while t < duration - frame * 0.5:
            raw.append(t)
            t += seg_length
    out: list[float] = []
    for t in raw:
        if t <= frame * 0.5 or t >= duration - frame * 0.5:
            continue
        if not out or abs(t - out[-1]) > 1e-6:
            out.append(t)
    return out


def _snap(t: float, keys: list[float], policy: str, duration: float) -> float:
    if not keys:
        return t
    if policy == "nearest":
        i = bisect.bisect_left(keys, t)
        cands = [k for k in (keys[i - 1] if i > 0 else None,
                             keys[i] if i < len(keys) else None) if k is not None]
        return min(cands, key=lambda k: abs(k - t)) if cands else t
    if policy == "ceil":
        i = bisect.bisect_left(keys, t - 1e-9)
        return keys[i] if i < len(keys) else duration
    # floor：不超过目标时刻的最大关键帧
    i = bisect.bisect_right(keys, t + 1e-9) - 1
    return keys[i] if i >= 0 else 0.0


def plan_copy(targets: list[float], keys: list[float], duration: float, fps: float,
              policy: str = "floor", min_tail: float = 30.0) -> tuple[list[Segment], PlanStats]:
    """无损流复制规划：按关键帧 floor 吸附，共享边界数组。"""
    frame = 1.0 / fps if fps else 0.04
    stats = PlanStats(mode="copy", policy=policy, targets=len(targets))

    bounds: list[float] = [0.0]
    bound_targets: list[float] = [0.0]
    for t in targets:
        s = _snap(t, keys, policy, duration)
        if s <= bounds[-1] + frame * 1.5:
            stats.collapsed += 1
            continue
        if s >= duration - frame * 1.5:
            stats.tail_dropped += 1
            continue
        bounds.append(s)
        bound_targets.append(t)

    if min_tail > 0 and len(bounds) >= 2 and (duration - bounds[-1]) < min_tail:
        dropped_tail = duration - bounds[-1]
        bounds.pop()
        bound_targets.pop()
        stats.tail_dropped += 1
        stats.warnings.append(f"尾段仅 {dropped_tail:.1f}s（<{min_tail:.0f}s），已并入上一段")

    bounds.append(duration)
    bound_targets.append(duration)

    segs: list[Segment] = []
    for i in range(len(bounds) - 1):
        start, end = bounds[i], bounds[i + 1]
        segs.append(Segment(
            idx=i + 1, start=start, end=end,
            target_start=bound_targets[i],
            target_end=bound_targets[i + 1],
            frames=int(round((end - start) * fps)),
        ))

    devs = [abs(s.start - s.target_start) for s in segs if s.target_start > 0]
    stats.max_dev = max(devs) if devs else 0.0
    stats.mean_abs_dev = (sum(devs) / len(devs)) if devs else 0.0
    if stats.collapsed:
        stats.warnings.append(
            f"{stats.collapsed} 个切点因段长小于关键帧间隔被合并，建议改用精确重编码模式")
    if targets and stats.max_dev > 0.5:
        stats.warnings.append(f"最大吸附偏差 {stats.max_dev:.2f}s（由关键帧间隔决定）")
    return segs, stats


def plan_encode(targets: list[float], duration: float, fps: float,
                min_tail: float = 30.0) -> tuple[list[Segment], PlanStats]:
    """精确重编码规划：按帧序号切，段内帧数严格等于 idx 差。"""
    stats = PlanStats(mode="encode", policy="frame", targets=len(targets))
    frame = 1.0 / fps if fps else 0.04

    frames_total = int(round(duration * fps))
    cuts = [0]
    cut_targets = [0.0]
    for t in targets:
        idx = int(round(t * fps))
        if idx <= cuts[-1] or idx >= frames_total:
            stats.collapsed += 1
            continue
        cuts.append(idx)
        cut_targets.append(idx / fps)

    if min_tail > 0 and len(cuts) >= 2 and (frames_total - cuts[-1]) / fps < min_tail:
        cuts.pop()
        cut_targets.pop()
        stats.tail_dropped += 1
        stats.warnings.append(f"尾段短于 {min_tail:.0f}s，已并入上一段")

    cuts.append(frames_total)
    cut_targets.append(duration)

    segs: list[Segment] = []
    for i in range(len(cuts) - 1):
        start = cuts[i] / fps
        end = cuts[i + 1] / fps
        segs.append(Segment(
            idx=i + 1, start=start, end=end,
            target_start=cut_targets[i],
            target_end=cut_targets[i + 1],
            frames=cuts[i + 1] - cuts[i],
        ))

    devs = [abs(s.start - s.target_start) for s in segs if s.target_start > 0]
    stats.max_dev = max(devs) if devs else 0.0
    stats.mean_abs_dev = (sum(devs) / len(devs)) if devs else 0.0
    if stats.collapsed:
        stats.warnings.append(f"{stats.collapsed} 个切点过近被合并")
    return segs, stats


def plan(mode: str, targets: list[float], destination_duration: float, fps: float,
         keys: list[float] | None = None, policy: str = "floor",
         min_tail: float = 30.0) -> tuple[list[Segment], PlanStats]:
    """按精度模式分派。"""
    if mode == "encode":
        return plan_encode(targets, destination_duration, fps, min_tail)
    return plan_copy(targets, keys or [], destination_duration, fps, policy, min_tail)


def parse_ranges(text: str) -> list[tuple[float, float]]:
    """解析时间段列表，每行 `起点-终点`。

    支持 00:00:00-00:10:00、600-1200、00:00:00~00:10:00、00:00:00 至 00:10:00、
         5分10秒-6分、1h2m-1h3m。
    区间分隔符不只短横线，所以时间内部不要再用短横线（用冒号或单位写法）。
    """
    out: list[tuple[float, float]] = []
    for raw in re.split(r"[\r\n;；]+", text or ""):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts: list[str] | None = None
        for sep in ("~", "～", "至", "→"):
            if sep in line:
                parts = line.split(sep)
                break
        if parts is None:
            parts = line.split("-")
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            raise ValueError(f"无法解析时间段「{line}」，请写成 起-止（时间用 00:00:00 形式）")
        start = parse_timecode(parts[0].strip())
        end = parse_timecode(parts[1].strip())
        if end <= start:
            raise ValueError(f"时间段「{line}」的结束时间必须大于开始时间")
        out.append((start, end))
    out.sort()
    for (s1, e1), (s2, e2) in zip(out, out[1:]):
        if s2 < e1 - 1e-6:
            raise ValueError(f"时间段重叠：{s1:.1f}-{e1:.1f} 与 {s2:.1f}-{e2:.1f}")
    return out


def plan_ranges(ranges: list[tuple[float, float]], keys: list[float], duration: float,
                fps: float, policy: str = "floor", mode: str = "copy",
                ) -> tuple[list[Segment], PlanStats]:
    """按用户输入的若干时间段切分；段与段之间允许留空，不允许重叠。"""
    frame = 1.0 / fps if fps else 0.04
    stats = PlanStats(mode=mode, policy=policy if mode == "copy" else "frame",
                      targets=len(ranges))
    segs: list[Segment] = []
    tail_gap = 0.0
    for rs, re_ in ranges:
        rs = max(0.0, min(rs, duration))
        re_ = min(re_, duration)
        if re_ <= rs + frame * 0.5:
            stats.collapsed += 1
            continue
        if mode == "encode":
            # 加 1e-6 帧的容差：输入可能正好落在帧边界（如 900/30 秒），
            # 浮点乘法偶尔会算出 899.9999999，round 成上一帧会让相邻镜头差一帧。
            a = int(round(rs * fps + 1e-6))
            b = int(round(re_ * fps + 1e-6))
            if b <= a:
                stats.collapsed += 1
                continue
            start, end, frames = a / fps, b / fps, b - a
        else:
            start = _snap(rs, keys, policy, duration)
            end = _snap(re_, keys, policy, duration)
            if end <= start + frame * 1.5:
                stats.collapsed += 1
                continue
            frames = int(round((end - start) * fps))
            tail_gap = max(tail_gap, re_ - end)
        segs.append(Segment(
            idx=len(segs) + 1, start=start, end=end,
            target_start=rs, target_end=re_, frames=frames,
        ))

    devs = [abs(s.start - s.target_start) for s in segs]
    stats.max_dev = max(devs) if devs else 0.0
    stats.mean_abs_dev = (sum(devs) / len(devs)) if devs else 0.0
    if stats.collapsed:
        stats.warnings.append(
            f"{stats.collapsed} 个时间段过短或落到同一关键帧，已跳过")
    if mode == "copy" and tail_gap > 0.5:
        stats.warnings.append(
            f"无损模式下段尾最多比输入时间早 {tail_gap:.2f}s（关键帧边界限制）")
    if not segs:
        stats.warnings.append("没有可切分的时间段")
    return segs, stats
