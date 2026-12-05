"""路径锚点与运行授权守卫。

APP_DIR 在源码模式指向项目根目录，在 PyInstaller 打包后指向 exe 所在目录，
因此 config / output / logs 始终落在程序自己的目录里，不会散落到桌面或盘符根。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

APP_NAME = "哨兵分段抽帧"
TOOL_VERSION = "1.0.48"

_ALLOWED: set[str] = set()


def app_dir() -> str:
    """程序锚点目录：打包后是 exe 所在目录，源码模式是项目根目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resource_dir() -> str:
    """只读资源目录：打包后是 _MEIPASS（onedir 下为 _internal），源码模式同项目根。"""
    return getattr(sys, "_MEIPASS", None) or app_dir()


def _ensure(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def config_dir() -> str:
    return _ensure(os.path.join(app_dir(), "config"))


def cache_dir() -> str:
    """可再生成的缓存目录，不混入任务配置。"""
    return _ensure(os.path.join(app_dir(), "cache"))


def logs_dir() -> str:
    return _ensure(os.path.join(app_dir(), "logs"))


def output_root() -> str:
    return _ensure(os.path.join(app_dir(), "output"))


def source_set_dir(root: str, files: list[str], *, create: bool = False) -> str:
    """按素材组合找到对应的「第几套」目录，必要时分配新目录。"""
    if not files:
        return root
    signatures = []
    for path in files:
        info = os.stat(path)
        signatures.append((os.path.normcase(os.path.realpath(path)),
                           info.st_size, info.st_mtime_ns))
    payload = json.dumps(sorted(set(signatures)), ensure_ascii=True)
    identity = hashlib.sha256(payload.encode("ascii")).hexdigest()
    parent = Path(root)
    if create:
        parent.mkdir(parents=True, exist_ok=True)
    if not parent.is_dir():
        return root
    marker = ".source-set"
    for folder in parent.iterdir():
        if not re.fullmatch(r"第[一二三四五六七八九十0-9]+套", folder.name):
            continue
        try:
            if (folder / marker).read_text(encoding="ascii").strip() == identity:
                return str(folder)
        except (OSError, UnicodeError):
            continue
    if not create:
        return root
    number = 1
    while True:
        label = "一二三四五六七八九十"[number - 1] if number <= 10 else str(number)
        folder = parent / f"第{label}套"
        try:
            folder.mkdir()
        except FileExistsError:
            number += 1
            continue
        (folder / marker).write_text(identity, encoding="ascii")
        return str(folder)


def allow_run(name: str) -> bool:
    """授权入口守卫。接入局域网控制台前恒为 True，接入时只替换本函数体。"""
    _ALLOWED.add(name)
    return True


def long_path(path: str) -> str:
    """超长路径加 \\\\?\\ 前缀，避免 Windows 260 字符限制。"""
    p = os.path.abspath(path)
    if len(p) >= 240 and not p.startswith("\\\\?\\"):
        return "\\\\?\\" + p
    return p
