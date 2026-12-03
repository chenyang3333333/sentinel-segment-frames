"""主镜头 PTS 轴：横轴显示主镜 OSD，其他轨道按各自时钟映射。"""
from __future__ import annotations

import datetime as _dt
import os
import sys
import tempfile
import unittest
from types import MethodType, SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.clock import ClockAnchor
from src.ui.main_window import MainWindow


class UnifiedTimelineTest(unittest.TestCase):
    def setUp(self):
        folder = os.path.join(tempfile.gettempdir(), "sentinel-unified-axis")
        self.fast = os.path.join(folder, "008右.mp4")
        self.slow = os.path.join(folder, "008左.mp4")
        self.base = _dt.datetime(2026, 11, 9).timestamp()

        self.fast_anchor = ClockAnchor(
            ok=True,
            offset=self.base,
            scanned=True,
            samples=[[0.0, "", "", 1], [600.0, "", "", 1]],
            jumps=[[600.0, self.base + 6.0, 0]],
        )
        self.slow_anchor = ClockAnchor(
            ok=True,
            offset=self.base,
            scanned=True,
            samples=[[0.0, "", "", 1], [600.0, "", "", 1]],
            jumps=[[600.0, self.base, 0]],
        )
        info = SimpleNamespace(duration=600.0)
        self.win = SimpleNamespace(
            cur_path=self.fast,
            cur_clock=self.fast_anchor,
            cur_info=info,
            cache={self.fast: {"info": info}, self.slow: {"info": info}},
            _track_data={
                self.fast: {"anchor": self.fast_anchor},
                self.slow: {"anchor": self.slow_anchor},
            },
            _timeline_base_epoch=None,
            _timeline_span=0.0,
            _alignment_epoch=self.base + 300.0,
        )
        self.win._sibling_tracks = lambda _path: [self.fast, self.slow]
        self.win._timeline_master_path = MethodType(
            MainWindow._timeline_master_path, self.win)
        self.win.cmb_master = SimpleNamespace(currentData=lambda: self.fast)
        self.win._anchor_for_path = MethodType(MainWindow._anchor_for_path, self.win)
        self.win._clock_standard_for = MethodType(
            MainWindow._clock_standard_for, self.win)
        self.win._timeline_metrics = MethodType(
            MainWindow._timeline_metrics, self.win)
        self.win._timeline_master = MethodType(
            MainWindow._timeline_master, self.win)
        self.win._display_from_local = MethodType(
            MainWindow._display_from_local, self.win)
        self.win._local_from_display = MethodType(
            MainWindow._local_from_display, self.win)
        self.win._switch_start_for_path = MethodType(
            MainWindow._switch_start_for_path, self.win)
        self.win._timeline_metrics()

    def test_master_axis_keeps_each_tracks_own_osd_mapping(self):
        self.assertAlmostEqual(
            self.win._display_from_local(self.fast, 200.0), 200.0, places=3)
        slow_target = self.fast_anchor.pts_of_epoch(
            self.slow_anchor.osd_epoch_at(200.0))
        self.assertAlmostEqual(
            self.win._display_from_local(self.slow, 200.0), slow_target, places=3)
        local_after = self.win._local_from_display(self.fast, 400.0)
        self.assertAlmostEqual(
            self.win._display_from_local(self.fast, local_after), 400.0, places=3)
        self.assertAlmostEqual(
            self.fast_anchor.osd_epoch_at(local_after),
            self.fast_anchor.osd_epoch_at(400.0),
            places=3)
        local_before = self.win._local_from_display(self.fast, 200.0)
        self.assertAlmostEqual(
            self.win._display_from_local(self.fast, local_before), 200.0, places=3)

    def test_track_switch_maps_display_time_to_target_pts(self):
        self.win.timeline = SimpleNamespace(playhead=400.0)
        start, pending = self.win._switch_start_for_path(self.slow, True)
        expected = self.slow_anchor.pts_of_epoch(
            self.fast_anchor.osd_epoch_at(400.0))
        self.assertAlmostEqual(start, expected, places=3)
        self.assertIsNone(pending)

    def test_metrics_span_is_same_for_both_preview_tracks(self):
        _base, span_fast, standard = self.win._timeline_metrics(
            [self.fast, self.slow], master_path=self.fast)
        self.assertAlmostEqual(span_fast, 600.0, places=3)
        self.assertEqual(standard, self.fast)

        self.win.cur_path = self.slow
        self.win.cur_clock = self.slow_anchor
        _base, span_slow, standard = self.win._timeline_metrics(
            [self.slow, self.fast], master_path=self.fast)
        self.assertAlmostEqual(span_slow, span_fast, places=3)
        self.assertEqual(standard, self.fast)


if __name__ == "__main__":
    unittest.main()
