"""轨道段块与任务列表必须始终一一对应。

背景：以前 `_plan_ranges_text()` 优先返回「正在标的那一段」，于是任务栏排了好几条，
轨道上却只剩最后标的那一段；从任务栏删一行也只在 280ms 防抖后才重算，删完轨道上还留着
已删任务的段块。这里锁死同步方向——段块只认任务列表，任何一边改动另一边立刻跟上。
"""
from __future__ import annotations

import datetime as _dt
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication              # noqa: E402

from src.clock import ClockAnchor                      # noqa: E402
from src.paths import config_dir                       # noqa: E402
from src.ui.main_window import MainWindow              # noqa: E402

DAY0 = _dt.datetime(2026, 11, 8).timestamp()


class _FakeInfo:
    duration = 60.0
    fps_float = 30.0
    width, height, rotation = 1920, 1080, 0
    fps = None


class JobsSyncTest(unittest.TestCase):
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
        w = self.w
        w.cur_path = os.path.join(tempfile.gettempdir(), "fake.mp4")
        w.cur_info = _FakeInfo()
        w.cur_keys = []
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

    def _mark(self, a: float, b: float) -> None:
        """模拟拖好起止标记（还没排进任务列表）。"""
        self.w.mark_in, self.w.mark_out = a, b
        self.w._sync_marks()

    # ---------------------------------------------------------------- 段块口径
    def test_track_mirrors_all_jobs_even_when_marking(self):
        """标记停在第一段上时，轨道上仍然要看到任务列表的三段。"""
        self._mark(0.0, 10.0)
        self.w.replan()
        self.assertEqual(len(self.w.cur_segments), 3)
        self.assertEqual(self.w._seg_owner, [0, 1, 2])

    def test_preview_only_for_uncommitted_range(self):
        """起止标记只是标记，不能额外画出段块；排进任务列表才多一段。"""
        self._mark(32.0, 36.0)                     # 还没排进去的一段
        self.w.replan()
        self.assertEqual(len(self.w.cur_segments), 3)   # 轨道上仍只有任务列表那三段
        self.w._push_job("00:00:32-00:00:36", master="")
        self.assertEqual(len(self.w.cur_segments), 4)
        self.assertEqual(self.w.tbl_jobs.rowCount(), 4)

    # ---------------------------------------------------------------- 删除同步
    def test_delete_from_table_updates_track_at_once(self):
        """从任务栏删一行：不调 replan，轨道段块也得立刻跟着少一段。"""
        self.w.tbl_jobs.selectRow(1)
        self.w.del_job()
        self.assertEqual(len(self.w._jobs), 2)
        self.assertEqual(len(self.w.cur_segments), 2)
        self.assertEqual(self.w._seg_owner, [0, 1])
        starts = [round(s.start, 1) for s in self.w.cur_segments]
        self.assertEqual(starts, [0.0, 40.0])

    def test_delete_all_leaves_empty_track(self):
        for _ in range(3):
            self.w.tbl_jobs.selectRow(0)
            self.w.del_job()
        self.assertEqual(self.w._jobs, [])
        self.assertEqual(self.w.cur_segments, [])
        self.assertEqual(self.w.timeline.segments, [])
        self.assertIsNone(self.w.timeline.sel_segment)

    def test_delete_from_track_updates_table_and_selection(self):
        self.w.timeline.segmentDeleteRequested.emit(1)
        self.assertEqual(len(self.w._jobs), 2)
        self.assertEqual(self.w.tbl_jobs.rowCount(), 2)
        self.assertEqual(len(self.w.cur_segments), 2)
        # 删掉后选中剩下最近的一条，两边不会都空着
        self.assertEqual(self.w.tbl_jobs.currentRow(), 1)

    # ---------------------------------------------------------------- 选中同步
    def test_selection_follows_table_row(self):
        self.w.tbl_jobs.selectRow(2)
        self.assertEqual(self.w.timeline.sel_segment, 2)
        self.w.tbl_jobs.clearSelection()
        self.assertIsNone(self.w.timeline.sel_segment)

    def test_track_click_selects_that_row(self):
        self.w.timeline.segmentClicked.emit(1)
        self.assertEqual(self.w.tbl_jobs.currentRow(), 1)
        self.assertEqual(self.w.timeline.sel_segment, 1)

    def test_one_job_with_two_ranges_keeps_clicked_segment(self):
        """一条任务含两段时，点第二段不能被"该任务第一段"顶掉。"""
        w = self.w
        w._jobs.clear()
        w._refresh_jobs()
        w._push_job("00:00:00-00:00:10,00:00:20-00:00:30", master="")
        self.assertEqual(len(w.cur_segments), 2)
        w.timeline.segmentClicked.emit(1)
        self.assertEqual(w.tbl_jobs.currentRow(), 0)
        self.assertEqual(w.timeline.sel_segment, 1)

    # ---------------------------------------------------------------- 四轨一致
    def test_every_track_gets_same_segments(self):
        tracks = [t for t in self.w.timeline.tracks]
        for t in tracks:
            self.assertEqual(len(t.segments), len(self.w.cur_segments))


if __name__ == "__main__":
    unittest.main()
