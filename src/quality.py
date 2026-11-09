"""图片质量刻度换算：1~100（越大越清晰）↔ ffmpeg 的 -q:v 2~31（越小越清晰）。

甲方工具用 1~100，用户看到的也是「清晰度」而不是反直觉的 q:v；
内部依旧交给 ffmpeg 的 -q:v，换算关系保持单调线性：
    100 → 2    92 → 4    95 → 3    1 → 31
"""
from __future__ import annotations

QV_MIN = 2
QV_MAX = 31
PCT_MIN = 1
PCT_MAX = 100


def clamp_pct(pct: float) -> int:
    return max(PCT_MIN, min(PCT_MAX, int(round(float(pct)))))


def pct_to_qv(pct: float) -> int:
    """1~100 → 2~31（100 最清晰）。"""
    p = clamp_pct(pct)
    qv = QV_MIN + (PCT_MAX - p) * (QV_MAX - QV_MIN) / (PCT_MAX - PCT_MIN)
    return max(QV_MIN, min(QV_MAX, int(round(qv))))


def qv_to_pct(qv: float) -> int:
    """2~31 → 1~100，供旧配置迁移（旧默认 q:v 2 会变成 100，不偷降画质）。"""
    q = max(QV_MIN, min(QV_MAX, int(round(float(qv)))))
    pct = PCT_MAX - (q - QV_MIN) * (PCT_MAX - PCT_MIN) / (QV_MAX - QV_MIN)
    return clamp_pct(pct)
