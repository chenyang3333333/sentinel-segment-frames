"""扫描调度：全队列一次完成时钟与码流扫描，四路并行、同一文件不重复起任务。

锁死的行为（改动前是串行逐条，切走就等；现在是并发池 + 独立线程池）：
  ① 全部扫一次把队列铺满，同时在跑不超过 RESCAN_LIMIT（四路一组正好装满）；
  ② 一条完成后立刻补位，总数不变；
  ③ 后台扫描切到别的视频，原任务仍在跑表里继续，不被取消、也不重复起第二个；
  ④ 全部完成才恢复按钮，中途一直禁用。
"""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication          # noqa: E402

from dataclasses import replace                    # noqa: E402
from src.clock import ClockAnchor, _SCAN_VERSION
from src.integrity import Defect, IntegrityReport
from src.paths import source_set_dir
from src.session_backup import load_session_snapshot, save_session_snapshot
from src.ui.main_window import MainWindow, RESCAN_LIMIT  # noqa: E402

BASE = os.path.join("E:", "哨兵", "t")


def _paths(n: int) -> list[str]:
    return [os.path.join(BASE, f"{i:02d}前.mp4") for i in range(1, n + 1)]


class RescanScheduleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from tests._isolate_session import isolate
        isolate(self)
        self.enterContext(mock.patch("src.ui.main_window.save_settings"))
        self.win = MainWindow()
        # 这些用例验证扫描调度本身，固定四路测试池，避免受测试机空路径
        # 磁盘探测结果影响。
        self.win._phase_profile = replace(
            self.win._phase_profile, scan_workers=RESCAN_LIMIT)
        self.win._scan_pool.setMaxThreadCount(RESCAN_LIMIT)
        self.win._clock_pool.setMaxThreadCount(RESCAN_LIMIT)
        self.launched: list[str] = []
        # 不真的跑 OCR：只记录谁被起了，由用例自己模拟完成回调
        self.win._launch_scan = self._fake_launch

    def tearDown(self):
        self.win.close()
        self.win.deleteLater()
        self.app.processEvents()

    def _fake_launch(self, path: str, kind: str) -> None:
        self.win._rescan_inflight[path] = kind
        self.win._batch_running.add(path)
        self.launched.append(path)

    def _finish(self, path: str) -> None:
        kind = self.win._rescan_inflight.pop(path, "")
        self.win._rescan_step_done(path, kind)

    def _queue_all(self, paths: list[str]) -> None:
        self.win.files = list(paths)
        self.win._start_batch(paths, "clock")

    def test_全部扫一次铺满但不超上限(self):
        paths = _paths(8)
        self._queue_all(paths)
        self.assertEqual(len(self.launched), RESCAN_LIMIT)
        self.assertEqual(self.win._clock_pool.maxThreadCount(), RESCAN_LIMIT)
        self.assertEqual(len(self.win._rescan_queue), 8 - RESCAN_LIMIT)
        self.assertEqual(self.win._rescan_total, 8)

    def test_扫描批次并发额度不会因分段结束而中途变化(self):
        self.win._scan_pool.setMaxThreadCount(1)
        self._queue_all(_paths(4))
        self.assertEqual(self.win._rescan_limit, 1)
        self.assertEqual(len(self.win._rescan_inflight), 1)
        self.assertEqual(len(self.win._rescan_queue), 3)

        # 模拟分段结束触发阶段切换，把线程池从 1 调到 4。
        self.win._scan_pool.setMaxThreadCount(4)
        self._finish(next(iter(self.win._rescan_inflight)))
        self.assertEqual(len(self.win._rescan_inflight), 1)
        self.assertEqual(len(self.win._rescan_queue), 2)

    def test_分段运行时明确显示一路扫描和三路等待(self):
        self.win._scan_pool.setMaxThreadCount(1)
        self.win.worker = object()
        self._queue_all(_paths(4))
        self.assertIn("扫描中 1 路", self.win.btn_scan.text())
        self.assertIn("排队 3 路", self.win.status_label.text())
        self.assertIn("最多 1 路并发", self.win.status_label.text())
        self.assertNotIn("分段输出继续", self.win.status_label.text())
        self.win.worker = None

    def test_完成一条立刻补位(self):
        self._queue_all(_paths(6))
        first = self.launched[0]
        self._finish(first)
        self.assertEqual(len(self.win._rescan_inflight), RESCAN_LIMIT)
        self.assertEqual(len(self.launched), RESCAN_LIMIT + 1)
        self.assertEqual(self.win._rescan_done, 1)

    def test_全部完成才恢复按钮(self):
        self._queue_all(_paths(6))
        while self.win._rescan_inflight or self.win._rescan_queue:
            running = list(self.win._rescan_inflight)
            self._finish(running[0])          # 只结束真正还在跑的
            if self.win._rescan_queue:
                self.assertFalse(self.win.btn_scan.isEnabled())
        self.assertTrue(self.win.btn_scan.isEnabled())
        self.assertEqual(self.win._rescan_done, 6)
        self.assertEqual(self.win.lbl_jumps.text(), "时钟 100%")

    def test_全队列按钮同时安排时钟和码流(self):
        paths = _paths(3)
        self.win.files = list(paths)
        self.win.scan_all_queue()
        self.assertEqual(self.win._rescan_total, 6)
        self.assertEqual(self.win._rescan_kind_total,
                         {"clock": 3, "defects": 3})
        self.assertEqual(
            len(self.win._rescan_queue) + len(self.win._rescan_inflight), 6)
        kinds = [kind for _path, kind in self.win._rescan_queue]
        kinds += list(self.win._rescan_inflight.values())
        self.assertEqual(kinds.count("clock"), 3)
        self.assertEqual(kinds.count("defects"), 3)

    def test_全队列扫描在处理任务期间只排队(self):
        self.win.files = _paths(2)
        self.win.worker = object()
        self.win.scan_all_queue()
        self.assertTrue(self.win._scan_waiting)
        self.assertEqual(self.launched, [])
        self.win.worker = None

    def test_全队列完成后两个进度都收口到100(self):
        paths = _paths(4)
        self.win.files = list(paths)
        self.win.scan_all_queue()
        while self.win._rescan_inflight or self.win._rescan_queue:
            self._finish(next(iter(self.win._rescan_inflight)))
        self.assertEqual(self.win.lbl_jumps.text(), "时钟 100%")
        self.assertEqual(self.win.lbl_defects.text(), "码流 100%")

    def test_扫描切套后排队和回填保持独立(self):
        w = self.win
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(w, "_start_probe"):
            output = str(Path(folder) / "输出")
            w.ed_out.setText(output)
            sets = []
            for name in ("041", "042", "043"):
                path = Path(folder) / name / "前_merged.mp4"
                path.parent.mkdir()
                path.touch()
                root = source_set_dir(output, [str(path)], create=True)
                self.assertTrue(save_session_snapshot([], {}, [str(path)], batch_dir=root)[0])
                sets.append((root, str(path)))
            first, second, visible = sets
            w._switch_source_set(first[0], output)
            w.scan_all_queue()
            w._switch_source_set(second[0], output)
            self.assertTrue(w.btn_scan.isEnabled())
            w.scan_all_queue()
            self.assertEqual(w.btn_scan.text(), "扫描已排队")
            self.assertEqual(w.table.item(0, 3).text(), "时钟 排队｜码流 排队")
            w._switch_source_set(visible[0], output)
            report = IntegrityReport(ok=False, frames=100, defects=[Defect(2.0, 3, 0.1, "drop")])
            anchor = ClockAnchor(ok=True, offset=100.0, scanned=True, scan_version=_SCAN_VERSION,
                                 jumps=[[12.0, 101.0, 1, 100.0, 1]])
            w._on_rescan_defects(first[1], report)
            w._on_rescan_clock(first[1], anchor)
            w._continue_work_queue()
            self.assertEqual(w._rescan_inflight, {second[1]: "defects"})
            record = load_session_snapshot(batch_dir=first[0])["scan_records"][first[1]]
            self.assertEqual([event["pts"] for event in record["jumps"]], [12.0])
            self.assertEqual(record["defects"][0]["missing"], 3)
            self.assertEqual(w.files, [visible[1]])
            self.assertNotIn(first[1], w._track_data)
            self.assertNotIn("100%", w.lbl_jumps.text())
            w._on_rescan_error(second[1], "测试超时")
            w._on_rescan_clock(second[1], anchor)
            w._switch_source_set(first[0], output)
            self.assertEqual(w._track_data[first[1]]["jumps"][0]["pts"], 12.0)
            self.assertTrue(load_session_snapshot(batch_dir=second[0])["scan_records"][second[1]]["defect_failed"])

    def test_单条采样进度按全队列折算(self):
        paths = _paths(4)
        self._queue_all(paths)
        first = next(iter(self.win._rescan_inflight))
        self.win._on_clock_progress(first, "正在顺序扫描全片时钟 50%")
        self.assertEqual(self.win.lbl_jumps.text(), "时钟 12%")
        self._finish(first)
        self.assertEqual(self.win.lbl_jumps.text(), "时钟 25%")

    def test_末次采样到达后先画跳点再显示完成(self):
        path, = _paths(1)
        self._queue_all([path])
        self.win._on_clock_progress(path, "正在扫描全片时钟 6/6…")
        self.assertEqual(self.win.lbl_jumps.text(), "时钟 99%")
        anchor = ClockAnchor(ok=True, offset=100.0, scanned=True, scan_version=_SCAN_VERSION,
                             jumps=[[12.0, 101.0, 1, 100.0, 1], [15.0, 98.0, 1, 101.0]])

        def sync():
            self.assertEqual(self.win.lbl_jumps.text(), "时钟 99%")
            self.assertEqual([e["pts"] for e in self.win._track_data[path]["jumps"]], [12.0])

        with mock.patch.object(self.win, "_sync_tracks", side_effect=sync) as painted:
            self.win._on_rescan_clock(path, anchor)
        painted.assert_called_once()
        self.assertEqual(self.win.lbl_jumps.text(), "时钟 100% · 1 处")

    def test_输入队列表格逐行显示时钟和码流(self):
        paths = _paths(2)
        self.win.files = list(paths)
        self.win.rows = {}
        self.win.table.setRowCount(2)
        self.win.table.setColumnCount(4)
        from PyQt6.QtWidgets import QTableWidgetItem
        for row, path in enumerate(paths):
            first = QTableWidgetItem(path)
            self.win.table.setItem(row, 0, first)
            self.win.table.setItem(row, 3, QTableWidgetItem("—"))
            self.win.rows[path] = row
        self.win._track_data[paths[0]] = {
            "anchor": object(), "integrity": "码流完整"}
        self.win._refresh_scan_cells()
        self.assertEqual(self.win.table.horizontalHeaderItem(3).text(), "扫描")
        self.assertEqual(self.win.table.item(0, 3).text(), "时钟 ✓｜码流 ✓")
        self.assertIn("时钟", self.win.table.item(1, 3).text())

    def test_旧版扫描缓存只用于预览(self):
        anchor = ClockAnchor(ok=True, offset=100.0, scanned=True, scan_version=_SCAN_VERSION - 1)
        self.win._apply_jumps(anchor)
        self.assertEqual(self.win.lbl_jumps.text(), "时钟 待扫描")
        self.assertFalse(self.win._scan_busy())

    def test_当前单轨预读不会禁用全队列扫描(self):
        self.win.btn_scan.setEnabled(False)
        self.win._clock_single_inflight.add(_paths(1)[0])
        self.win._refresh_scan_buttons()
        self.assertTrue(self.win.btn_scan.isEnabled())

    def test_单扫切走任务继续且不重复起(self):
        path = _paths(2)[0]
        self.win.files = [path]
        self.win._start_batch([path], "clock")
        self.assertIn(path, self.win._rescan_inflight)
        # 切到别的视频：_load_clock 看到在跑表里有它，就不再起第二个
        with_patch = self.win
        before = len(self.launched)
        with_patch.cur_path = _paths(2)[1]
        with_patch._load_clock(path)
        self.assertEqual(len(self.launched), before)
        self.assertIn(path, self.win._rescan_inflight)

    def test_同一文件不会重复排进队列(self):
        paths = _paths(3)
        self._queue_all(paths)
        before = len(self.win._rescan_queue) + len(self.launched)
        self.win._start_batch(paths, "clock")      # 再点一次
        after = len(self.win._rescan_queue) + len(self.launched)
        self.assertEqual(after, before)

    def test_刚扫过且文件未变的跳过(self):
        import time
        paths = _paths(2)
        for p in paths:
            self.win._rescan_at[p] = time.monotonic()
            self.win._rescan_mtime[p] = self.win._file_mtime(p)
            self.win._rescan_size[p] = self.win._file_size(p)
        self._queue_all(paths)
        self.assertEqual(self.launched, [])

    def test_校验阶段百分比优先于采样计数且可刷新码流进度(self):
        paths = _paths(2)
        self.win.files = list(paths)
        self.win.scan_all_queue()
        # 模拟一条正在跑时钟、另一条正在跑码流
        clock_path, defect_path = paths[0], paths[1]
        self.win._rescan_queue.clear()
        self.win._rescan_inflight = {clock_path: "clock", defect_path: "defects"}
        self.win._on_clock_progress(clock_path, "正在校验全片时钟 78%（8/20）")
        self.assertEqual(self.win.lbl_jumps.text(), "时钟 39%")
        self.win._on_defect_progress(defect_path, "码流 60%")
        self.assertEqual(self.win.lbl_defects.text(), "码流 30%")

    def test_轨道绘制红色竖线与紫色短条并保留悬停(self):
        from PyQt6.QtGui import QColor, QImage, QPainter
        from src.ui.widgets import TimelineTrack, TimelineWidget

        widget = TimelineWidget()
        widget.resize(500, 60)
        widget.set_axis_duration(100)
        track = TimelineTrack("前")
        track.jumps = [{"pts": 20, "delta": 1}, {"pts": 55, "delta": -1}]
        track.defects = [{"pts": 60, "span": 5, "missing": 150}, {"pts": 70, "missing": 0}]
        widget.set_tracks([track])
        image = QImage(500, 60, QImage.Format.Format_ARGB32)
        image.fill(QColor("#14171a"))
        painter = QPainter(image)
        widget._paint_track_body(painter, track, 10, 46, True)
        painter.end()
        x = widget._x(20)
        self.assertGreater(image.pixelColor(x, 22).red(), 200)
        self.assertLess(image.pixelColor(x + 2, 15).red(), 100)
        x = widget._x(62)
        self.assertGreater(image.pixelColor(x, 42).blue(), 200)
        self.assertLess(image.pixelColor(x, 20).blue(), 100)
        self.assertIn("150", widget._mark_at(x, track)["tip"])
        self.assertEqual(len(track.marks), 2)
        widget.deleteLater()

    def test_回拨事件记录日志但不标红轨道(self):
        path = _paths(1)[0]
        self.win.cur_path = path
        anchor = ClockAnchor(ok=True, offset=100.0, scanned=True, scan_version=_SCAN_VERSION,
                             jumps=[[20.0, 85.0, 1, 100.0]])
        self.win._apply_jumps(anchor)
        self.assertEqual(self.win.lbl_jumps.text(), "时钟 100%")
        self.assertIn("回拨", self.win.lbl_jumps.toolTip())
        self.assertEqual(anchor.missing_time_events(), [])


if __name__ == "__main__":
    unittest.main()
