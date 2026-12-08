"""跨套排队落盘。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import session_backup as sb  # noqa: E402
from src.set_queue import clear_queue, load_queue, save_queue  # noqa: E402


class SetQueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(sb, "config_dir", lambda: self.tmp.name)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_roundtrip_and_clear(self):
        items = [{"type": "scan", "files": ["a.mp4"], "folder": "out"},
                 {"type": "output", "files": ["b.mp4"], "folder": "out2",
                  "jobs": [{"no": 1}], "requested": [{"key": "k", "retry": True}],
                  "settings": {}, "batch": True}]
        ok, message = save_queue(items)
        self.assertTrue(ok, message)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, "set_queue.json")))
        self.assertEqual(load_queue(), items)
        clear_queue()
        self.assertEqual(load_queue(), [])

    def test_empty_save_removes_file(self):
        save_queue([{"type": "scan"}])
        save_queue([])
        self.assertEqual(load_queue(), [])

    def test_bad_file_returns_empty(self):
        with open(os.path.join(self.tmp.name, "set_queue.json"), "w", encoding="utf-8") as f:
            f.write("{bad")
        self.assertEqual(load_queue(), [])


if __name__ == "__main__":
    unittest.main()
