"""轨道切换改成双击：单点不换片，双击与数字键一样联动主镜头。

背景：四条轨道上下只隔 7px，以前随便点一下就换播放器，标注途中手一抖就把正在看的
那一路换掉了。现在单点只给一句提示，双击才切预览并同步主镜头；已有任务保存的
主镜头不改写。
"""
from __future__ import annotations

import datetime as _dt
import os
import shutil
import sys
import tempfile
import unittest
from types import MethodType, SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, QPointF, Qt              # noqa: E402
from PyQt6.QtGui import QKeyEvent, QMouseEvent             # noqa: E402
from PyQt6.QtWidgets import QApplication, QTableWidgetItem  # noqa: E402

from src.paths import config_dir                          # noqa: E402
from src.clock import ClockAnchor                         # noqa: E402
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
    """双击切轨和数字键一样更新主镜头下拉，已有任务不改写。"""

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

    def test_merged_camera_names_form_one_track_group(self):
        """062右_merged / 062前_merged 要认成同一组，切轨才能停在当前位置。"""
        folder = os.path.join(tempfile.gettempdir(), "哨兵合并")
        files = [os.path.join(folder, f"062{cam}_merged.mp4")
                 for cam in ("右", "前", "后", "左")]
        self.w.files = files
        self.assertTrue(self.w._same_group(files[0], files[1]))
        self.assertEqual(len(self.w._sibling_tracks(files[0])), 4)

    def test_track_activated_switches_preview_and_master(self):
        """双击轨道同时切预览与主镜头下拉。"""
        self.w.files = [self.left, self.right]
        self.w.table.blockSignals(True)
        self.w.table.setRowCount(2)
        self.w.rows = {self.left: 0, self.right: 1}
        for i, p in enumerate((self.left, self.right)):
            item = QTableWidgetItem(p)
            item.setData(Qt.ItemDataRole.UserRole, p)
            self.w.table.setItem(i, 0, item)
        self.w.table.blockSignals(False)
        self.w.cmb_master.setCurrentIndex(self.w.cmb_master.findData(self.left))

        self.w._on_track_clicked(self.right)
        self.assertEqual(self.w.table.currentRow(), 1)
        self.assertEqual(self.w.cmb_master.currentData(), self.right)

    def test_track_activated_keeps_selected_job_saved_master(self):
        """切换下拉不偷偷改写已有任务已保存的主镜头。"""
        self.w._jobs = [{
            "ranges": "00:00:10-00:00:20", "master": self.left,
            "no": 1, "name": "测试任务", "label": "", "count": 1,
        }]
        self.w._refresh_jobs()
        self.w.tbl_jobs.selectRow(0)
        self.w.cmb_master.setCurrentIndex(self.w.cmb_master.findData(self.left))
        self.w.table.blockSignals(True)
        self.w.table.setRowCount(2)
        self.w.rows = {self.left: 0, self.right: 1}
        for i, path in enumerate((self.left, self.right)):
            item = QTableWidgetItem(path)
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.w.table.setItem(i, 0, item)
        self.w.table.blockSignals(False)

        self.w._on_track_clicked(self.right)
        self.assertEqual(self.w._jobs[0]["master"], self.left)
        self.assertEqual(self.w.tbl_jobs.item(0, 3).text(), "左")
        self.assertEqual(self.w.cmb_master.currentData(), self.right)

    def test_input_item_click_updates_master_like_digit_key(self):
        self.w.table.blockSignals(True)
        self.w.table.setRowCount(2)
        self.w.rows = {self.left: 0, self.right: 1}
        for i, path in enumerate((self.left, self.right)):
            item = QTableWidgetItem(path)
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.w.table.setItem(i, 0, item)
        self.w.table.blockSignals(False)
        self.w.cmb_master.setCurrentIndex(self.w.cmb_master.findData(self.left))

        self.w._on_input_item_clicked(self.w.table.item(1, 0))
        self.assertEqual(self.w.cmb_master.currentData(), self.right)

    def test_anomaly_preview_keeps_master_unchanged(self):
        self.w.files = [self.left, self.right]
        self.w.rows = {self.left: 0, self.right: 1}
        self.w.table.setRowCount(2)
        for i, path in enumerate((self.left, self.right)):
            item = QTableWidgetItem(path)
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.w.table.setItem(i, 0, item)
        self.w.cur_path = self.left
        self.w.cmb_master.setCurrentIndex(self.w.cmb_master.findData(self.left))
        with mock.patch.object(self.w.timeline, "set_playhead"), \
                mock.patch.object(self.w, "seek_preview"), \
                mock.patch.object(self.w, "_sync_marks"):
            self.w._preview_anomaly(self.right, 10.0)
        self.assertEqual(self.w.cmb_master.currentData(), self.left)

    def test_new_job_uses_master_combo_or_preview_when_automatic(self):
        self.w.cur_path = self.right
        self.w.cmb_master.setCurrentIndex(self.w.cmb_master.findData(self.left))

        self.assertTrue(self.w._push_job("18:03:30-18:03:40"))
        self.assertEqual(self.w._jobs[-1]["master"], self.left)
        self.w.cmb_master.setCurrentIndex(0)
        self.assertTrue(self.w._push_job("18:03:40-18:03:50"))
        self.assertEqual(self.w._jobs[-1]["master"], self.right)
        self.assertEqual(self.w.cmb_master.currentData(), "")

    def test_digits_update_master_and_only_idle_preview_starts_a_scan(self):
        w = self.w
        front = self.left.replace("左.mp4", "前.mp4")
        rear = self.left.replace("左.mp4", "后.mp4")
        paths = [front, self.left, self.right, rear]
        w.files = paths
        w.rows = {path: row for row, path in enumerate(paths)}
        info = SimpleNamespace(duration=DUR, fps_float=30.0, rotation=0, height=1080)
        w.cache = {path: {"info": info} for path in paths}
        w.table.blockSignals(True)
        w.table.setRowCount(len(paths))
        for row, path in enumerate(paths):
            item = QTableWidgetItem(path)
            item.setData(Qt.ItemDataRole.UserRole, path)
            w.table.setItem(row, 0, item)
        w.table.selectRow(1)
        w.table.blockSignals(False)
        w.cur_path, w.cur_info = self.left, info
        w._refresh_master_combo()
        w.cmb_master.setCurrentIndex(w.cmb_master.findData(self.left))
        w.timeline.setFocus()
        with mock.patch.object(w._scan_pool, "start"), \
                mock.patch.object(w, "_load_clock"), mock.patch.object(w, "_prefetch_siblings"), \
                mock.patch.object(w.vplayer, "open"), mock.patch.object(w, "_hint_quality"):
            for has_task, processing in ((False, False), (True, False), (True, True)):
                if has_task:
                    w._jobs = [{"ranges": "00:00:10-00:00:20", "master": self.left, "no": 1}]
                    w._task_results[0] = "completed"
                    w._refresh_jobs()
                    w.tbl_jobs.selectRow(0)
                w._rescan_inflight.clear()
                with mock.patch.object(w, "worker", object() if processing else None):
                    for digit, path in ((3, self.right), (4, rear), (1, front), (2, self.left)):
                        with self.subTest(has_task=has_task, processing=processing, digit=digit):
                            event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_0 + digit,
                                              Qt.KeyboardModifier.NoModifier)
                            self.assertTrue(w.eventFilter(w, event))
                            if processing:
                                self.assertFalse(w._rescan_inflight)
                            else:
                                self.assertIn(path, w._rescan_inflight)
                            self.assertEqual(w.cur_path, path)
                            self.assertEqual(w.cmb_master.currentData(), path)
                            self.assertEqual([t.key for t in w.timeline.tracks if t.master], [path])
                            if has_task:
                                self.assertEqual(w._jobs[0]["master"], self.left)
                                self.assertEqual(w.tbl_jobs.item(0, 5).text(), "100%")
                                self.assertEqual(w.tbl_jobs.cellWidget(0, 6).text(), "重试")
                            else:
                                self.assertEqual(w._jobs, [])


