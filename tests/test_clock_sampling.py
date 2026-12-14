"""画面时钟跳秒和原位补抽回归。"""
import csv
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.extractor import _find_clock_frame, _offsets, clock_sampling, extract_segment
from src.manifest import segments_from_payload
from src.planner import Segment


class ClockSamplingTest(unittest.TestCase):
    def test_retry_preserves_expected_clock_span(self):
        row = dict(actual_start=2631.133, actual_end=2684.6, frames=1604,
                   ts_offset=38725, clock_start="2026-12-13 10:45:25",
                   clock_end="2026-12-13 10:46:20", frames_expected=55, frames_extracted=54)
        seg = replace(segments_from_payload({"segments": [row]})[0], bound_photos=True)
        self.assertEqual(seg.ts_end, 38780)
        self.assertEqual(len(_offsets("time", 1, seg, 30, False)), 55)
        self.assertEqual(len(_offsets("time", 1, seg, 30, True)), 54)
        self.assertFalse(clock_sampling(replace(seg, sample_span=seg.dur), "time", 1, 30))
        self.assertFalse(clock_sampling(seg, "frame", 30, 30))
        self.assertFalse(clock_sampling(seg, "time", .5, 30))

    def test_one_frame_and_midnight(self):
        stamps = [86399]*19 + [0] + [1]*10
        self.assertEqual(_find_clock_frame(stamps.__getitem__, 86400, 29, 0, 29, None), 19)
        self.assertIsNone(_find_clock_frame(stamps.__getitem__, 86402, 30, 0, 29, None))

    def test_missing_second_is_not_filled_by_neighbour(self):
        seg = Segment(1, 0, 2, 0, 60, ts_offset=0, ts_end=3, bound_photos=True)
        def grab(source, at, out, *args, **kwargs):
            self.assertTrue(0 <= at < 2)
            Path(out).write_bytes(b"0" if at < .99 else b"2")
            return True, ""
        with tempfile.TemporaryDirectory() as out, patch("src.clock._Ocr") as reader, patch(
                "src.extractor.grab_frame", grab), patch("src.extractor.extract_segment_dense",
                                                        return_value={"files": [], "pts": []}):
            reader.return_value.read.side_effect = lambda b: datetime(2026, 1, 1)+timedelta(seconds=int(b))
            result = extract_segment("test", seg, out, 1, fps=30)
            self.assertEqual(len(result), 2)
            self.assertEqual(result.failures[0]["clock"], "00:00:01.000")
            with open(Path(out, "_index.csv"), encoding="utf-8-sig") as stream:
                rows = list(csv.reader(stream))[1:]
            self.assertEqual([x[6] for x in rows], ["00:00:00.000", "00:00:02.000"])
            self.assertFalse(Path(out, "seg_0001_0002.jpg").exists())
