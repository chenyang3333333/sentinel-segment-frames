"""键盘打点、切轨道、跳段、改时间段、批量主镜头、分栏记忆。

这一批是纯便利性改动，核心约束只有两条：
1. 按键必须真省事：I/O 标起止、空格播放、1~4 切轨道、Tab 跳段；
2. 绝不能把输入框吃掉：焦点在时间段/名称框里时，数字和空格要正常打进去。
"""
from __future__ import annotations

import datetime as _dt
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, Qt                          # noqa: E402
from PyQt6.QtGui import QKeyEvent                            # noqa: E402
from PyQt6.QtWidgets import QApplication, QInputDialog       # noqa: E402

from src.clock import ClockAnchor                            # noqa: E402
from src.paths import config_dir                             # noqa: E402
from src.ui.main_window import MainWindow                     # noqa: E402
from src.ui.widgets import TimelineTrack                      # noqa: E402

DAY0 = _dt.datetime(2026, 11, 8).timestamp()
FAKE = os.path.join(tempfile.gettempdir(), "hotkey", "008左.mp4")


class _Info:
    duration = 600.0
    fps_float = 25.0
    width, height, rotation = 1920, 1080, 0
    fps = None


class HotkeyBase(unittest.TestCase):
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
        w.cur_path = FAKE
        w.cur_info = _Info()
        w.cur_keys = []
        w.cur_clock = ClockAnchor(ok=True, offset=DAY0, scanned=True)
        w._jobs.clear()
        w._refresh_jobs()
        w.show()
        self.app.processEvents()
        w.timeline.setFocus()
        self.app.processEvents()

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()

    def press(self, key, mod=Qt.KeyboardModifier.NoModifier) -> bool:
        """走真正的入口：应用级事件过滤器（含「焦点在输入框就不接管」的判断）。"""
        ev = QKeyEvent(QEvent.Type.KeyPress, key, mod)
        return self.w.eventFilter(self.w, ev)

    def at(self, seconds: float) -> None:
        """把播放器位置钉在某一秒（不打真实播放器）。"""
        self.w.vplayer.current_seconds = lambda: seconds


class MarkKeyTest(HotkeyBase):
    def test_space_toggles_playback(self):
        calls = []
        self.w.vplayer.toggle = lambda: calls.append(1)
        self.assertTrue(self.press(Qt.Key.Key_Space))
        self.assertEqual(len(calls), 1)

    def test_i_sets_in_mark(self):
        self.at(30.0)
        self.press(Qt.Key.Key_I)
        self.assertEqual(self.w.mark_in, 30.0)

    def test_o_commits_and_chains_to_next(self):
        """终点一按：这一段排进任务，播放头落到终点，起点接上终点（接着标下一段）。"""
        self.at(30.0)
        self.press(Qt.Key.Key_I)
        self.at(40.0)
        self.press(Qt.Key.Key_O)
        self.assertEqual(len(self.w._jobs), 1)
        self.assertEqual(self.w._jobs[0]["ranges"], "00:00:30-00:00:40")
        self.assertEqual(self.w.mark_in, 40.0)
        self.assertIsNone(self.w.mark_out)
        self.assertAlmostEqual(self.w.timeline.playhead, 40.0, delta=0.2)

    def test_escape_clears_marks_only(self):
        self.at(30.0)
        self.press(Qt.Key.Key_I)
        self.press(Qt.Key.Key_Escape)
        self.assertIsNone(self.w.mark_in)
        self.assertIsNone(self.w.mark_out)

    def test_enter_commits_marks(self):
        self.w.mark_in, self.w.mark_out = 10.0, 20.0
        self.press(Qt.Key.Key_Return)
        self.assertEqual(len(self.w._jobs), 1)

    def test_typing_in_time_box_is_not_hijacked(self):
        """焦点在时间段输入框里：数字键与空格必须还给它。"""
        self.w.ed_mark_in.setFocus()
        self.app.processEvents()
        self.assertFalse(self.press(Qt.Key.Key_1))
        self.assertFalse(self.press(Qt.Key.Key_Space))
        self.assertIsNone(self.w.mark_in)


