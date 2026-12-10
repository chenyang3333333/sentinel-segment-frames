"""本地节日彩蛋日期计算。"""
from __future__ import annotations

import datetime as dt


def christmas_egg_active(now: dt.datetime | None = None) -> bool:
    value = now or dt.datetime.now()
    return value.month == 12 and value.day == 25


def milliseconds_until_next_day(now: dt.datetime | None = None) -> int:
    value = now or dt.datetime.now()
    tomorrow = dt.datetime.combine(
        value.date() + dt.timedelta(days=1), dt.time.min)
    return max(1000, int((tomorrow - value).total_seconds() * 1000))
