"""输出结构：<批次>\\<任务名称>\\<任务名称>_<镜头>\\视频|图片。

这里锁死三件容易出错的事：
1. 任务名里的下划线必须留着（`_地上停车场_晴天` 不能被削成 `地上停车场_晴天`）；
2. 镜头目录与文件名要带任务名，且镜头用「左/右/前/后」而不是 `008左`；
3. 同一批次里任务重名、同镜头重名都要自动加后缀，不能写进同一个目录。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication              # noqa: E402

from src.config import Settings                        # noqa: E402
from src.manifest import (build_frame_prefix, build_seg_name,    # noqa: E402
                          camera_short, clean_component, split_camera)
from src.planner import Segment                        # noqa: E402
from src.worker import JobWorker                       # noqa: E402


def _seg(idx: int = 1, ts: float = 64990.0) -> Segment:
    """一段 10 秒、起点画面时间 18:03:10 的假段。"""
    return Segment(idx=idx, start=0.0, end=10.0, target_start=0.0,
                   frames=300, ts_offset=ts)


class CleanNameTest(unittest.TestCase):
    def test_keeps_leading_and_trailing_underscore(self):
        self.assertEqual(clean_component("_地上停车场_晴天"), "_地上停车场_晴天")

    def test_replaces_illegal_chars(self):
        got = clean_component('a/b:c*d?e"f<g>h|i')
        for ch in '/:*?"<>|':
            self.assertNotIn(ch, got)

    def test_blank_and_dots(self):
        self.assertEqual(clean_component("   "), "")
        self.assertEqual(clean_component("大厅..."), "大厅")     # Windows 不许结尾点

    def test_length_limited(self):
        self.assertLessEqual(len(clean_component("甲" * 100, 40)), 40)


class CameraNameTest(unittest.TestCase):
    def test_chinese_suffix(self):
        self.assertEqual(split_camera("E:/x/008左.mp4"), ("008", "左"))
        self.assertEqual(camera_short("E:/x/008右.mp4"), "右")

    def test_letter_suffix(self):
        self.assertEqual(camera_short("E:/x/HIG_20261108_180312_F.mp4"), "F")

    def test_no_suffix_falls_back(self):
        self.assertEqual(split_camera("E:/x/abc.mp4"), ("abc", ""))
        self.assertEqual(camera_short("E:/x/abc.mp4"), "abc")


class FileNameTest(unittest.TestCase):
    def test_seg_name_uses_task_and_camera(self):
        name = build_seg_name("_地上停车场_晴天_左", _seg(3), "mp4")
        self.assertEqual(name, "_地上停车场_晴天_左_seg0003_18-03-10-000__18-03-20-000.mp4")

    def test_frame_prefix_carries_seg_no(self):
        self.assertEqual(build_frame_prefix("_地上停车场_晴天_左", _seg(3)),
                         "_地上停车场_晴天_左_seg0003")


class DirLayoutTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="layout_")
        self.batch = os.path.join(self.dir, "批次_20261110_2000")
        os.makedirs(self.batch)
        self.w = JobWorker([], Settings(), self.dir, batch_dir=self.batch)

    def tearDown(self):
        self.w.deleteLater()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_task_dir_uses_task_name(self):
        p = self.w._task_dir(3, "_地上停车场_晴天", "18:03:30 → 18:03:40")
        self.assertEqual(os.path.basename(p), "_地上停车场_晴天")
        self.assertTrue(os.path.isdir(p))

    def test_task_dir_falls_back_to_time_range(self):
        p = self.w._task_dir(3, "", "18:03:30 → 18:03:40")
        self.assertEqual(os.path.basename(p), "任务03_18_03_30__18_03_40")

    def test_duplicate_task_names_get_suffix(self):
        a = self.w._task_dir(1, "大厅", "")
        b = self.w._task_dir(2, "大厅", "")
        self.assertEqual(os.path.basename(a), "大厅")
        self.assertEqual(os.path.basename(b), "大厅_2")
        self.assertNotEqual(a, b)

    def test_camera_dir_is_task_name_plus_camera(self):
        job = self.w._task_dir(1, "_地上停车场_晴天", "")
        cam = self.w._camera_dir(r"E:\哨兵\008左.mp4", job)
        self.assertEqual(os.path.basename(cam), "_地上停车场_晴天_左")
        self.assertEqual(self.w._cam_name, "_地上停车场_晴天_左")
        cam2 = self.w._camera_dir(r"E:\哨兵\008右.mp4", job)
        self.assertEqual(os.path.basename(cam2), "_地上停车场_晴天_右")

    def test_same_camera_from_different_files_gets_suffix(self):
        job = self.w._task_dir(1, "大厅", "")
        a = self.w._camera_dir(r"E:\A\008左.mp4", job)
        b = self.w._camera_dir(r"E:\B\008左.mp4", job)
        self.assertEqual(os.path.basename(a), "大厅_左")
        self.assertEqual(os.path.basename(b), "大厅_左_2")

    def test_frame_list_filters_by_prefix(self):
        """图片平铺在一个目录里，按前缀只认自己这段的图。"""
        job = self.w._task_dir(1, "大厅", "")
        cam = self.w._camera_dir(r"E:\哨兵\008左.mp4", job)
        names = ["大厅_左_seg0001_0001_18-03-10-000.jpg",
                 "大厅_左_seg0002_0001_18-03-20-000.jpg",
                 "_index_seg0001.csv"]
        for n in names:
            open(os.path.join(cam, n), "wb").close()
        got = self.w._list_frames(cam, "大厅_左_seg0001", ".jpg")
        self.assertEqual(got, ["大厅_左_seg0001_0001_18-03-10-000.jpg"])


if __name__ == "__main__":
    unittest.main()
