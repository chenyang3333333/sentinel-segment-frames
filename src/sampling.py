"""抽帧采样点计算：四种模式统一成「段内偏移秒」序列。

四种模式（口径与甲方 v2.0 一致）：
    time   每 N 秒 1 张（默认，首张落在段首）
    fps    每秒 N 张
    frame  每 N 帧取 1 帧（帧号严格对应）
    count  指定总张数 M，按时间中点均匀取样（1/2M, 3/2M… 避开片头片尾）

时间型与每秒张数型按统一内置时间段计算，避免不同帧率或慢漂移让同一段
一路 10 张、另一路 11 张；按帧型仍严格使用本镜头的帧号口径。
"""
from __future__ import annotations

import math

MODES = ("time", "fps", "frame", "count")

MODE_LABELS = {
    "time": "每 N 秒 1 张",
    "fps": "每秒 N 张",
    "frame": "每 N 帧 1 张",
    "count": "每段指定张数",
}

MODE_HINTS = {
    "time": "段内每 N 秒一张，可填小数，首张在段首",
    "fps": "每秒抽 N 张，超过源帧率会自动收到上限",
    "frame": "每 N 帧取一帧，帧号与源视频严格对应",
    "count": "每段固定 N 张，按时间中点均匀分布",
}

# 段尾这一帧属于下一段的首帧，抽到就停
_END_GUARD = 1e-6


def count_for_step(frames: int, step: float) -> int:
    """按「每 step 帧一张」算张数（原 interval_count 的公式，逐位保持不变）。"""
    if step <= 0 or frames <= 0:
        return 0
    return int(math.floor((frames - 1) / step + 1e-9)) + 1


def step_frames(mode: str, value: float, fps: float) -> float:
    """每种模式换算成「每张跨多少帧」。"""
    if mode == "time":
        return value * fps
    if mode == "fps":
        return fps / value if value > 0 else 0.0
    if mode == "frame":
        return float(value)
    return 0.0


def normalize(mode: str, value: float, dur: float, frames: int,
              fps: float) -> tuple[float, list[str]]:
    """把明显不合理的参数收拢到可执行范围，并把调整原因带回界面/日志。"""
    notes: list[str] = []
    value = float(value or 0)
    if mode == "fps":
        if fps > 0 and value > fps:
            notes.append(f"每秒 {value:g} 张超过源帧率 {fps:g}，已收到 {fps:g} 张/秒")
            value = fps
        if value <= 0:
            value = 1.0
            notes.append("每秒张数必须大于 0，已按 1 张/秒处理")
    elif mode == "frame":
        value = max(1.0, round(value))
    elif mode == "count":
        n = max(1, int(round(value)))
        if frames > 0 and n > frames:
            notes.append(f"指定 {n} 张超过本段帧数 {frames}，已收到 {frames} 张")
            n = frames
        value = float(max(1, n))
    else:                                   # time
        if value < 0:
            value = 0.0
    return value, notes


def build_offsets(mode: str, value: float, dur: float, frames: int, fps: float,
                  skip_first: bool = False) -> list[tuple[int, float]]:
    """返回 [(序号, 段内偏移秒)]；序号从 1 起，跳过首帧时首条序号为 2（保持旧行为）。"""
    if mode not in MODES or dur <= 0:
        return []
    value, _ = normalize(mode, value, dur, frames, fps)
    if value <= 0:
        return []

    if mode == "count":
        total = int(round(value))
        if total <= 0:
            return []
        step = dur / total
        pairs = [(k + 1, (k + 0.5) * step) for k in range(total)]
    elif mode == "frame":
        step = step_frames(mode, value, fps)
        if step <= 0 or frames <= 0:
            return []
        total = count_for_step(frames, step)
        offsets = [k * value / fps for k in range(total)]
        pairs = [(k + 1, offset) for k, offset in enumerate(offsets)
                 if offset < dur - _END_GUARD]
    else:
        step_seconds = value if mode == "time" else 1.0 / value
        if step_seconds <= 0:
            return []
        pairs = []
        k = 0
        offset = 0.0
        while offset < dur - _END_GUARD:
            pairs.append((k + 1, offset))
            k += 1
            offset = k * step_seconds

    if skip_first:
        pairs = pairs[1:]
    return pairs


def expected_count(mode: str, value: float, dur: float, frames: int, fps: float,
                   skip_first: bool = False) -> int:
    """期望张数：与 build_offsets 同源，供 worker 校验。"""
    return len(build_offsets(mode, value, dur, frames, fps, skip_first))


def strategy(mode: str, value: float, dur: float, frames: int, fps: float,
             dense_threshold: int = 240) -> str:
    """稀疏（逐点 seek）还是密集（一次解码）。"""
    n = expected_count(mode, value, dur, frames, fps)
    if mode != "count" and n > max(1, dense_threshold) and dur >= 60.0:
        return "dense"
    return "sparse"
