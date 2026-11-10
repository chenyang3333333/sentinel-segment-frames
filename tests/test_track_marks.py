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

    def test_defect_stays_inside_its_own_track(self):
        w = self._build()
        rows = w._rows()
        y0, y1 = rows[2]
        hits = self._scan(w, _purple)
        self.assertTrue(hits, "丢帧紫带没画出来")
        ys = [y for _x, y in hits]
        self.assertGreaterEqual(min(ys), y0, f"丢帧紫带顶到轨道外：{min(ys)} < {y0}")
        self.assertLessEqual(max(ys), y1, f"丢帧紫带超出轨道底：{max(ys)} > {y1}")

    def test_rows_keep_visible_gap(self):
        w = self._build()
        rows = w._rows()
        for (a0, a1), (b0, _b1) in zip(rows, rows[1:]):
            self.assertGreaterEqual(b0 - a1, 5,
                                    f"轨道之间只隔 {b0 - a1}px，标记会看成一条长竖线")
        self.assertLessEqual(rows[-1][1], w.height() - 1)


if __name__ == "__main__":
    unittest.main()
