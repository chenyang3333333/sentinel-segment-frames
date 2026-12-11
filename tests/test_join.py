"""按内置时间拼接：排序、重叠裁头、音频策略和命令构造。"""
from __future__ import annotations

import csv
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.ffmpeg_bin import ffmpeg_path, run_ffmpeg            # noqa: E402
from src.config import Settings                                # noqa: E402
from src.probe import probe_media                               # noqa: E402
from src.joiner import (JoinClip, JoinPlan, build_join_cmd,            # noqa: E402
                        _write_concat_cut_list, _write_concat_list,
                        build_concat_reencode_cmd, build_streamcopy_join_cmd,
                        _stream_copy_blocker, plan_join, read_join_gaps,
                        run_join, write_join_report)
from unittest import mock                                    # noqa: E402


def _info(path: str, duration: float, *, audio: bool = True,
          width: int = 640, height: int = 360, fps: float = 30.0):
    return SimpleNamespace(path=path, duration=duration, has_audio=audio,
                           width=width, height=height, fps_float=fps)


class _Anchor:
    def __init__(self, start: float):
        self.ok = True
        self.start = start

    def osd_epoch_at(self, pts: float) -> float:
        return self.start + pts


class JoinPlanTest(unittest.TestCase):
    def setUp(self):
        from src.segmenter import reset_encoder_failures
        reset_encoder_failures()
        self.addCleanup(reset_encoder_failures)

    def test_file_name_number_order_skips_osd_and_reports_no_clock(self):
        with tempfile.TemporaryDirectory() as folder:
            names = ("镜头10.mp4", "镜头2.mp4", "镜头1.mp4")
            files = [os.path.join(folder, name) for name in names]
            for path, modified in zip(files, (100, 100, 200)):
                with open(path, "wb"):
                    pass
                os.utime(path, (modified, modified))
            read = mock.Mock(side_effect=AssertionError("文件时间方式不读画面时码"))
            result = plan_join(files, probe=lambda path: _info(path, 3), clock=read,
                               boundaries=read, file_order=True)
            read.assert_not_called()
            # 按文件名编号自然排序：镜头1 → 镜头2 → 镜头10。
            self.assertEqual([os.path.basename(clip.path) for clip in result.clips],
                             [names[2], names[1], names[0]])
            self.assertEqual(result.duration, 9)
            self.assertEqual(result.gaps, [])
            report = write_join_report(result, os.path.join(folder, "合并.mp4"))
            with open(report, newline="", encoding="utf-8-sig") as stream:
                self.assertTrue(all(not row["画面起点"] and not row["画面终点"]
                                    for row in csv.DictReader(stream)))

    def test_file_order_uses_fixed_project_fps_instead_of_first_clip(self):
        """合并页可指定统一项目帧率，不能沿用第一条片段的 29.x/25。"""
        with tempfile.TemporaryDirectory() as folder:
            files = [os.path.join(folder, "镜头1.mp4"),
                     os.path.join(folder, "镜头2.mp4")]
            for path in files:
                with open(path, "wb"):
                    pass
            result = plan_join(
                files,
                probe=lambda path: _info(path, 3, fps=29.97 if path == files[0] else 25),
                direct=True, file_order=True, project_fps=30)
        self.assertEqual(result.fps, 30)

    def test_file_order_uses_complete_filename_time_before_high_low_prefix(self):
        """HIG/LOW 前缀不能压过文件名里的完整日期时间。"""
        with tempfile.TemporaryDirectory() as folder:
            names = (
                "HIG_20261209_152038_F.mp4",
                "LOW_20261209_151544_F.mp4",
                "LOW_20261209_152132_F.mp4",
            )
            files = [os.path.join(folder, name) for name in names]
            for path, mtime in zip(files, (200, 100, 300)):
                with open(path, "wb"):
                    pass
                os.utime(path, (mtime, mtime))
            boundaries = mock.Mock(side_effect=AssertionError("顺序一致时不应读 OSD"))
            result = plan_join(
                files, probe=lambda path: _info(path, 3), boundaries=boundaries,
                file_order=True)
        self.assertEqual(
            [os.path.basename(clip.path) for clip in result.clips],
            [names[1], names[0], names[2]])
        boundaries.assert_not_called()

    def test_file_order_conflict_falls_back_to_first_frame_osd(self):
        """文件名时间与 mtime 顺序冲突时，按首帧内置时间重新排序。"""
        with tempfile.TemporaryDirectory() as folder:
            first = os.path.join(folder, "HIG_20261209_152038_F.mp4")
            second = os.path.join(folder, "LOW_20261209_151544_F.mp4")
            for path in (first, second):
                with open(path, "wb"):
                    pass
            os.utime(first, (100, 100))
            os.utime(second, (300, 300))
            starts = {first: 300.0, second: 100.0}
            result = plan_join(
                [first, second], probe=lambda path: _info(path, 3),
                boundaries=lambda path, _duration: (starts[path], starts[path] + 3, ""),
                file_order=True)
        self.assertEqual(
            [os.path.basename(clip.path) for clip in result.clips],
            [os.path.basename(second), os.path.basename(first)])

    def test_small_mtime_inversion_uses_filename_time_without_osd(self):
        """一两秒的文件系统时间抖动不应触发全量 OSD 读取。"""
        with tempfile.TemporaryDirectory() as folder:
            first = os.path.join(folder, "LOW_20261209_151544_F.mp4")
            second = os.path.join(folder, "HIG_20261209_151546_F.mp4")
            for path in (first, second):
                with open(path, "wb"):
                    pass
            # mtime 顺序轻微相反，但文件名开始时间只差 2 秒。
            os.utime(first, (200, 200))
            os.utime(second, (199, 199))
            boundaries = mock.Mock(side_effect=AssertionError("小抖动不应读 OSD"))
            result = plan_join(
                [second, first], probe=lambda path: _info(path, 3),
                boundaries=boundaries, file_order=True)
        self.assertEqual(
            [os.path.basename(clip.path) for clip in result.clips],
            [os.path.basename(first), os.path.basename(second)])
        boundaries.assert_not_called()

    def _plan(self, specs, audio=True, *, direct=False):
        infos = {name: _info(name, dur, audio=audio) for name, dur, _start in specs}
        anchors = {name: _Anchor(start) for name, _dur, start in specs}
        return plan_join(
            list(infos),
            probe=lambda path: infos[path],
            clock=lambda path, _duration: anchors[path],
            direct=direct,
        )

    def test_sorted_by_osd_and_gaps_kept(self):
        plan = self._plan([
            ("c.mp4", 10.0, 200.0),
            ("a.mp4", 10.0, 100.0),
            ("b.mp4", 10.0, 150.0),
        ])
        self.assertEqual([c.path for c in plan.clips],
                         ["a.mp4", "b.mp4", "c.mp4"])
        self.assertEqual(plan.gaps, [40.0, 40.0])
        self.assertEqual([c.gap_before for c in plan.clips], [0.0, 40.0, 40.0])
        self.assertEqual(plan.duration, 30.0)

    def test_later_overlap_trims_head(self):
        plan = self._plan([
            ("first.mp4", 20.0, 100.0),
            ("second.mp4", 20.0, 110.0),
        ])
        self.assertEqual(len(plan.clips), 2)
        self.assertAlmostEqual(plan.clips[1].trim, 10.0)
        self.assertAlmostEqual(plan.clips[1].usable, 10.0)
        self.assertAlmostEqual(plan.duration, 30.0)

    def test_direct_join_keeps_complete_clips_across_overlap_and_gap(self):
        plan = self._plan([
            ("late.mp4", 5.0, 140.0),
            ("overlap.mp4", 4.0, 106.0),
            ("first.mp4", 12.0, 100.0),
        ], direct=True)
        self.assertEqual([c.path for c in plan.clips],
                         ["first.mp4", "overlap.mp4", "late.mp4"])
        self.assertEqual(plan.gaps, [])
        self.assertTrue(all(c.trim == c.fill_before == 0 for c in plan.clips))
        self.assertAlmostEqual(plan.duration, 21.0)

    def test_fast_boundaries_avoid_full_clock_scan(self):
        infos = {
            "a.mp4": _info("a.mp4", 20.0),
            "b.mp4": _info("b.mp4", 20.0),
        }
        with mock.patch("src.joiner.read_clock") as full_scan:
            plan = plan_join(
                list(infos),
                probe=lambda path: infos[path],
                boundaries=lambda path, _duration: (
                    100.0 if path == "a.mp4" else 110.0,
                    120.0 if path == "a.mp4" else 130.0,
                    "",
                ),
                max_workers=2,
            )
        full_scan.assert_not_called()
        self.assertEqual([c.path for c in plan.clips], ["a.mp4", "b.mp4"])

    def test_fully_overlapped_later_clip_is_dropped(self):
        plan = self._plan([
            ("first.mp4", 20.0, 100.0),
            ("covered.mp4", 5.0, 110.0),
        ])
        self.assertEqual([c.path for c in plan.clips], ["first.mp4"])

    def test_audio_kept_only_when_all_clips_have_audio(self):
        self.assertTrue(self._plan(
            [("a.mp4", 5.0, 100.0), ("b.mp4", 5.0, 110.0)]).with_audio)
        plan = plan_join(
            ["a.mp4", "b.mp4"],
            probe=lambda p: _info(p, 5.0, audio=p == "a.mp4"),
            clock=lambda p, _d: _Anchor(100.0 if p == "a.mp4" else 110.0),
        )
        self.assertFalse(plan.with_audio)

    def test_dropped_clip_does_not_disable_surviving_audio(self):
        plan = plan_join(
            ["first.mp4", "covered.mp4"],
            probe=lambda p: _info(p, 20.0 if p == "first.mp4" else 5.0,
                                  audio=p == "first.mp4"),
            clock=lambda p, _d: _Anchor(100.0 if p == "first.mp4" else 105.0),
        )
        self.assertEqual([c.path for c in plan.clips], ["first.mp4"])
        self.assertTrue(plan.with_audio)

    def test_command_normalizes_and_concatenates(self):
        plan = self._plan([
            ("a.mp4", 10.0, 100.0),
            ("b.mp4", 10.0, 110.0),
        ], audio=False)
        plan.clips[1].trim = 2.5
        cmd = build_join_cmd(plan, r"D:\out\joined.mp4")
        text = " ".join(cmd)
        self.assertIn("-ss 2.500000", text)
        self.assertIn("scale=640:360", text)
        self.assertIn("concat=n=2:v=1:a=0", text)
        self.assertIn("-an", cmd)

    def test_command_audio_concat_when_all_audio(self):
        plan = self._plan([
            ("a.mp4", 10.0, 100.0),
            ("b.mp4", 10.0, 110.0),
        ], audio=True)
        cmd = build_join_cmd(plan, r"D:\out\joined.mp4")
        text = " ".join(cmd)
        self.assertIn("concat=n=2:v=1:a=1", text)
        self.assertIn("-map [outa]", text)

    def test_encoder_preset_crf_and_threads_are_configurable(self):
        plan = self._plan([
            ("a.mp4", 10.0, 100.0),
            ("b.mp4", 10.0, 110.0),
        ], audio=False)
        cmd = build_join_cmd(
            plan, r"D:\out\joined.mp4", preset="fast", crf=21, threads=2)
        self.assertEqual(cmd[cmd.index("-preset") + 1], "fast")
        self.assertEqual(cmd[cmd.index("-crf") + 1], "21")
        self.assertEqual(cmd[cmd.index("-threads") + 1], "2")

    def test_join_always_stream_copies_and_ignores_encoder_settings(self):
        """合并固定无损拼接：即使设置了硬件编码器，也只走一次 copy。"""
        plan = self._plan([
            ("a.mp4", 10.0, 100.0),
            ("b.mp4", 10.0, 110.0),
        ], audio=False)
        for clip in plan.clips:
            clip.info.format_name = "mov,mp4"
            clip.info.vcodec = "h264"
            clip.info.pix_fmt = "yuv420p"
            clip.info.fps = 30
            clip.info.time_base = 1
            clip.info.rotation = 0
        with tempfile.TemporaryDirectory(prefix="join_always_copy_") as folder:
            output = os.path.join(folder, "out.mp4")
            calls = []
            settings = Settings(
                hardware_encoder="auto", auto_encoder_choice="h264_mf")

            def fake_ffmpeg(args, **_kwargs):
                calls.append(args)
                with open(args[-1], "wb") as f:
                    f.write(b"copied")
                return 0, ""

            with mock.patch("src.joiner.plan_join", return_value=plan), \
                    mock.patch("src.joiner.run_ffmpeg", side_effect=fake_ffmpeg), \
                    mock.patch("src.joiner.probe_media",
                               return_value=SimpleNamespace(duration=20.0)), \
                    mock.patch("src.joiner.write_join_report",
                               return_value="report.csv"), \
                    mock.patch("src.joiner.save_settings"):
                result = run_join(
                    ["a.mp4", "b.mp4"], output, settings=settings)
        self.assertEqual(result["mode"], "copy")
        self.assertEqual(result["encoder"], "copy")
        self.assertEqual(len(calls), 1)
        text = " ".join(calls[0])
        self.assertIn("-c:v copy", text)
        self.assertNotIn("libx264", text)
        self.assertNotIn("h264_mf", text)

    def test_streamcopy_command_only_used_for_compatible_video(self):
        plan = self._plan([
            ("a.mp4", 10.0, 100.0),
            ("b.mp4", 10.0, 110.0),
        ], audio=False)
        infos = {c.path: c.info for c in plan.clips}
        for info in infos.values():
            info.format_name = "mov,mp4"
            info.vcodec = "h264"
            info.pix_fmt = "yuv420p"
            info.fps = 30
            info.time_base = 1
            info.rotation = 0
        cmd = build_streamcopy_join_cmd(plan, "list.ffconcat", "out.mp4")
        self.assertIn("copy", cmd)
        self.assertIn("concat", cmd)
        self.assertNotIn("+faststart", cmd)

    def test_streamcopy_allows_mixed_fps_but_same_decode_params(self):
        plan = self._plan([
            ("a.mp4", 10.0, 100.0),
            ("b.mp4", 10.0, 110.0),
        ], audio=False)
        for clip, fps in zip(plan.clips, (30, 30000 / 1001)):
            clip.info.format_name = "mov,mp4"
            clip.info.vcodec = "hevc"
            clip.info.pix_fmt = "yuv420p"
            clip.info.fps = fps
            clip.info.time_base = 1 / 90000
            clip.info.rotation = 0
        self.assertEqual(
            _stream_copy_blocker(plan, os.path.join("F:\\", "out.mp4")), "")

    def test_mixed_fps_join_reencodes_to_uniform_project_fps(self):
        plan = self._plan([
            ("a.mp4", 10.0, 100.0),
            ("b.mp4", 10.0, 110.0),
        ], audio=False)
        for clip, fps in zip(plan.clips, (30.0, 30000 / 1001)):
            clip.info.format_name = "mov,mp4"
            clip.info.vcodec = "hevc"
            clip.info.pix_fmt = "yuv420p"
            clip.info.fps = 30
            clip.info.fps_float = fps
            clip.info.time_base = 1 / 90000
            clip.info.rotation = 0
        with tempfile.TemporaryDirectory(prefix="join_mixed_encode_") as folder:
            output = os.path.join(folder, "out.mp4")
            calls = []

            def fake_ffmpeg(args, **kwargs):
                calls.append((args, kwargs))
                with open(args[-1], "wb") as stream:
                    stream.write(b"encoded")
                return 0, ""

            with mock.patch("src.joiner.plan_join", return_value=plan), \
                    mock.patch("src.joiner.run_ffmpeg", side_effect=fake_ffmpeg), \
                    mock.patch("src.joiner.probe_media",
                               return_value=SimpleNamespace(duration=20.0)), \
                    mock.patch("src.joiner.write_join_report",
                               return_value="report.csv"):
                result = run_join(
                    ["a.mp4", "b.mp4"], output,
                    settings=Settings(hardware_encoder="cpu"))
        self.assertEqual(result["mode"], "encode")
        self.assertEqual(result["encoder"], "cpu")
        text = " ".join(calls[0][0])
        self.assertIn("fps=30.000000", text)
        self.assertIn("libx264", text)
        self.assertNotIn("+faststart", text)

    def test_forced_project_fps_reencodes_even_when_clips_match(self):
        """固定项目帧率必须强制执行 CFR，不能因各片段同为 29.97 就流复制。"""
        plan = self._plan([
            ("a.mp4", 10.0, 100.0),
            ("b.mp4", 10.0, 110.0),
        ], audio=False)
        for clip in plan.clips:
            clip.info.format_name = "mov,mp4"
            clip.info.vcodec = "h264"
            clip.info.pix_fmt = "yuv420p"
            clip.info.fps = 30
            clip.info.fps_float = 29.97
            clip.info.time_base = 1 / 90000
            clip.info.rotation = 0
        with tempfile.TemporaryDirectory(prefix="join_forced_fps_") as folder:
            output = os.path.join(folder, "out.mp4")
            calls = []

            def fake_ffmpeg(args, **kwargs):
                calls.append(args)
                with open(args[-1], "wb") as stream:
                    stream.write(b"encoded")
                return 0, ""

            with mock.patch("src.joiner.plan_join", return_value=plan), \
                    mock.patch("src.joiner.run_ffmpeg", side_effect=fake_ffmpeg), \
                    mock.patch("src.joiner.probe_media",
                               return_value=SimpleNamespace(duration=20.0)), \
                    mock.patch("src.joiner.write_join_report",
                               return_value="report.csv"):
                result = run_join(
                    ["a.mp4", "b.mp4"], output,
                    settings=Settings(hardware_encoder="cpu"), project_fps=30)
        self.assertEqual(result["mode"], "encode")
        self.assertIn("fps=30.000000", " ".join(calls[0]))

    def test_matching_project_fps_keeps_stream_copy(self):
        """所有片段已经在项目帧率时，不得因为统一目标而重复编码。"""
        plan = self._plan([
            ("a.mp4", 10.0, 100.0),
            ("b.mp4", 10.0, 110.0),
        ], audio=False)
        for clip in plan.clips:
            clip.info.format_name = "mov,mp4"
            clip.info.vcodec = "h264"
            clip.info.pix_fmt = "yuv420p"
            clip.info.fps = 30
            clip.info.fps_float = 29.97
            clip.info.time_base = 1 / 90000
            clip.info.rotation = 0
        with tempfile.TemporaryDirectory(prefix="join_same_fps_") as folder:
            output = os.path.join(folder, "out.mp4")
            calls = []

            def fake_ffmpeg(args, **kwargs):
                calls.append(args)
                with open(args[-1], "wb") as stream:
                    stream.write(b"copied")
                return 0, ""

            with mock.patch("src.joiner.plan_join", return_value=plan), \
                    mock.patch("src.joiner.run_ffmpeg", side_effect=fake_ffmpeg), \
                    mock.patch("src.joiner.probe_media",
                               return_value=SimpleNamespace(duration=20.0)), \
                    mock.patch("src.joiner.write_join_report",
                               return_value="report.csv"):
                result = run_join(
                    ["a.mp4", "b.mp4"], output,
                    settings=Settings(hardware_encoder="cpu"), project_fps=29.97)
        self.assertEqual(result["mode"], "copy")
        self.assertIn("-c:v", calls[0])
        self.assertIn("copy", calls[0])

    def test_mixed_fps_run_join_reencode_smoke(self):
        with tempfile.TemporaryDirectory(prefix="join_uniform_fps_") as folder:
            files = []
            for name, rate, color in (
                    ("30fps.mp4", "30", "red"),
                    ("2997fps.mp4", "30000/1001", "blue")):
                path = os.path.join(folder, name)
                rc, err = run_ffmpeg([
                    "-f", "lavfi", "-i",
                    f"color=c={color}:s=160x96:r={rate}:d=1",
                    "-c:v", "libx264", "-threads", "1",
                    "-bf", "0", "-pix_fmt", "yuv420p",
                    "-video_track_timescale", "90000", path,
                ], hard_timeout=25)
                self.assertEqual(rc, 0, err[-500:])
                files.append(path)
            output = os.path.join(folder, "uniform.mp4")
            result = run_join(
                files, output, threads=1, file_order=True,
                settings=Settings(hardware_encoder="cpu"), project_fps=30)
            self.assertEqual(result["mode"], "encode")
            info = probe_media(output)
            self.assertAlmostEqual(info.fps_float, 30.0, delta=0.05)
            self.assertAlmostEqual(info.duration, 2.0, delta=0.15)

    def test_mixed_fps_streamcopy_keeps_all_frames(self):
        with tempfile.TemporaryDirectory(prefix="join_mixed_fps_") as folder:
            files = []
            for name, rate, color in (
                    ("30fps.mp4", "30", "red"),
                    ("2997fps.mp4", "30000/1001", "blue")):
                path = os.path.join(folder, name)
                rc, err = run_ffmpeg([
                    "-f", "lavfi", "-i",
                    f"color=c={color}:s=160x96:r={rate}:d=1",
                    "-c:v", "libx264", "-threads", "1",
                    "-bf", "0", "-pix_fmt", "yuv420p",
                    "-video_track_timescale", "90000", path,
                ], hard_timeout=25)
                self.assertEqual(rc, 0, err[-500:])
                files.append(path)
            source_frames = sum(probe_media(path).nb_frames for path in files)
            plan = plan_join(files, direct=True, file_order=True)
            list_path = os.path.join(folder, "list.ffconcat")
            output = os.path.join(folder, "joined.mp4")
            _write_concat_list(plan, list_path)
            rc, err = run_ffmpeg(
                build_streamcopy_join_cmd(plan, list_path, output),
                hard_timeout=30)
            self.assertEqual(rc, 0, err[-800:])
            joined = probe_media(output)
            # 合成测试文件的 edit list 会放大 concat 容器时长，但包数量必须
            # 与原文件完全一致；真实监控片段的时长验证见发布验收记录。
            self.assertEqual(joined.nb_frames, source_frames)

    def test_refuses_when_video_parameters_differ(self):
        plan = self._plan([
            ("a.mp4", 10.0, 100.0),
            ("b.mp4", 10.0, 110.0),
        ], audio=False)
        for clip, codec in zip(plan.clips, ("h264", "hevc")):
            clip.info.format_name = "mov,mp4"
            clip.info.vcodec = codec
            clip.info.pix_fmt = "yuv420p"
            clip.info.fps = 30
            clip.info.time_base = 1
            clip.info.rotation = 0
        with tempfile.TemporaryDirectory(prefix="join_copy_refuse_") as folder:
            output = os.path.join(folder, "out.mp4")
            with mock.patch("src.joiner.plan_join", return_value=plan), \
                    mock.patch("src.joiner.run_ffmpeg") as ffmpeg_call:
                with self.assertRaisesRegex(RuntimeError, "无法无损拼接"):
                    run_join(["a.mp4", "b.mp4"], output)
        ffmpeg_call.assert_not_called()

    def test_refuses_when_copied_duration_is_wrong(self):
        plan = self._plan([
            ("a.mp4", 10.0, 100.0),
            ("b.mp4", 10.0, 110.0),
        ], audio=False)
        for clip in plan.clips:
            clip.info.format_name = "mov,mp4"
            clip.info.vcodec = "h264"
            clip.info.pix_fmt = "yuv420p"
            clip.info.fps = 30
            clip.info.time_base = 1
            clip.info.rotation = 0
        with tempfile.TemporaryDirectory(prefix="join_copy_bad_duration_") as folder:
            output = os.path.join(folder, "out.mp4")
            calls = []

            def fake_ffmpeg(args, **_kwargs):
                calls.append(args)
                with open(args[-1], "wb") as f:
                    f.write(b"output")
                return 0, ""

            def fake_probe(path):
                self.assertIn(".part", path)
                return SimpleNamespace(duration=1.0)

            with mock.patch("src.joiner.plan_join", return_value=plan), \
                    mock.patch("src.joiner.run_ffmpeg", fake_ffmpeg), \
                    mock.patch("src.joiner.probe_media", side_effect=fake_probe), \
                    mock.patch("src.joiner.write_join_report",
                               return_value="report.csv"):
                with self.assertRaisesRegex(RuntimeError, "偏差过大"):
                    run_join(["a.mp4", "b.mp4"], output)
        self.assertEqual(len(calls), 1)
        self.assertIn("copy", calls[0])
        self.assertFalse(os.path.exists(output))

    def test_ffmpeg_command_actually_concatenates_normalized_clips(self):
        """真实 ffmpeg 冒烟：不同分辨率的两段带音频视频能拼成一个 mp4。"""
        with tempfile.TemporaryDirectory(prefix="join_smoke_") as folder:
            clips = []
            for name, size, color in (
                    ("a.mp4", "320x180", "red"),
                    ("b.mp4", "640x360", "blue")):
                path = os.path.join(folder, name)
                rc, err = run_ffmpeg([
                    "-f", "lavfi", "-i",
                    f"color=c={color}:s={size}:r=25:d=1",
                    "-f", "lavfi", "-i",
                    "sine=frequency=1000:sample_rate=44100",
                    "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", path,
                ], hard_timeout=60)
                self.assertEqual(rc, 0, err[-500:])
                clips.append(JoinClip(
                    path, SimpleNamespace(has_audio=True), 0.0, 1.0,
                    duration=1.0))
            out = os.path.join(folder, "joined.mp4")
            plan = JoinPlan(clips, [], 320, 180, 25.0, True)
            rc, err = run_ffmpeg(build_join_cmd(plan, out), hard_timeout=60)
            self.assertEqual(rc, 0, err[-500:])
            self.assertTrue(os.path.isfile(out))
            self.assertGreater(os.path.getsize(out), 0)

    def test_streamcopy_command_actually_joins_compatible_clips(self):
        with tempfile.TemporaryDirectory(prefix="join_copy_smoke_") as folder:
            clips = []
            for name, color in (("a.mp4", "red"), ("b.mp4", "blue")):
                path = os.path.join(folder, name)
                rc, err = run_ffmpeg([
                    "-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=25:d=1",
                    "-f", "lavfi", "-i",
                    "sine=frequency=1000:sample_rate=44100",
                    "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", path,
                ], hard_timeout=60)
                self.assertEqual(rc, 0, err[-500:])
                info = probe_media(path)
                clips.append(JoinClip(path, info, 0.0, 1.0, duration=1.0))
            plan = JoinPlan(clips, [], 320, 180, 25.0, True)
            listing = os.path.join(folder, "list.ffconcat")
            _write_concat_list(plan, listing)
            out = os.path.join(folder, "joined.mp4")
            rc, err = run_ffmpeg(
                build_streamcopy_join_cmd(plan, listing, out), hard_timeout=60)
            self.assertEqual(rc, 0, err[-500:])
            self.assertTrue(os.path.isfile(out))
            self.assertAlmostEqual(probe_media(out).duration, 2.0, delta=0.15)

    def test_concat_reencode_handles_trimmed_clips(self):
        with tempfile.TemporaryDirectory(prefix="join_cut_smoke_") as folder:
            clips = []
            for name, color in (("a.mp4", "red"), ("b.mp4", "blue")):
                path = os.path.join(folder, name)
                rc, err = run_ffmpeg([
                    "-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=25:d=1",
                    "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", path,
                ], hard_timeout=60)
                self.assertEqual(rc, 0, err[-500:])
                info = probe_media(path)
                clips.append(JoinClip(path, info, 0.0, 1.0, duration=1.0))
            clips[1].trim = 0.2
            plan = JoinPlan(clips, [], 320, 180, 25.0, False)
            listing = os.path.join(folder, "list.ffconcat")
            _write_concat_cut_list(plan, listing)
            out = os.path.join(folder, "joined.mp4")
            rc, err = run_ffmpeg(
                build_concat_reencode_cmd(plan, listing, out), hard_timeout=60)
            self.assertEqual(rc, 0, err[-500:])
            self.assertAlmostEqual(
                probe_media(out).duration, 1.8, delta=0.15)

    def test_run_join_uses_part_file_then_replaces(self):
        with tempfile.TemporaryDirectory(prefix="join_part_") as folder:
            source = os.path.join(folder, "a.mp4")
            output = os.path.join(folder, "out.mp4")
            with open(source, "wb") as f:
                f.write(b"input")
            info = SimpleNamespace(
                format_name="mov,mp4", vcodec="h264", pix_fmt="yuv420p",
                width=320, height=180, fps=25, time_base=1, rotation=0,
                has_audio=False, acodec="")
            clip = JoinClip(source, info, 100.0, 101.0, duration=1.0)
            plan = JoinPlan([clip], [], 320, 180, 25.0, False)
            calls = []

            def fake_ffmpeg(args, **_kwargs):
                part = args[-1]
                calls.append(part)
                with open(part, "wb") as f:
                    f.write(b"joined")
                return 0, ""

            with mock.patch("src.joiner.plan_join", return_value=plan), \
                    mock.patch("src.joiner.run_ffmpeg", fake_ffmpeg), \
                    mock.patch("src.joiner.probe_media",
                               return_value=SimpleNamespace(duration=1.0)), \
                    mock.patch("src.joiner.write_join_report",
                               return_value="report.csv"):
                result = run_join([source], output)

            self.assertTrue(calls[0].endswith(".part.mp4"))
            self.assertTrue(os.path.isfile(output))
            self.assertFalse(os.path.exists(calls[0]))
            self.assertEqual(result["output"], output)

    def test_run_join_refuses_to_overwrite_input(self):
        with tempfile.TemporaryDirectory(prefix="join_input_") as folder:
            source = os.path.join(folder, "same.mp4")
            with open(source, "wb") as f:
                f.write(b"input")
            with self.assertRaisesRegex(RuntimeError, "不能覆盖"):
                run_join([source], source)

    def test_gaps_are_never_filled_with_black(self):
        with tempfile.TemporaryDirectory(prefix="join_gap_smoke_") as folder:
            files = []
            for i, color in enumerate(("red", "blue")):
                path = os.path.join(folder, f"{i}.mp4")
                rc, err = run_ffmpeg([
                    "-f", "lavfi", "-i", f"color=c={color}:s=160x96:r=25:d=1",
                    "-c:v", "libx264", "-threads", "1", path,
                ], hard_timeout=20)
                self.assertEqual(rc, 0, err[-500:])
                files.append(path)

            def make_plan():
                return plan_join(files, clock=lambda path, _: _Anchor(
                    100.0 if path == files[0] else 102.0))

            with mock.patch("src.joiner.plan_join", return_value=make_plan()):
                pending = os.path.join(folder, "pending.mp4")
                run_join(files, pending)
            self.assertAlmostEqual(probe_media(pending).duration, 2.0, delta=0.12)
            self.assertFalse(read_join_gaps(pending)[0]["filled"])

            # 旧参数不再生效：即便传 auto_fill_gaps 也只做无损首尾相接，不补黑。
            with mock.patch("src.joiner.plan_join", return_value=make_plan()):
                filled = os.path.join(folder, "filled.mp4")
                confirm = mock.Mock(side_effect=AssertionError("不应询问补黑"))
                result = run_join(files, filled, auto_fill_gaps=True,
                                  confirm_gap=confirm)
                confirm.assert_not_called()
            self.assertEqual(result["mode"], "copy")
            gap, = read_join_gaps(filled)
            self.assertFalse(gap["filled"])
            self.assertAlmostEqual(probe_media(filled).duration, 2.0, delta=0.12)
            with self.assertRaisesRegex(RuntimeError, "已有同名合并结果"):
                run_join(files, filled)


if __name__ == "__main__":
    unittest.main()
