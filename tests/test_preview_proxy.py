"""预览代理（低画质预览）的缓存命名、生成与播放器选用。

这几项都是「预览卡不卡」的关键：代理路径必须稳定可复用、源文件换了要自动作废、
生成失败要能安静退回原画，播放器选了低画质就得真的播代理而不是原片。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src.ffmpeg_bin import ffmpeg_path, ffprobe_path   # noqa: E402
from src.preview_proxy import (QUALITY_CHOICES, build, cache_dir, proxy_path,
                               ready)  # noqa: E402


def _make_video(path: str, seconds: int = 2, width: int = 640, height: int = 360) -> bool:
    """造一段极小的测试视频（纯色），返回是否成功。"""
    try:
        subprocess.run([ffmpeg_path(), "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", f"color=c=gray:s={width}x{height}:d={seconds}",
                        "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
                        path], check=True, timeout=120,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return os.path.isfile(path)
    except Exception:  # noqa: BLE001
        return False


def _video_height(path: str) -> int:
    try:
        out = subprocess.run([ffprobe_path(), "-v", "error", "-select_streams", "v:0",
                              "-show_entries", "stream=height", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=60)
        return int((out.stdout or "0").strip().splitlines()[0])
    except Exception:  # noqa: BLE001
        return 0


class _CacheIsolated(unittest.TestCase):
    """代理缓存目录指到临时目录：别把测试产物写进真实 cache。"""

    def setUp(self):
        self.tmp_root = tempfile.mkdtemp(prefix="proxy_cache_")
        self.cache_tmp = os.path.join(self.tmp_root, "cache")
        patcher = patch("src.preview_proxy.app_cache_dir", lambda: self.cache_tmp)
        patcher.start()
        self.addCleanup(patcher.stop)


class ProxyPathTest(_CacheIsolated):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="proxy_")
        self.src = os.path.join(self.tmp, "008左.mp4")
        with open(self.src, "wb") as f:
            f.write(b"x" * 32)

    def test_同源同档位路径固定(self):
        a = proxy_path(self.src, 720)
        b = proxy_path(self.src, 720)
        self.assertEqual(a, b)
        self.assertTrue(a.endswith(".mp4"))
        self.assertIn("720p", os.path.basename(a))
        self.assertTrue(a.startswith(os.path.join(self.cache_tmp, "preview")))

    def test_旧版配置目录代理自动迁到独立缓存(self):
        old = os.path.join(self.tmp_root, "config", "preview_cache")
        os.makedirs(old, exist_ok=True)
        name = "008左_540p_old.mp4"
        with open(os.path.join(old, name), "wb") as f:
            f.write(b"proxy")

        target = cache_dir()

        self.assertTrue(os.path.isfile(os.path.join(target, name)))
        self.assertFalse(os.path.exists(old))

    def test_档位不同路径不同(self):
        self.assertNotEqual(proxy_path(self.src, 720), proxy_path(self.src, 540))

    def test_源文件改了自动作废(self):
        before = proxy_path(self.src, 720)
        time.sleep(0.01)
        os.utime(self.src, (time.time() + 5, time.time() + 5))
        self.assertNotEqual(before, proxy_path(self.src, 720))

    def test_原画档位没有代理(self):
        self.assertEqual(ready(self.src, 0), "")

    def test_代理不存在时返回空(self):
        self.assertEqual(ready(self.src, 720), "")

    def test_代理生成后能被认出(self):
        path = proxy_path(self.src, 720)
        with open(path, "wb") as f:
            f.write(b"fake")
        try:
            self.assertEqual(ready(self.src, 720), path)
        finally:
            os.remove(path)


class ProxyBuildTest(_CacheIsolated):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="proxy_build_")
        cls.src = os.path.join(cls.tmp, "src.mp4")
        cls.ok = _make_video(cls.src)

    def setUp(self):
        super().setUp()
        if not self.ok:
            self.skipTest("没有可用的 ffmpeg/ffprobe")

    def test_生成的低画质代理确实更低(self):
        from src.ffmpeg_bin import run_media

        with patch("src.preview_proxy.run_media", wraps=run_media) as run:
            out = build(self.src, 240, low_spec=True)
            cmd = run.call_args.args[0]
            self.assertEqual([cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-threads"],
                             ["2", "2"])
            self.assertEqual(cmd[cmd.index("-filter_threads") + 1], "1")
        self.assertTrue(out and os.path.isfile(out), "代理没有生成")
        self.assertLess(_video_height(out), _video_height(self.src))
        self.assertEqual(ready(self.src, 240), out)      # 第二次直接复用

    def test_源比目标矮时不放大(self):
        out = build(self.src, 720)                        # 源只有 360 高
        self.assertTrue(out and os.path.isfile(out))
        self.assertLessEqual(_video_height(out), _video_height(self.src))

    def test_原画档位直接返回源(self):
        self.assertEqual(build(self.src, 0), self.src)


class VideoPlayerQualityTest(_CacheIsolated):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        cls.tmp = tempfile.mkdtemp(prefix="proxy_play_")
        cls.src = os.path.join(cls.tmp, "a.mp4")
        cls.ok = _make_video(cls.src, seconds=1, width=320, height=180)

    def setUp(self):
        super().setUp()

    def _player(self):
        from src.ui.widgets import VideoPlayer
        return VideoPlayer()

    def _src(self, name: str) -> str:
        """用真实的小视频：假字节会让预览降级去调 ffmpeg 抓帧，输出一堆噪声。"""
        if not self.ok:
            self.skipTest("没有可用的 ffmpeg")
        path = os.path.join(self.tmp, name)
        if not os.path.isfile(path):
            with open(self.src, "rb") as f, open(path, "wb") as out:
                out.write(f.read())
        return path

    def test_档位列表含原画与720(self):
        values = [h for _t, h in QUALITY_CHOICES]
        self.assertIn(0, values)
        self.assertIn(720, values)

    def test_选了低画质且代理已在就播代理(self):
        src = self._src("play1.mp4")
        proxy = proxy_path(src, 540)
        with open(proxy, "wb") as f:
            f.write(b"y" * 32)
        p = None
        try:
            p = self._player()
            p.set_quality(540)
            p.open(src, 25.0, 0, start=0.0, src_height=2160)
            self.assertEqual(p.play_path, proxy)
        finally:
            if p is not None:
                p.stop()          # 播放器还占着文件时删不掉
            try:
                os.remove(proxy)
            except OSError:
                pass

    def test_源比目标矮就播原片(self):
        src = self._src("play2.mp4")
        p = self._player()
        p.set_quality(720)
        with patch.object(p.fallback, "open", wraps=p.fallback.open) as fallback_open:
            p.open(src, 25.0, 0, start=0.0, src_height=180)
            self.assertEqual(p.play_path, src)
            if p.player is not None:
                fallback_open.assert_not_called()
                p._degrade("模拟无法播放")
                fallback_open.assert_called_once()
        p.stop()

    def test_原画档位播原片(self):
        src = self._src("play3.mp4")
        p = self._player()
        p.set_quality(0)
        p.open(src, 25.0, 0, start=0.0, src_height=2160)
        self.assertEqual(p.play_path, src)

    def test_切轨目标位置先显示在进度条(self):
        p = self._player()
        p._start_at = 180.2
        p._ignore_positions = True
        p._on_dur(600000)
        self.assertEqual(p.slider.value(), 180200)
        p.deleteLater()

    def test_切轨加载期间忽略归零位置直到目标点(self):
        p = self._player()
        real_player = p.player
        if real_player is None:
            p.deleteLater()
            self.skipTest("没有 Qt 多媒体播放器")
        p.player = SimpleNamespace(duration=lambda: 600000)
        p._fps = 30.0
        p._start_at = 180.2
        p._ignore_positions = True
        emitted = []
        p.positionChanged.connect(emitted.append)
        try:
            p._on_pos(0)
            self.assertEqual(emitted, [])
            p._on_pos(180170)
            self.assertEqual(len(emitted), 1)
            self.assertAlmostEqual(emitted[0], 180.17, places=3)
            self.assertFalse(p._ignore_positions)
        finally:
            p.player = real_player
            p.deleteLater()

    def test_切轨目标按帧率容差对齐(self):
        p = self._player()
        real_player = p.player
        if real_player is None:
            p.deleteLater()
            self.skipTest("没有 Qt 多媒体播放器")
        p.player = SimpleNamespace(duration=lambda: 600000)
        p._fps = 29.0
        p._start_at = 240.0
        p._ignore_positions = True
        emitted = []
        p.positionChanged.connect(emitted.append)
        try:
            p._on_pos(239966)          # 29fps 前后一帧的落点差
            self.assertEqual(len(emitted), 1)
            self.assertFalse(p._ignore_positions)
        finally:
            p.player = real_player
            p.deleteLater()

    def test_拖动进度条期间持续提交真实预览位置(self):
        p = self._player()
        real_player = p.player
        calls = []
        p.player = SimpleNamespace(
            setPosition=calls.append,
            pause=lambda: calls.append("pause"),
            play=lambda: calls.append("play"),
            playbackState=lambda: "playing",
        )
        try:
            p._dragging = True
            p._drag_target_ms = 12_500
            p._flush_drag_seek()
            self.assertIn(12_500, calls)
        finally:
            p._dragging = False
            p.player = real_player
            p.deleteLater()

    def test_逐帧跳转使用立即定位(self):
        p = self._player()
        real_player = p.player
        calls = []
        p.path = "source.mp4"
        p.player = SimpleNamespace(setPosition=calls.append)
        try:
            p.seek(12.0, immediate=True)
            self.assertEqual(calls, [12_000])
            self.assertFalse(p._seek_timer.isActive())
        finally:
            p.player = real_player
            p.deleteLater()


if __name__ == "__main__":
    unittest.main()
