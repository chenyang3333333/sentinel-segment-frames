"""圣诞节彩蛋只在本地 12 月 25 日有效。"""
import datetime as dt
import unittest

from src.holiday import christmas_egg_active, milliseconds_until_next_day


class HolidayEggTest(unittest.TestCase):
    def test_christmas_day_only(self):
        self.assertFalse(christmas_egg_active(dt.datetime(2026, 12, 24, 23, 59)))
        self.assertTrue(christmas_egg_active(dt.datetime(2026, 12, 25, 0, 0)))
        self.assertTrue(christmas_egg_active(dt.datetime(2026, 12, 25, 23, 59)))
        self.assertFalse(christmas_egg_active(dt.datetime(2026, 12, 26, 0, 0)))

    def test_timer_targets_next_midnight(self):
        self.assertEqual(
            milliseconds_until_next_day(dt.datetime(2026, 12, 25, 23, 59, 50)),
            10_000)


if __name__ == "__main__":
    unittest.main()
