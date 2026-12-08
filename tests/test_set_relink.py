"""素材套重新定位：按文件名匹配新位置并改写快照路径。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.set_relink import apply_file_map, match_missing, missing_files  # noqa: E402


class SetRelinkTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="relink_")
        self.old = os.path.join(self.tmp, "旧素材")
        self.new = os.path.join(self.tmp, "新素材")
        os.makedirs(self.old)
        os.makedirs(self.new)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _touch(self, folder, name, data=b"video"):
        path = os.path.join(folder, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def test_missing_files(self):
        ok = self._touch(self.old, "前.mp4")
        self.assertEqual(missing_files([ok, os.path.join(self.old, "后.mp4")]),
                         [os.path.join(self.old, "后.mp4")])

    def test_matches_same_names_in_new_folder(self):
        old = [os.path.join(self.old, name) for name in ("前.mp4", "后.mp4")]
        new_front = self._touch(self.new, "前.mp4")
        new_back = self._touch(self.new, "sub/后.mp4")
        mapping, unmatched = match_missing(old, self.new)
        self.assertEqual(unmatched, [])
        self.assertEqual(mapping[old[0]], new_front)
        self.assertEqual(mapping[old[1]], os.path.normpath(new_back))

    def test_ambiguous_same_name_is_left_unmatched(self):
        old = [os.path.join(self.old, "前.mp4")]
        self._touch(self.new, "a/前.mp4")
        self._touch(self.new, "b/前.mp4")
        mapping, unmatched = match_missing(old, self.new)
        self.assertEqual(mapping, {})
        self.assertEqual(unmatched, old)

    def test_apply_file_map_rewrites_jobs_and_records(self):
        old = os.path.join(self.old, "前.mp4")
        new = self._touch(self.new, "前.mp4")
        data = {
            "files": [old],
            "active_file": old,
            "master_file": old,
            "jobs": [{
                "master": old,
                "master_selection": {"source": old, "start": 1.0},
                "output_refs": [[old, "段", 1]],
            }],
            "scan_records": {old: {"clock_done": True}},
            "clock_errors": {old: [{"reason": "x"}]},
        }
        updated = apply_file_map(data, {old: new})
        self.assertEqual(updated["files"], [new])
        self.assertEqual(updated["active_file"], new)
        self.assertEqual(updated["jobs"][0]["master"], new)
        self.assertEqual(updated["jobs"][0]["master_selection"]["source"], new)
        self.assertEqual(updated["jobs"][0]["output_refs"][0][0], new)
        self.assertEqual(list(updated["scan_records"]), [new])
        self.assertEqual(list(updated["clock_errors"]), [new])
        # 原数据不被原地修改
        self.assertEqual(data["files"], [old])


if __name__ == "__main__":
    unittest.main()
