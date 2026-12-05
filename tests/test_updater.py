"""覆盖新版识别、下载验证和 Windows 替换回退。"""
from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import updater


class UpdateTest(unittest.TestCase):
    @staticmethod
    def _response(value):
        return io.BytesIO(json.dumps(value).encode())

    def test_latest_keeps_notes_and_requires_digest(self):
        asset = {"name": "SentinelSegmentFrames-2.1.0.exe", "size": 3, "id": 8,
                 "digest": "sha256:" + "a" * 64, "state": "uploaded"}
        release = {"tag_name": "v2.1.0", "body": "新版说明", "assets": [asset]}
        with patch.object(updater, "TOOL_VERSION", "2.0.0"), \
                patch.object(updater, "_open", side_effect=[self._response(release),
                                                            self._response([])]):
            self.assertEqual(updater.check_update().notes, "版本 2.1.0\n新版说明")
        asset["digest"] = None
        with patch.object(updater, "_open", return_value=self._response(release)):
            with self.assertRaisesRegex(RuntimeError, "可校验"):
                updater.check_update()
        release["prerelease"] = True
        with patch.object(updater, "_open", return_value=self._response(release)):
            self.assertIsNone(updater.check_update())

    def test_history_is_sorted_by_version_and_only_lists_formal_updates(self):
        latest = {"tag_name": "v1.0.11", "body": "最新"}
        first = [
            {"tag_name": "v1.0.9", "body": "旧更新"},
            {"tag_name": "v1.0.10", "body": ""},
            {"tag_name": "v1.0.8", "body": "客户端已安装"},
            {"tag_name": "v1.0.99", "body": "超出最新版"},
            {"tag_name": "v1.0.10-rc.1", "body": "候选版本", "prerelease": True},
        ] + [{"tag_name": "v1.0.1"}] * 25
        second = [{"tag_name": "v1.0.9", "body": "重复"},
                  {"tag_name": "v1.0.10", "draft": True, "body": "草稿"}]
        with patch.object(updater, "_open", side_effect=[self._response(first), self._response(second)]) as request:
            notes = updater._release_notes(latest, (1, 0, 8))
        self.assertEqual(request.call_count, 2)
        self.assertEqual(notes, "版本 1.0.11\n最新\n\n版本 1.0.10\n此版本未填写更新说明。\n\n版本 1.0.9\n旧更新")

    def test_history_failure_retains_latest_notes_and_reports_incomplete(self):
        latest = {"tag_name": "v1.0.11", "body": "最新"}
        with patch.object(updater, "_open", side_effect=OSError):
            notes = updater._release_notes(latest, (1, 0, 8))
        self.assertIn("版本 1.0.11\n最新", notes)
        self.assertIn("部分历史更新说明暂未获取", notes)

    def test_download_verifies_size_and_sha256_before_staging(self):
        data = b"new"
        url = ("https://github.com/chenyang3333333/sentinel-segment-frames"
               "/releases/download/v2.1.0/SentinelSegmentFrames-2.1.0.exe")
        update = updater.Update("2.1.0", "说明", 3, hashlib.sha256(data).hexdigest(), 8)
        with tempfile.TemporaryDirectory() as root:
            target = Path(root, "app.exe")
            target.write_bytes(b"old")
            for received in (data, b"bad"):
                responses = [self._response({"browser_download_url": url}), io.BytesIO(received)]
                with patch.object(updater, "_open", side_effect=responses):
                    if received == data:
                        stage = updater.download_update(update, target, lambda *_: None)
                        self.assertEqual((stage / "candidate.exe").read_bytes(), data)
                        self.assertEqual((stage / "updater.exe").read_bytes(), b"old")
                    else:
                        with self.assertRaisesRegex(RuntimeError, "SHA256"):
                            updater.download_update(update, target, lambda *_: None)
            self.assertEqual(list(Path(root).glob(updater.STAGE_PREFIX + "*")), [stage])
            self.assertEqual(target.read_bytes(), b"old")

    def test_install_keeps_previous_or_restores_it_when_startup_fails(self):
        for healthy in (True, False):
            with self.subTest(healthy=healthy), tempfile.TemporaryDirectory() as root:
                target = Path(root, "app.exe")
                target.write_bytes(b"old")
                stage = Path(root, updater.STAGE_PREFIX + "test")
                stage.mkdir()
                (stage / "candidate.exe").write_bytes(b"new")

                class Trial:
                    @staticmethod
                    def poll():
                        return None if healthy else 1

                def spawn(_path, *args):
                    if args[0] == "--update-startup" and healthy:
                        Path(args[1]).touch()
                    return Trial()

                with patch.object(updater.sys, "executable", str(stage / "updater.exe")), \
                        patch.object(updater, "_wait_for_exit") as wait, \
                        patch.object(updater, "_spawn", side_effect=spawn) as launch:
                    result = updater.install_update(
                        target, hashlib.sha256(b"new").hexdigest(), "2.1.0", 123)
                wait.assert_called_once_with(123)
                self.assertEqual(result, 0 if healthy else 1)
                self.assertEqual(target.read_bytes(), b"new" if healthy else b"old")
                if healthy:
                    self.assertEqual((stage / "previous.exe").read_bytes(), b"old")
                else:
                    launch.assert_called_with(target, "--update-failed")
