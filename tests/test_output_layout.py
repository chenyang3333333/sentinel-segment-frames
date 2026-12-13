"""输出结构（主目录版）：

    <主目录>\\<方向>\\<镜头文件夹>\\{动作视频.mp4, <动作名>\\*.jpg + _index.csv}
    <主目录>\\_记录\\<镜头文件夹>\\<动作名>\\{manifest, state, 时间区间记录, logs, 段级清单}
    <主目录>\\_记录\\映射记录.xlsx|csv

这里锁死几件容易出错的事：
1. 任务名里的下划线必须留着（`_地上停车场_晴天` 不能被削成 `地上停车场_晴天`）；
2. 主镜头文件夹叫「X置」、其余三路叫「Y对应」，方向层跟主镜头的机位走；
3. 同一动作的图片序号在动作文件夹内连续（跨段接着排），文件名不带段号；
4. 段级清单/日志藏进 _记录，动作文件夹里只留汇总的 _index.csv / _failures.csv。
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication              # noqa: E402

from src.config import Settings                        # noqa: E402
from src.manifest import (DIR_RECORD,                  # noqa: E402
                          build_frame_prefix, build_seg_name,
                          camera_short, clean_component, split_camera,
                          write_manifest)
from src.planner import Segment                        # noqa: E402
from src.verify import manifest_dirs                   # noqa: E402
from src.worker import JobWorker                       # noqa: E402

LEFT = r"E:\哨兵\008左.mp4"
RIGHT = r"E:\哨兵\008右.mp4"


def _row_like(idx: int):
    """带段号的假 SegmentRow（汇总清单按 rows 里的段号找段级文件）。"""
    from src.manifest import SegmentRow
    return SegmentRow(plan_id="p", source_file="008左.mp4", seg_index=idx)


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

    def test_chinese_prefix(self):
        # 机位字写在开头（合并素材的常见命名）也能认出，四路归同一基底
        self.assertEqual(split_camera("E:/x/左_merged.mp4"), ("merged", "左"))
        self.assertEqual(split_camera("E:/x/右_merged.mp4"), ("merged", "右"))
        self.assertEqual(split_camera("E:/x/前_merged.mp4"), ("merged", "前"))
        self.assertEqual(split_camera("E:/x/后_merged.mp4"), ("merged", "后"))
        self.assertEqual(split_camera("E:/x/062右_merged.mp4"), ("062", "右"))
        self.assertEqual(split_camera("E:/x/062前_merged.mp4"), ("062", "前"))
        self.assertEqual(camera_short("E:/x/左_merged.mp4"), "左")

    def test_prefix_needs_separator(self):
        # 开头机位字后必须有分隔符，「前后对比」「左手」不误拆
        self.assertEqual(split_camera("E:/x/前后对比.mp4"), ("前后对比", ""))
        self.assertEqual(split_camera("E:/x/左手.mp4"), ("左手", ""))

    def test_letter_tail_not_word_char(self):
        # 英文单字母机位字前面不能是英文字母：实验F 认出 F；
        # 左_merged 结尾的 d 不误判成机位 D（改走开头规则认出 左）
        self.assertEqual(split_camera("E:/x/实验F.mp4"), ("实验", "F"))
        self.assertEqual(split_camera("E:/x/实验_F.mp4"), ("实验", "F"))
        self.assertEqual(split_camera("E:/x/左_merged.mp4"), ("merged", "左"))
        self.assertEqual(split_camera("E:/x/seed.mp4"), ("seed", ""))

    def test_letter_prefix(self):
        self.assertEqual(split_camera("E:/x/F_cam3.mp4"), ("cam3", "F"))


class FileNameTest(unittest.TestCase):
    def test_seg_name_is_action_only(self):
        """段文件名 = 动作名.mp4，不带时间尾缀与段号（镜头靠文件夹区分）。"""
        name = build_seg_name("靠近 地上停车场_晴天", _seg(3), "mp4")
        self.assertEqual(name, "靠近 地上停车场_晴天.mp4")

    def test_seg_name_variant_for_duplicate(self):
        """同名段第 2 条起加 _2、_3：一次运行内撞名时不互覆，第 1 条名字保持干净。"""
        name1 = build_seg_name("靠近", _seg(3), "mp4")
        name2 = build_seg_name("靠近", _seg(4), "mp4", 2)
        self.assertEqual(name1, "靠近.mp4")
        self.assertEqual(name2, "靠近_2.mp4")

    def test_frame_prefix_is_action_and_camera(self):
        """图片名前缀 = 动作名_镜头，序号与画面时间跟在后面（不带段号）。"""
        self.assertEqual(build_frame_prefix("靠近_左"), "靠近_左")


class SegNameDedupeTest(unittest.TestCase):
    """输出名称完全按任务名使用，不再自动追加 _2、_3。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="segname_")
        self.w = JobWorker([], Settings(), self.dir, batch_dir=self.dir)

    def tearDown(self):
        self.w.deleteLater()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_同名任务第二条加_2(self):
        a = self.w._seg_name_for(os.path.join(self.dir, "前"), "靠近", "mp4")
        b = self.w._seg_name_for(os.path.join(self.dir, "前"), "靠近", "mp4")
        self.assertEqual(a, "靠近.mp4")
        self.assertEqual(b, "靠近.mp4")

    def test_不同镜头目录同名不编号(self):
        a = self.w._seg_name_for(os.path.join(self.dir, "前"), "靠近", "mp4")
        b = self.w._seg_name_for(os.path.join(self.dir, "左"), "靠近", "mp4")
        self.assertEqual(a, "靠近.mp4")
        self.assertEqual(b, "靠近.mp4")

    def test_重跑顺序一致名字不变(self):
        dirs = [os.path.join(self.dir, d) for d in ("前", "前", "前")]
        first = [self.w._seg_name_for(d, "靠近", "mp4") for d in dirs]
        self.w._used_seg_names.clear()
        again = [self.w._seg_name_for(d, "靠近", "mp4") for d in dirs]
        self.assertEqual(first, again)
        self.assertEqual(first, ["靠近.mp4", "靠近.mp4", "靠近.mp4"])


class DirLayoutTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="layout_")
        self.w = JobWorker([], Settings(), self.dir, batch_dir=self.dir)
        self.w._task_name = "靠近"
        self.w._rec_name = "靠近"

    def tearDown(self):
        self.w.deleteLater()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_master_camera_gets_zhi_folder(self):
        """主镜头那路叫「左置主镜头」，方向层跟主镜头机位走。"""
        ctx = self.w._camera_dirs(LEFT, self.dir, lens_master=LEFT)
        self.assertEqual(ctx["tag"], "左置主镜头")
        self.assertEqual(ctx["direction"], "左")
        self.assertEqual(os.path.dirname(ctx["video"]),
                         os.path.join(self.dir, "左"))
        self.assertEqual(ctx["image"], os.path.join(ctx["video"], "靠近"))
        self.assertEqual(ctx["name"], "靠近_左")
        self.assertTrue(os.path.isdir(ctx["video"]))
        self.assertTrue(os.path.isdir(ctx["meta"]))

    def test_other_cameras_get_duibi_folders(self):
        """陪衬三路前冠主镜头名叫「左置右对应」，且都挂在主镜头的方向层下面。"""
        mst = self.w._camera_dirs(LEFT, self.dir, lens_master=LEFT)
        other = self.w._camera_dirs(RIGHT, self.dir, lens_master=LEFT)
        self.assertEqual(other["tag"], "左置右对应")
        self.assertEqual(os.path.dirname(other["video"]),
                         os.path.dirname(mst["video"]))       # 同一个「左」方向层
        self.assertEqual(other["image"], os.path.join(other["video"], "靠近"))

    def test_direction_follows_master(self):
        """换主镜头，方向层跟着换：主镜头是右 → 主目录\\右\\右置主镜头。"""
        ctx = self.w._camera_dirs(RIGHT, self.dir, lens_master=RIGHT)
        self.assertEqual(ctx["tag"], "右置主镜头")
        self.assertEqual(os.path.dirname(ctx["video"]),
                         os.path.join(self.dir, "右"))

    def test_meta_lands_in_record(self):
        """manifest/state/日志进 主目录\\_记录\\<镜头文件夹>\\<动作名>\\。"""
        ctx = self.w._camera_dirs(LEFT, self.dir, lens_master=LEFT)
        self.assertEqual(ctx["meta"],
                         os.path.join(self.dir, DIR_RECORD, "左置主镜头", "靠近"))
        self.assertEqual(ctx["logs"], os.path.join(ctx["meta"], "logs"))

    def test_same_camera_from_different_files_gets_suffix(self):
        """同机位出现两个源时也按当前任务名命名，不自动追加 _2。"""
        a = self.w._camera_dirs(LEFT, self.dir, lens_master=LEFT)
        b = self.w._camera_dirs(r"E:\B\008左.mp4", self.dir, lens_master=LEFT)
        self.assertEqual(a["tag"], "左置主镜头")
        self.assertEqual(b["tag"], "左置左对应")
        self.assertEqual(b["name"], "靠近_左")
        self.assertNotEqual(a["video"], b["video"])

    def test_frame_list_filters_by_prefix(self):
        """多动作/多镜头的图混在同一动作文件夹里的按前缀只认自己这套。"""
        cam = self.w._camera_dirs(LEFT, self.dir, lens_master=LEFT)
        frames = cam["image"]
        os.makedirs(frames, exist_ok=True)
        names = ["靠近_左_0001_18-03-10-000.jpg",
                 "靠近_左_0002_18-03-15-000.jpg",
                 "敲打_左_0001_19-00-00-000.jpg",
                 "_index.csv"]
        for n in names:
            open(os.path.join(frames, n), "wb").close()
        got = self.w._list_frames(frames, "靠近_左", ".jpg")
        self.assertEqual(got, ["靠近_左_0001_18-03-10-000.jpg",
                               "靠近_左_0002_18-03-15-000.jpg"])

    def test_next_seq_continues_across_segments(self):
        """动作文件夹里的序号连续：已有最大序号 4，下一段从 5 接着排。"""
        cam = self.w._camera_dirs(LEFT, self.dir, lens_master=LEFT)
        frames = cam["image"]
        os.makedirs(frames, exist_ok=True)
        for seq in (1, 2, 4):
            open(os.path.join(frames, f"靠近_左_{seq:04d}_18-03-10-000.jpg"),
                 "wb").close()
        self.assertEqual(self.w._next_seq(frames, "靠近_左", ".jpg"), 4)
        self.assertEqual(self.w._next_seq(frames, "敲打_左", ".jpg"), 0)

    def test_next_seq_reads_short_names(self):
        """新命名「前缀_0001.jpg」（不带时间尾缀）也要认得序号，重跑才能接着排。"""
        cam = self.w._camera_dirs(LEFT, self.dir, lens_master=LEFT)
        frames = cam["image"]
        os.makedirs(frames, exist_ok=True)
        for seq in (1, 2, 7):
            open(os.path.join(frames, f"靠近_左_{seq:04d}.jpg"), "wb").close()
        self.assertEqual(self.w._next_seq(frames, "靠近_左", ".jpg"), 7)
        self.assertEqual(len(self.w._list_frames(frames, "靠近_左", ".jpg")), 3)

    def test_frames_index_merged_with_seg_column(self):
        """段级清单在 _记录 里，动作文件夹里汇总成带段号列的 _index.csv。"""
        cam = self.w._camera_dirs(LEFT, self.dir, lens_master=LEFT)
        frames, book = cam["image"], cam["meta"]
        os.makedirs(frames, exist_ok=True)
        os.makedirs(book, exist_ok=True)
        for seg_idx, rows in (
                (1, [["靠近_左_0001_18-03-10-000.jpg", 1, "0.0", "0.0", "", "", "", ""]]),
                (2, [["靠近_左_0002_18-03-20-000.jpg", 2, "0.0", "0.0", "", "", "", ""]])):
            with open(os.path.join(book, f"_index_seg{seg_idx:04d}.csv"), "w",
                      encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["文件名", "序号", "段内偏移(s)", "绝对时间(s)",
                            "墙钟时间", "绝对时码", "画面时码", "备注"])
                w.writerows(rows)
        self.w._write_frames_index_all(frames, book,
                                       [_row_like(1), _row_like(2)])
        out = os.path.join(frames, "_index.csv")
        self.assertTrue(os.path.isfile(out))
        with open(out, encoding="utf-8-sig", newline="") as f:
            table = list(csv.reader(f))
        self.assertEqual(table[0][0], "段号")
        self.assertEqual([r[0] for r in table[1:]], ["1", "2"])
        self.assertFalse(os.path.exists(os.path.join(frames, "_failures.csv")))

    def test_extract_one_targets_action_folder_and_record(self):
        """图片平铺进动作文件夹；段级清单走 index_dir=_记录；序号接着排。"""
        import inspect
        src = inspect.getsource(JobWorker._extract_one)
        self.assertIn("frames_dir = frames_root", src)
        self.assertIn("index_dir=meta_dir", src)
        self.assertIn("self._next_seq(frames_dir, prefix, ext)", src)
        self.assertIn("seq_start=seq_start", src)


