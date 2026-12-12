"""空闲扫描不能被误写成跨套队列。"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from src.config import Settings
from src.set_queue import load_queue
from src.ui.main_window import MainWindow, _SetScan


class ScanQueueStartTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from tests._isolate_session import isolate
        isolate(self)
        self.load_patch = mock.patch(
            "src.ui.main_window.load_settings", return_value=Settings())
        self.save_patch = mock.patch("src.ui.main_window.save_settings")
        self.load_patch.start()
        self.save_patch.start()
        self.tmp = tempfile.mkdtemp(prefix="scan_start_")
        self.w = MainWindow()

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()
        self.save_patch.stop()
        self.load_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_idle_scan_starts_directly_without_cross_set_queue(self):
        source = os.path.join(self.tmp, "前_merged.mp4")
        with open(source, "wb") as stream:
            stream.write(b"fixture")
        self.w.files = [source]
        self.w.ed_out.setText(os.path.join(self.tmp, "输出"))
        with mock.patch.object(self.w, "_start_batch") as start:
            self.w.scan_all_queue()
        start.assert_called_once()
        self.assertFalse(self.w._set_work)
        self.assertEqual(load_queue(), [])

    def test_restored_current_scan_is_promoted_instead_of_staying_queued(self):
        source = os.path.join(self.tmp, "前_merged.mp4")
        with open(source, "wb") as stream:
            stream.write(b"fixture")
        self.w.files = [source]
        folder = os.path.join(self.tmp, "输出")
        self.w.ed_out.setText(folder)
        work = _SetScan((source,), folder, {}, False)
        self.w._set_work.append(work)
        with mock.patch.object(self.w, "_begin_set_scan") as begin:
            self.w.scan_all_queue()
        begin.assert_called_once_with(work)
        self.assertNotIn(work, self.w._set_work)

    def test_fine_scan_runs_only_the_selected_camera_clock(self):
        clips = [os.path.join(self.tmp, name) for name in ("前_merged.mp4", "左_merged.mp4")]
        for path in clips:
            with open(path, "wb") as stream:
                stream.write(b"fixture")
        self.w.files = clips
        self.w.cur_path = clips[1]
        self.w.ed_out.setText(os.path.join(self.tmp, "输出"))
        with mock.patch.object(self.w, "_start_batch") as start:
            self.w.scan_selected_clock_fine()
        start.assert_called_once_with([clips[1]], "clock", force=True, limit=1)
        self.assertEqual(self.w._active_set_scan.files, tuple(clips))


if __name__ == "__main__":
    unittest.main()