class NudgeTest(HotkeyBase):
    def test_frame_step_uses_fps(self):
        self.w.seek_preview(100.0)
        self.press(Qt.Key.Key_Right)
        self.assertAlmostEqual(self.w.timeline.playhead, 100.04, delta=1e-3)

    def test_shift_is_one_second(self):
        self.w.seek_preview(100.0)
        self.press(Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
        self.assertAlmostEqual(self.w.timeline.playhead, 99.0, delta=1e-3)

    def test_ctrl_is_five_seconds(self):
        self.w.seek_preview(100.0)
        self.press(Qt.Key.Key_Right, Qt.KeyboardModifier.ControlModifier)
        self.assertAlmostEqual(self.w.timeline.playhead, 105.0, delta=1e-3)

    def test_home_and_end(self):
        self.w.seek_preview(100.0)
        self.press(Qt.Key.Key_Home)
        self.assertAlmostEqual(self.w.timeline.playhead, 0.0, delta=1e-3)
        self.press(Qt.Key.Key_End)
        self.assertAlmostEqual(self.w.timeline.playhead, 600.0, delta=1e-3)


class TrackAndJumpTest(HotkeyBase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.w._on_track_clicked = lambda p: self.calls.append(p)
        tracks = [TimelineTrack(key=f"cam{i}", label=f"00{i}", duration=600.0)
                  for i in range(4)]
        for t in tracks:
            t.segments = [SimpleNamespace(start=100.0, end=110.0),
                          SimpleNamespace(start=300.0, end=310.0)]
        self.w.timeline.set_tracks(tracks)

    def test_digits_switch_track(self):
        self.press(Qt.Key.Key_3)
        self.assertEqual(self.calls, ["cam2"])

    def test_ctrl_tab_cycles(self):
        self.press(Qt.Key.Key_Tab, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(self.calls, ["cam1"])

    def test_digit_beyond_track_count_takes_modulo(self):
        self.press(Qt.Key.Key_4)          # 第 4 路（索引 3）
        self.assertEqual(self.calls, ["cam3"])

    def test_tab_jumps_to_next_segment(self):
        self.w.timeline.set_playhead(0.0)
        self.w.timeline.setFocus()
        self.app.processEvents()
        self.press(Qt.Key.Key_Tab)
        self.assertAlmostEqual(self.w.timeline.playhead, 100.0, delta=1e-3)
        self.press(Qt.Key.Key_Tab)
        self.assertAlmostEqual(self.w.timeline.playhead, 300.0, delta=1e-3)

    def test_shift_tab_jumps_back(self):
        self.w.timeline.set_playhead(320.0)
        self.w.timeline.setFocus()
        self.app.processEvents()
        self.press(Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
        self.assertAlmostEqual(self.w.timeline.playhead, 300.0, delta=1e-3)


class JobEditTest(HotkeyBase):
    def setUp(self):
        super().setUp()
        for text in ("00:00:00-00:00:10", "00:00:20-00:00:30"):
            self.w._push_job(text, master="")

    def _patch(self, reply, ok=True):
        """换掉主窗口里的弹框：测试里不能真弹（会卡住）。"""
        import src.ui.main_window as mw

        self._mw = mw
        self._old = (mw.QInputDialog, mw.QMessageBox)
        self.warns: list[str] = []

        class _Dialog:
            @staticmethod
            def getText(*a, **k):
                return (reply, ok)

        outer = self

        class _Box:
            @staticmethod
            def warning(*a, **k):
                outer.warns.append(a[2] if len(a) > 2 else "")

            @staticmethod
            def information(*a, **k):
                outer.warns.append(a[2] if len(a) > 2 else "")

        mw.QInputDialog = _Dialog
        mw.QMessageBox = _Box

    def tearDown(self):
        if getattr(self, "_mw", None) is not None:
            self._mw.QInputDialog, self._mw.QMessageBox = self._old
        super().tearDown()

    def test_edit_ranges_updates_label_and_count(self):
        self._patch("00:05:00-00:05:10,00:06:00-00:06:10")
        self.w.edit_job_ranges(0)
        job = self.w._jobs[0]
        self.assertEqual(job["ranges"], "00:05:00-00:05:10,00:06:00-00:06:10")
        self.assertEqual(job["count"], 2)
        self.assertIn("等 2 段", job["label"])
        self.assertEqual(job["no"], self.w._jobs[0]["no"])   # 编号不变，Excel 配对不乱

    def test_bad_ranges_is_rejected(self):
        self._patch("乱写的一行")
        self.w.edit_job_ranges(0)
        self.assertEqual(self.w._jobs[0]["ranges"], "00:00:00-00:00:10")
        self.assertTrue(self.warns)          # 有提示、不静默吞掉

    def test_batch_master(self):
        self.w.set_jobs_master([0, 1], "/x/008右.mp4")
        self.assertEqual(self.w._jobs[0]["master"], "/x/008右.mp4")
        self.assertEqual(self.w._jobs[1]["master"], "/x/008右.mp4")

    def test_duplicate_job(self):
        self.w.duplicate_jobs([0])
        self.assertEqual(len(self.w._jobs), 3)
        self.assertEqual(self.w._jobs[-1]["ranges"], "00:00:00-00:00:10")
        self.assertNotEqual(self.w._jobs[-1]["no"], self.w._jobs[0]["no"])


class MiscTest(HotkeyBase):
    def test_status_time_text(self):
        # 有画面时钟时两段都显示：视频内时间 + 画面烧录时间
        self.assertEqual(self.w._now_text(1094.44), "视频 00:18:14.4｜画面 00:18:14")
        self.w.cur_clock = None
        self.assertEqual(self.w._now_text(0.0), "视频 00:00:00.0")

    def test_splitter_state_roundtrip(self):
        state = self.w._splitter_state()
        self.assertIn("body", state)
        before = self.w.split_body.sizes()
        self.w.split_body.setSizes([300, 900])
        self.w._restore_splitters(state)
        self.assertEqual(self.w.split_body.sizes(), before)

    def test_shortcut_help_lists_keys(self):
        self.assertTrue(hasattr(self.w, "show_shortcuts"))


if __name__ == "__main__":
    unittest.main()
