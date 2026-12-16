"""手动保存任务和输入队列。每套使用自己的记录目录，主文件损坏时读取同套备份。"""
from __future__ import annotations

import json
import os
import shutil
import time

from .paths import config_dir

_NAME = "tasks_snapshot.json"
_BAK = "tasks_snapshot.bak"
_VERSION = 2
TIMELINE_AXIS = "master_pts_v1"


def _path(bak: bool = False, *, batch_dir: str = "") -> str:
    if batch_dir:
        return os.path.join(batch_dir, "_记录", "任务快照.bak" if bak else "任务快照.json")
    return os.path.join(config_dir(), _BAK if bak else _NAME)


def _snapshot_paths(data: dict, convert) -> dict:
    """转换快照里供恢复、定位和输出核对使用的路径字段。"""
    result = dict(data)
    if isinstance(data.get("files"), list):
        result["files"] = [convert(path) for path in data["files"]]
    for key in ("active_file", "master_file", "session_folder"):
        if key in data:
            result[key] = convert(data[key])
    if isinstance(data.get("jobs"), list):
        jobs = []
        for job in data["jobs"]:
            if isinstance(job, dict):
                job = dict(job)
                if "master" in job:
                    job["master"] = convert(job["master"])
                selection = job.get("master_selection")
                if isinstance(selection, dict) and "source" in selection:
                    job["master_selection"] = {**selection, "source": convert(selection["source"])}
                refs = job.get("output_refs")
                if isinstance(refs, list):
                    job["output_refs"] = [[convert(ref[0]), *ref[1:]]
                                          for ref in refs if isinstance(ref, (list, tuple)) and len(ref) == 3]
            jobs.append(job)
        result["jobs"] = jobs
    return result


def _encode_snapshot_paths(data: dict, snapshot: str) -> dict:
    base = os.path.dirname(os.path.abspath(snapshot))

    def relative(path):
        if not isinstance(path, str) or not path:
            return path
        try:
            return os.path.relpath(path, base)
        except ValueError:
            # Windows 不同卷之间没有相对路径，单独记录卷和卷内相对位置。
            volume, tail = os.path.splitdrive(os.path.abspath(path))
            return {"volume": volume, "path": tail.lstrip("\\/")}

    result = _snapshot_paths(data, relative)
    for key in ("scan_records", "clock_errors"):
        if isinstance(data.get(key), dict):
            result[key] = [[relative(path), record] for path, record in data[key].items()]
    return result


def resolve_snapshot_paths(data: dict, snapshot: str | os.PathLike) -> dict:
    """按快照所在目录还原素材路径；旧快照的绝对路径直接沿用。"""
    if data.get("version") != _VERSION:
        return data
    base = os.path.dirname(os.path.abspath(snapshot))

    def absolute(path):
        if isinstance(path, dict):
            volume, relative = path.get("volume"), path.get("path")
            if (isinstance(volume, str) and volume
                    and os.path.splitdrive(volume) == (volume, "")
                    and isinstance(relative, str) and not os.path.splitdrive(relative)[0]
                    and not os.path.isabs(relative) and not relative.startswith(("\\", "/"))):
                return os.path.normpath(volume + os.sep + relative)
            return ""
        return os.path.abspath(os.path.join(base, path)) if isinstance(path, str) and path else path

    result = _snapshot_paths(data, absolute)
    for key in ("scan_records", "clock_errors"):
        if isinstance(data.get(key), list):
            records = {}
            for entry in data[key]:
                if isinstance(entry, list) and len(entry) == 2:
                    path = absolute(entry[0])
                    if isinstance(path, str) and path:
                        records[path] = entry[1]
            result[key] = records
    return result


