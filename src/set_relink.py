"""素材套重新定位：旧快照里的文件不存在时，按文件名匹配新位置并改写路径。

只在“切换套/恢复任务”时使用，不碰输出目录里的成品。
"""
from __future__ import annotations

import os

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".ts", ".m2ts", ".mts",
              ".dav", ".flv", ".wmv", ".mpg", ".mpeg", ".m4v"}


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def missing_files(files) -> list[str]:
    return [path for path in (files or [])
            if isinstance(path, str) and path and not os.path.isfile(path)]


def _candidates(folder: str) -> dict[str, list[str]]:
    """按文件名和去扩展名索引候选视频；浅层目录优先。"""
    by_name: dict[str, list[tuple[int, str]]] = {}
    root = os.path.abspath(folder)
    for current, dirs, names in os.walk(root):
        depth = current[len(root):].count(os.sep)
        # 输出记录目录里是清单/图片，不参与素材匹配。
        dirs[:] = [d for d in dirs if d not in ("_记录", "_待调整")]
        for name in names:
            stem, ext = os.path.splitext(name)
            if ext.lower() not in VIDEO_EXTS:
                continue
            path = os.path.join(current, name)
            by_name.setdefault(name.casefold(), []).append((depth, path))
            by_name.setdefault(stem.casefold(), []).append((depth, path))
    result: dict[str, list[str]] = {}
    for key, items in by_name.items():
        items.sort()
        result[key] = [path for _depth, path in items]
    return result


def match_missing(missing, folder: str) -> tuple[dict[str, str], list[str]]:
    """返回 ({旧路径: 新路径}, 未匹配旧路径)。

    先按完整文件名匹配，再按去扩展名匹配；同名有多个候选时视为歧义不猜。
    """
    candidates = _candidates(folder)
    mapping: dict[str, str] = {}
    unmatched: list[str] = []
    for old in missing:
        name = os.path.basename(old).casefold()
        stem = os.path.splitext(name)[0]
        options = candidates.get(name) or candidates.get(stem) or []
        unique = list(dict.fromkeys(options))
        if len(unique) == 1:
            mapping[old] = unique[0]
        else:
            unmatched.append(old)
    return mapping, unmatched


def _convert(value, mapping: dict[str, str]):
    if not isinstance(value, str) or not value:
        return value
    return mapping.get(_norm(value), value)


def apply_file_map(data: dict, mapping: dict[str, str]) -> dict:
    """把快照里的素材路径替换成新位置，jobs/活动文件/扫描记录一起改。"""
    if not mapping:
        return data
    keyed = {_norm(old): new for old, new in mapping.items()}
    result = dict(data)
    files = data.get("files")
    if isinstance(files, list):
        result["files"] = [_convert(path, keyed) for path in files]
    for key in ("active_file", "master_file"):
        if key in result:
            result[key] = _convert(result[key], keyed)
    jobs = []
    for job in data.get("jobs") or []:
        if not isinstance(job, dict):
            jobs.append(job)
            continue
        job = dict(job)
        if "master" in job:
            job["master"] = _convert(job["master"], keyed)
        selection = job.get("master_selection")
        if isinstance(selection, dict) and "source" in selection:
            job["master_selection"] = {
                **selection, "source": _convert(selection["source"], keyed)}
        refs = job.get("output_refs")
        if isinstance(refs, list):
            job["output_refs"] = [
                [_convert(ref[0], keyed), *ref[1:]]
                for ref in refs if isinstance(ref, (list, tuple)) and len(ref) == 3]
        jobs.append(job)
    if "jobs" in result:
        result["jobs"] = jobs
    for field in ("scan_records", "clock_errors"):
        records = data.get(field)
        if isinstance(records, dict):
            result[field] = {
                _convert(path, keyed): value for path, value in records.items()}
        elif isinstance(records, list):
            result[field] = [
                [_convert(entry[0], keyed), entry[1]]
                for entry in records
                if isinstance(entry, list) and len(entry) == 2]
    return result
