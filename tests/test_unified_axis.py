"""四轨主镜头 PTS 时间轴：刻度显示 OSD，切轨与选区共用主轨坐标。"""
from __future__ import annotations

import datetime as _dt
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from src.clock import ClockAnchor  # noqa: E402
from src.planner import Segment  # noqa: E402
from src import sampling  # noqa: E402
from src.timecode import format_clock  # noqa: E402
from src.ui.main_window import MainWindow  # noqa: E402
from src.worker import JobWorker  # noqa: E402


DAY = _dt.datetime(2026, 11, 9).timestamp()
TOD = 17 * 3600 + 4 * 60 + 50


class _Info:
    def __init__(self, duration: float, fps: float) -> None:
        self.duration = float(duration)
        self.fps_float = float(fps)
        self.width = 1920
        self.height = 1080
        self.rotation = 0
        self.fps = None


def _anchor(offset: float, rate: float) -> ClockAnchor:
    return ClockAnchor(
        ok=True, offset=DAY + TOD + offset, scanned=True,
        samples=[[0.0, "", "", 1], [300.0, "", "", 1],
                 [600.0, "", "", 1]],
        jumps=[[300.0, DAY + TOD + offset + 300.0 * rate, 0],
               [600.0, DAY + TOD + offset + 600.0 * rate, 0]],
    )


class UnifiedAxisTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        from tests._isolate_session import isolate
        isolate(self)
        self.w = MainWindow()
        folder = os.path.join(tempfile.gettempdir(), "哨兵统一轴")
        self.front = os.path.join(folder, "008前.mp4")
        self.rear = os.path.join(folder, "008后.mp4")
        self.w.files = [self.front, self.rear]
        self.w._refresh_master_combo()
        self.a1 = _anchor(0.0, 0.0010)
        self.a2 = _anchor(0.75, 0.0020)
        self.w.cur_path = self.front
        self.w.cur_info = _Info(600.0, 29.97)
        self.w.cur_clock = self.a1
        self.w.cache = {
            self.front: {"info": self.w.cur_info, "keys": []},
            self.rear: {"info": _Info(600.0, 30.0), "keys": []},
        }
        self.w._track_data = {
            self.front: {"anchor": self.a1, "done": True},
            self.rear: {"anchor": self.a2, "done": True},
        }
        self.w._jobs = [{
            "ranges": "17:05:00-17:05:10", "master": self.front,
            "no": 1, "name": "", "label": "", "count": 1,
        }]
        self.w.timeline.resize(1000, self.w.timeline.minimumHeight())
        self.w.timeline.show()
        self.app.processEvents()
        self.w.replan()

    def tearDown(self) -> None:
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()

    def test_axis_uses_selected_master_as_origin_and_span(self) -> None:
        self.w.cmb_master.setCurrentIndex(
            self.w.cmb_master.findData(self.rear))
        base, span, standard = self.w._timeline_metrics()
        self.assertEqual(standard, self.rear)
        self.assertAlmostEqual(base, self.a2.osd_epoch_at(0.0), places=3)
        self.assertAlmostEqual(span, 600.0, places=3)

        self.w.cmb_master.setCurrentIndex(
            self.w.cmb_master.findData(self.front))
        base, span, standard = self.w._timeline_metrics()
        self.assertEqual(standard, self.front)
        self.assertAlmostEqual(base, self.a1.osd_epoch_at(0.0), places=3)
        self.assertAlmostEqual(span, 600.0, places=3)

    def test_axis_origin_does_not_follow_drift_realign(self) -> None:
        self.w._alignment_epoch = self.a1.osd_epoch_at(300.0)
        base, _span, standard = self.w._timeline_metrics()
        self.assertEqual(standard, self.front)
        self.assertAlmostEqual(base, self.a1.osd_epoch_at(0.0), places=3)

    def test_sync_tracks_uses_selected_master_for_labels_and_span(self) -> None:
        self.w.cmb_master.setCurrentIndex(
            self.w.cmb_master.findData(self.rear))
        self.w._sync_tracks()
        self.assertAlmostEqual(
            self.w.timeline._axis_epoch, self.a2.osd_epoch_at(0.0), places=3)
        self.assertAlmostEqual(self.w.timeline.duration, 600.0, places=3)
        self.assertEqual(
            [track.master for track in self.w.timeline.tracks], [False, True])

    def test_same_osd_maps_to_each_tracks_local_pts(self) -> None:
        _base, _span, _standard = self.w._timeline_metrics()
        display = 123.25
        target_epoch = self.a1.osd_epoch_at(display)
        for path in (self.front, self.rear):
            local = self.w._local_from_display(path, display)
            back = self.w._display_from_local(path, local)
            self.assertAlmostEqual(back, display, places=3)
            anchor = self.w._anchor_for_path(path)
            self.assertAlmostEqual(anchor.osd_epoch_at(local), target_epoch,
                                   places=3)

    def test_task_segments_only_render_on_their_own_master_track(self) -> None:
        self.w._jobs.append({
            "ranges": "17:05:20-17:05:30", "master": self.rear,
            "no": 2, "name": "后镜头任务", "label": "", "count": 1,
        })
        self.w.replan()
        front, rear = self.w.timeline.tracks[:2]
        self.assertEqual(front.badges, ["01"])
        self.assertEqual(rear.badges, ["02"])
        self.assertTrue(front.segments)
        self.assertTrue(rear.segments)
        self.assertEqual(front.segment_indices, [0])
        self.assertEqual(rear.segment_indices, [1])
        active_duration = self.w.timeline.duration
        self.w.timeline.set_active_key(self.rear)
        self.assertEqual(self.w.timeline.duration, active_duration)

    def test_preview_switch_does_not_recompute_task_geometry(self) -> None:
        self.w.cmb_master.setCurrentIndex(
            self.w.cmb_master.findData(self.front))
        self.w.replan()
        before = next(t for t in self.w.timeline.tracks
                      if t.key == self.front)
        before_span = [(round(s.start, 6), round(s.end, 6))
                       for s in before.segments]

        self.w.cur_path = self.rear
        self.w.cur_info = self.w.cache[self.rear]["info"]
        self.w.cur_clock = self.a2
        self.w.cur_keys = []
        self.w.replan()

        after = next(t for t in self.w.timeline.tracks
                     if t.key == self.front)
        self.assertEqual(
            [(round(s.start, 6), round(s.end, 6)) for s in after.segments],
            before_span)
        self.assertEqual(after.badges, ["01"])

    def test_new_task_clock_range_uses_selected_master_while_previewing_other_track(self) -> None:
        self.w.cmb_master.setCurrentIndex(
            self.w.cmb_master.findData(self.front))
        self.w.cur_path = self.rear
        self.w.cur_info = self.w.cache[self.rear]["info"]
        self.w.cur_clock = self.a2
        self.w.cur_keys = []
        self.w.replan()
        self.w.mark_in = self.w._display_from_local(self.rear, 123.25)
        self.w.mark_out = self.w._display_from_local(self.rear, 133.25)

        self.w.commit_mark_range(snapshot=False)

        def tod(local: float) -> str:
            epoch = self.a2.osd_epoch_at(local)
            return format_clock(
                int(round(epoch - MainWindow._day_base(epoch))) % 86400)

        self.assertEqual(self.w._jobs[-1]["master"], self.front)
        self.assertEqual(
            self.w._jobs[-1]["ranges"],
            f"{tod(123.25)}-{tod(133.25)}")

    def test_track_switch_uses_unified_axis_not_local_seconds(self) -> None:
        self.w.timeline.set_playhead(123.25, follow=False)
        start, pending = self.w._switch_start_for_path(self.rear, True)
        self.assertIsNone(pending)
        self.assertAlmostEqual(
            start, self.a2.pts_of_epoch(
                self.a1.osd_epoch_at(123.25)), places=3)

    def test_seek_converts_axis_seconds_to_current_track_pts(self) -> None:
        self.w.vplayer.seek = mock.Mock()
        self.w.timeline.set_playhead(130.0, follow=False)
        self.w.seek_preview(130.0)
        self.w.vplayer.seek.assert_called_once()
        self.assertAlmostEqual(self.w.vplayer.seek.call_args.args[0], 130.0,
                               places=3)
        self.assertAlmostEqual(self.w.timeline.playhead, 130.0, places=3)

    def test_player_follow_writes_back_on_unified_axis(self) -> None:
        local = 177.4
        self.w.timeline_follow(local)
        expected = self.w._display_from_local(self.front, local)
        self.assertAlmostEqual(self.w.timeline.playhead, expected, places=3)

    def test_hard_jump_is_not_crossed_by_linear_interpolation(self) -> None:
        base = DAY + TOD
        anchor = ClockAnchor(
            ok=True, offset=base, scanned=True,
            jumps=[[100.0, base + 84.0, 1, base]])
        self.assertAlmostEqual(anchor.pts_of_epoch(base + 120.0), 100.0,
                               places=3)
        self.assertAlmostEqual(anchor.pts_of_epoch(base + 190.0), 106.0,
                               places=3)

    def test_master_preview_stays_on_real_pts_when_osd_jumps(self) -> None:
        base = DAY + TOD
        anchor = ClockAnchor(
            ok=True, offset=base, scanned=True,
            jumps=[[100.0, base + 84.0, 1, base]])
        info = _Info(300.0, 30.0)
        self.w.cur_path = self.front
        self.w.cur_info = info
        self.w.cur_clock = anchor
        self.w.cache[self.front]["info"] = info
        self.w._track_data[self.front]["anchor"] = anchor
        self.w.vplayer.seek = mock.Mock()
        self.w._sync_tracks()

        for target in (99.9, 100.0, 101.0):
            self.w.seek_preview(target, immediate=True)
            self.w.timeline_follow(target)
            self.assertAlmostEqual(self.w.timeline.playhead, target, places=3)
            self.assertAlmostEqual(
                self.w.vplayer.seek.call_args.args[0], target, places=3)

    def test_drift_adjusts_time_without_an_anomaly_marker(self) -> None:
        self.w._sync_tracks()
        for track in self.w.timeline.tracks:
            self.assertEqual(track.marks, [])
        self.assertAlmostEqual(self.w._anchor_for_path(self.rear).offset_at(600.0),
                               self.a2.offset + 1.2, places=3)

    def test_mark_near_realign_uses_current_track_osd_without_jumping(self) -> None:
        self.w.cache[self.rear]["info"].duration = 700.0
        self.w.cur_path = self.rear
        self.w.cur_clock = self.a2
        self.w.cur_info = self.w.cache[self.rear]["info"]
        self.w._sync_tracks()
        self.w.mark_in = self.w._display_from_local(self.rear, 610.0)
        self.w.mark_out = self.w._display_from_local(self.rear, 620.0)
        self.assertAlmostEqual(self.w._parse_mark_text("17:15:02"),
                               self.w.mark_in, delta=0.06)
        self.assertEqual(self.w._mark_range_text(), "17:15:02-17:15:12")
        with mock.patch.object(QMessageBox, "warning") as warning, \
                mock.patch.object(QMessageBox, "information") as information:
            self.w.commit_mark_range(snapshot=False)

        self.assertEqual(information.call_count, 0, information.call_args_list)
        self.assertEqual(warning.call_count, 0, warning.call_args_list)
        self.assertEqual(self.w._jobs[-1]["ranges"], "17:15:02-17:15:12")
        self.assertEqual(self.w._mark_text(self.w.mark_in), "17:15:02")
        master_path, _master_anchor, _master_info = self.w._timeline_master()
        self.assertAlmostEqual(
            self.w._display_from_local(master_path,
                                       self.w._local_from_display(master_path,
                                                                  self.w.mark_in)),
            self.w.mark_in, delta=0.06)
        self.assertAlmostEqual(
            self.w._display_from_local(master_path,
                                       self.w._local_from_display(master_path,
                                                                  self.w.mark_out)),
            self.w.mark_out, delta=0.06)

    def test_time_sampling_count_uses_same_internal_span_across_fps(self) -> None:
        low_fps = Segment(
            idx=1, start=10.0, end=19.9767, target_start=10.0,
            frames=299, ts_offset=65010.0, ts_end=65020.0)
        high_fps = Segment(
            idx=1, start=10.0, end=20.3, target_start=10.0,
            frames=309, ts_offset=65010.0, ts_end=65020.0)
        spans = [JobWorker._sampling_span(low_fps),
                 JobWorker._sampling_span(high_fps)]
        for span in spans:
            self.assertAlmostEqual(span, 10.0, places=6)
        counts = [
            sampling.expected_count("time", 1.0, spans[0], low_fps.frames, 29.97),
            sampling.expected_count("time", 1.0, spans[1], high_fps.frames, 30.0),
        ]
        self.assertEqual(counts, [10, 10])


if __name__ == "__main__":
    unittest.main(verbosity=2)
