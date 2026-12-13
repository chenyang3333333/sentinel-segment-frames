"""轨道上的段块：选中要能对上任务行，Delete 要能撤掉那一条（并可撤销）。

背景：以前标错一段只能去任务列表里找那一行删，轨道上看着段块却点不动。
这里锁死三件事——段块能对上任务、点了能选中对应行、删了能撤销回来。
"""
from __future__ import annotations

import datetime as _dt
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from src.clock import ClockAnchor                      # noqa: E402
from src.paths import config_dir                       # noqa: E402
from src.ui.main_window import MainWindow              # noqa: E402

DAY0 = _dt.datetime(2026, 11, 8).timestamp()


class _FakeInfo:
    duration = 60.0
    fps_float = 30.0
    width, height, rotation = 1920, 1080, 0
    fps = None


class SegmentSelectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        # 测完把 settings.json 复原，别把界面上手调的时间段写进仓库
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
        self.enterContext(patch.object(self.w, "_ask_delete_job_outputs",
                                       return_value=QMessageBox.StandardButton.Yes))
        self.enterContext(patch.object(self.w, "_trash_job_outputs", return_value=True))
        w = self.w
        w.cur_path = os.path.join(tempfile.gettempdir(), "fake.mp4")
        w.cur_info = _FakeInfo()
        w.cur_keys = []
        # 画面时间从 00:00:00 起，方便直接写 00:00:20-00:00:30
        w.cur_clock = ClockAnchor(ok=True, offset=DAY0, scanned=True)
        w._jobs.clear()
        w._refresh_jobs()
        for text in ("00:00:00-00:00:10", "00:00:20-00:00:30", "00:00:40-00:00:50"):
            w._push_job(text, master="")
        w.replan()

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()

    def test_segments_map_to_jobs(self):
        w = self.w
        self.assertEqual(len(w.cur_segments), 3)
        self.assertEqual(w._seg_owner, [0, 1, 2])
        self.assertAlmostEqual(w.cur_segments[1].start, 20.0, delta=0.05)

    def test_click_selects_job_row(self):
        self.w.timeline.segmentClicked.emit(1)
        self.assertEqual(self.w.timeline.sel_segment, 1)
        self.assertEqual(self.w.tbl_jobs.currentRow(), 1)
        self.assertIn("第 2 段", self.w.lbl_mark.text())

    def test_delete_removes_that_job(self):
        self.w.timeline.segmentDeleteRequested.emit(1)
        self.w.replan()                       # 正常走 280ms 防抖，测试里直接重算
        self.assertEqual(len(self.w._jobs), 2)
        self.assertEqual(len(self.w.cur_segments), 2)
        self.assertEqual(self.w._seg_owner, [0, 1])
        # 删掉的是中间那段，剩下的两段区间应该还接得上
        starts = [round(s.start, 1) for s in self.w.cur_segments]
        self.assertEqual(starts, [0.0, 40.0])

    def test_delete_is_undoable(self):
        self.w.timeline.segmentDeleteRequested.emit(0)
        self.w.replan()
        self.assertEqual(len(self.w._jobs), 2)
        self.w.undo_job()
        self.assertEqual(len(self.w._jobs), 3)
        self.w.replan()
        self.assertEqual(len(self.w.cur_segments), 3)

    def test_delete_without_owner_is_noop(self):
        self.w._seg_owner = [-1] * len(self.w.cur_segments)
        n = len(self.w._jobs)
        self.w.timeline.segmentDeleteRequested.emit(0)
        self.assertEqual(len(self.w._jobs), n)
        self.assertIn("找不到对应任务", self.w.lbl_mark.text())

    def test_click_clears_selection_outside_segments(self):
        self.w.timeline.set_selected_segment(2)
        self.assertEqual(self.w.timeline.sel_segment, 2)
        self.w.timeline.set_segments([])      # 段块清空后选中态要跟着失效
        self.assertIsNone(self.w.timeline.sel_segment)

    def test_reset_clears_track_and_table(self):
        """重置要把轨道上的段块、选中态、任务行全部清掉，不能只清表。"""
        w = self.w
        w.timeline.set_selected_segment(1)
        w.tbl_jobs.selectRow(0)
        w.timeline.zoom_to(20.0, 30.0)
        w.reset_jobs()
        self.assertEqual(w._jobs, [])
        self.assertEqual(w.cur_segments, [])
        self.assertEqual(w.timeline.segments, [])
        self.assertIsNone(w.timeline.sel_segment)
        self.assertEqual(w.tbl_jobs.selectedIndexes(), [])
        self.assertFalse(w.timeline.zoomed())
        self.assertIsNone(w.mark_in)
        self.assertIn("轨道段块", w.lbl_mark.text())

    def test_reset_is_undoable(self):
        self.w.reset_jobs()
        self.assertEqual(self.w._jobs, [])
        self.w.undo_job()
        self.assertEqual(len(self.w._jobs), 3)
        self.w.replan()
        self.assertEqual(len(self.w.cur_segments), 3)

    def test_switch_track_keeps_playhead(self):
        """点另一条轨道换机位：播放头停在我滑到的地方，不退回片头；换另一组才回片头。"""
        from PyQt6.QtWidgets import QTableWidgetItem
        from PyQt6.QtCore import Qt

        w = self.w
        A = os.path.join(tempfile.gettempdir(), "008左.mp4")
        B = os.path.join(tempfile.gettempdir(), "008右.mp4")
        C = os.path.join(tempfile.gettempdir(), "009左.mp4")
        w.files = [A, B, C]
        w.table.clearContents()
        w.table.setRowCount(0)
        for i, p in enumerate((A, B, C)):
            w.table.insertRow(i)
            it = QTableWidgetItem(os.path.basename(p))
            it.setData(Qt.ItemDataRole.UserRole, p)
            w.table.setItem(i, 0, it)
            for c in (1, 2):
                w.table.setItem(i, c, QTableWidgetItem(""))
        w.rows = {A: 0, B: 1, C: 2}
        for p in (A, B, C):
            w.cache[p] = {"info": _FakeInfo(), "keys": []}
        w.cur_path = A
        w.timeline.set_media(_FakeInfo.duration)
        w.timeline.set_playhead(37.5)

        w.table.selectRow(1)                     # 同组换镜头
        self.assertEqual(w.cur_path, B)
        self.assertAlmostEqual(w.timeline.playhead, 37.5, delta=0.05)
        self.assertAlmostEqual(w._open_start, 37.5, delta=0.05)

        w.timeline.set_playhead(42.0)
        w.table.selectRow(2)                     # 换到另一组素材
        self.assertEqual(w.cur_path, C)
        self.assertAlmostEqual(w.timeline.playhead, 0.0, delta=0.05)
        self.assertAlmostEqual(w._open_start, 0.0, delta=0.05)

    def test_hscroll_follows_zoom_and_drags_view(self):
        """剪映式底部滚动条：整片时藏着；放大后出现、位置同步；拖动挪视野。"""
        w = self.w
        w.timeline.set_media(60.0)
        w._sync_hscroll()
        self.assertTrue(w.hscroll.isHidden())
        w.timeline.zoom_to(20.0, 30.0)
        w._sync_hscroll()
        self.assertFalse(w.hscroll.isHidden())
        start, span = w.timeline._view()
        self.assertAlmostEqual(w.hscroll.value() / 1000.0, start, delta=0.01)
        self.assertAlmostEqual(w.hscroll.pageStep() / 1000.0, span, delta=0.01)
        # 拖到最右 = 视野挪到片尾
        w.hscroll.setValue(w.hscroll.maximum())
        start2, span2 = w.timeline._view()
        self.assertAlmostEqual(start2 + span2, 60.0, delta=0.01)
        self.assertAlmostEqual(span2, span, delta=0.01)
        # 复原整片后滚动条重新藏起来
        w.timeline.reset_zoom()
        w._sync_hscroll()
        self.assertTrue(w.hscroll.isHidden())


if __name__ == "__main__":
    unittest.main()
