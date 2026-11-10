"""时间输入格式的单测：起点/终点、时间段、切点各入口都要认多种写法。

运行： python -m unittest discover -s tests -v
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.timecode import (parse_clock_ranges, parse_clock_value,  # noqa: E402
                          parse_mmss, parse_timecode)


def _hms(h: int, m: int, s: float) -> float:
    return h * 3600 + m * 60 + s


class TestParseTimecode(unittest.TestCase):
    """切点 / 视频内时间段用的秒数口径。"""

    def test_plain_and_colon(self):
        for text in ("600", "600.0", "00:10:00", "10:00", "00-10-00-000"):
            self.assertAlmostEqual(parse_timecode(text), 600.0, places=3, msg=text)

    def test_millisecond_forms(self):
        self.assertAlmostEqual(parse_timecode("00-10-00-500"), 600.5, places=3)
        self.assertAlmostEqual(parse_timecode("00:10:00.500"), 600.5, places=3)

    def test_chinese_units(self):
        self.assertAlmostEqual(parse_timecode("5分10秒"), 310.0, places=3)
        self.assertAlmostEqual(parse_timecode("1小时2分3秒"), 3723.0, places=3)
        self.assertAlmostEqual(parse_timecode("90秒"), 90.0, places=3)
        self.assertAlmostEqual(parse_timecode("1.5分"), 90.0, places=3)
        self.assertAlmostEqual(parse_timecode("5分10"), 310.0, places=3)

    def test_letter_units(self):
        self.assertAlmostEqual(parse_timecode("1h2m3s"), 3723.0, places=3)
        self.assertAlmostEqual(parse_timecode("500ms"), 0.5, places=3)


class TestParseMmss(unittest.TestCase):
    """视频内时间（起点/终点）口径：纯数字按秒。"""

    def test_existing_forms_unchanged(self):
        for text in ("5.10", "5-10", "5：10", "5:10", "05:10", "00:05:10"):
            self.assertAlmostEqual(parse_mmss(text), 310.0, places=3, msg=text)
        self.assertAlmostEqual(parse_mmss("310"), 310.0, places=3)
        self.assertAlmostEqual(parse_mmss("1:02:03"), 3723.0, places=3)

    def test_chinese_units(self):
        self.assertAlmostEqual(parse_mmss("5分10秒"), 310.0, places=3)
        self.assertAlmostEqual(parse_mmss("5分10"), 310.0, places=3)
        self.assertAlmostEqual(parse_mmss("1分30"), 90.0, places=3)
        self.assertAlmostEqual(parse_mmss("90秒"), 90.0, places=3)
        self.assertAlmostEqual(parse_mmss("1小时2分3秒"), 3723.0, places=3)
        self.assertAlmostEqual(parse_mmss("1h2m3s"), 3723.0, places=3)

    def test_bad_input_raises(self):
        for text in ("", "abc", "5分半"):
            with self.assertRaises(ValueError):
                parse_mmss(text)


class TestParseClockValue(unittest.TestCase):
    """画面时间（当天秒数）解析。"""

    def test_colon_like_forms(self):
        expect = _hms(18, 3, 30)
        for text in ("18:03:30", "18：03：30", "18.03.30", "18 03 30",
                     "18时03分30秒", "180330", "2026-11-08 18:03:30",
                     "2026/11/08 18:03:30", "2026年11月8日 18:03:30"):
            value, _day = parse_clock_value(text)
            self.assertAlmostEqual(value, expect, places=3, msg=text)

    def test_hour_minute_forms(self):
        expect = _hms(18, 3, 0)
        for text in ("18:03", "1803", "18点03分", "18时03分"):
            self.assertAlmostEqual(parse_clock_value(text)[0], expect, places=3, msg=text)

    def test_compact_with_date(self):
        value, day = parse_clock_value("20261108180330")
        self.assertAlmostEqual(value, _hms(18, 3, 30), places=3)
        self.assertEqual(day, dt.date(2026, 11, 8))

    def test_fraction(self):
        self.assertAlmostEqual(parse_clock_value("18:03:30.500")[0],
                               _hms(18, 3, 30.5), places=3)

    def test_dash_mode(self):
        self.assertAlmostEqual(parse_clock_value("18-03-30", dash=True)[0],
                               _hms(18, 3, 30), places=3)
        # 时间段文本里 - 是区间分隔符，默认不能当时间分隔符
        with self.assertRaises(ValueError):
            parse_clock_value("18-03-30")

    def test_invalid_raises(self):
        for text in ("18时70分", "183", "24:00:00", "18:60:00", "abc", ""):
            with self.assertRaises(ValueError, msg=text):
                parse_clock_value(text)


class TestParseClockRanges(unittest.TestCase):
    """「起-止」文本：每一半都可以是任意支持的写法。"""

    def test_mixed_formats_on_one_line(self):
        pairs = parse_clock_ranges("18:03:30-18:04:00")
        self.assertEqual(len(pairs), 1)
        self.assertAlmostEqual(pairs[0][0], _hms(18, 3, 30), places=3)
        self.assertAlmostEqual(pairs[0][1], _hms(18, 4, 0), places=3)

        pairs = parse_clock_ranges("18时03分30秒～18时04分")
        self.assertAlmostEqual(pairs[0][0], _hms(18, 3, 30), places=3)
        self.assertAlmostEqual(pairs[0][1], _hms(18, 4, 0), places=3)

        pairs = parse_clock_ranges("180330-180400")
        self.assertAlmostEqual(pairs[0][0], _hms(18, 3, 30), places=3)
        self.assertAlmostEqual(pairs[0][1], _hms(18, 4, 0), places=3)

        pairs = parse_clock_ranges("1803-1804")
        self.assertAlmostEqual(pairs[0][0], _hms(18, 3, 0), places=3)
        self.assertAlmostEqual(pairs[0][1], _hms(18, 4, 0), places=3)

    def test_date_with_dashes_still_parses(self):
        pairs = parse_clock_ranges("2026-11-08 18:03:30 - 18:03:40")
        self.assertEqual(len(pairs), 1)
        self.assertAlmostEqual(pairs[0][1] - pairs[0][0], 10.0, places=3)

    def test_multiple_lines_and_separators(self):
        pairs = parse_clock_ranges("18:03:30-18:03:40；18:05:00 至 18:05:10")
        self.assertEqual(len(pairs), 2)
        self.assertAlmostEqual(pairs[1][0], _hms(18, 5, 0), places=3)

    def test_comma_separated_ranges(self):
        pairs = parse_clock_ranges("18:03:30-18:03:40，18:05:00-18:05:10")
        self.assertEqual(len(pairs), 2)
        self.assertAlmostEqual(pairs[0][0], _hms(18, 3, 30), places=3)
        self.assertAlmostEqual(pairs[1][1], _hms(18, 5, 10), places=3)

    def test_decimal_comma_inside_units_not_split(self):
        # 时间内部的小数逗号不能当成两段的间隔
        pairs = parse_clock_ranges("1,5分-2分")
        self.assertEqual(len(pairs), 1)
        self.assertAlmostEqual(pairs[0][0], 90.0, places=3)
        self.assertAlmostEqual(pairs[0][1], 120.0, places=3)

    def test_reversed_range_raises(self):
        with self.assertRaises(ValueError):
            parse_clock_ranges("18:04:00-18:03:00")


if __name__ == "__main__":
    unittest.main()
