"""扫描调度：单扫 / 全部扫两种模式，四路并行、切走不打断、同一文件不重复起任务。

锁死的行为（改动前是串行逐条，切走就等；现在是并发池 + 独立线程池）：
  ① 全部扫一次把队列铺满，同时在跑不超过 RESCAN_LIMIT（四路一组正好装满）；
  ② 一条完成后立刻补位，总数不变；
  ③ 单扫切到别的视频，原任务仍在在跑表里继续，不被取消、也不重复起第二个；
  ④ 全部完成才恢复按钮，中途一直禁用。
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication          # noqa: E402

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
        self.win = MainWindow()
        self.launched: list[str] = []
        # 不真的跑 OCR：只记录谁被起了，由用例自己模拟完成回调
        self.win._launch_scan = self._fake_launch

    def _fake_launch(self, path: str, kind: str) -> None:
        self.win._rescan_inflight[path] = kind
        self.win._batch_running.add(path)
        self.launched.append(path)

    def _finish(self, path: str) -> None:
        self.win._rescan_inflight.pop(path, None)
        self.win._rescan_step_done(path)

    def _queue_all(self, paths: list[str]) -> None:
        self.win.files = list(paths)
        self.win._start_batch(paths, "clock")

    def test_全部扫一次铺满但不超上限(self):
        paths = _paths(8)
        self._queue_all(paths)
        self.assertEqual(len(self.launched), RESCAN_LIMIT)
        self.assertEqual(len(self.win._rescan_queue), 8 - RESCAN_LIMIT)
        self.assertEqual(self.win._rescan_total, 8)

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
                self.assertFalse(self.win.btn_jumps.isEnabled())
        self.assertTrue(self.win.btn_jumps.isEnabled())
        self.assertTrue(self.win.btn_defects.isEnabled())
        self.assertEqual(self.win._rescan_done, 6)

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
        self._queue_all(paths)
        self.assertEqual(self.launched, [])


if __name__ == "__main__":
    unittest.main()
