"""按任务身份收集分段产物，避免因目录或文件名相同误删。"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .manifest import DIR_PENDING, DIR_RECORD, task_identity, task_segment_name, task_storage_name
from .pending import ARCHIVE_DIR, DESCRIPTOR, find_descriptors


def task_output_ref(root: str, files: list[str], job: dict, no: int) -> list[str]:
    ranges = str(job.get("ranges") or "")
    name = task_storage_name(job, no, ranges)
    return [os.path.abspath(root), name,
            task_identity(files, no, name, ranges, str(job.get("master") or ""))]


def output_refs(values) -> list[list[str]]:
    if not isinstance(values, list):
        return []
    return [list(item) for item in values
            if isinstance(item, (list, tuple)) and len(item) == 3
            and all(isinstance(v, str) for v in item)
            and os.path.isabs(item[0]) and item[1] not in (".", "..")
            and re.fullmatch(r"[^/\\:]+", item[1]) and re.fullmatch(r"[a-f0-9]{16}", item[2])]


def _object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def remember_frame_export(record: str, destination: str) -> None:
    """独立抽帧写到其他输出根时，让正式清单仍能找到这份产物。"""
    path = Path(record) / "外部抽帧.json"
    data = _object(path)
    stored = data.get("folders")
    folders = [item for item in stored if isinstance(item, str)] if isinstance(stored, list) else []
    absolute = os.path.abspath(destination)
    if absolute not in folders:
        folders.append(absolute)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps({"folders": folders}, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, path)


def _inside(root: Path, path: Path) -> bool:
    """只接受输出根内的真实路径，拒绝越界与目录联接。"""
    try:
        return path != root and path.is_relative_to(root) and path.resolve() == path
    except (OSError, RuntimeError):
        return False


def _record_candidates(root: Path, action: str, pending: bool = False):
    suffix = DIR_PENDING if pending else ""
    for camera in (root / (DIR_RECORD + suffix)).glob("*"):
        record = camera / (action + suffix)
        if _inside(root, record) and record.is_dir():
            yield camera.name.removesuffix(suffix) if suffix else camera.name, record


def _output_path(root: Path, start: Path, text, camera: str, action: str,
                 *, images: bool, pending: bool = False) -> Path | None:
    if not isinstance(text, str) or not text:
        return None
    path = Path(os.path.abspath(start / text))
    if not _inside(root, path):
        return None
    parts = path.relative_to(root).parts
    suffix = DIR_PENDING if pending else ""
    if len(parts) < 3 or parts[1] != camera + suffix:
        return None
    if images:
        if parts[2] == action + suffix and path.is_dir():
            return path
    elif (len(parts) == 3 and path.is_file()
          and re.fullmatch(re.escape(action) + r"(?:_段\d{4,})?" + (f"(?:{re.escape(suffix)})?" if pending else "")
                           + r"\.mp4", path.name, flags=re.IGNORECASE)):
        return path
    return None


def _export_records(root: Path, action: str):
    for record in (root / action).glob("*"):
        if record.name.startswith(action + "_") and _inside(root, record):
            yield record


def _old_state_video(root: Path, camera: str, action: str, index: str, item: dict) -> Path | None:
    """旧状态没有相对路径时，只接受唯一且与记录大小一致的已完成段。"""
    if item.get("status") != "done" or not index.isdecimal() or not isinstance(item.get("size"), int):
        return None
    names = {task_segment_name(action, "mp4", int(index), total) for total in (1, 2)}
    matches = []
    for direction in root.glob("*"):
        for name in names:
            path = direction / camera / name
            if _inside(root, path) and path.is_file() and path.stat().st_size == item["size"]:
                matches.append(path)
    return matches[0] if len(matches) == 1 else None


@dataclass
class TaskOutputStatus:
    result: str
    locations: list[tuple[str, str]]
    issues: list[tuple[str, int, str, str, bool, float]]


def read_task_output_status(ref, sources: list[str], segment_count: int) -> TaskOutputStatus | None:
    """按单次任务身份校对各镜头的清单与实际产物。"""
    location, action, identity = ref
    root = Path(location).resolve()
    expected_sources = {os.path.normcase(os.path.abspath(p)): p for p in sources}
    if not expected_sources or segment_count <= 0 or not root.is_dir():
        return None
    expected_segments = set(range(1, segment_count + 1))
    done = {path: set() for path in expected_sources}
    formal: dict[Path, str] = {}
    locations = []
    issues = {}
    for camera, record in _record_candidates(root, action):
        payload = _object(record / "manifest.json")
        params = payload.get("params")
        media = payload.get("media")
        if not isinstance(params, dict) or params.get("task_identity") != identity or not isinstance(media, dict):
            continue
        source = media.get("path")
        if not isinstance(source, str) or not source:
            continue
        key = os.path.normcase(os.path.abspath(source))
        if key not in expected_sources:
            continue
        formal[record] = key
        folder_counts: dict[Path, int] = {}
        folder_segments: dict[Path, list[int]] = {}
        valid_videos = 0
        for entry in payload.get("segments") or []:
            if not isinstance(entry, dict) or not isinstance(entry.get("seg_index"), int):
                continue
            index = entry["seg_index"]
            if index not in expected_segments:
                continue
            video = _output_path(root, root, entry.get("rel_path"), camera, action, images=False)
            if video is not None and video.stat().st_size > 0:
                valid_videos += 1
            else:
                video = None
            if entry.get("status") not in ("done", "skipped") or video is None:
                reason = str(entry.get("error") or "正式成品不存在或未通过校验")
                marker = record / f"段{index:04d}_待调整.json"
                descriptor = _object(marker)
                pending = (descriptor.get("status") == "needs_adjustment"
                           and descriptor.get("task_identity") == identity
                           and _inside(root, marker))
                issues[key, index] = (
                    source, index, reason, str(marker if pending else record), pending, -1.0)
                continue
            count = entry.get("frames_extracted")
            if isinstance(count, int) and count > 0:
                images = _output_path(root, root, entry.get("frames_dir"), camera, action, images=True)
                if images is None:
                    issues[key, index] = (source, index, "抽帧目录不存在", str(record), False, -1.0)
                    continue
                folder_counts[images] = folder_counts.get(images, 0) + count
                folder_segments.setdefault(images, []).append(index)
            else:
                done[key].add(index)
        if valid_videos:
            locations.append((str(root), str(record)))
        for folder, count in folder_counts.items():
            available = sum(1 for item in folder.iterdir()
                            if item.suffix.lower() in (".jpg", ".jpeg", ".png") and item.is_file())
            if available >= count:
                done[key].update(folder_segments[folder])
            else:
                for index in folder_segments[folder]:
                    issues[key, index] = (source, index, f"抽帧目录应有 {count} 张，现有 {available} 张",
                                          str(folder), False, -1.0)
    for _, record in _record_candidates(root, action, pending=True):
        for folder in (record, *record.glob(f"段*{DIR_PENDING}")):
            if not _inside(root, folder):
                continue
            descriptor = _object(folder / DESCRIPTOR)
            if descriptor.get("status") != "needs_adjustment":
                continue
            owner = descriptor.get("task_identity")
            recorded_formal = descriptor.get("formal_meta")
            source = descriptor.get("source")
            index = descriptor.get("segment")
            if not isinstance(source, str) or not isinstance(index, int) or index not in expected_segments:
                continue
            key = os.path.normcase(os.path.abspath(source))
            matched = (isinstance(recorded_formal, str)
                       and formal.get(Path(os.path.abspath(recorded_formal))) == key)
            if key not in expected_sources or (owner != identity and (owner or not matched)):
                continue
            if index not in done[key]:
                start = descriptor.get("start_pts")
                local_start = float(start) if isinstance(start, (int, float)) else -1.0
                issues[key, index] = (source, index, str(descriptor.get("reason") or "存在待调整产物"),
                                      str(folder), True, local_start)
    if not formal and not issues:
        return None
    for key, source in expected_sources.items():
        for index in expected_segments - done[key]:
            issues.setdefault((key, index), (source, index, "未找到已完成的分段输出", str(root), False, -1.0))
    result = "failed" if issues else "completed"
    return TaskOutputStatus(result, locations, list(issues.values()))


def collect_task_outputs(refs, *, frames_root: str = "", sources=()) -> tuple[list[Path], list[Path]]:
    """返回先移除的媒体和后移除的清单。任何未证实的路径都不加入。"""
    media: set[Path] = set()
    records: set[Path] = set()
    protected = [Path(path).resolve() for path in sources]
    for location, action, identity in output_refs(list(refs)):
        root = Path(location).resolve()
        if not root.is_dir():
            continue
        formal: dict[Path, str] = {}
        exports: set[Path] = set()
        if frames_root:
            exports.update(_export_records(Path(frames_root).resolve(), action))
        for camera, record in _record_candidates(root, action):
            state = _object(record / "state.json")
            payload = _object(record / "manifest.json")
            params = payload.get("params") or {}
            if not isinstance(params, dict):
                continue
            known = {v for v in (state.get("job_identity"), params.get("task_identity"))
                     if isinstance(v, str) and v}
            if known != {identity}:
                continue
            formal[record] = camera
            records.add(record)
            items = payload.get("segments")
            entries = [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
            segments = state.get("segments") or {}
            if isinstance(segments, dict):
                logged = {str(item.get("seg_index")) for item in entries if item.get("rel_path")}
                for index, item in segments.items():
                    if not isinstance(item, dict):
                        continue
                    entries.append(item)
                    if index not in logged and not item.get("rel_path"):
                        candidate = _old_state_video(root, camera, action, index, item)
                        if candidate is not None:
                            entries.append({"rel_path": str(candidate)})
            frame_state = state.get("frames") or {}
            if isinstance(frame_state, dict):
                entries.extend({"frames_dir": item.get("dir")}
                               for item in frame_state.values() if isinstance(item, dict))
            for item in entries:
                for key, images in (("rel_path", False), ("frames_dir", True)):
                    candidate = _output_path(root, root, item.get(key), camera, action, images=images)
                    if candidate is not None:
                        media.add(candidate)
                        if not images:
                            folder = candidate.parent / action
                            if _inside(root, folder) and folder.is_dir():
                                media.add(folder)
            items = _object(record / "外部抽帧.json").get("folders")
            if isinstance(items, list):
                exports.update(Path(item) for item in items if isinstance(item, str) and os.path.isabs(item))
        for record in exports:
            export_root = record.parent.parent
            if (record.parent.name != action or not record.name.startswith(action + "_")
                    or not _inside(export_root, record)):
                continue
            payload = _object(record / "manifest.json")
            params = payload.get("params") or {}
            recorded_root = payload.get("root")
            if (isinstance(params, dict) and params.get("task_identity") == identity
                    and isinstance(recorded_root, str) and Path(recorded_root).resolve() == export_root):
                media.add(record)
        archives = [p for p in (root / ARCHIVE_DIR).glob("归档_*")
                    if _inside(root, p) and p.is_dir()]
        for base in (root, *archives):
            for camera, record in _record_candidates(base, action, pending=True):
                for folder in (record, *record.glob(f"段*{DIR_PENDING}")):
                    if not _inside(base, folder):
                        continue
                    data = _object(folder / DESCRIPTOR)
                    owner = data.get("task_identity")
                    formal_path = data.get("formal_meta")
                    old_match = (isinstance(formal_path, str)
                                 and formal.get(Path(os.path.abspath(formal_path))) == camera)
                    if owner != identity and (owner or not old_match):
                        continue
                    records.add(folder)
                    for key, images in (("pending_file", False), ("pending_images", True)):
                        candidate = _output_path(base, folder, data.get(key), camera, action,
                                                 images=images, pending=True)
                        if candidate is not None:
                            media.add(candidate)
            # 旧版待调整把产物和描述文件放同一任务包内。
            if base == root:
                legacy = base / DIR_PENDING
                legacy_folders = find_descriptors(str(legacy)) if _inside(base, legacy) else []
            else:
                legacy_folders = find_descriptors(str(base))
            for item in legacy_folders:
                folder = Path(item)
                relative = folder.relative_to(base) if folder.is_relative_to(base) else None
                if (not relative or relative.parts[0] == DIR_RECORD + DIR_PENDING
                        or not _inside(base, folder)):
                    continue
                data = _object(folder / DESCRIPTOR)
                owner = data.get("task_identity")
                formal_path = data.get("formal_meta")
                if (owner == identity or (not owner and isinstance(formal_path, str)
                                           and Path(os.path.abspath(formal_path)) in formal)):
                    records.add(folder)

    def allowed(path: Path) -> bool:
        return not any(source == path or source.is_relative_to(path) for source in protected)

    return sorted(p for p in media if allowed(p)), sorted(p for p in records if allowed(p))
