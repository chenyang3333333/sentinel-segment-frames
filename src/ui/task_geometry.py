"""任务区间几何缓存：任务只按自己的主镜头计算，预览切轨不重算。"""
from __future__ import annotations

import os
from collections import OrderedDict
from dataclasses import replace

from ..clock import clock_ranges_to_pts
from ..planner import Segment, plan_ranges
from ..timecode import parse_clock_ranges


class TaskGeometryCache:
    """缓存每条任务在其主镜头坐标系里的规划段。"""

    def __init__(self, max_entries: int = 1024) -> None:
        self.max_entries = max(32, int(max_entries))
        self._items: OrderedDict[tuple, tuple[Segment, ...]] = OrderedDict()

    @staticmethod
    def _path_key(path: str) -> str:
        return os.path.normcase(os.path.abspath(path)) if path else ""

    def clear(self, path: str = "") -> None:
        if not path:
            self._items.clear()
            return
        key = self._path_key(path)
        for cache_key in [k for k in self._items if k[0] == key]:
            self._items.pop(cache_key, None)

    def segments(self, master_path: str, anchor, info,
                 ranges_text: str) -> tuple[Segment, ...]:
        ranges_text = str(ranges_text or "").strip()
        if not master_path or anchor is None or not getattr(anchor, "ok", False) \
                or info is None or not ranges_text:
            return ()
        key = (
            self._path_key(master_path),
            id(anchor),
            float(info.duration),
            float(info.fps_float),
            ranges_text,
        )
        cached = self._items.get(key)
        if cached is not None:
            self._items.move_to_end(key)
            return cached
        try:
            ranges_osd = parse_clock_ranges(ranges_text)
            ranges, _notes, _day0, pairs = clock_ranges_to_pts(
                ranges_osd, anchor, info.duration, info.fps_float)
            if not ranges:
                return ()
            segs, _stats = plan_ranges(
                ranges, [], info.duration, info.fps_float, "floor", "encode")
            if len(pairs) == len(segs):
                segs = [replace(seg, ts_offset=pair[0])
                        for seg, pair in zip(segs, pairs)]
        except (OSError, OverflowError, TypeError, ValueError):
            return ()
        cached = tuple(segs)
        self._items[key] = cached
        self._items.move_to_end(key)
        while len(self._items) > self.max_entries:
            self._items.popitem(last=False)
        return cached
