"""用画面带帧号和独立颜色的短片验收原片逐帧浏览。"""
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from src.ffmpeg_bin import ffmpeg_path
from src.preview_frames import load_frame_window
from src.timecode import format_tc
from src.ui.widgets import VideoPlayer

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class FramePreviewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        tmp = tempfile.TemporaryDirectory(prefix="frame_step_probe_")
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for i in range(24):
            img = Image.new("RGB", (160, 96), (30 + i * 8, 60, 120))
            ImageDraw.Draw(img).text((4, 4), f"{i:02d}", fill="white")
            img.save(root / f"frame{i:02d}.png")
        cls.sources = {}
        for label, vf in (("cfr", "null"),
                          ("vfr", r"select=not(mod(n\,3))+eq(mod(n\,9)\,1),setpts=PTS+9/TB")):
            path = root / f"{label}.mp4"
            result = subprocess.run([
                ffmpeg_path(), "-hide_banner", "-loglevel", "error",
                "-framerate", "30", "-i", str(root / "frame%02d.png"),
                "-vf", vf, "-fps_mode", "vfr", "-c:v", "libx264", "-threads", "1",
                str(path),
            ], stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
            if result.returncode:
                raise RuntimeError(result.stderr.decode("utf-8", "replace")[-500:])
            cls.sources[label] = path

    def test_preview_speed_and_quality_stay_visible_when_narrow(self):
        player = VideoPlayer()
        self.addCleanup(player.close)
        player.resize(570, 320)
        player.show()
        self.app.processEvents()
        self.assertTrue(player._options_button.isVisible())
        self.assertTrue(player.btn_prev_frame.isVisible())
        self.assertTrue(player.btn_next_frame.isVisible())
        self.assertTrue(player.lbl_time.isVisible())
        self.assertTrue(player.cmb_speed.isVisible())
        self.assertTrue(player.cmb_quality.isVisible())
        self.assertFalse(player.sld_vol.isVisible())
        player.cmb_speed.setCurrentIndex(player.cmb_speed.findData(2.0))
        player.cmb_quality.setCurrentIndex(player.cmb_quality.findData(720))
        player._options_button.click()
        self.assertTrue(player.sld_vol.isVisible())
        player.sld_vol.setValue(45)
        player.resize(1280, 320)
        self.app.processEvents()
        self.assertFalse(player._options_button.isVisible())
        self.assertTrue(player.cmb_speed.isVisible())
        self.assertTrue(player.cmb_quality.isVisible())
        self.assertEqual(player.cmb_speed.currentData(), 2.0)
        self.assertEqual(player.quality_height(), 720)
        self.assertTrue(player.sld_vol.isVisible())
        self.assertEqual(player.sld_vol.value(), 45)
        player.resize(570, 320)
        self.app.processEvents()
        self.assertTrue(player.cmb_speed.isVisible())
        self.assertTrue(player.cmb_quality.isVisible())

    def test_original_frame_and_mark_move_forward_and_back(self):
        for label, steps in (("cfr", (6, 7)), ("vfr", (6, 9))):
            with self.subTest(label=label):
                p = VideoPlayer()
                p.resize(640, 480)
                original_player = p.player
                p.path = str(self.sources[label])
                p.play_path = "只用于连续播放的代理.mp4"
                p.player = SimpleNamespace(position=lambda: 200, pause=lambda: None)
                observed = []
                p.positionChanged.connect(lambda pos: observed.append((pos, p.current_seconds())))
                try:
                    p.step_frame(1)
                    for _ in range(60):
                        if observed:
                            break
                        QTest.qWait(50)
                    self.assertTrue(observed, p.lbl_time.text())
                    self.assertAlmostEqual(observed[0][0], steps[1] / 30.0, places=5)
                    self.assertEqual(observed[0][0], observed[0][1])
                    self.assertIs(p.stack.currentWidget(), p._frame_view)
                    self._assert_image_frame(p, steps[1])
                    p.step_frame(-1)
                    self.assertAlmostEqual(p.current_seconds(), steps[0] / 30.0, places=5)
                    self._assert_image_frame(p, steps[0])
                    p._on_hover(None)
                    self.assertEqual(p.lbl_time.text(), f"视频 {format_tc(p.current_seconds())}")
                finally:
                    p.player = original_player
                    p.stop()
                    p.deleteLater()

    def test_cancelled_repeat_result_does_not_change_display(self):
        window = load_frame_window(str(self.sources["cfr"]), 0.2, 1, 30, 360,
                                   threading.Event())
        self.assertIsNotNone(window)
        p = VideoPlayer()
        p._frame_mode = True
        p._frame_pos = 0.2
        old_token = p._frame_token
        cancel = p._frame_cancel = threading.Event()
        p._frame_repeat = True
        try:
            p.stop_frame_repeat()
            self.assertTrue(cancel.is_set())
            p._on_frame_step(old_token, 1, window)
            self.assertEqual(p.current_seconds(), 0.2)
            self.assertIsNot(p.stack.currentWidget(), p._frame_view)
        finally:
            p.stop()
            p.deleteLater()

    def _assert_image_frame(self, player, index):
        image = player._frame_view.pixmap().toImage()
        actual = image.pixelColor(image.width() // 2, image.height() // 2)
        self.assertAlmostEqual(actual.red(), 30 + index * 8, delta=4)
