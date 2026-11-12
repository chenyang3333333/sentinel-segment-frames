"""轨道切换改成双击：单点不再换片，主镜头跟着切到的那一路走。

背景：四条轨道上下只隔 7px，以前随便点一下就换播放器，标注途中手一抖就把正在看的
那一路换掉了。现在单点只给一句提示，双击才切；切过去时「主镜头」下拉一起跟着换，
免得切到右路却还按左路当主镜头去排任务。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, QPointF, Qt              # noqa: E402
from PyQt6.QtGui import QMouseEvent                       # noqa: E402
from PyQt6.QtWidgets import QApplication                  # noqa: E402

from src.paths import config_dir                          # noqa: E402
from src.ui.main_window import MainWindow                 # noqa: E402
from src.ui.widgets import TimelineTrack, TimelineWidget  # noqa: E402

DUR = 600.0


def _click(widget, kind, x: int, y: int) -> None:
    ev = QMouseEvent(kind, QPointF(x, y), Qt.MouseButton.LeftButton,
                     Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    if kind == QEvent.Type.MouseButtonDblClick:
        widget.mouseDoubleClickEvent(ev)
    else:
        widget.mousePressEvent(ev)


class TrackSwitchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.w = TimelineWidget()
        tracks = [TimelineTrack(key=f"k{i}", label=n, duration=DUR)
                  for i, n in enumerate(("008左", "008右"))]
        self.w.set_tracks(tracks)
        self.w.resize(1000, self.w.minimumHeight())
        self.w.show()
        self.app.processEvents()
        self.rows = self.w._rows()
        self.x = self.w._left() + 40
        self.got: list[str] = []
        self.hints: list[str] = []
        self.w.trackActivated.connect(self.got.append)
        self.w.trackHintRequested.connect(self.hints.append)

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()

    def _y(self, row: int) -> int:
        return sum(self.rows[row]) // 2

    def test_single_click_does_not_switch(self):
        _click(self.w, QEvent.Type.MouseButtonPress, self.x, self._y(1))
        self.assertEqual(self.got, [])
        self.assertEqual(self.w.active, 0)

    def test_single_click_hints_only_once(self):
        for _ in range(3):
            _click(self.w, QEvent.Type.MouseButtonPress, self.x, self._y(1))
        self.assertEqual(len(self.hints), 1)
        self.assertIn("双击", self.hints[0])
        self.assertIn("008右", self.hints[0])

    def test_double_click_switches(self):
        _click(self.w, QEvent.Type.MouseButtonDblClick, self.x, self._y(1))
        self.assertEqual(self.got, ["k1"])

    def test_double_click_on_active_track_does_not_re_activate(self):
        """双击自己这条轨道不能当成「切换」，否则会打断放大/复原的手感。"""
        _click(self.w, QEvent.Type.MouseButtonPress, self.x, self._y(0))
        _click(self.w, QEvent.Type.MouseButtonDblClick, self.x, self._y(0))
        self.assertEqual(self.got, [])

    def test_single_track_never_switches(self):
        self.w.set_tracks([TimelineTrack(key="k0", label="008左", duration=DUR)])
        self.rows = self.w._rows()
        _click(self.w, QEvent.Type.MouseButtonPress, self.x, self._y(0))
        _click(self.w, QEvent.Type.MouseButtonDblClick, self.x, self._y(0))
        self.assertEqual(self.got, [])


class MasterFollowTest(unittest.TestCase):
    """双击切到某一路后，任务区的「主镜头」下拉要跟着换成那一路。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.cfg = os.path.join(config_dir(), "settings.json")
        cls.backup = None
        if os.path.exists(cls.cfg):
            fd, cls.backup = tempfile.mkstemp(suffix=".json")
            os.close(fd)
            shutil.copy2(cls.cfg, cls.backup)

    @classmethod
    def tearDownClass(cls):
        if cls.backup and os.path.exists(cls.backup):
            shutil.copy2(cls.backup, cls.cfg)
            os.unlink(cls.backup)

    def setUp(self):
        from tests._isolate_session import isolate
        isolate(self)
        self.w = MainWindow()
        self.left = os.path.join(tempfile.gettempdir(), "哨兵", "008左.mp4")
        self.right = os.path.join(tempfile.gettempdir(), "哨兵", "008右.mp4")
        self.w.files = [self.left, self.right]
        self.w._refresh_master_combo()

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()

    def test_follow_master_switches_combo(self):
        self.w._follow_master_to(self.right)
        self.assertEqual(self.w.cmb_master.currentData(), self.right)
        self.w._follow_master_to(self.left)
        self.assertEqual(self.w.cmb_master.currentData(), self.left)

    def test_follow_master_ignores_unknown_path(self):
        before = self.w.cmb_master.currentData()
        self.w._follow_master_to(os.path.join(tempfile.gettempdir(), "nope.mp4"))
        self.assertEqual(self.w.cmb_master.currentData(), before)

    def test_track_activated_switches_preview_and_master(self):
        """双击轨道（trackActivated）→ 预览换片 + 主镜头跟着换。"""
        self.w.files = [self.left, self.right]
        self.w.table.blockSignals(True)
        self.w.table.setRowCount(2)
        self.w.rows = {self.left: 0, self.right: 1}
        for i, p in enumerate((self.left, self.right)):
            from PyQt6.QtWidgets import QTableWidgetItem

            item = QTableWidgetItem(p)
            item.setData(Qt.ItemDataRole.UserRole, p)
            self.w.table.setItem(i, 0, item)
        self.w.table.blockSignals(False)

        self.w._on_track_clicked(self.right)
        self.assertEqual(self.w.table.currentRow(), 1)
        self.assertEqual(self.w.cmb_master.currentData(), self.right)


if __name__ == "__main__":
    unittest.main()
