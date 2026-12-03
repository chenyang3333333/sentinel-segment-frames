"""已有结果状态：待调整、已解决、部分失败与合并失败。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QThreadPool                         # noqa: E402
from PyQt6.QtWidgets import QApplication                    # noqa: E402

from src.config import Settings                            # noqa: E402
from src.ui.main_window import MainWindow                   # noqa: E402


class ResultStatusTest(unittest.TestCase):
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
        self.tmp = tempfile.mkdtemp(prefix="result_status_")
        self.w = MainWindow()

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        QThreadPool.globalInstance().waitForDone(3000)
        self.app.processEvents()
        self.save_patch.stop()
        self.load_patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _manifest(self, pictures: int, pending: str | None = None) -> str:
        meta = os.path.join(self.tmp, "_记录", "前主镜头", "靠近")
        os.makedirs(meta)
        segment = {
            "seg_index": 1, "frames": 300, "frames_extracted": pictures,
            "rel_path": "前主镜头/靠近.mp4", "status": "done",
        }
        with open(os.path.join(meta, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"root": self.tmp, "segments": [segment]}, f,
                      ensure_ascii=False)
        if pending:
            folder = os.path.join(self.tmp, "_待调整", "靠近", "item")
            os.makedirs(folder)
            with open(os.path.join(folder, "待调整.json"), "w",
                      encoding="utf-8") as f:
                json.dump({
                    "status": pending, "segment": 1, "formal_meta": meta,
                    "kind": "frame_extract",
                }, f, ensure_ascii=False)
        self.w._frame_task_manifests = [meta]
        self.w.refresh_frame_jobs()
        return meta

    def test_frame_result_reports_pending_and_resolved(self):
        self._manifest(10, "needs_adjustment")
        self.assertEqual(self.w.tbl_frame_results.item(0, 3).text(), "待调整")
        self.w._frame_task_manifests.clear()
        path = os.path.join(self.tmp, "_待调整", "靠近", "item", "待调整.json")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["status"] = "resolved"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        self.w._frame_task_manifests = [os.path.dirname(
            os.path.join(self.tmp, "_记录", "前主镜头", "靠近", "manifest.json"))]
        self.w.refresh_frame_jobs()
        self.assertEqual(self.w.tbl_frame_results.item(0, 3).text(), "已解决")

    def test_frame_result_reports_partial_failure(self):
        meta = os.path.join(self.tmp, "_记录", "前主镜头", "靠近")
        os.makedirs(meta)
        with open(os.path.join(meta, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"root": self.tmp, "segments": [
                {"seg_index": 1, "frames_extracted": 10},
                {"seg_index": 2, "frames_extracted": 0},
            ]}, f, ensure_ascii=False)
        self.w._frame_task_manifests = [meta]
        self.w.refresh_frame_jobs()
        self.assertEqual(self.w.tbl_frame_results.item(0, 3).text(), "部分失败")

    def test_merge_result_reports_partial_output_as_failed(self):
        root = os.path.join(self.tmp, "merge")
        folder = os.path.join(root, "靠近")
        os.makedirs(folder)
        with open(os.path.join(folder, "靠近_合并.part.mp4"), "wb") as f:
            f.write(b"partial")
        self.w.ed_merge_root.setText(root)
        self.w._merge_tasks.clear()
        self.w.refresh_merge_results()
        self.assertEqual(self.w.tbl_merge_results.item(0, 2).text(), "失败")

    def test_merge_result_reports_finished_output(self):
        root = os.path.join(self.tmp, "merge")
        folder = os.path.join(root, "靠近")
        os.makedirs(folder)
        with open(os.path.join(folder, "靠近_合并.mp4"), "wb") as f:
            f.write(b"finished")
        self.w.ed_merge_root.setText(root)
        self.w._merge_tasks.clear()
        self.w.refresh_merge_results()
        self.assertEqual(self.w.tbl_merge_results.item(0, 2).text(), "完成")


if __name__ == "__main__":
    unittest.main()
