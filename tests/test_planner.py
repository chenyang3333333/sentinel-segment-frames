"""切点规划与时间码的单测（仅依赖标准库）。

运行： python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.planner import (plan, plan_copy, plan_encode, plan_ranges,  # noqa: E402
                         parse_ranges, resolve_targets)
from src.timecode import format_tc, format_tc_file, parse_timecode  # noqa: E402


def keys_every(step: float, duration: float) -> list[float]:
    out, t = [], 0.0
    while t <= duration + 1e-9:
        out.append(round(t, 6))
        t += step
    return out


class TestTimecode(unittest.TestCase):
    def test_parse_variants(self):
        self.assertAlmostEqual(parse_timecode("600"), 600.0)
        self.assertAlmostEqual(parse_timecode("10:00"), 600.0)
        self.assertAlmostEqual(parse_timecode("00:10:00"), 600.0)
        self.assertAlmostEqual(parse_timecode("00:10:00.500"), 600.5)
        self.assertAlmostEqual(parse_timecode("00-10-00-500"), 600.5)

    def test_format_roundtrip(self):
        for v in (0.0, 59.999, 3600.0, 3725.125, 86399.999):
            self.assertAlmostEqual(parse_timecode(format_tc(v)), v, places=3)
        self.assertEqual(format_tc_file(3725.125), "01-02-05-125")


class TestResolveTargets(unittest.TestCase):
    def test_fixed(self):
        t = resolve_targets("fixed", 240.0, 60.0, fps=25)
        self.assertEqual(t, [60.0, 120.0, 180.0])

    def test_fixed_not_exceed(self):
        t = resolve_targets("fixed", 180.0, 60.0, fps=25)
        self.assertEqual(t, [60.0, 120.0])

    def test_custom_sorted_dedup(self):
        t = resolve_targets("custom", 240.0, 60.0, "120\n60\n60\n300", fps=25)
        self.assertEqual(t, [60.0, 120.0])


class TestPlanCopy(unittest.TestCase):
    def test_invariants_floor(self):
        duration, fps = 630.0, 25.0
        keys = keys_every(2.0, duration)
        targets = resolve_targets("fixed", duration, 60.0, fps=fps)
        segs, stats = plan_copy(targets, keys, duration, fps, "floor", min_tail=30)
        self.assertEqual(segs[0].start, 0.0)
        self.assertAlmostEqual(segs[-1].end, duration, places=6)
        for a, b in zip(segs, segs[1:]):
            self.assertEqual(a.end, b.start)          # 精确相等，非近似
        self.assertTrue(all(s.dur > 0 for s in segs))
        self.assertEqual([s.idx for s in segs], list(range(1, len(segs) + 1)))
        self.assertLessEqual(stats.max_dev, 2.0 + 1e-6)

    def test_floor_snaps_backward(self):
        duration, fps = 300.0, 25.0
        keys = [0.0, 2.0, 4.0, 60.0, 62.0, 120.0, 180.0, 240.0, 300.0]
        segs, stats = plan_copy([60.0, 120.0, 180.0], keys, duration, fps, "floor", 0)
        self.assertEqual([s.start for s in segs], [0.0, 60.0, 120.0, 180.0])
        self.assertEqual(stats.collapsed, 0)

    def test_floor_picks_previous_keyframe(self):
        duration, fps = 300.0, 25.0
        keys = [0.0, 58.0, 118.0, 178.0, 240.0, 300.0]
        segs, stats = plan_copy([60.0, 120.0, 180.0], keys, duration, fps, "floor", 0)
        self.assertEqual([s.start for s in segs], [0.0, 58.0, 118.0, 178.0])
        self.assertTrue(all(s.snap_dev < 0 for s in segs[1:]))

    def test_collapse_when_segment_shorter_than_gop(self):
        duration, fps = 300.0, 25.0
        keys = keys_every(10.0, duration)          # GOP 10s
        targets = resolve_targets("fixed", duration, 5.0, fps=fps)
        segs, stats = plan_copy(targets, keys, duration, fps, "floor", 0)
        self.assertGreater(stats.collapsed, 0)
        self.assertLess(len(segs), len(targets))
        for a, b in zip(segs, segs[1:]):
            self.assertEqual(a.end, b.start)

    def test_tail_merged(self):
        duration, fps = 610.0, 25.0
        keys = keys_every(2.0, duration)
        segs, stats = plan_copy([60.0, 120.0, 180.0, 240.0, 300.0, 360.0,
                                 420.0, 480.0, 540.0, 600.0], keys, duration, fps,
                                "floor", min_tail=30)
        self.assertAlmostEqual(segs[-1].start, 540.0)
        self.assertAlmostEqual(segs[-1].end, duration)
        self.assertEqual(stats.tail_dropped, 1)

    def test_nearest_and_ceil(self):
        duration, fps = 300.0, 25.0
        keys = [0.0, 50.0, 100.0, 150.0, 200.0, 250.0, 300.0]
        floor_segs, _ = plan_copy([58.0], keys, duration, fps, "floor", 0)
        near_segs, _ = plan_copy([58.0], keys, duration, fps, "nearest", 0)
        ceil_segs, _ = plan_copy([58.0], keys, duration, fps, "ceil", 0)
        self.assertEqual(floor_segs[1].start, 50.0)
        self.assertEqual(near_segs[1].start, 50.0)
        self.assertEqual(ceil_segs[1].start, 100.0)


class TestPlanEncode(unittest.TestCase):
    def test_frame_exact(self):
        duration, fps = 600.0, 25.0
        targets = resolve_targets("fixed", duration, 60.0, fps=fps)
        segs, stats = plan_encode(targets, duration, fps, min_tail=0)
        self.assertEqual(len(segs), 10)
        self.assertTrue(all(s.frames == 1500 for s in segs))
        self.assertEqual(sum(s.frames for s in segs), int(round(duration * fps)))
        for a, b in zip(segs, segs[1:]):
            self.assertEqual(a.end, b.start)
        self.assertEqual(segs[-1].end, duration)

    def test_non_integer_boundary(self):
        duration, fps = 301.0, 25.0
        segs, stats = plan_encode([100.3, 200.7], duration, fps, min_tail=0)
        self.assertEqual(sum(s.frames for s in segs), int(round(duration * fps)))

    def test_dispatch(self):
        segs, stats = plan("copy", [60.0], 300.0, 25.0, keys_every(2.0, 300.0), "floor", 0)
        self.assertEqual(stats.mode, "copy")
        segs2, stats2 = plan("encode", [60.0], 300.0, 25.0, None, "floor", 0)
        self.assertEqual(stats2.mode, "encode")


class TestParseRanges(unittest.TestCase):
    def test_colon_form(self):
        r = parse_ranges("00:00:00-00:10:00\n00:12:00-00:20:00")
        self.assertEqual(r, [(0.0, 600.0), (720.0, 1200.0)])

    def test_seconds_form(self):
        self.assertEqual(parse_ranges("600-1200"), [(600.0, 1200.0)])

    def test_alt_separators(self):
        self.assertEqual(parse_ranges("00:00:00~00:05:00"), [(0.0, 300.0)])
        self.assertEqual(parse_ranges("00:00:00 至 00:05:00"), [(0.0, 300.0)])

    def test_sorted(self):
        self.assertEqual(parse_ranges("00:10:00-00:20:00\n00:00:00-00:05:00"),
                         [(0.0, 300.0), (600.0, 1200.0)])

    def test_invalid(self):
        with self.assertRaises(ValueError):
            parse_ranges("00:10:00-00:05:00")
        with self.assertRaises(ValueError):
            parse_ranges("00:00:00-00:10:00\n00:05:00-00:15:00")
        with self.assertRaises(ValueError):
            parse_ranges("abc")


class TestPlanRanges(unittest.TestCase):
    def test_copy_ranges_not_contiguous(self):
        duration, fps = 600.0, 25.0
        keys = keys_every(2.0, duration)
        segs, stats = plan_ranges([(0.0, 120.0), (300.0, 360.0)], keys, duration, fps, "floor", "copy")
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0].start, 0.0)
        self.assertEqual(segs[0].end, 120.0)
        self.assertEqual(segs[1].start, 300.0)
        self.assertEqual(segs[1].end, 360.0)
        self.assertEqual(segs[1].target_start, 300.0)
        self.assertEqual(segs[1].target_end, 360.0)

    def test_copy_snaps_to_keyframe(self):
        duration, fps = 600.0, 25.0
        keys = [0.0, 58.0, 118.0, 300.0, 358.0, 600.0]
        segs, stats = plan_ranges([(60.0, 120.0)], keys, duration, fps, "floor", "copy")
        self.assertEqual(segs[0].start, 58.0)
        self.assertEqual(segs[0].end, 118.0)
        self.assertLess(segs[0].start, segs[0].target_start)

    def test_encode_ranges_frame_exact(self):
        duration, fps = 600.0, 25.0
        segs, stats = plan_ranges([(0.0, 60.0), (120.0, 180.0)], [], duration, fps,
                                  "floor", "encode")
        self.assertEqual([s.frames for s in segs], [1500, 1500])
        self.assertEqual(segs[1].start, 120.0)

    def test_short_range_dropped(self):
        duration, fps = 600.0, 25.0
        segs, stats = plan_ranges([(0.0, 0.02)], [], duration, fps, "floor", "encode")
        self.assertEqual(segs, [])
        self.assertGreaterEqual(stats.collapsed, 1)

    def test_clamped_to_duration(self):
        duration, fps = 300.0, 25.0
        keys = keys_every(2.0, duration)
        segs, stats = plan_ranges([(250.0, 999.0)], keys, duration, fps, "floor", "copy")
        self.assertEqual(len(segs), 1)
        self.assertLessEqual(segs[0].end, duration + 1e-6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
