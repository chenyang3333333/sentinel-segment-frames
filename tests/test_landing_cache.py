"""跨运行端点落点缓存。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.landing_cache import LandingCache  # noqa: E402


class LandingCacheTest(unittest.TestCase):
    def test_value_persists_and_source_signature_invalidates(self):
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, "video.mp4")
            with open(source, "wb") as f:
                f.write(b"video")
            with mock.patch("src.landing_cache.config_dir",
                            return_value=folder):
                cache = LandingCache()
                cache.put(source, 100.0, 123.25)
                cache.flush()
                again = LandingCache()
                self.assertEqual(again.get(source, 100.0), 123.25)
                with open(source, "ab") as f:
                    f.write(b"changed")
                self.assertIsNone(again.get(source, 100.0))
                again.close()
                cache.close()

    def test_identical_copied_source_can_reuse_cache_after_rename(self):
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, "a.mp4")
            copied = os.path.join(folder, "b.mp4")
            with open(source, "wb") as f:
                f.write(b"A" * 200000)
            with open(copied, "wb") as f:
                f.write(b"A" * 200000)
            with mock.patch("src.landing_cache.config_dir",
                            return_value=folder):
                cache = LandingCache()
                cache.put(source, 100.0, 321.5)
                self.assertEqual(cache.get(copied, 100.0), 321.5)
                cache.close()


if __name__ == "__main__":
    unittest.main()
