from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.integrity import (Defect, IntegrityReport, _parse_freeze_events,
                           scan_integrity)  # noqa: E402


class FreezeScanTest(unittest.TestCase):
    def test_parse_freeze_metadata(self) -> None:
        text = "\n".join((
            "[freezedetect @ 000] lavfi.freezedetect.freeze_start: 12.340",
            "[freezedetect @ 000] lavfi.freezedetect.freeze_duration: 1.250",
            "[freezedetect @ 000] lavfi.freezedetect.freeze_end: 13.590",
        ))
        events = _parse_freeze_events(text)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "freeze")
        self.assertAlmostEqual(events[0].pts, 12.34, places=3)
        self.assertAlmostEqual(events[0].span, 1.25, places=3)

    def test_deep_scan_keeps_codec_ok_and_reports_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "source.mp4")
            with open(path, "wb") as f:
                f.write(b"video")
            cache = os.path.join(folder, "cache.json")
            base = IntegrityReport(ok=True, source="index", frames=30,
                                   duration=2.0, fps=15.0)
            with mock.patch("src.integrity._scan_index", return_value=base), \
                    mock.patch("src.integrity.scan_freeze",
                               return_value=([Defect(1.0, 0, 0.5, "freeze")], "")):
                report = scan_integrity(path, 2.0, 15.0, cache, deep=True)
        self.assertTrue(report.ok)
        self.assertEqual(len(report.freezes), 1)
        self.assertIn("画面疑似冻结 1 处", report.message)

    def test_freeze_label(self) -> None:
        self.assertEqual(Defect(1.0, 0, 1.2, "freeze").label, "画面冻结 1.2 秒")


if __name__ == "__main__":
    unittest.main()
