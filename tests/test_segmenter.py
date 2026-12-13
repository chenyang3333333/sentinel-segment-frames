"""中间分段不重复执行 faststart 写入的回归。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from dataclasses import replace
from fractions import Fraction
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config import Settings                                  # noqa: E402
from src.planner import Segment                                  # noqa: E402
from src.probe import MediaInfo                                  # noqa: E402
from src.segmenter import (benchmark_auto_encoder, build_copy_cmd,  # noqa: E402
                           build_encode_cmd, clear_encoder_failure,
                           encoder_candidates, encoder_codec_args, mark_encoder_failed,
                           run_segment, selected_encoder)
from unittest import mock  # noqa: E402


class SegmentCommandTest(unittest.TestCase):
    def setUp(self):
        self.info = MediaInfo(
            path="input.mp4", duration=60.0, start_time=0.0,
            fps=Fraction(25, 1), width=1920, height=1080,
            vcodec="h264", acodec="aac", pix_fmt="yuv420p",
            time_base=Fraction(1, 25), nb_frames=1500, rotation=0,
            has_audio=True, format_name="mov,mp4", size=1)
        self.seg = Segment(
            idx=1, start=10.0, end=20.0, target_start=10.0,
            target_end=20.0, frames=250, ts_offset=10.0, ts_end=20.0)

    def test_intermediate_segments_skip_faststart(self):
        for cmd in (
                build_copy_cmd(self.info, self.seg, "out.mp4", "mp4"),
                build_encode_cmd(self.info, self.seg, "out.mp4", "mp4", Settings())):
            self.assertNotIn("+faststart", cmd)

    def test_mp4_output_uses_fixed_90khz_timescale(self):
        cmd = build_encode_cmd(
            self.info, self.seg, "out.mp4", "mp4", Settings())
        self.assertEqual(cmd[cmd.index("-video_track_timescale") + 1], "90000")

    def test_hardware_encoder_is_optional_and_keeps_frame_limit(self):
        settings = replace(Settings(), hardware_encoder="h264_nvenc", crf=21)
        cmd = build_encode_cmd(
            self.info, self.seg, "out.mp4", "mp4", settings)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "h264_nvenc")
        self.assertEqual(cmd[cmd.index("-frames:v") + 1], "250")
        self.assertEqual(cmd[cmd.index("-t") + 1], "10.000000")
        self.assertIn("-cq", cmd)
        self.assertEqual(cmd[cmd.index("-cq") + 1], "20")
        self.assertEqual(cmd[cmd.index("-preset") + 1], "p6")
        self.assertNotIn("libx264", cmd)

    def test_encoder_profiles_map_to_native_encoder_options(self):
        settings = Settings()
        cpu = encoder_codec_args("cpu", settings)
        self.assertEqual(cpu[cpu.index("-crf") + 1], "18")
        self.assertEqual(cpu[cpu.index("-preset") + 1], "medium")
        nvenc = encoder_codec_args("h264_nvenc", settings)
        self.assertEqual(nvenc[nvenc.index("-cq") + 1], "20")
        self.assertEqual(nvenc[nvenc.index("-preset") + 1], "p6")
        qsv = encoder_codec_args("h264_qsv", settings)
        self.assertEqual(qsv[qsv.index("-global_quality") + 1], "20")
        amf = encoder_codec_args("h264_amf", settings)
        self.assertEqual(amf[amf.index("-qvbr_quality_level") + 1], "20")
        self.assertEqual(amf[amf.index("-quality") + 1], "high_quality")
        mf = encoder_codec_args("h264_mf", settings)
        self.assertEqual(mf[mf.index("-quality") + 1], "78")

    def test_encode_rewrites_frame_order_timestamps_without_cfr_resampling(self):
        info = replace(self.info, fps=Fraction(48645000, 1622389))
        cmd = build_encode_cmd(
            info, self.seg, "out.mp4", "mp4",
            replace(Settings(), hardware_encoder="h264_mf"))
        self.assertEqual(
            cmd[cmd.index("-vf") + 1],
            "settb=AVTB,setpts=N*1622389/(48645000*TB)")
        self.assertEqual(cmd[cmd.index("-fps_mode") + 1], "passthrough")
        self.assertNotIn("-r", cmd)

    def test_hardware_failure_falls_back_to_cpu(self):
        settings = replace(
            Settings(), hardware_encoder="h264_mf", precision_mode="encode")
        calls = []

        def fake_ffmpeg(args, **_kwargs):
            codec = args[args.index("-c:v") + 1]
            calls.append(codec)
            if codec != "libx264":
                return 1, "hardware unavailable"
            with open(args[-1], "wb") as f:
                f.write(b"ok")
            return 0, ""

        with mock.patch("src.segmenter.run_ffmpeg", fake_ffmpeg):
            rc, _err = run_segment(
                self.info, self.seg, os.path.join(
                    tempfile.gettempdir(), "sentinel_seg_test.mp4"),
                "mp4", settings)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["h264_mf", "libx264"])

    def test_hard_timeout_scales_and_hardware_uses_gpu_lane(self):
        """超时重试放宽看门狗上限；硬件编码走 GPU 会话池。"""
        settings = replace(
            Settings(), hardware_encoder="h264_mf", precision_mode="encode")
        seen = []

        def fake_ffmpeg(args, **kwargs):
            seen.append((kwargs.get("kind"), kwargs.get("hard_timeout"),
                         kwargs.get("io_paths")))
            with open(args[-1], "wb") as f:
                f.write(b"ok")
            return 0, ""

        out = os.path.join(tempfile.gettempdir(), "sentinel_seg_scale.mp4")
        with mock.patch("src.segmenter.run_ffmpeg", side_effect=fake_ffmpeg):
            rc, _err = run_segment(
                self.info, self.seg, out, "mp4", settings, hard_scale=2.0)
        self.assertEqual(rc, 0)
        kind, hard, io_paths = seen[0]
        self.assertEqual(kind, "gpu")
        self.assertGreaterEqual(hard, (self.seg.dur * 20.0 + 300.0) * 2.0 - 1e-6)
        self.assertEqual(io_paths[0], self.info.path)

    def test_auto_encoder_benchmarks_once_and_persists_fastest(self):
        settings = replace(
            Settings(), hardware_encoder="auto", auto_encoder_choice="")
        clocks = iter([0] + [v for duration in (10, 6, 5, 5, 2)
                             for v in (0, duration, 0, duration * 2)])

        def fake_ffmpeg(args, **_kwargs):
            with open(args[-1], "wb") as f:
                f.write(b"video")
            return 0, ""

        with mock.patch("src.segmenter.run_ffmpeg", side_effect=fake_ffmpeg), \
                mock.patch("src.segmenter.probe_media",
                           return_value=SimpleNamespace(duration=2.0)), \
                mock.patch("src.segmenter.available_memory_gb", return_value=16), \
                mock.patch("src.segmenter.time.monotonic",
                           side_effect=lambda: next(clocks)), \
                mock.patch("src.segmenter._encoder_signature",
                           return_value="sig"), \
                mock.patch("src.segmenter._quality_ssim",
                           return_value=0.99), \
                mock.patch("src.segmenter.save_settings"):
            choice = benchmark_auto_encoder(settings, sample_seconds=2.0)
        self.assertEqual(choice, "h264_mf")
        self.assertEqual(settings.auto_encoder_choice, "h264_mf")

    def test_quality_edit_reuses_budget_until_manual_detection(self):
        settings = Settings(hardware_encoder="cpu")
        def encode(args, **kwargs):
            self.assertIn("libx264", args)
            if "-2-" in args[-1]:
                return 1, ""
            with open(args[-1], "wb") as f:
                f.write(b"video")
            return 0, ""
        with mock.patch("src.segmenter._encoder_signature", return_value="machine"), \
                mock.patch("src.segmenter.probe_media", return_value=SimpleNamespace(duration=6)), \
                mock.patch("src.segmenter.run_ffmpeg", side_effect=encode) as run:
            benchmark_auto_encoder(settings, persist=False)
            self.assertEqual(settings.encoder_trials["cpu"]["workers"], 1)
            run.reset_mock()
            benchmark_auto_encoder(settings, persist=False)
            run.assert_not_called()
            settings.encoder_profiles["cpu"]["quality"] = 16
            benchmark_auto_encoder(settings, persist=False)
            run.assert_not_called()
            benchmark_auto_encoder(settings, persist=False, force=True)
            self.assertIn("16", run.call_args.args[0])

    def test_saved_auto_encoder_is_reused_without_rebenchmark(self):
        settings = replace(
            Settings(), hardware_encoder="auto",
            auto_encoder_choice="h264_mf", auto_encoder_signature="sig")
        from src.segmenter import signature_for
        with mock.patch("src.segmenter._encoder_signature", return_value="sig"):
            settings.auto_encoder_signature = signature_for(settings)
        with mock.patch("src.segmenter._encoder_signature",
                        return_value="sig"), \
                mock.patch("src.segmenter.run_ffmpeg") as ffmpeg:
            self.assertEqual(benchmark_auto_encoder(settings), "h264_mf")
        ffmpeg.assert_not_called()

    def test_failed_hardware_is_remembered_and_not_retested(self):
        """硬件失败后落到 CPU，并记住，不再下一条任务重新测速。"""
        settings = replace(Settings(), hardware_encoder="auto",
                           auto_encoder_choice="h264_mf")
        self.addCleanup(clear_encoder_failure, "h264_mf")
        with mock.patch("src.segmenter.save_settings") as save:
            mark_encoder_failed(settings, "h264_mf")
        save.assert_called()
        self.assertEqual(settings.auto_encoder_choice, "cpu")
        self.assertEqual(selected_encoder(settings), "cpu")
        self.assertEqual(encoder_candidates(settings), ["cpu"])
        clear_encoder_failure("h264_mf")
        settings.auto_encoder_choice = "h264_mf"
        self.assertEqual(encoder_candidates(settings), ["h264_mf", "cpu"])


if __name__ == "__main__":
    unittest.main()
