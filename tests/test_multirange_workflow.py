"""用合成四路视频回归多区间切段、隔离与单段补抽。"""
import os
import tempfile
import unittest
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtWidgets import QApplication

from src.clock import ClockAnchor
from src.config import Settings
from src.extractor import ExtractResult, extract_segment
from src.ffmpeg_bin import run_ffmpeg
from src.manifest import load_payload
from src.pending import descriptor_base, find_descriptors, read_descriptor
from src.probe import count_packets
from src.verify import audit_batch_output, manifest_dirs
from src.worker import JobWorker

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_app = QApplication.instance() or QApplication([])


class MultiRangeWorkflowTest(unittest.TestCase):
    def test_four_cameras_keep_other_segments_when_one_is_retried(self):
        epoch = datetime(2026, 12, 3).timestamp()
        anchor = ClockAnchor(ok=True, offset=epoch, first_osd="2026-12-03 00:00:00")

        def landed(_path, target, _guess, duration, _fps, **_kwargs):
            pos = target - epoch
            return pos if 0 <= pos < duration else None

        def extract(path, *args, **kwargs):
            if Path(path).stem == "左":
                return ExtractResult()
            return extract_segment(path, *args, **kwargs)

        with tempfile.TemporaryDirectory(prefix="multirange_smoke_") as temp:
            base = Path(temp)
            root = base / "输出"
            root.mkdir()
            files = []
            for camera, duration, color in (
                    ("前", 6, "red"), ("后", 6, "blue"),
                    ("左", 6, "green"), ("右", 4.5, "yellow")):
                source = base / f"{camera}.mp4"
                rc, err = run_ffmpeg([
                    "-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=30:d={duration}",
                    "-c:v", "libx264", "-threads", "1", str(source)], hard_timeout=25)
                self.assertEqual(rc, 0, err[-500:])
                files.append(str(source))
            job = {"no": 1, "name": "动作", "master": files[0],
                   "ranges": "00:00:01-00:00:02;00:00:04-00:00:05"}
            settings = Settings(
                segment_mode="ranges", time_base="clock", precision_mode="encode",
                keep_pts=False, verify_after=False, image_format="png", sampling_mode="time",
                frame_interval=0.5, extract_frames=True, performance_mode="standard")
            with patch("src.worker.LandingCache"):
                worker = JobWorker(files, settings, str(root), batch_dir=str(root), jobs=[job])
            logs = []
            worker.log_signal.connect(lambda _level, msg: logs.append(msg))
            worker._landing_store.get.return_value = None
            with patch("src.worker.read_clock", return_value=anchor), \
                    patch("src.worker.load_cached_clock", return_value=None), \
                    patch.object(worker, "_probe_for", return_value=None), \
                    patch.object(worker, "_verify_output_rows", return_value=set()), \
                    patch("src.worker.find_pts_for_epoch", side_effect=landed), \
                    patch("src.worker.extract_segment", side_effect=extract):
                worker.run()
            descriptors = {}
            for folder in find_descriptors(str(root)):
                data = read_descriptor(folder)
                descriptors[data["camera"], data["segment"]] = folder
            self.assertEqual(set(descriptors),
                             {("前置左对应", 1), ("前置左对应", 2), ("前置右对应", 2)},
                             "\n".join(logs[-20:]))
            all_files = sorted((root / "前").glob("*/*.mp4"))
            # 新版采用原地待调整标记：未通过的段仍保留正式文件，便于原位修复，
            # 不再把整段视频搬出正式目录。
            self.assertEqual(len(all_files), 8)
            pending = {key: (Path(descriptor_base(loc)) / read_descriptor(loc)["pending_file"]).resolve()
                       for key, loc in descriptors.items()}
            self.assertEqual(len(set(pending.values())), 3)
            self.assertTrue(set(pending.values()).issubset(set(all_files)))
            for index in (1, 2):
                self.assertEqual(count_packets(str(pending["前置左对应", index])), 30)
            good = [path for path in all_files if path not in pending.values()]
            self.assertEqual(len(good), 5)
            self.assertTrue(all(count_packets(str(f)) == 30 for f in good))
            self.assertTrue((root / "前" / "前置右对应" / "动作_段0001.mp4").is_file())
            short_dir = descriptors["前置右对应", 2]
            short_video = pending["前置右对应", 2]
            self.assertGreater(count_packets(str(short_video)), 0)
            self.assertLess(count_packets(str(short_video)), 30)
            audit = audit_batch_output(str(root), {"files": files, "jobs": [job]})
            self.assertFalse(audit["image_problems"], audit["image_problems"])

            left2 = descriptors["前置左对应", 2]
            left2_video = pending["前置左对应", 2]
            before = sha256(left2_video.read_bytes()).digest()
            healthy = {p: sha256(p.read_bytes()).digest() for p in good}
            left1 = descriptors["前置左对应", 1]
            self.assertIn(descriptor_base(left1), manifest_dirs(str(root)))
            with patch("src.worker.LandingCache"):
                retry = JobWorker([], settings, str(root), task="frames", batch_dir=str(root),
                                  job_dirs=[left1])
            results = []
            retry.finished_all.connect(lambda ok, msg: results.append((ok, msg)))
            retry.run()
            self.assertTrue(results and results[-1][0], results)
            recovered = root / "前" / "前置左对应" / "动作_段0001.mp4"
            self.assertEqual(count_packets(str(recovered)), 30)
            self.assertEqual(len(list((recovered.parent / "动作").glob("*.png"))), 2)
            self.assertEqual(read_descriptor(left1)["status"], "resolved")
            self.assertEqual(read_descriptor(left2)["status"], "needs_adjustment")
            self.assertEqual(sha256(left2_video.read_bytes()).digest(), before)
            self.assertTrue(all(sha256(p.read_bytes()).digest() == digest
                                for p, digest in healthy.items()))
            formal = load_payload(str(root / "_记录" / "前置左对应" / "动作"))
            self.assertEqual([r["status"] for r in formal["segments"]], ["done", "failed"])

            preserved = {item: sha256(item.read_bytes()).digest() for item in
                         [recovered, *(recovered.parent / "动作").glob("*.png")]}
            with patch("src.worker.LandingCache"):
                retry = JobWorker([], settings, str(root), task="frames", batch_dir=str(root),
                                  job_dirs=[left2])
            results.clear()
            retry.finished_all.connect(lambda ok, msg: results.append((ok, msg)))
            retry.run()
            self.assertTrue(results and results[-1][0], results)
            self.assertTrue(all(sha256(p.read_bytes()).digest() == digest
                                for p, digest in preserved.items()))
            self.assertEqual(
                sorted(p.name for p in (recovered.parent / "动作").glob("*.png")),
                [f"动作_{i:04d}.png" for i in range(1, 5)])
            self.assertEqual(read_descriptor(left2)["status"], "resolved")
