"""质量刻度换算测试：1~100 ↔ ffmpeg -q:v 2~31。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import unittest  # noqa: E402

from src import quality  # noqa: E402


class TestQuality(unittest.TestCase):
    def test_anchor_points(self):
        self.assertEqual(quality.pct_to_qv(100), 2)
        self.assertEqual(quality.pct_to_qv(92), 4)
        self.assertEqual(quality.pct_to_qv(95), 3)
        self.assertEqual(quality.pct_to_qv(1), 31)

    def test_monotonic(self):
        vals = [quality.pct_to_qv(p) for p in range(1, 101)]
        self.assertEqual(vals, sorted(vals, reverse=True))

    def test_roundtrip(self):
        for pct in range(1, 101):
            back = quality.qv_to_pct(quality.pct_to_qv(pct))
            self.assertLessEqual(abs(back - pct), 3, pct)

    def test_old_default_not_downgraded(self):
        # 旧默认 -q:v 2（最清晰）迁移后必须是 100
        self.assertEqual(quality.qv_to_pct(2), 100)
        self.assertEqual(quality.qv_to_pct(31), 1)

    def test_clamp(self):
        self.assertEqual(quality.pct_to_qv(-5), 31)
        self.assertEqual(quality.pct_to_qv(500), 2)


if __name__ == "__main__":
    unittest.main()
