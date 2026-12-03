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
from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt         # noqa: E402
from PyQt6.QtGui import QMouseEvent, QWheelEvent             # noqa: E402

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

    def test_playhead_does_not_steal_view_after_manual_zoom(self):
        """放大到某段后，播放回调不能再把视野拽回播放头（否则"归到片段"等于没用）。"""
        self.w.zoom_to(*SEG)
        start, span = self.w._view()
        self.w.set_playhead(450.0)           # 播放头远远在视野之外
        self.assertEqual(self.w._view(), (start, span))

    def test_explicit_seek_takes_view_back(self):
        """用户主动定位（点时间轴/缩略图）才重新接管视野。"""
        self.w.zoom_to(*SEG)
        self.w.set_playhead(450.0, follow=True)
        start, span = self.w._view()
        self.assertLessEqual(start, 450.0)
        self.assertGreaterEqual(start + span, 450.0)

    def test_reset_zoom_restores_follow(self):
        self.w.zoom_to(*SEG)
        self.w.reset_zoom()
        self.w.zoom_to(*SEG)
        self.w.reset_zoom()
        self.w._zoom_at(500, 1.6)             # 手动缩放（等效原按钮放大）
        start, _span = self.w._view()
        self.w.set_playhead(450.0)
        self.assertEqual(self.w._view()[0], start)
        self.w.reset_zoom()
        self.assertFalse(self.w.zoomed())

    def test_ctrl_wheel_zooms_plain_wheel_does_not(self):
        """剪映式：Ctrl+滚轮才缩放；整片视野下普通滚轮不缩放（不误触发）。"""
        x = 500
        before = self.w._t(x)
        for _ in range(3):                    # 普通滚轮：什么也不该发生
            ev = QWheelEvent(QPointF(x, 30), QPointF(x, 30), QPoint(0, 0), QPoint(0, 120),
                             Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                             Qt.ScrollPhase.NoScrollPhase, False)
            QApplication.sendEvent(self.w, ev)
            self.app.processEvents()
        self.assertFalse(self.w.zoomed())
        for _ in range(2):                    # Ctrl+滚轮：以光标为锚点放大
            ev = QWheelEvent(QPointF(x, 30), QPointF(x, 30), QPoint(0, 0), QPoint(0, 120),
                             Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier,
                             Qt.ScrollPhase.NoScrollPhase, False)
            QApplication.sendEvent(self.w, ev)
            self.app.processEvents()
        self.assertTrue(self.w.zoomed())
        self.assertAlmostEqual(self.w._t(x), before, delta=0.4)

    def test_plain_wheel_pans_when_zoomed(self):
        """放大后普通滚轮＝前后平移：上滚往前（视野起点变小），跨度不变。"""
        self.w.zoom_to(*SEG)
        start, span = self.w._view()
        ev = QWheelEvent(QPointF(500, 30), QPointF(500, 30), QPoint(0, 0), QPoint(0, 120),
                         Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                         Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(self.w, ev)
        self.app.processEvents()
        new_start, new_span = self.w._view()
        self.assertAlmostEqual(new_span, span, places=6)
        self.assertLess(new_start, start)     # 上滚 = 往前看

    def test_set_media_keep_position_for_track_switch(self):
        """切换镜头用 keep_position：播放头和缩放视野都不复位；换新片子才回整片+片头。"""
        self.w.zoom_to(*SEG)
        self.w.set_playhead(305.0, follow=False)
        start, span = self.w._view()
        self.w.set_media(DUR, keep_position=True)
        self.assertAlmostEqual(self.w.playhead, 305.0, delta=1e-6)
        self.assertAlmostEqual(self.w._view()[0], start, delta=1e-6)
        self.assertAlmostEqual(self.w._view()[1], span, delta=1e-6)
        self.w.set_media(DUR)                  # 换另一组素材：整片 + 片头
        self.assertEqual(self.w.playhead, 0.0)
        self.assertFalse(self.w.zoomed())

    def test_view_changed_signal_and_set_view_start(self):
        """视窗变化广播 viewChanged（主窗口据此亮出滚动条）；set_view_start 只挪起点。"""
        seen = []
        self.w.viewChanged.connect(lambda: seen.append(self.w._view()))
        self.w.zoom_to(*SEG)
        self.assertTrue(seen)                 # zoom_to 触发了信号
        _s, span = self.w._view()
        self.w.set_view_start(100.0)
        start2, span2 = self.w._view()
        self.assertAlmostEqual(span2, span, places=6)
        self.assertAlmostEqual(start2, 100.0, delta=1e-6)
        self.assertEqual(seen[-1], (start2, span2))
        self.w.reset_zoom()
        self.assertFalse(self.w.zoomed())
        self.assertEqual(seen[-1], (0.0, self.w.duration))

    def test_middle_drag_pans_view(self):
        self.w.zoom_to(*SEG)
        start, span = self.w._view()
        for typ, x in ((QEvent.Type.MouseButtonPress, 500),
                       (QEvent.Type.MouseMove, 380),
                       (QEvent.Type.MouseButtonRelease, 380)):
            ev = QMouseEvent(typ, QPointF(x, 40), Qt.MouseButton.MiddleButton,
                             Qt.MouseButton.MiddleButton if typ != QEvent.Type.MouseButtonRelease
                             else Qt.MouseButton.NoButton,
                             Qt.KeyboardModifier.NoModifier)
            QApplication.sendEvent(self.w, ev)
            self.app.processEvents()
        new_start, new_span = self.w._view()
        self.assertAlmostEqual(new_span, span, places=6)
        self.assertGreater(new_start, start)         # 往左拖 = 视野往右挪
        self.assertIsNone(self.w._pan_drag)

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

    # ---------------------------------------------- 悬停时间徽标 + 拖动跟手
    def test_badge_text_video_and_osd(self):
        """徽标文本：主轨 PTS 0.1s 一位小数，有主镜头时钟时多一行内置时间到秒。"""
        from src.clock import ClockAnchor
        import datetime
        day0 = datetime.datetime(2026, 11, 8, 18, 3, 18).timestamp()
        anchor = ClockAnchor(ok=True, offset=day0, scanned=True)
        self.w.set_clock(anchor)
        line1, line2 = self.w._badge_text(125.4)
        self.assertEqual(line1, "主轨 00:02:05.4")
        self.assertEqual(line2, "画面 18:05:23")
        # 没有时钟（或未读成功）就不该胡编内置时间
        self.w.set_clock(None)
        _l1, line2 = self.w._badge_text(125.4)
        self.assertEqual(line2, "")

    def test_tooltip_only_updates_on_change(self):
        """拖动卡顿主因：每次 move 都 setToolTip 会让 Qt 反复弹窗。内容没变就别调。"""
        self.w._set_tip("abc")
        self.w._set_tip("abc")               # 第二次内容相同，不应覆盖缓存
        self.assertEqual(self.w._tip, "abc")

    def test_scrub_moves_playhead_and_throttles_seek(self):
        """按住空白拖动 = 播放头跟着走，seek 限流（160ms 一条），松手补一次。"""
        seeks: list[float] = []
        self.w.seekRequested.connect(seeks.append)
        # 在空白处按下（不在段上、不在标记手上）
        x = self.w._left() + self.w.PAD + 5
        y = sum(self.w._rows()[0]) // 2
        press = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(x, y),
                            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                            Qt.KeyboardModifier.NoModifier)
        self.w.mousePressEvent(press)
        self.assertTrue(self.w._scrub)
        self.assertEqual(len(seeks), 1)      # 按下立刻定位一次
        for i in range(5):                   # 连续 move：即使时间变了，160ms 内只发一次
            if i:                            # 第一次 move 距按下已超过限流窗口，该发
                self.w._last_scrub_ms = __import__("time").monotonic() * 1000.0
            mv = QMouseEvent(QEvent.Type.MouseMove, QPointF(x + 60, y),
                             Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                             Qt.KeyboardModifier.NoModifier)
            self.w.mouseMoveEvent(mv)
            x += 60
        self.assertEqual(len(seeks), 2)      # 限流：5 次 move 只多 1 条
        self.assertAlmostEqual(self.w.playhead, self.w._t(x), delta=1e-6)
        rel = QMouseEvent(QEvent.Type.MouseButtonRelease, QPointF(x, y),
                          Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                          Qt.KeyboardModifier.NoModifier)
        self.w.mouseReleaseEvent(rel)
        self.assertFalse(self.w._scrub)
        self.assertEqual(len(seeks), 3)      # 松手补最后一次


if __name__ == "__main__":
    unittest.main()