def _current_rev(batch_dir: str = "") -> int:
    """当前快照修订号；没有快照或旧快照按 0 起算。"""
    try:
        with open(_path(batch_dir=batch_dir), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return 0
    if not isinstance(data, dict):
        return 0
    try:
        return max(0, int(data.get("rev") or 0))
    except (TypeError, ValueError):
        return 0


def save_session_snapshot(jobs: list[dict], marks: dict,
                          files: list[str], clean: bool = False,
                          manual: bool = False,
                          context: dict | None = None, *,
                          batch_dir: str = "",
                          expected_rev: int | None = None) -> tuple[bool, str]:
    """原子写入任务快照。jobs/marks/files 由主窗口整理好传入。

    clean=True 表示正常退出：下次启动不再恢复（任务列表从空开始）；
    False 表示会话仍在进行（编辑中/开跑前）：异常退出后启动会恢复。
    expected_rev 用于“读-改-写”场景：快照在此期间被别的操作改过时返回失败，
    调用方可以重读后合并，避免后台扫描把切套刚保存的任务覆盖掉。
    返回 (成功?, 失败原因)；失败时主文件保持上一次的完整内容，不受影响。
    """
    current_rev = _current_rev(batch_dir)
    if expected_rev is not None and current_rev != expected_rev:
        return False, "快照已被其他操作更新，请重试"
    data = {
        "version": _VERSION,
        "rev": current_rev + 1,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "clean": bool(clean),
        "manual": bool(manual),
        "timeline_axis": TIMELINE_AXIS,
        "jobs": jobs,
        "marks": marks,
        "files": files,
    }
    if isinstance(context, dict):
        data.update(context)
    path = _path(batch_dir=batch_dir)
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_encode_snapshot_paths(data, path), f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        # 新快照落定后同步一份到 .bak：主文件下次写坏时兜底
        # （尽力而为，失败不影响主流程；坏在这一步时 .bak 还是上一版，也安全）
        try:
            shutil.copy2(path, _path(bak=True, batch_dir=batch_dir))
        except OSError:
            pass
        return True, ""
    except OSError as exc:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False, str(exc)


def load_session_snapshot(*, batch_dir: str = "") -> dict | None:
    """读快照：主文件坏了退 .bak，版本不认也当没有。读不到返回 None。"""
    for path in (_path(batch_dir=batch_dir), _path(bak=True, batch_dir=batch_dir)):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            continue                     # 半个文件/坏 JSON → 试下一份
        if isinstance(data, dict) and data.get("version") in (1, _VERSION):
            return resolve_snapshot_paths(data, path)
    return None


def _scan_path(folder: str) -> str:
    return os.path.join(folder, "_记录", "扫描记录.json")


def save_scan_records(folder: str, data: dict) -> None:
    """只写扫描结果，避免自动提交未保存的任务和标记。"""
    if not folder or not data.get("scan_records"):
        return
    path = _scan_path(folder)
    payload = {k: data[k] for k in ("files", "scan_records", "clock_errors") if k in data}
    payload["version"] = _VERSION
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as stream:
        json.dump(_encode_snapshot_paths(payload, path), stream, ensure_ascii=False)
    os.replace(path + ".tmp", path)


def with_scan_records(folder: str, snapshot: dict | None) -> dict | None:
    """手动快照含完整扫描状态，仅叠加之后完成的同套扫描。"""
    if not folder:
        return snapshot
    path = _scan_path(folder)
    try:
        task = _path(batch_dir=folder)
        if snapshot and os.path.isfile(task) and os.stat(task).st_mtime_ns > os.stat(path).st_mtime_ns:
            return snapshot
        with open(path, encoding="utf-8") as stream:
            raw = json.load(stream)
        if not isinstance(raw, dict) or raw.get("version") != _VERSION:
            return snapshot
        scan = resolve_snapshot_paths(raw, path)
        files = scan.get("files")
        if not isinstance(files, list) or not files or not all(isinstance(p, str) for p in files):
            return snapshot
        result = dict(snapshot or {"files": files, "jobs": [], "marks": {"in": None, "out": None}})
        for key in ("scan_records", "clock_errors"):
            if isinstance(scan.get(key), dict):
                result[key] = {**(result.get(key) or {}), **{
                    p: v for p, v in scan[key].items() if p in result["files"] and p in files
                    and isinstance(v, dict if key == "scan_records" else list)}}
        return result if result.get("scan_records") else snapshot
    except (OSError, ValueError, KeyError, TypeError):
        return snapshot


def has_batch_snapshot(batch_dir: str) -> bool:
    """用于界面提示。点击恢复时仍由读取逻辑验证快照。"""
    return bool(batch_dir) and (
        os.path.isfile(_scan_path(batch_dir))
        or os.path.isfile(_path(batch_dir=batch_dir))
        or os.path.isfile(_path(bak=True, batch_dir=batch_dir)))


def marks_are_compatible(data: dict | None) -> bool:
    """旧版快照的首尾标记是 OSD 横轴秒数，不能直接用于主镜头 PTS 轴。"""
    return bool(data and data.get("timeline_axis") == TIMELINE_AXIS)


def discard_session_snapshot() -> tuple[bool, str]:
    """退出时选择不保存：写入空快照，让下次启动不再恢复本次任务。"""
    return save_session_snapshot(
        [], {"in": None, "out": None}, [], clean=True, manual=False,
        context={
            "active_file": "",
            "active_tab": 0,
            "selected_job_no": None,
            "selected_segment": None,
            "scan_records": {},
            "clock_errors": {},
        })


def forget_session_copies(folder: str, files: list[str]) -> str:
    """分别核对启动快照和备份，避免误删另一套的恢复记录。"""
    def key(path):
        return os.path.normcase(os.path.abspath(path)) if isinstance(path, str) and path else ""

    wanted = {key(p) for p in files}
    for bak in (True, False):
        path = _path(bak)
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                continue
            data = resolve_snapshot_paths(raw, path)
            saved = key(data.get("session_folder"))
            if saved:
                matches = saved == key(folder)
            else:
                root = key(data.get("output_root"))
                matches = (wanted and "" not in wanted
                           and (not root or root == key(os.path.dirname(folder)))
                           and wanted == {key(p) for p in (data.get("files") or [])})
            if matches:
                os.remove(path)
        except (FileNotFoundError, ValueError):
            continue
        except OSError as exc:
            return str(exc)
    return ""


def delete_session_snapshot(*, batch_dir: str = "") -> tuple[bool, str]:
    """删除某个套（或当前会话）的任务快照记录，保留素材和输出。"""
    removed = False
    paths = [_path(bak, batch_dir=batch_dir) for bak in (False, True)]
    if batch_dir:
        paths.append(_scan_path(batch_dir))
    for path in paths:
        try:
            if os.path.isfile(path):
                os.remove(path)
                removed = True
        except OSError as exc:
            return False, str(exc)
    return removed, ""