class TrackClockMapTest(unittest.TestCase):
    """纯逻辑测试：不创建 Qt 窗口，避免多媒体对象回收干扰全套回归。"""

    class _Timeline:
        def __init__(self, playhead: float):
            self.playhead = playhead

        def set_playhead(self, seconds: float, follow=None) -> None:
            self.playhead = seconds

    def _fake(self, base: float):
        target = os.path.join(tempfile.gettempdir(), "哨兵", "008右.mp4")
        fake = SimpleNamespace(
            cur_path=os.path.join(tempfile.gettempdir(), "哨兵", "008左.mp4"),
            cur_clock=ClockAnchor(ok=True, offset=base),
            timeline=self._Timeline(120.0),
            cache={target: {"info": SimpleNamespace(duration=600.0)}},
            _track_data={}, cur_info=SimpleNamespace(duration=600.0),
            vplayer=SimpleNamespace(seek=mock.Mock()),
            _clock_switch_target=None,
            _alignment_epoch=None,
            _timeline_base_epoch=None,
            log=mock.Mock(), _update_now_label=mock.Mock())
        fake._sibling_tracks = lambda _path: [fake.cur_path, target]
        fake._timeline_master_path = MethodType(
            MainWindow._timeline_master_path, fake)
        fake._anchor_for_path = MethodType(MainWindow._anchor_for_path, fake)
        fake._clock_standard_for = MethodType(
            MainWindow._clock_standard_for, fake)
        fake._timeline_master = MethodType(
            MainWindow._timeline_master, fake)
        fake._display_from_local = MethodType(
            MainWindow._display_from_local, fake)
        fake._local_from_display = MethodType(
            MainWindow._local_from_display, fake)
        return fake, target

    def test_switch_preserves_internal_time_across_29_and_30_fps(self):
        base = _dt.datetime(2026, 11, 9).timestamp()
        fake, target = self._fake(base)
        fake._track_data[target] = {
            "anchor": ClockAnchor(ok=True, offset=base + 1.0)}
        start, pending = MainWindow._switch_start_for_path(fake, target, True)
        self.assertAlmostEqual(start, 119.0, places=3)
        self.assertIsNone(pending)

    def test_missing_target_anchor_waits_then_corrects(self):
        base = _dt.datetime(2026, 11, 9).timestamp()
        fake, target = self._fake(base)
        with mock.patch("src.ui.main_window.load_cached_clock", return_value=None):
            start, pending = MainWindow._switch_start_for_path(fake, target, True)
        self.assertAlmostEqual(start, 120.0, places=3)
        self.assertAlmostEqual(pending, base + 120.0, places=3)

        fake.cur_path = target
        fake._clock_switch_target = pending
        MainWindow._apply_pending_clock_switch(
            fake, target, ClockAnchor(ok=True, offset=base + 1.0))
        self.assertAlmostEqual(fake.timeline.playhead, 119.0, places=3)
        fake.vplayer.seek.assert_called_once_with(119.0)

    def test_task_master_is_selected_as_standard(self):
        base = _dt.datetime(2026, 11, 9).timestamp()
        fake, target = self._fake(base)
        fake.cur_clock = ClockAnchor(
            ok=True, offset=base, scanned=True,
            samples=[[100.0, "", "", 1], [200.0, "", "", 1]],
            jumps=[[100.0, base + 0.5, 0], [200.0, base + 1.0, 0]])
        fake._track_data[target] = {
            "anchor": ClockAnchor(
                ok=True, offset=base + 10.0, scanned=True,
                samples=[[100.0, "", "", 1], [200.0, "", "", 1]],
                jumps=[[100.0, base + 11.5, 0], [200.0, base + 13.0, 0]])}
        path, anchor = MainWindow._clock_standard_for(
            fake, [fake.cur_path, target])
        self.assertEqual(path, fake.cur_path)
        self.assertIs(anchor, fake.cur_clock)

    def test_missing_master_clock_does_not_fall_back_to_another_track(self):
        base = _dt.datetime(2026, 11, 9).timestamp()
        fake, target = self._fake(base)
        fake.cur_clock = ClockAnchor(ok=False)
        fake._track_data[target] = {
            "anchor": ClockAnchor(ok=True, offset=base + 1.0)}
        path, anchor = MainWindow._clock_standard_for(
            fake, [fake.cur_path, target])
        self.assertEqual(path, fake.cur_path)
        self.assertIsNone(anchor)


if __name__ == "__main__":
    unittest.main()
