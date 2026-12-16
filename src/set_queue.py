"""跨套排队任务的落盘：程序退出/更新后还能恢复未跑的扫描和输出。"""
from __future__ import annotations

import json
import os
import time

from . import session_backup

_NAME = "set_queue.json"
_VERSION = 1


def _path() -> str:
    return os.path.join(session_backup.config_dir(), _NAME)


def save_queue(items) -> tuple[bool, str]:
    path = _path()
    if not items:
        try:
            if os.path.isfile(path):
                os.remove(path)
            return True, ""
        except OSError as exc:
            return False, str(exc)
    data = {"version": _VERSION, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "items": list(items)}
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return True, ""
    except (OSError, TypeError, ValueError) as exc:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False, str(exc)


def load_queue() -> list[dict]:
    try:
        with open(_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict) or data.get("version") != _VERSION:
        return []
    items = data.get("items")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def clear_queue() -> None:
    try:
        if os.path.isfile(_path()):
            os.remove(_path())
    except OSError:
        pass


def load_merge_session() -> dict:
    """合成页全部输入独立于待执行队列，任务出队后仍可恢复。"""
    path = os.path.join(session_backup.config_dir(), "merge_session.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("tasks"), list):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_merge_session(data: dict) -> tuple[bool, str]:
    path = os.path.join(session_backup.config_dir(), "merge_session.json")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(path + ".tmp", path)
        return True, ""
    except (OSError, TypeError, ValueError) as exc:
        return False, str(exc)
