"""画面扫描的合成素材、软硬解回退和任务策略验收。"""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from src import visual_scan as vs
from src.clock import ClockAnchor
from src.ffmpeg_bin import run_ffmpeg


def frame(x):
    img = np.full((180, 320), 55, np.uint8)
    cv2.rectangle(img, (x, 60), (x+46, 120), 210, -1)
    for dx in (6, 20, 36):
        for dy in (8, 28, 46):
            cv2.circle(img, (x+dx, 60+dy), 4, 30, -1)
    return img


class VisualTest(unittest.TestCase):
    def analyze(self, images, joins=()):
        detector = vs.Detector(vs.Options(), 30, joins)
        for i, img in enumerate(images):
            detector.feed(i/30, img)
        return detector.finish()

    def test_normal_static_and_light(self):
        self.assertFalse(self.analyze([frame(5)] * 120))
        self.assertFalse(self.analyze([frame(5)]*10+[frame(5)+30]*10))
        self.assertFalse(self.analyze([frame(i*2) for i in range(90)]))

    def test_jumps(self):
        for n in (1, 2, 5, 10):
            with self.subTest(n=n):
                events = self.analyze([frame(2*i + (n*2 if i >= 30 else 0)) for i in range(60)])
                self.assertTrue(any(e["kind"] == "jump" and abs(e["pts"]-1)<.04 for e in events), events)

    def test_repeat_freeze(self):
        for n in (1, 5, 15, 30, 90):
            with self.subTest(n=n):
                frames = [frame(i*2) for i in range(60)]
                events = self.analyze(frames[:30]+[frames[29]]*n+frames[30:])
                expected = "freeze" if n >= 15 else "repeat"
                found = [e for e in events if e["kind"] == expected]
                self.assertTrue(found, events)
                self.assertAlmostEqual(found[0]["span"], n/30, places=3)

    def test_black_and_seam(self):
        frames = [frame(i*2) for i in range(60)]
        black = np.zeros_like(frames[0])
        self.assertIn("black", [e["kind"] for e in self.analyze(frames[:15]+[black]+frames[15:])])
        self.assertIn("join", [e["kind"] for e in self.analyze(frames[:15]+frames[25:], [(.5, 0, 0)])])

    def test_clock(self):
        a = ClockAnchor(ok=True, offset=100, samples=[[0, 100, 100, True],[20,120,120,True]])
        b = ClockAnchor(ok=True, offset=100, jumps=[[10,102,True],[20,99,True]],
                        samples=[[0,100,100,True],[10,110,112,False],[20,120,119,False]])
        rows = vs.clock_events({"a":{"anchor":a},"b":{"anchor":b}}, ["a","b"], vs.Options())["b"]
        self.assertEqual([r["kind"] for r in rows].count("clock"), 2)
        self.assertIn("sync", [r["kind"] for r in rows])

    def test_skip_and_ignore(self):
        e = vs.event("freeze", 1.5, .5)
        self.assertEqual(vs.excluded_samples([e], [(1,0),(2,.5),(3,1)], 1, 30),
                         [dict(seq=2, pts=1.5, reason="疑似冻结")])
        self.assertFalse(list(vs.findings({"visual":[e], "scan_ignored":[vs.event_key(e)]})))

    def test_block_and_checkpoint(self):
        d = vs.Detector(vs.Options(), 30)
        d.feed(0., frame(20))
        d.feed(1/30, frame(22))
        bars = np.tile(np.repeat([10, 120], 8), (180, 20)).astype(np.uint8)
        d.feed(2/30, bars)
        self.assertIn("corrupt", [e["kind"] for e in d.finish()])
        starts = []
        def decode(path, options, backend, start, cancel, detector, tick):
            starts.append(start)
            if len(starts) == 1:
                tick(30., [0.])
                raise InterruptedError()
            detector.prev_pts = 40.
            return 1
        with tempfile.TemporaryDirectory() as folder, patch.object(vs, "_decode", decode):
            path = Path(folder, "前.mp4")
            path.write_bytes(b"test")
            def scan():
                vs.scan_video(str(path), 40, 30, vs.Options(), lambda *_: None,
                              threading.Event(), threading.Event(), cache_root=folder)
            self.assertRaises(InterruptedError, scan)
            scan()
            scan()
            path.write_bytes(b"changed")
            scan()
            self.assertEqual(starts, [0., 26., 0.])

    def test_cpu_fallback_and_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder, "前.mp4"))
            rc, err = run_ffmpeg(["-f", "lavfi", "-i", "color=black:s=320x180:r=30:d=1",
                                  "-c:v","libx264","-threads","1",path], hard_timeout=20)
            self.assertEqual(rc, 0, err[-300:])
            attempts = []
            decode = vs._decode
            def use(*args):
                attempts.append(args[2])
                if args[2]:
                    raise RuntimeError("设备不可用")
                return decode(*args)
            def scan(opts):
                return vs.scan_video(path, 1, 30, opts, lambda *_:None, threading.Event(),
                                     threading.Event(), cache_root=folder)
            with patch.object(vs, "_decode", side_effect=use):
                events, engine = scan(vs.Options())
                self.assertIn("CPU", engine)
                self.assertEqual(events[0]["kind"], "black")
                self.assertIn("缓存", scan(vs.Options())[1])
                self.assertIn("回退", scan(vs.Options(encoder="h264_nvenc"))[1])
                self.assertEqual(attempts, ["", "cuda", ""])
                scan(vs.Options(mode="deep", gpu=False, encoder="h264_nvenc"))
                self.assertEqual(attempts[-1], "")
                self.assertFalse(scan(vs.Options(mode="fast"))[0])
