"""运行期浮动并发：高低负载、内存和输出优先策略。"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.adaptive_load import AdaptiveConcurrency
from src.proc_guard import _Gate


class AdaptiveConcurrencyTest(unittest.TestCase):
    def test_idle_cpu_does_not_toggle_scan_while_heavy_recovers(self):
        control = AdaptiveConcurrency(heavy=1, scan=2)
        values = [control.update(base_heavy=4, base_scan=2, cpu_percent=1,
                                 available_gb=8.8, output_active=False, now=t).scan
                  for t in range(10, 41, 5)]
        self.assertEqual(values, [2, 3, 3, 3, 3, 3, 3])

    def test_busy_encoder_only_reduces_after_sustained_decline(self):
        control = AdaptiveConcurrency(heavy=3, scan=1)
        results = [control.update(base_heavy=3, base_scan=1, cpu_percent=95,
                                  available_gb=10, output_active=True,
                                  throughput=speed, now=i*5).heavy
                   for i, speed in enumerate((5, 5, 3, 3))]
        self.assertEqual(results, [3, 3, 3, 2])

    def test_high_cpu_reduces_heavy_slots_immediately(self):
        control = AdaptiveConcurrency(heavy=3, scan=2)
        target = control.update(
            base_heavy=3, base_scan=2, cpu_percent=92,
            available_gb=16, output_active=True, now=10)
        self.assertEqual(target.heavy, 2)
        self.assertEqual(target.scan, 1)
        self.assertIn("CPU 高", target.reason)

    def test_low_memory_forces_single_heavy_and_scan(self):
        control = AdaptiveConcurrency(heavy=3, scan=3)
        target = control.update(
            base_heavy=3, base_scan=3, cpu_percent=35,
            available_gb=1.2, output_active=False, now=10)
        self.assertEqual(target.heavy, 1)
        self.assertEqual(target.scan, 1)
        self.assertIn("可用内存低", target.reason)

    def test_scan_boosts_only_after_sustained_low_load_without_output(self):
        control = AdaptiveConcurrency(heavy=2, scan=1)
        first = control.update(
            base_heavy=3, base_scan=1, cpu_percent=40,
            available_gb=12, output_active=False, now=10)
        self.assertEqual(first.scan, 1)
        second = control.update(
            base_heavy=3, base_scan=1, cpu_percent=40,
            available_gb=12, output_active=False, now=30)
        self.assertEqual(second.scan, 3)
        self.assertEqual(second.heavy, 3)
        self.assertEqual(control.update(
            base_heavy=3, base_scan=1, cpu_percent=40, available_gb=12,
            output_active=False, now=32).scan, 3)

    def test_output_active_keeps_scan_low_even_when_cpu_is_idle(self):
        control = AdaptiveConcurrency(heavy=2, scan=3)
        target = control.update(
            base_heavy=3, base_scan=3, cpu_percent=30,
            available_gb=16, output_active=True, now=10)
        self.assertEqual(target.scan, 2)
        blocked = control.update(
            base_heavy=3, base_scan=3, cpu_percent=75,
            available_gb=16, output_active=True, now=20)
        self.assertEqual(blocked.scan, 1)

    def test_gate_only_shrinks_new_admissions(self):
        gate = _Gate()
        gate.set_limit(4)
        gate.set_adaptive_limits(2, 1)
        self.assertEqual(gate.heavy_capacity, 2)
        gate.set_adaptive_limits(None, None)
        self.assertEqual(gate.heavy_capacity, 4)


if __name__ == "__main__":
    unittest.main()
