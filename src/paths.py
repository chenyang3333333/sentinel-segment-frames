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
TOOL_VERSION = "2.0.4"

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
    """按素材组合复用已有目录，新目录以素材文件夹命名。"""
    if not files:
        return root
    parent = Path(root)
    output_base = os.path.realpath(parent)
    signatures = []
    portable = []
    for path in files:
        info = os.stat(path)
        actual = os.path.normcase(os.path.realpath(path))
        signature = (info.st_size, info.st_mtime_ns)
        signatures.append((actual, *signature))
        try:
            relative = os.path.relpath(actual, output_base)
        except ValueError:
            relative = actual
        portable.append((relative, *signature))

    def digest(items):
        payload = json.dumps(sorted(set(items)), ensure_ascii=True)
        return hashlib.sha256(payload.encode("ascii")).hexdigest()

    identity = digest(portable)
    identities = {identity, digest(signatures)}
    if create:
        parent.mkdir(parents=True, exist_ok=True)
    if not parent.is_dir():
        return root
    folders = sorted({os.path.dirname(os.path.abspath(path)) for path in files},
                     key=os.path.normcase)
    try:
        common = os.path.commonpath(folders)
    except ValueError:
        common = ""
    label = Path(common).name or Path(folders[0]).name or Path(files[0]).stem
    marker = ".source-set"
    for folder in parent.iterdir():
        if not folder.is_dir() or folder.is_symlink():
            continue
        try:
            if (folder / marker).read_text(encoding="ascii").strip() in identities:
                return str(folder)
        except (OSError, UnicodeError):
            continue
    # 输出根里已有同编号目录（如 062）时直接并进去，不再生成 062_2。
    source_dirs = {os.path.realpath(folder) for folder in folders}

    def reuse(folder: Path) -> str:
        if create:
            try:
                (folder / marker).write_text(identity, encoding="ascii")
            except OSError:
                pass
        return str(folder)

    def reusable(folder: Path) -> bool:
        """现有目录能不能并进来：不能是素材目录本身，标记为空或属于同一组素材。"""
        if not folder.is_dir() or folder.is_symlink():
            return False
        if os.path.realpath(folder) in source_dirs:
            return False
        try:
            existing = (folder / marker).read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            existing = ""
        return not existing or existing in identities

    if (parent.name == label
            and os.path.realpath(parent) not in source_dirs):
        # 直接选中了套目录本身：它就是这一套的输出位置，不再往下套一层。
        return reuse(parent)
    if reusable(parent / label):
        return reuse(parent / label)
    # 名称带编号时（如 062_2_4路）并入已有的同编号目录（062、062_2 等），
    # 不再生成 062_2_4路_2 或再套一层同名目录。
    leading = re.match(r"(\d+)", label)
    if leading:
        prefix = leading.group(1)
        candidates: list[Path] = []
        try:
            children = list(parent.iterdir())
        except OSError:
            children = []
        for folder in children:
            match = re.match(r"^(\d+)", folder.name)
            if not match or match.group(1) != prefix or folder.name == label:
                continue
            if reusable(folder):
                candidates.append(folder)
        if candidates:
            candidates.sort(key=lambda item: (len(item.name), item.name))
            return reuse(candidates[0])
    if not create:
        return root
    number = 1
    while True:
        folder = parent / (label if number == 1 else f"{label}_{number}")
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
