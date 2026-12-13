"""覆盖新版识别、下载验证和 Windows 替换回退。"""
from __future__ import annotations

import hashlib
import io
import json
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch
from urllib.error import URLError

from src import updater


class UpdateTest(unittest.TestCase):
    @staticmethod
    def _response(value):
        return io.BytesIO(json.dumps(value).encode())

    @staticmethod
    def _asset(data, content_range=None):
        response = io.BytesIO(data)
        response.status = 200 if content_range is None else 206
        response.headers = {} if content_range is None else {"Content-Range": content_range}
        return response

    @unittest.skipUnless(updater.sys.platform == "win32", "需要 Windows 证书验证")
    def test_update_uses_windows_certificate_verification(self):
        from truststore import SSLContext

        with patch.object(updater, "urlopen", return_value=io.BytesIO()) as request:
            updater._open(updater.RELEASES, "application/vnd.github+json").close()
        context = request.call_args.kwargs["context"]
        self.assertIsInstance(context, SSLContext)
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_resume_sends_http_range(self):
        with patch.object(updater, "urlopen", return_value=io.BytesIO()) as request:
            updater._open(updater.RELEASES, "application/octet-stream", offset=51).close()
        self.assertEqual(request.call_args.args[0].get_header("Range"), "bytes=51-")

    def test_untrusted_certificate_stops_update_without_retrying(self):
        error = URLError(ssl.SSLCertVerificationError("unable to get local issuer certificate"))
        with patch.object(updater, "urlopen", side_effect=error) as request:
            with self.assertRaisesRegex(OSError, "无法验证 GitHub 的 HTTPS 证书"):
                updater._open(updater.RELEASES, "application/vnd.github+json")
        request.assert_called_once()

    @patch.object(updater, "TOOL_VERSION", "2.0.0")
    def test_latest_keeps_notes_and_requires_digest(self):
        asset = {"name": "SentinelSegmentFrames-2.1.0.exe", "size": 3, "id": 8,
                 "digest": "sha256:" + "a" * 64, "state": "uploaded"}
        release = {"tag_name": "v2.1.0", "body": "新版说明", "assets": [asset]}
        with patch.object(updater, "_open", side_effect=[self._response(release),
                                                        self._response([])]):
            self.assertEqual(updater.check_update().notes, "### 本次更新 · 2.1.0\n\n1. 新版说明")
        asset["digest"] = None
        with patch.object(updater, "_open", return_value=self._response(release)):
            with self.assertRaisesRegex(RuntimeError, "可校验"):
                updater.check_update()
        release["prerelease"] = True
        with patch.object(updater, "_open", return_value=self._response(release)):
            self.assertIsNone(updater.check_update())

    def test_history_is_sorted_by_version_and_only_lists_formal_updates(self):
        latest = {"tag_name": "v1.0.11", "body": "\ufeff## 本次更新\r\n- 修复跳时\r\n4、切套恢复\r\n\r\nSHA256 校验值"}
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
        self.assertEqual(notes, "### 本次更新 · 1.0.11\n\n1. 修复跳时\n2. 切套恢复"
                                "\n\n### 版本 1.0.10\n\n此版本未填写更新说明。"
                                "\n\n### 版本 1.0.9\n\n1. 旧更新")

    def test_history_failure_retains_latest_notes_and_reports_incomplete(self):
        latest = {"tag_name": "v1.0.11", "body": "最新"}
        with patch.object(updater, "_open", side_effect=OSError):
            notes = updater._release_notes(latest, (1, 0, 8))
        self.assertIn("本次更新 · 1.0.11\n\n1. 最新", notes)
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
                responses = [self._response({"browser_download_url": url}), self._asset(received)]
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

    def test_download_resumes_after_disconnect_or_restarts_on_full_response(self):
        data = b"new"
        url = ("https://github.com/chenyang3333333/sentinel-segment-frames"
               "/releases/download/v2.1.0/SentinelSegmentFrames-2.1.0.exe")
        update = updater.Update("2.1.0", "", len(data), hashlib.sha256(data).hexdigest(), 8)
        for content_range in ("bytes 1-2/3", None):
            with self.subTest(content_range=content_range), tempfile.TemporaryDirectory() as root:
                target = Path(root, "app.exe")
                target.write_bytes(b"old")
                interrupted = self._asset(b"")
                interrupted.read = Mock(side_effect=[b"n", TimeoutError()])
                rest = self._asset(data[1:] if content_range else data, content_range)
                responses = [self._response({"browser_download_url": url}), interrupted, rest]
                with patch.object(updater, "_open", side_effect=responses) as opened, \
                        patch.object(updater.time, "sleep"):
                    stage = updater.download_update(update, target, lambda *_: None)
                self.assertEqual(opened.call_args_list[1:], [
                    call(url, "application/octet-stream", offset=0),
                    call(url, "application/octet-stream", offset=1),
                ])
                self.assertEqual((stage / "candidate.exe").read_bytes(), data)
                self.assertEqual(target.read_bytes(), b"old")

    def test_incorrect_range_aborts_without_appending(self):
        update = updater.Update("2.1.0", "", 3, "a" * 64, 8)
        with tempfile.TemporaryDirectory() as root:
            target = Path(root, "candidate.exe")
            responses = [self._asset(b"n"), self._asset(b"ew", "bytes 0-1/3")]
            with patch.object(updater, "_open", side_effect=responses), \
                    patch.object(updater.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, "下载范围与已下载内容不一致"):
                    updater._download_asset(updater.RELEASES, update, target, lambda *_: None)
            self.assertEqual(target.read_bytes(), b"n")

    @patch.object(updater, "TOOL_VERSION", "2.0.0")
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
