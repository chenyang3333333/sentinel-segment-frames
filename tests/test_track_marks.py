"""轨道的标记不许串轨：跳变/丢帧只画在它自己那条轨道里。

背景：四路同机位录的视频，跳变几乎都发生在同一时刻，各轨道的色带上下贴着画，
看上去就是一条贯穿所有轨道的大竖线，分不清标的是哪一路。这里把「标记不出轨」
和「轨道之间留缝」两件事锁住。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication                      # noqa: E402
from PyQt6.QtCore import QPoint, Qt                           # noqa: E402
from PyQt6.QtTest import QTest                                # noqa: E402

from src.planner import Segment                               # noqa: E402
from src.ui.widgets import TimelineTrack, TimelineWidget      # noqa: E402

JUMP = {"pts": 300.0, "delta": 74.0,
        "before": "18:03:30", "after": "18:04:44"}
DEFECT = {"pts": 420.0, "missing": 360, "span": 12.0, "kind": "drop"}


def _warm(r: int, g: int, b: int) -> bool:
    """跳变色带（红 #ff6b5a / 橙 #ffb020），无论浓淡都算。"""
    return r > 90 and r - g > 35 and r - b > 25


def _purple(r: int, g: int, b: int) -> bool:
    """丢帧紫 #c07bff；排除播放头和当前轨道左侧的蓝色条。"""
    return b > 100 and b - g > 40 and b - r > 20 and r > 70


class TrackMarkPaintTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _build(self) -> TimelineWidget:
        w = TimelineWidget()
        tracks = [TimelineTrack(key=f"k{i}", label=name, duration=2460.0)
                  for i, name in enumerate(("008前", "008左", "008右", "008后"))]
        tracks[1].jumps = [dict(JUMP)]          # 只有第二条有跳变
        tracks[1].defects = []
        tracks[2].defects = [dict(DEFECT)]      # 只有第三条有丢帧
        w.set_tracks(tracks)
        w.set_active_key("k1")
        w.set_playhead(600.0)
        w.resize(1000, w.minimumHeight())
        w.show()
        self.app.processEvents()
        return w

    def _scan(self, widget: TimelineWidget, test) -> list[tuple[int, int]]:
        img = widget.grab().toImage()
        hits = []
        for x in range(widget.width()):
            for y in range(widget.height()):
                c = img.pixelColor(x, y)
                if test(c.red(), c.green(), c.blue()):
                    hits.append((x, y))
        return hits

    def test_jump_stays_inside_its_own_track(self):
        w = self._build()
        rows = w._rows()
        y0, y1 = rows[1]
        hits = self._scan(w, _warm)
        self.assertTrue(hits, "跳变色带没画出来")
        ys = [y for _x, y in hits]
        self.assertGreaterEqual(min(ys), y0, f"跳变色带顶到轨道外：{min(ys)} < {y0}")
        self.assertLessEqual(max(ys), y1, f"跳变色带超出轨道底：{max(ys)} > {y1}")
        self.assertLessEqual(len({x for x, y in hits if y > y0 + 8}), 2)
        self.assertEqual(w._mark_at(w._x(JUMP["pts"]) + 5, w.tracks[1])["kind"], "clock_point")

    def test_defect_stays_inside_its_own_track(self):
        w = self._build()
        rows = w._rows()
        y0, y1 = rows[2]
        hits = self._scan(w, _purple)
        self.assertTrue(hits, "丢帧紫带没画出来")
        ys = [y for _x, y in hits]
        self.assertGreaterEqual(min(ys), y0, f"丢帧紫带顶到轨道外：{min(ys)} < {y0}")
        self.assertLessEqual(max(ys), y1, f"丢帧紫带超出轨道底：{max(ys)} > {y1}")

    def test_only_time_gaps_and_missing_frames_create_markers(self):
        w = self._build()
        track = w.tracks[3]
        track.jumps = [{**JUMP, "delta": -1}]
        track.defects = [{"pts": 15.0, "kind": "dup", "missing": 0}]
        track.clock_errors = [{"start": 20.0, "end": 23.0, "reason": "画面时钟不可读"}]
        w.set_tracks(w.tracks)
        self.assertEqual(track.marks, [])

    def test_rows_keep_visible_gap(self):
        w = self._build()
        rows = w._rows()
        for (a0, a1), (b0, _b1) in zip(rows, rows[1:]):
            self.assertGreaterEqual(b0 - a1, 5,
                                    f"轨道之间只隔 {b0 - a1}px，标记会看成一条长竖线")
        self.assertLessEqual(rows[-1][1], w.height() - 1)

    def test_confirmed_merge_gap_is_a_thin_bounded_red_line(self):
        w = TimelineWidget()
        track = TimelineTrack(key="front", label="前", duration=10.0)
        track.clock_errors = [{"start": 2.0, "end": 4.0, "join_gap": True,
                               "filled": True, "reason": "已确认缺画面"}]
        w.set_tracks([track])
        w.resize(1000, w.minimumHeight())
        w.show()
        self.app.processEvents()
        hits = self._scan(w, lambda r, g, b: r >= 180 and 60 <= g <= 85 and 70 <= b <= 95)
        self.assertTrue(hits)
        self.assertLessEqual(len({y for _, y in hits}), 3)
        self.assertGreaterEqual(min(x for x, _ in hits), w._x(2.0))
        self.assertLessEqual(max(x for x, _ in hits), w._x(4.0))
        tip = w._mark_at(w._x(3.0), track)["tip"]
        self.assertIn("分段将跳过", tip)
        events = []
        w.anomalyRequested.connect(lambda key, start: events.append((key, start)))
        QTest.mouseClick(w, Qt.MouseButton.LeftButton,
                         pos=QPoint(w._x(3.0), w._rows()[0][1] - 3))
        self.assertEqual(events, [("front", 2.0)])

    def test_each_master_track_shows_its_own_task_badge(self):
        w = TimelineWidget()
        tracks = [TimelineTrack(key=f"k{i}", label=str(i), duration=500.0)
                  for i in range(4)]
        tracks[1].segments = [
            Segment(idx=1, start=20.0, end=30.0,
                    target_start=20.0, frames=300)
        ]
        tracks[1].badges = ["02"]
        tracks[1].master = True
        w.set_tracks(tracks)
        w.set_active_key("k0")
        w.resize(1000, w.minimumHeight())
        w.show()
        self.app.processEvents()

        y0, y1 = w._rows()[1]
        x0, x1 = w._x(20.0), w._x(30.0)
        img = w.grab().toImage()
        light = 0
        for x in range(max(0, x0 - 1), min(img.width(), x1 + 2)):
            for y in range(y0, min(img.height(), y1 + 1)):
                c = img.pixelColor(x, y)
                if c.red() > 180 and c.green() > 180 and c.blue() > 180:
                    light += 1
        self.assertGreater(light, 0, "非全局主镜头轨道没有画出任务编号")

    def test_narrow_selection_still_shows_color_and_badge(self):
        w = TimelineWidget()
        track = TimelineTrack(key="k0", label="前", duration=6900.0)
        track.master = True
        track.segments = [
            Segment(idx=1, start=20.0, end=45.0,
                    target_start=20.0, frames=750)
        ]
        track.badges = ["01"]
        w.set_tracks([track])
        w.set_active_key("k0")
        w.resize(1000, w.minimumHeight())
        w.show()
        self.app.processEvents()

        y0, y1 = w._rows()[0]
        x0 = w._x(20.0)
        img = w.grab().toImage()
        light = 0
        blue = 0
        for x in range(max(0, x0 - 2), min(img.width(), x0 + 20)):
            for y in range(y0, min(img.height(), y1 + 1)):
                c = img.pixelColor(x, y)
                if c.red() > 180 and c.green() > 180 and c.blue() > 180:
                    light += 1
                if c.blue() > c.red() + 20:
                    blue += 1
        self.assertGreater(light, 0, "窄选区编号仍应可见")
        self.assertGreater(blue, 0, "窄选区颜色仍应可见")


if __name__ == "__main__":
    unittest.main()
