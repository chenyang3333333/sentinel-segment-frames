"""采样点算法测试：四种模式、边界、与旧张数公式逐位一致。"""
import math
import random
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import unittest  # noqa: E402

from src import sampling  # noqa: E402
from src.config import Settings  # noqa: E402

FPS = 25.0


class DefaultsTest(unittest.TestCase):
    def test_frames_default_to_one_second_and_keep_first(self):
        s = Settings()
        self.assertEqual(s.frame_interval, 1.0)
        self.assertFalse(s.skip_first_frame)


def old_interval_count(frames: int, interval: float, fps: float) -> int:
    """改造前的公式，逐位对照用。"""
    if interval <= 0:
        return 0
    step = interval * fps
    if step <= 0 or frames <= 0:
        return 0
    return int(math.floor((frames - 1) / step + 1e-9)) + 1


class TestCountForStep(unittest.TestCase):
    def test_matches_old_formula(self):
        rnd = random.Random(20261109)
        for _ in range(10000):
            frames = rnd.randint(1, 20000)
            interval = round(rnd.uniform(0.05, 60.0), 3)
            self.assertEqual(sampling.count_for_step(frames, interval * FPS),
                             old_interval_count(frames, interval, FPS),
                             (frames, interval))

    def test_zero_and_negative(self):
        self.assertEqual(sampling.count_for_step(0, 5), 0)
        self.assertEqual(sampling.count_for_step(300, 0), 0)
        self.assertEqual(sampling.count_for_step(300, -1), 0)


class TestTimeMode(unittest.TestCase):
    def test_offsets_unchanged(self):
        pairs = sampling.build_offsets("time", 5.0, 10.0, 300, FPS)
        self.assertEqual([s for s, _ in pairs], [1, 2])
        self.assertEqual([o for _, o in pairs], [0.0, 5.0])

    def test_end_guard(self):
        # 301 帧 / 2 秒：最后一张 10 秒正好落在段尾，应该被丢掉
        pairs = sampling.build_offsets("time", 2.0, 12.0, 301, FPS)
        self.assertLess(len(pairs), sampling.count_for_step(301, 2.0 * FPS))
        self.assertTrue(all(o < 12.0 - 1e-6 for _, o in pairs))

    def test_skip_first_numbers_start_at_two(self):
        pairs = sampling.build_offsets("time", 5.0, 10.0, 300, FPS, skip_first=True)
        self.assertEqual(pairs, [(2, 5.0)])

    def test_bad_value(self):
        self.assertEqual(sampling.build_offsets("time", 0, 10.0, 300, FPS), [])
        self.assertEqual(sampling.build_offsets("time", 5.0, 0, 300, FPS), [])


class TestOtherModes(unittest.TestCase):
    def test_fps_mode(self):
        pairs = sampling.build_offsets("fps", 1.0, 10.0, 300, FPS)
        self.assertEqual(len(pairs), 10)
        self.assertAlmostEqual(pairs[1][1], 1.0)

    def test_fps_mode_clamped_to_fps(self):
        value, notes = sampling.normalize("fps", 60.0, 10.0, 300, FPS)
        self.assertEqual(value, FPS)
        self.assertTrue(notes)

    def test_frame_mode(self):
        pairs = sampling.build_offsets("frame", 50, 10.0, 300, FPS)
        self.assertEqual([o for _, o in pairs], [0.0, 2.0, 4.0, 6.0, 8.0])

    def test_count_mode_midpoints(self):
        pairs = sampling.build_offsets("count", 5, 10.0, 300, FPS)
        self.assertEqual([o for _, o in pairs], [1.0, 3.0, 5.0, 7.0, 9.0])

    def test_count_mode_clamped_to_frames(self):
        value, notes = sampling.normalize("count", 1000, 1.0, 30, FPS)
        self.assertEqual(value, 30)
        self.assertTrue(notes)

    def test_expected_count_matches_offsets(self):
        for mode, value in (("time", 2.0), ("fps", 2.0), ("frame", 10), ("count", 7)):
            pairs = sampling.build_offsets(mode, value, 10.0, 300, FPS)
            self.assertEqual(sampling.expected_count(mode, value, 10.0, 300, FPS),
                             len(pairs), mode)


class TestStrategy(unittest.TestCase):
    def test_sparse_when_few(self):
        # 10 秒 / 5 秒 = 2 张
        self.assertEqual(sampling.strategy("time", 5.0, 10.0, 250, FPS), "sparse")

    def test_dense_when_many(self):
        # 600 秒 / 2 秒 = 300 张，超过 240 且段够长
        self.assertEqual(sampling.strategy("time", 2.0, 600.0, 15000, FPS), "dense")

    def test_short_segment_stays_sparse(self):
        self.assertEqual(sampling.strategy("time", 0.5, 30.0, 750, FPS), "sparse")

    def test_count_mode_never_dense(self):
        self.assertEqual(sampling.strategy("count", 5000, 600.0, 15000, FPS), "sparse")


if __name__ == "__main__":
    unittest.main()
