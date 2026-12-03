"""任务资源占用日志的采样值回归。"""
from __future__ import annotations

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.worker import _ResourceSampler  # noqa: E402


class ResourceSamplerTest(unittest.TestCase):
    def test_sampler_reports_cpu_memory_and_available_memory(self):
        sampler = _ResourceSampler().start()
        time.sleep(0.6)
        stats = sampler.stop()

        self.assertEqual(
            set(stats),
            {"cpu_avg", "cpu_peak", "memory_peak_mb", "available_min_gb"},
        )
        self.assertGreaterEqual(stats["cpu_avg"], 0.0)
        self.assertGreaterEqual(stats["cpu_peak"], stats["cpu_avg"])
        self.assertLessEqual(stats["cpu_peak"], 100.0)
        self.assertGreater(stats["memory_peak_mb"], 0.0)
        self.assertGreaterEqual(stats["available_min_gb"], 0.0)


if __name__ == "__main__":
    unittest.main()
