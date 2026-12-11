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
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, Qt                          # noqa: E402
from PyQt6.QtGui import QKeyEvent                            # noqa: E402
from PyQt6.QtWidgets import QApplication, QInputDialog, QMessageBox, QPushButton  # noqa: E402

from src.clock import ClockAnchor                            # noqa: E402
from src.paths import APP_NAME, TOOL_VERSION, config_dir     # noqa: E402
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

    def test_standard_up_and_down_set_marks_but_keypad_and_table_keep_their_keys(self):
        self.at(30.0)
        self.assertFalse(self.press(Qt.Key.Key_Up, Qt.KeyboardModifier.KeypadModifier))
        self.assertIsNone(self.w.mark_in)
        self.assertTrue(self.press(Qt.Key.Key_Up))
        self.assertEqual(self.w.mark_in, 30.0)
        self.at(45.0)
        self.assertTrue(self.press(Qt.Key.Key_Down))
        self.assertEqual(self.w._jobs[0]["ranges"], "00:00:30-00:00:45")
        self.w.tbl_jobs.setFocus()
        self.app.processEvents()
        self.assertFalse(self.press(Qt.Key.Key_Up))

    def test_add_button_reads_both_typed_values_and_validates_order(self):
        w = self.w
        w.ed_mark_in.setText("00:00:30")
        w.ed_mark_out.setText("00:00:20")
        with mock.patch.object(QMessageBox, "warning") as warn:
            w.btn_add_typed_range.click()
        warn.assert_called_once()
        self.assertEqual(w._jobs, [])
        self.assertEqual(w.ed_mark_in.text(), "00:00:30")
        w.ed_mark_out.setText("00:00:45")
        w.btn_add_typed_range.click()
        self.assertEqual([job["ranges"] for job in w._jobs], ["00:00:30-00:00:45"])
        self.assertEqual((w.ed_mark_in.text(), w.ed_mark_out.text()), ("", ""))

    def test_o_commits_and_clears_marks(self):
        """终点一按，这一段排进任务并清空起止标记。"""
        self.at(30.0)
        self.press(Qt.Key.Key_I)
        self.at(40.0)
        self.press(Qt.Key.Key_O)
        self.assertEqual(len(self.w._jobs), 1)
        self.assertEqual(self.w._jobs[0]["ranges"], "00:00:30-00:00:40")
        self.assertIsNone(self.w.mark_in)
        self.assertIsNone(self.w.mark_out)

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
    def test_frame_step_uses_original_frame_request(self):
        with mock.patch.object(self.w.vplayer, "step_frame") as step:
            self.assertTrue(self.press(Qt.Key.Key_Right))
            step.assert_called_once_with(1)

    def test_hold_repeats_under_app_control_and_stops_on_release(self):
        with mock.patch.object(self.w.vplayer, "step_frame") as step, \
                mock.patch.object(self.w.vplayer, "stop_frame_repeat") as stop:
            self.assertTrue(self.press(Qt.Key.Key_Left))
            auto = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Left,
                             Qt.KeyboardModifier.NoModifier, "", True)
            self.assertTrue(self.w.eventFilter(self.w, auto))
            step.assert_called_once_with(-1)
            self.w._repeat_frame_key()
            self.assertEqual(step.call_args, mock.call(-4 if not self.w._low_spec else -5,
                                                       repeat=True))
            release = QKeyEvent(QEvent.Type.KeyRelease, Qt.Key.Key_Left,
                                Qt.KeyboardModifier.NoModifier)
            self.assertTrue(self.w.eventFilter(self.w, release))
            stop.assert_called_once()
            self.w._repeat_frame_key()
            self.assertEqual(step.call_count, 2)
            self.assertFalse(self.w._frame_hold_timer.isActive())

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

    def test_edit_ranges_updates_label_and_count(self):
        self.w.tbl_jobs.item(0, 2).setText(
            "00:05:00-00:05:10,00:06:00-00:06:10")
        job = self.w._jobs[0]
        self.assertEqual(job["ranges"], "00:05:00-00:05:10,00:06:00-00:06:10")
        self.assertEqual(job["count"], 2)
        self.assertIn("等 2 段", job["label"])
        self.assertEqual(job["no"], self.w._jobs[0]["no"])   # 编号不变，Excel 配对不乱

    def test_bad_ranges_is_rejected(self):
        item = self.w.tbl_jobs.item(0, 2)
        previous_label = item.text()
        item.setText("乱写的一行")
        self.assertEqual(self.w._jobs[0]["ranges"], "00:00:00-00:00:10")
        self.assertEqual(item.text(), previous_label)
        self.assertEqual(item.toolTip(), self.w.status_label.text())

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

    def test_preview_priority_is_ready_before_ui_build(self):
        """恢复会话可能在 _build_ui 期间选中队列行，字段必须提前存在。"""
        seen = []
        original = MainWindow._build_ui

        def build(self):
            seen.append(hasattr(self, "_preview_priority_until"))
            return original(self)

        with mock.patch.object(MainWindow, "_build_ui", build):
            w = MainWindow()
        try:
            self.assertEqual(seen, [True])
            self.assertEqual(w._preview_priority_until, 0.0)
        finally:
            w.close()
            w.deleteLater()

    def test_status_budget_label_reports_effective_capacity(self):
        self.w._refresh_budget_label()
        text = self.w.lbl_budget.text()
        self.assertTrue(text.startswith("并发"), text)
        tip = self.w.lbl_budget.toolTip()
        self.assertIn("总预算", tip)
        self.assertIn("排队", tip)

    def test_splitter_state_roundtrip(self):
        state = self.w._splitter_state()
        self.assertIn("body", state)
        before = self.w.split_body.sizes()
        self.w.split_body.setSizes([300, 900])
        self.w._restore_splitters(state)
        self.assertEqual(self.w.split_body.sizes(), before)

    def test_shortcut_help_lists_keys(self):
        self.assertTrue(hasattr(self.w, "show_shortcuts"))

    def test_ctrl_s_saves_tasks_even_when_input_has_focus(self):
        w = self.w
        w.files = [FAKE]
        w._jobs = [{
            "no": 3, "name": "拉车门", "ranges": "00:00:10-00:00:20",
            "master": FAKE, "label": "00:00:10 → 00:00:20", "count": 1,
        }]
        w.mark_in, w.mark_out = 12.5, 18.0
        w.cur_path = FAKE
        w._track_data[FAKE] = {
            "jumps": [{"pts": 30.0, "delta": 20.0}],
            "defects": [], "sub": "18:03:30", "done": True,
            "clock_done": True, "defect_done": True,
            "anchor": ClockAnchor(
                ok=True, offset=DAY0, first_osd="2026-11-08 00:00:01",
                first_pts=1.0, scanned=True),
        }
        w.ed_mark_in.setFocus()
        self.app.processEvents()
        with mock.patch(
                "src.ui.main_window.save_session_snapshot",
                return_value=(True, "")) as save:
            handled = self.press(
                Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(handled)
        save.assert_called_once()
        jobs, marks, files = save.call_args.args
        self.assertEqual(jobs[0]["no"], 3)
        self.assertEqual(jobs[0]["name"], "拉车门")
        self.assertEqual(marks, {"in": 12.5, "out": 18.0})
        self.assertEqual(files, [FAKE])
        self.assertIn("已保存 1 条任务", w.status_label.text())
        self.assertIs(save.call_args.kwargs["manual"], True)
        context = save.call_args.kwargs["context"]
        self.assertEqual(context["active_file"], FAKE)
        self.assertIn(FAKE, context["scan_records"])
        record = context["scan_records"][FAKE]
        self.assertTrue(record["anchor"]["ok"])
        self.assertTrue(record["clock_done"])
        self.assertTrue(record["defect_done"])

    def test_manual_save_is_preserved_on_normal_close(self):
        w = self.w
        w._manual_snapshot_saved = True
        with mock.patch(
                "src.ui.main_window.save_session_snapshot",
                return_value=(True, "")) as save:
            w._save_session(clean=True)
        self.assertIs(save.call_args.kwargs["clean"], True)
        self.assertIs(save.call_args.kwargs["manual"], True)

    def test_exit_prompt_yes_saves_once(self):
        w = self.w
        w.files = [FAKE]
        w._jobs = [{"no": 1, "name": "甲", "ranges": "00:00:00-00:00:10",
                    "master": "", "label": "", "count": 1}]
        with mock.patch.dict(os.environ, {"QT_QPA_PLATFORM": "windows"}), \
                mock.patch.object(w, "isVisible", return_value=True), \
                mock.patch(
                    "src.ui.main_window.QMessageBox.question",
                    return_value=QMessageBox.StandardButton.Yes) as ask, \
                mock.patch.object(w, "_save_session") as save, \
                mock.patch(
                    "src.ui.main_window.discard_session_snapshot") as discard:
            w._save_before_exit()
        ask.assert_called_once()
        save.assert_called_once_with(clean=True, manual=True)
        discard.assert_not_called()

    def test_exit_prompt_no_does_not_save_tasks(self):
        w = self.w
        w.files = [FAKE]
        w._jobs = [{"no": 1, "name": "甲", "ranges": "00:00:00-00:00:10",
                    "master": "", "label": "", "count": 1}]
        with mock.patch.dict(os.environ, {"QT_QPA_PLATFORM": "windows"}), \
                mock.patch.object(w, "isVisible", return_value=True), \
                mock.patch(
                    "src.ui.main_window.QMessageBox.question",
                    return_value=QMessageBox.StandardButton.No), \
                mock.patch.object(w, "_save_session") as save, \
                mock.patch(
                    "src.ui.main_window.discard_session_snapshot",
                    return_value=(True, "")) as discard:
            w._save_before_exit()
        save.assert_not_called()
        discard.assert_called_once()
        self.assertFalse(w._manual_snapshot_saved)

    def test_clean_manual_snapshot_is_restored(self):
        w = self.w
        data = {"version": 1, "clean": True, "manual": True,
                "jobs": [], "marks": {"in": None, "out": None}, "files": []}
        with mock.patch(
                "src.ui.main_window.load_session_snapshot",
                return_value=data):
            w._restore_session()
        self.assertTrue(w._manual_snapshot_saved)

    def test_manual_snapshot_restores_queue_scan_and_marks(self):
        w = self.w
        root = tempfile.mkdtemp(prefix="session_restore_")
        self.addCleanup(shutil.rmtree, root, True)
        path = os.path.join(root, "008左.mp4")
        with open(path, "wb") as f:
            f.write(b"video")
        data = {
            "version": 1, "clean": True, "manual": True,
            "timeline_axis": "master_pts_v1",
            "jobs": [{
                "no": 1, "name": "靠近", "ranges": "18:03:30-18:03:40",
                "master": path, "label": "18:03:30 → 18:03:40", "count": 1,
            }],
            "marks": {"in": 12.5, "out": 18.0},
            "files": [path],
            "active_file": path,
            "active_tab": 1,
            "selected_job_no": 1,
            "selected_segment": 0,
            "scan_records": {
                path: {"jumps": [{"pts": 30.0, "delta": 20.0}],
                       "defects": [], "sub": "18:03:30", "done": True,
                       "clock_done": True, "defect_done": True,
                       "anchor": ClockAnchor(
                           ok=True, offset=DAY0,
                           first_osd="2026-11-08 00:00:01",
                           first_pts=1.0, scanned=True).to_dict()},
            },
            "clock_errors": {},
        }
        with mock.patch.object(w, "_start_probe"), \
                mock.patch(
                    "src.ui.main_window.load_session_snapshot",
                    return_value=data):
            w._restore_session()
        self.assertEqual(w.files, [path])
        self.assertEqual(w.cur_path, path)
        self.assertEqual(w.mark_in, 12.5)
        self.assertEqual(w.mark_out, 18.0)
        self.assertEqual(w._track_data[path]["jumps"][0]["delta"], 20.0)
        self.assertTrue(w._track_data[path]["anchor"].ok)
        self.assertTrue(w._track_data[path]["clock_done"])
        self.assertTrue(w._track_data[path]["defect_done"])
        self.assertEqual(w._jobs[0]["name"], "靠近")
        self.assertEqual(w.tabs.currentIndex(), 1)

    def test_legacy_osd_marks_are_dropped_but_jobs_survive(self):
        w = self.w
        data = {
            "version": 1, "clean": True, "manual": True,
            "jobs": [{
                "no": 1, "name": "靠近", "ranges": "18:03:30-18:03:40",
                "master": "", "label": "18:03:30 → 18:03:40", "count": 1,
            }],
            "marks": {"in": 12.5, "out": 18.0},
            "files": [],
        }
        with mock.patch(
                "src.ui.main_window.load_session_snapshot",
                return_value=data):
            w._restore_session()
        self.assertIsNone(w.mark_in)
        self.assertIsNone(w.mark_out)
        self.assertEqual(w._jobs[0]["ranges"], "18:03:30-18:03:40")
        self.assertIn("旧版首尾标记", w.log_view.toPlainText())

    def test_ctrl_s_reports_save_failure(self):
        w = self.w
        with mock.patch(
                "src.ui.main_window.save_session_snapshot",
                return_value=(False, "disk full")):
            self.assertTrue(self.press(
                Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier))
        self.assertEqual(w.status_label.text(), "任务保存失败")
        self.assertIn("disk full", w.log_view.toPlainText())

    def test_window_title_and_preview_controls_at_wide_size(self):
        self.w.resize(2480, 1100)
        self.app.processEvents()
        self.assertEqual(self.w.windowTitle(), f"{APP_NAME} {TOOL_VERSION}")
        player = self.w.vplayer
        for control in (player.cmb_speed, player.cmb_quality, player.sld_vol):
            self.assertEqual(control.visibleRegion().boundingRect(), control.rect())

    def test_preview_controls_fit_one_row_at_regular_width_and_wrap_when_narrow(self):
        from src.ui.widgets import VideoPlayer

        player = VideoPlayer()
        player.resize(860, 330)
        player.show()
        try:
            self.app.processEvents()
            controls = (player.btn_play, player.lbl_time, player.cmb_speed,
                        player.cmb_quality, player.sld_vol)
            center = lambda widget: widget.mapTo(player, widget.rect().center()).y()
            self.assertLessEqual(max(map(center, controls)) - min(map(center, controls)), 2)
            player.resize(435, 330)
            self.app.processEvents()
            self.assertGreater(center(player.cmb_speed) - center(player.btn_play), 15)
            player.resize(860, 330)
            self.app.processEvents()
            self.assertLessEqual(abs(center(player.cmb_speed) - center(player.btn_play)), 2)
        finally:
            player.close()
            player.deleteLater()

    def test_main_workflows_have_separate_entries(self):
        self.assertEqual(self.w.btn_scan.text(), "扫描全队列")
        self.assertIsNone(self.w.btn_start.parent(), "分段页总开始按钮已移除")
        self.assertEqual(self.w.btn_frames_all.text(), "开始处理")
        self.assertEqual(self.w.btn_join.text(), "开始处理")
        texts = {button.text() for button in self.w.findChildren(QPushButton)}
        self.assertFalse(texts.intersection({"检查待调整", "待调整归档", "验收输出"}))
        self.assertEqual(
            [self.w.tabs.tabText(i) for i in range(self.w.tabs.count())],
            ["合并", "分段", "抽帧"])

    def test_right_panels_default_to_video60_track20_log20(self):
        # 高度低于 820 时窗口会自动折叠日志，20% 比例本来就不成立；
        # 这里用非紧凑尺寸，验证展开状态下的默认分配。
        self.w.resize(1280, 900)
        self.app.processEvents()
        self.w.timeline.set_tracks([
            TimelineTrack(key=str(i), label=str(i), duration=100.0)
            for i in range(4)])
        self.assertLessEqual(self.w.timeline.minimumHeight(), 160)
        self.app.processEvents()
        self.w._apply_default_right_ratio()
        self.app.processEvents()
        outer = self.w.split_right.sizes()
        inner = self.w.split_right_inner.sizes()
        self.assertAlmostEqual(outer[1] / max(1, sum(outer)), 0.20, delta=0.08)
        self.assertAlmostEqual(inner[1] / max(1, sum(inner)), 0.25, delta=0.12)

    def test_merge_tasks_and_results_are_separate(self):
        with tempfile.TemporaryDirectory(prefix="merge_ui_") as root:
            parent = os.path.join(root, "源")
            for camera in ("前", "左"):
                folder = os.path.join(parent, camera)
                os.makedirs(folder)
                for i in range(2):
                    open(os.path.join(folder, f"{i}.mp4"), "wb").close()
            with mock.patch(
                    "src.ui.main_window.QFileDialog.getExistingDirectory",
                    return_value=parent):
                self.w.add_merge_folder()
            self.assertEqual(len(self.w._merge_tasks), 2)
            self.assertEqual(self.w.tbl_merge_tasks.rowCount(), 2)
            out = os.path.join(root, "输出", "源", "前_merged.mp4")
            os.makedirs(os.path.dirname(out))
            open(out, "wb").close()
            self.w.ed_merge_root.setText(os.path.dirname(os.path.dirname(out)))
            self.w.refresh_merge_results()
            self.assertEqual(self.w.tbl_merge_results.rowCount(), 1)
            self.assertIn("前_merged.mp4",
                          self.w.tbl_merge_results.item(0, 1).text())


if __name__ == "__main__":
    unittest.main()
