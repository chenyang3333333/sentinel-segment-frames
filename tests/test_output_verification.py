from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.verify import verify_output_osd  # noqa: E402
from src.config import Settings  # noqa: E402
from src.manifest import SegmentRow  # noqa: E402
from src.worker import JobWorker  # noqa: E402


class OutputOsdVerificationTest(unittest.TestCase):
    def _run(self, start: str, last: str) -> dict:
        info = SimpleNamespace(duration=40.0, fps_float=30.0)

        def fake_probe(_path, _reader, _frame, _duration, *, nearby=False):
            def probe(pts):
                value = start if pts == 0.0 else last
                return pts, dt.datetime.strptime(
                    f"2026-11-09 {value}", "%Y-%m-%d %H:%M:%S").timestamp()
            return probe

        with mock.patch("src.verify.probe_media", return_value=info), \
                mock.patch("src.clock._Ocr", return_value=SimpleNamespace(
                    read=lambda _: dt.datetime.strptime(f"2026-11-09 {start}", "%Y-%m-%d %H:%M:%S"))), \
                mock.patch("src.clock.grab_head_frames", return_value=([0.0], [b"first"])), \
                mock.patch("src.clock._frame_probe", side_effect=fake_probe):
            return verify_output_osd(
                "segment.mp4", "2026-11-09 17:13:47",
                "2026-11-09 17:14:28")

    def test_previous_second_is_accepted(self) -> None:
        result = self._run("17:13:47", "17:14:27")
        self.assertTrue(result["ok"])
        self.assertEqual(result["expected_last"], "2026-11-09 17:14:27")

    def test_end_boundary_second_is_accepted(self) -> None:
        self.assertTrue(self._run("17:13:47", "17:14:28")["ok"])

    def test_wrong_first_or_last_is_rejected(self) -> None:
        self.assertFalse(self._run("17:13:46", "17:14:27")["ok"])
        self.assertFalse(self._run("17:13:47", "17:14:29")["ok"])

    def test_worker_marks_wrong_output_as_failed(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            video = os.path.join(folder, "segment.mp4")
            with open(video, "wb") as f:
                f.write(b"video")
            row = SegmentRow(
                plan_id="p", source_file="source.mp4", seg_index=1,
                duration=10.0, frames=300, rel_path="segment.mp4",
                status="done", clock_start="2026-11-09 17:00:00",
                clock_end="2026-11-09 17:00:10")
            worker = JobWorker([], Settings(), folder, batch_dir=folder)
            self.addCleanup(worker.deleteLater)
            with mock.patch("src.worker.verify_output_osd", return_value={
                    "ok": False,
                    "actual_start": "2026-11-09 16:59:59",
                    "actual_last": "2026-11-09 17:00:09",
                    "expected_start": "2026-11-09 17:00:00",
                    "expected_last": "2026-11-09 17:00:09",
            }):
                failed = worker._verify_output_rows([row], folder)
        self.assertEqual(failed, {1})
        self.assertEqual(row.status, "failed")
        self.assertIn("OSD验收失败", row.error)

    def test_non_master_end_offset_must_match_previous_route(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            video = os.path.join(folder, "segment.mp4")
            with open(video, "wb") as f:
                f.write(b"video")
            row = SegmentRow(
                plan_id="p", source_file="source.mp4", seg_index=1,
                duration=10.0, frames=300, rel_path="segment.mp4",
                status="done", clock_start="2026-11-09 17:00:00",
                clock_end="2026-11-09 17:00:10")
            worker = JobWorker([], Settings(), folder, batch_dir=folder)
            self.addCleanup(worker.deleteLater)
            worker._master = {"end_offsets": {1: 1}}
            master = {1: {"actual_last": "2026-11-09 17:00:10", "duration": 10.0}}
            with mock.patch("src.worker.verify_output_osd", return_value={
                    "ok": True,
                    "actual_start": "2026-11-09 17:00:00",
                    "actual_last": "2026-11-09 17:00:09",
                    "expected_start": "2026-11-09 17:00:00",
                    "expected_last": "2026-11-09 17:00:09",
                    "duration": 10.0,
            }):
                failed = worker._verify_output_rows(
                    [row], folder, master_outputs=master, follow=True)
        self.assertEqual(failed, {1})
        self.assertIn("其他路已统一用 +1 秒", row.error)

    def test_low_spec_keeps_output_osd_verification(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            settings = Settings()
            settings.verify_after = True
            worker = JobWorker([], settings, folder, batch_dir=folder)
            self.addCleanup(worker.deleteLater)

            worker._low_spec = True
            self.assertTrue(worker._should_verify_output_osd())

            worker._low_spec = False
            self.assertTrue(worker._should_verify_output_osd())

            worker.task = "frames"
            self.assertFalse(worker._should_verify_output_osd())

    def test_source_media_and_clock_are_reused_for_the_batch(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, "source.mp4")
            with open(source, "wb") as f:
                f.write(b"video")
            settings = Settings()
            worker = JobWorker([source], settings, folder, batch_dir=folder)
            self.addCleanup(worker.deleteLater)
            info = SimpleNamespace(
                duration=60.0, fps_float=30.0,
                to_dict=lambda: {"duration": 60.0, "fps": "30/1"})
            anchor = SimpleNamespace(ok=True)

            with mock.patch("src.worker.probe_media", return_value=info) as probe, \
                    mock.patch("src.worker.list_keyframes",
                               return_value=[0.0, 2.0]) as keyframes, \
                    mock.patch("src.worker.read_clock",
                               return_value=anchor) as clock:
                first_media = worker._source_media(source)
                second_media = worker._source_media(source)
                first_clock, first_reused = worker._clock_for(source, info, settings)
                second_clock, second_reused = worker._clock_for(source, info, settings)

            self.assertIs(first_media, second_media)
            self.assertIs(first_clock, second_clock)
            self.assertFalse(first_reused)
            self.assertTrue(second_reused)
            probe.assert_called_once()
            keyframes.assert_called_once()
            clock.assert_called_once()

            worker._release_batch_caches()
            self.assertEqual(worker._source_media_cache, {})
            self.assertEqual(worker._clock_cache, {})


if __name__ == "__main__":
    unittest.main()