class ManifestRootTest(unittest.TestCase):
    """清单放在 _记录\\<镜头文件夹>\\<动作名>\\ 里，主目录可被发现。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="meta_")
        self.meta = os.path.join(self.dir, DIR_RECORD, "左置主镜头", "靠近")
        os.makedirs(self.meta)
        os.makedirs(os.path.join(self.dir, "左", "左置主镜头", "靠近"))
        self.seg = _seg(1)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _row(self):
        from src.manifest import SegmentRow
        rel = os.path.join("左", "左置主镜头", "靠近",
                           build_seg_name("靠近", self.seg, "mp4"))
        return SegmentRow(plan_id="p", source_file="008左.mp4", seg_index=1,
                          target_start=0.0, actual_start=0.0, actual_end=10.0,
                          duration=10.0, frames=300, rel_path=rel,
                          clock_start="18:03:10", clock_end="18:03:20")

    def test_manifest_records_root_and_is_discoverable(self):
        from src.planner import PlanStats as _PS
        stats = _PS(mode="encode", policy="floor", max_dev=0.0, collapsed=0, warnings=[])
        write_manifest(self.meta, [self._row()], {}, {}, stats, {}, root=self.dir)
        with open(os.path.join(self.meta, "manifest.json"), "r", encoding="utf-8") as f:
            payload = json.load(f)
        self.assertEqual(os.path.normcase(payload["root"]),
                         os.path.normcase(os.path.abspath(self.dir)))
        self.assertIn(self.meta, manifest_dirs(self.dir))

    def test_empty_root_has_no_manifest_dirs(self):
        self.assertEqual(manifest_dirs(self.dir), [])


if __name__ == "__main__":
    unittest.main()
