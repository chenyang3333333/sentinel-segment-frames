"""时间轴的缩放视窗：Ctrl+滚轮以光标处为锚点放大缩小，双击回到整片。

背景：41 分钟的片子铺满一屏时，1 秒只有 0.4 个像素，标好的那 10 秒段根本看不清，
更别说对准跳变。这里锁住缩放的几件事——锚点不动、能缩到段、能复位、视野外的标记不乱画。
"""
from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication                      # noqa: E402

from src.ui.widgets import TimelineTrack, TimelineWidget      # noqa: E402

DUR = 600.0
SEG = (300.0, 310.0)


class TimelineZoomTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.w = TimelineWidget()
        tracks = [TimelineTrack(key=f"k{i}", label=n, duration=DUR)
                  for i, n in enumerate(("008前", "008左"))]
        for t in tracks:
            t.segments = [SimpleNamespace(start=SEG[0], end=SEG[1],
                                          dur=SEG[1] - SEG[0])]
        self.w.set_tracks(tracks)
        self.w.resize(1000, self.w.minimumHeight())
        self.w.show()
        self.app.processEvents()

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()

    def test_full_view_by_default(self):
        self.assertFalse(self.w.zoomed())
        self.assertEqual(self.w._view(), (0.0, DUR))
        self.assertAlmostEqual(self.w.zoom_scale(), 1.0, places=6)

    def test_zoom_keeps_anchor_pixel(self):
        """Ctrl+滚轮放大后，光标下那个时间还应该在原来的位置。"""
        x = 640
        before = self.w._t(x)
        for _ in range(4):
            self.w._zoom_at(x, 1.25)
            self.app.processEvents()
        self.assertTrue(self.w.zoomed())
        self.assertLess(self.w.zoom_scale(), 3.2)
        self.assertAlmostEqual(self.w._t(x), before, delta=0.4)

    def test_zoom_in_is_bounded(self):
        for _ in range(80):
            self.w._zoom_at(500, 1.25)
        _start, span = self.w._view()
        self.assertGreaterEqual(span, self.w.ZOOM_MIN_SPAN - 1e-6)

    def test_zoom_out_returns_to_full(self):
        self.w._zoom_at(500, 1.25)
        for _ in range(20):
            self.w._zoom_at(500, 0.8)
        self.assertFalse(self.w.zoomed())
        self.assertEqual(self.w._view(), (0.0, DUR))

    def test_zoom_to_segment_fills_width(self):
        self.w.zoom_to(*SEG)
        start, span = self.w._view()
        self.assertLess(span, (SEG[1] - SEG[0]) * 1.2)
        x1, x2 = self.w._x(SEG[0]), self.w._x(SEG[1])
        px = self.w.width() - self.w._left() - 2 * self.w.PAD
        self.assertGreater(x2 - x1, px * 0.85)
        self.assertGreaterEqual(x1, self.w._left())

    def test_reset_zoom(self):
        self.w.zoom_to(*SEG)
        self.w.reset_zoom()
        self.assertEqual(self.w._view(), (0.0, DUR))

    def test_playhead_follows_when_out_of_view(self):
        self.w.zoom_to(*SEG)
        self.w.set_playhead(450.0)           # 远远在视野之外
        start, span = self.w._view()
        self.assertLessEqual(start, 450.0)
        self.assertGreaterEqual(start + span, 450.0)

    def test_x_and_t_roundtrip_in_view(self):
        self.w.zoom_to(*SEG)
        for t in (300.5, 304.0, 308.75):
            self.assertAlmostEqual(self.w._t(self.w._x(t)), t, delta=0.05)

    def test_marks_outside_view_are_not_painted(self):
        """放大到段的左边，段上的跳变不该在最左/最右边缘留个假标记。"""
        self.w.tracks[0].jumps = [{"pts": 305.0, "delta": 74.0,
                                   "before": "18:03:30", "after": "18:04:44"}]
        self.w.set_active_key("k0")
        self.w._rebuild_track_marks(self.w.tracks[0])
        self.w.zoom_to(0.0, 60.0)            # 跳变在 305s，完全在视野外
        self.app.processEvents()
        img = self.w.grab().toImage()
        rows = self.w._rows()
        y = (rows[0][0] + rows[0][1]) // 2
        for x in (self.w._left() + self.w.PAD + 1, self.w.width() - self.w.PAD - 1):
            c = img.pixelColor(x, y)
            warm = c.red() > 90 and c.red() - c.green() > 35 and c.red() - c.blue() > 25
            self.assertFalse(warm, f"视野边缘出现了假跳变标记：x={x} {c.getRgb()}")


if __name__ == "__main__":
    unittest.main()
