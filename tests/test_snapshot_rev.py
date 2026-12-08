"""快照修订号：读-改-写时避免后台扫描覆盖切套保存。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import session_backup as sb  # noqa: E402


class SnapshotRevTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(sb, "config_dir", lambda: self.tmp.name)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_rev_increments_and_stale_write_is_rejected(self):
        ok, message = sb.save_session_snapshot([], {}, [], batch_dir=self.tmp.name)
        self.assertTrue(ok, message)
        first = sb.load_session_snapshot(batch_dir=self.tmp.name)
        self.assertEqual(first["rev"], 1)
        ok, message = sb.save_session_snapshot(
            [{"no": 1}], {}, [], batch_dir=self.tmp.name, expected_rev=1)
        self.assertTrue(ok, message)
        second = sb.load_session_snapshot(batch_dir=self.tmp.name)
        self.assertEqual(second["rev"], 2)
        self.assertEqual(second["jobs"][0]["no"], 1)
        ok, message = sb.save_session_snapshot(
            [], {}, [], batch_dir=self.tmp.name, expected_rev=1)
        self.assertFalse(ok)
        self.assertIn("更新", message)
        still = sb.load_session_snapshot(batch_dir=self.tmp.name)
        self.assertEqual(still["rev"], 2)
        self.assertEqual(still["jobs"][0]["no"], 1)

    def test_old_snapshot_without_rev_starts_at_zero(self):
        path = os.path.join(self.tmp.name, "_记录", "任务快照.json")
        os.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as f:
            f.write('{"version": 2, "jobs": [], "marks": {}, "files": []}')
        self.assertEqual(sb._current_rev(self.tmp.name), 0)
        ok, message = sb.save_session_snapshot([], {}, [], batch_dir=self.tmp.name,
                                               expected_rev=0)
        self.assertTrue(ok, message)
        self.assertEqual(sb.load_session_snapshot(batch_dir=self.tmp.name)["rev"], 1)


if __name__ == "__main__":
    unittest.main()
