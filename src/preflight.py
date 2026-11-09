"""开工前的写入自检：目录能建、能写、能删，不行就当场报中文原因，别跑一半才炸。"""
from __future__ import annotations

import os
import shutil

PROBE_NAME = ".write_probe.tmp"


class PreflightError(RuntimeError):
    """输出目录不可用（权限、只读盘、路径被占）。"""


def check_writable(path: str, label: str = "输出目录") -> str:
    """建目录 → 写 1KB 探针 → 删掉。失败抛 PreflightError。"""
    if not path:
        raise PreflightError(f"{label}为空")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise PreflightError(
            f"{label}无法创建：{path}（{exc.strerror or exc}）") from exc
    probe = os.path.join(path, PROBE_NAME)
    try:
        with open(probe, "wb") as f:
            f.write(b"\0" * 1024)
        os.remove(probe)
    except OSError as exc:
        raise PreflightError(
            f"{label}不可写：{path}（{exc.strerror or exc}）") from exc
    return path


def free_gb(path: str) -> float:
    """所在卷剩余空间（GB）；取不到返回 -1。"""
    try:
        target = path
        while target and not os.path.exists(target):
            parent = os.path.dirname(target)
            if parent == target:
                break
            target = parent
        return shutil.disk_usage(target or ".").free / 1e9
    except OSError:
        return -1.0
