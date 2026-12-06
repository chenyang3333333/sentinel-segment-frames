"""通过 GitHub 正式发行包更新 Windows 单文件版。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .paths import TOOL_VERSION

RELEASES = "https://api.github.com/repos/chenyang3333333/sentinel-segment-frames/releases"
STAGE_PREFIX = ".sentinel-update-"
MAX_SIZE = 1024 ** 3
DOWNLOAD_RETRY_DELAYS = (1, 2, 4)


@dataclass(frozen=True)
class Update:
    version: str
    notes: str
    size: int
    digest: str
    asset_id: int


def _version(text: str) -> tuple[int, ...]:
    if not re.fullmatch(r"v?\d{1,6}\.\d{1,6}\.\d{1,6}", text):
        return ()
    return tuple(map(int, text.removeprefix("v").split(".")))


def can_install() -> bool:
    return (sys.platform == "win32" and getattr(sys, "frozen", False)
            and Path(sys._MEIPASS).resolve().parent != Path(sys.executable).resolve().parent)


def _open(url: str, accept: str, *, offset: int = 0):
    request = Request(url, headers={"Accept": accept, "User-Agent": "SentinelSegmentFrames"})
    if offset:
        request.add_header("Range", f"bytes={offset}-")
    context = None
    if sys.platform == "win32":
        # 交给 Windows 构建并验证证书链，可获取服务器未附带的中间证书。
        from truststore import SSLContext

        context = SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        return urlopen(request, timeout=20, context=context)
    except URLError as exc:
        if isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise OSError("无法验证 GitHub 的 HTTPS 证书。请检查这台电脑的日期、时间和 Windows 受信任证书。") from exc
        raise


def _numbered_changes(body: str) -> str:
    """优先采用发行正文里的条目，兼容只写普通文字的旧版说明。"""
    items: list[str] = []
    paragraphs: list[str] = []
    for raw in body.lstrip("\ufeff").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or re.fullmatch(r"[-*_]{3,}", line):
            continue
        item = re.match(r"^(?:[-*+]\s+|\d+[.、)）]\s*)(.+)$", line)
        if item:
            items.append(item[1].strip())
        elif items and raw[:1].isspace():
            items[-1] += " " + line
        else:
            paragraphs.append(line)
    changes = items or paragraphs
    return ("\n".join(f"{index}. {change}" for index, change in enumerate(changes, 1))
            if changes else "此版本未填写更新说明。")


def _release_notes(latest: dict, current: tuple[int, ...]) -> str:
    newest = _version(latest["tag_name"])
    releases = {newest: latest}
    incomplete = False
    # 同一系列的相邻补丁版之间没有可显示的版本，省去发行列表请求。
    if newest[:2] != current[:2] or newest[-1] != current[-1] + 1:
        page = 1
        while True:
            try:
                with _open(f"{RELEASES}?per_page=30&page={page}",
                           "application/vnd.github+json") as response:
                    entries = json.loads(response.read(8 * 1024 * 1024))
                if not isinstance(entries, list):
                    raise ValueError("发行列表格式不正确")
                for entry in entries:
                    number = _version(entry["tag_name"])
                    if current < number <= newest and not (entry.get("draft") or entry.get("prerelease")):
                        releases.setdefault(number, entry)
            except (OSError, ValueError, KeyError, TypeError):
                incomplete = True
                break
            if len(entries) < 30:
                break
            page += 1
    sections = []
    for number in sorted(releases, reverse=True):
        entry = releases[number]
        title = ".".join(map(str, number))
        body = entry.get("body")
        heading = f"本次更新 · {title}" if number == newest else f"版本 {title}"
        sections.append(f"### {heading}\n\n{_numbered_changes(body if isinstance(body, str) else '')}")
    if incomplete:
        sections.append("部分历史更新说明暂未获取，稍后可重新检查。")
    return "\n\n".join(sections)


def check_update() -> Update | None:
    with _open(RELEASES + "/latest", "application/vnd.github+json") as response:
        release = json.loads(response.read(2 * 1024 * 1024))
    tag = release["tag_name"]
    current = _version(TOOL_VERSION)
    if release.get("draft") or release.get("prerelease") or _version(tag) <= current:
        return None
    version = tag.removeprefix("v")
    name = f"SentinelSegmentFrames-{version}.exe"
    for asset in release.get("assets", []):
        digest = re.fullmatch(r"sha256:([a-fA-F0-9]{64})", asset.get("digest") or "")
        size = asset.get("size", 0)
        asset_id = asset.get("id", 0)
        if (asset.get("name") == name and asset.get("state") == "uploaded" and digest
                and isinstance(size, int) and 0 < size <= MAX_SIZE
                and isinstance(asset_id, int) and asset_id > 0):
            return Update(version, _release_notes(release, current),
                          size, digest[1].lower(), asset_id)
    raise RuntimeError("新版发行包缺少可校验的单文件 EXE。")


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _download_asset(url: str, update: Update, candidate: Path, progress) -> None:
    with candidate.open("xb") as out:
        for delay in (*DOWNLOAD_RETRY_DELAYS, None):
            offset = out.tell()
            try:
                with _open(url, "application/octet-stream", offset=offset) as stream:
                    end = update.size
                    if stream.status == 200:
                        # 服务器忽略 Range 时，完整响应必须从文件开头写入。
                        if offset:
                            out.seek(0)
                            out.truncate()
                    elif stream.status == 206 and offset:
                        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)",
                                             stream.headers.get("Content-Range", ""))
                        if not match:
                            raise RuntimeError("发行附件返回了无效的下载范围。")
                        start, last, size = map(int, match.groups())
                        if start != offset or size != update.size or not start <= last < size:
                            raise RuntimeError("发行附件返回的下载范围与已下载内容不一致。")
                        end = last + 1
                    else:
                        raise RuntimeError("发行附件返回了意外的 HTTP 状态。")
                    while chunk := stream.read(1024 * 1024):
                        count = out.tell() + len(chunk)
                        if count > end:
                            raise RuntimeError("下载数据超出了发行附件的预期范围。")
                        out.write(chunk)
                        progress(count, update.size)
                if out.tell() == update.size:
                    return
                raise ConnectionError("发行附件尚未下载完整。")
            except (URLError, ConnectionError, TimeoutError, IncompleteRead) as exc:
                if isinstance(exc, HTTPError):
                    exc.close()
                    if exc.code not in {408, 500, 502, 503, 504}:
                        raise
                if delay is None:
                    raise OSError("更新下载未完成，重试后仍未能取回完整文件。请稍后重试。") from exc
                time.sleep(delay)


def download_update(update: Update, target: Path, progress) -> Path:
    stage = Path(tempfile.mkdtemp(prefix=STAGE_PREFIX, dir=target.parent))
    candidate = stage / "candidate.exe"
    helper = stage / "updater.exe"
    try:
        url = f"{RELEASES}/assets/{update.asset_id}"
        # 公开资产使用 API 返回的正式下载地址，兼容 API 对未登录客户端返回元数据。
        with _open(url, "application/vnd.github+json") as response:
            asset = json.loads(response.read(256 * 1024))
        expected_url = ("https://github.com/chenyang3333333/sentinel-segment-frames"
                        f"/releases/download/v{update.version}/SentinelSegmentFrames-{update.version}.exe")
        if asset.get("browser_download_url") != expected_url:
            raise RuntimeError("发行附件地址和版本不一致。")
        _download_asset(expected_url, update, candidate, progress)
        if candidate.stat().st_size != update.size or _sha256(candidate) != update.digest:
            raise RuntimeError("下载文件的大小或 SHA256 校验失败。")
        shutil.copyfile(target, helper)
        return stage
    except Exception:
        candidate.unlink(missing_ok=True)
        helper.unlink(missing_ok=True)
        stage.rmdir()
        raise


def _spawn(exe: Path, *args: str) -> subprocess.Popen:
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    return subprocess.Popen([str(exe), *args], cwd=exe.parent, env=env,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def start_install(stage: Path, target: Path, update: Update) -> None:
    _spawn(stage / "updater.exe", "--install-update", str(target), update.digest,
           update.version, str(os.getpid()))


def _wait_for_exit(pid: int) -> None:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    process = kernel.OpenProcess(0x00100000, False, pid)
    if not process:
        if ctypes.get_last_error() == 87:  # 原窗口进程已经退出
            return
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.WaitForSingleObject(process, 60_000) != 0:
            raise RuntimeError("等待原程序退出超时。")
    finally:
        kernel.CloseHandle(process)


def _retry_replace(source: Path, target: Path) -> None:
    deadline = time.monotonic() + 60
    while True:
        try:
            source.replace(target)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)


def _stop_trial(process: subprocess.Popen) -> None:
    if process.poll() is None:
        taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                       capture_output=True, timeout=10,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        process.wait(timeout=10)


def install_update(target: Path, digest: str, version: str, old_pid: int) -> int:
    """由暂存目录中的旧版副本执行，待原程序退出后换包。"""
    helper = Path(sys.executable).resolve()
    stage = helper.parent
    target = target.resolve()
    if (helper.name != "updater.exe" or not stage.name.startswith(STAGE_PREFIX)
            or target.parent != stage.parent or target.suffix.lower() != ".exe"
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or _version(version) <= _version(TOOL_VERSION) or old_pid <= 0):
        return 1
    candidate = stage / "candidate.exe"
    backup = stage / "previous.exe"
    ready = stage / "ready"
    changed = False
    trial = None
    try:
        _wait_for_exit(old_pid)
        if _sha256(candidate) != digest:
            raise RuntimeError("安装前校验失败。")
        _retry_replace(target, backup)
        changed = True
        candidate.replace(target)
        trial = _spawn(target, "--update-startup", str(ready), version)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and trial.poll() is None:
            if ready.is_file():
                # 新版已显示主窗口，可保留此备份用于手工回退。
                return 0
            time.sleep(0.25)
        raise RuntimeError("新版未确认主窗口启动。")
    except Exception as exc:
        (stage / "error.txt").write_text(str(exc), encoding="utf-8")
        try:
            if trial is not None:
                _stop_trial(trial)
        finally:
            if changed:
                _retry_replace(backup, target)
        if target.is_file():
            _spawn(target, "--update-failed")
        return 1


def mark_started(path: Path, version: str) -> bool:
    exe = Path(sys.executable).resolve()
    path = path.resolve()
    if (version == TOOL_VERSION and path.name == "ready"
            and path.parent.name.startswith(STAGE_PREFIX)
            and path.parent.parent == exe.parent):
        path.touch(exist_ok=False)
        return True
    return False
