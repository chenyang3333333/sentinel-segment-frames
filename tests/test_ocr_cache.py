from __future__ import annotations

import os
import sys
import unittest
from collections import OrderedDict

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.clock import _Ocr  # noqa: E402


class _Engine:
    def __init__(self):
        self.calls = 0

    def __call__(self, *_args, **_kwargs):
        self.calls += 1
        return [("2026-11-09 17:04:50", 0.99)], None


class OcrRoiCacheTest(unittest.TestCase):
    def test_identical_roi_skips_repeat_inference(self):
        ocr = _Ocr.__new__(_Ocr)
        ocr.engine = _Engine()
        ocr.roi = (10, 10, 180, 50)
        ocr.size = (100, 300)
        ocr._roi_cache = OrderedDict()
        image = np.zeros((100, 300, 3), dtype=np.uint8)
        image[10:50, 10:180] = 200

        first = ocr._rec_in_roi_scored(image)
        second = ocr._rec_in_roi_scored(image.copy())

        self.assertEqual(first, second)
        self.assertEqual(ocr.engine.calls, 1)


if __name__ == "__main__":
    unittest.main()
