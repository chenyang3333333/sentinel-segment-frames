from __future__ import annotations

import datetime as _dt
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.clock import ClockAnchor  # noqa: E402
from src.ui.task_geometry import TaskGeometryCache  # noqa: E402

DAY = _dt.datetime(2026, 11, 9).timestamp()
TOD = 17 * 3600 + 4 * 60 + 50


class TaskGeometryCacheTest(unittest.TestCase):
    def test_cache_is_scoped_to_master_clock_and_invalidates(self):
        cache = TaskGeometryCache()
        anchor = ClockAnchor(ok=True, offset=DAY + TOD)
        info = SimpleNamespace(duration=600.0, fps_float=30.0)

        first = cache.segments(
            r"D:\素材\02前.mp4", anchor, info, "17:05:00-17:05:10")
        second = cache.segments(
            r"D:\素材\02前.mp4", anchor, info, "17:05:00-17:05:10")

        self.assertEqual(len(first), 1)
        self.assertIs(first, second)
        self.assertAlmostEqual(first[0].start, 10.0, places=3)
        self.assertAlmostEqual(first[0].end, 20.0, places=3)

        cache.clear(r"D:\素材\02前.mp4")
        rebuilt = cache.segments(
            r"D:\素材\02前.mp4", anchor, info, "17:05:00-17:05:10")
        self.assertEqual(
            [(round(s.start, 3), round(s.end, 3)) for s in rebuilt],
            [(10.0, 20.0)])


if __name__ == "__main__":
    unittest.main()
