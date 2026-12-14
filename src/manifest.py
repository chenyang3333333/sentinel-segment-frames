"""清单（manifest）与断点续跑状态。

manifest.csv  中文表头，给 Excel 看；
manifest.json 英文键 + 完整参数快照，给程序看；
state.json    执行状态机，决定哪些段可以跳过。
所有写入先落 .tmp 再 os.replace，崩溃不会留下半截文件。
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field, fields

from .planner import PlanStats, Segment
from .timecode import format_tc, safe_name

CSV_HEADER = [
    "计划ID", "源文件", "源时长(s)", "源帧率", "段序号",
    "目标起点(s)", "目标终点(s)", "实际起点(s)", "实际终点(s)",
    "起始时码", "结束时码", "画面起始", "画面结束", "时长(s)",
    "帧数", "实测包数", "吸附偏差(s)",
    "文件路径", "大小(字节)", "抽帧张数", "抽帧目录",
    "模式", "吸附策略", "校验", "状态", "错误",
]


@dataclass
class SegmentRow:
    plan_id: str = ""
    source_file: str = ""
    source_duration: float = 0.0
    source_fps: str = ""
    seg_index: int = 0
    target_start: float = 0.0
    target_end: float = 0.0
    actual_start: float = 0.0
    actual_end: float = 0.0
    duration: float = 0.0
    frames: int = 0
    packets: int = -1
    snap_dev: float = 0.0
    rel_path: str = ""
    size_bytes: int = 0
    frames_extracted: int = 0
    frames_expected: int = -1    # 旧清单未记录时保留未知状态
    frames_dir: str = ""
    mode: str = "copy"
    policy: str = "floor"
    verify_ok: int = 0
    status: str = "pending"
    error: str = ""
    clock_start: str = ""        # 画面内置时间，起点
    clock_end: str = ""          # 画面内置时间，终点
    ts_offset: float = -1.0      # 段文件时间戳基准（画面时间当天秒）；<0 表示用实际起点
    pts_start: float = -1.0      # 实际写入文件的首帧 PTS 基准（keep_pts 时=ts_base，否则=0）；<0 表示旧清单未记录

    excluded_samples: list = field(default_factory=list)
    ts_end: float = -1.0
    sample_span: float = 0.0

    def to_csv_row(self) -> list:
        return [
            self.plan_id, self.source_file, f"{self.source_duration:.3f}", self.source_fps,
            self.seg_index, f"{self.target_start:.3f}", f"{self.target_end:.3f}",
            f"{self.actual_start:.3f}", f"{self.actual_end:.3f}",
            format_tc(self.actual_start), format_tc(self.actual_end),
            self.clock_start, self.clock_end,
            f"{self.duration:.3f}", self.frames, self.packets, f"{self.snap_dev:+.3f}",
            self.rel_path, self.size_bytes, self.frames_extracted, self.frames_dir,
            self.mode, self.policy, "通过" if self.verify_ok else "未通过",
            self.status, self.error,
        ]


def _atomic_write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


def build_plan_id(fingerprint: str, source_path: str = "") -> str:
    stem = hashlib.md5(os.path.abspath(source_path).encode("utf-8")).hexdigest()[:6] if source_path else "000000"
    return f"{time.strftime('%Y%m%d')}_{fingerprint[:4]}{stem}"


def build_job_dir(output_root: str, source_path: str) -> str:
    stem = safe_name(os.path.splitext(os.path.basename(source_path))[0])
    return os.path.join(output_root, f"{stem}_{time.strftime('%Y%m%d_%H%M%S')}")


# ---------------------------------------------------------------- 任务 / 镜头目录
# 输出结构（主目录版）：用户自建主目录（= 输出根），直接往下铺——
#   <主目录>\<方向>\                          方向 = 本任务主镜头的机位（前/后/左/右）
#       <镜头文件夹>\                         前冠主镜头名：主镜头「前置主镜头」，其余「前置左对应」等
#           <动作名>_<时间起>__<时间止>.mp4    分段视频：与动作文件夹同级平铺
#           <动作名>\                         每个动作（任务名）一个图片文件夹
#               <动作名>_<镜头>_<序号>.jpg   序号动作内连续，不带段号与时间尾缀
#               _index.csv / _failures.csv    全动作照片清单（含段号列）
#   <主目录>\_记录\<镜头文件夹>\<动作名>\      manifest / state / 时间区间记录 / 日志 / 段级清单
#   <主目录>\_记录\映射记录.xlsx|csv           内置时间 → 各镜头 PTS
# 旧结构（<输出根>\批次_…\<任务名>\…、<任务>\清单\…）仍能识别，不再新建
BATCH_PREFIX = "批次_"
DIR_ORIGIN = "原视频"      # 已停用：不再镜像源视频，保留常量仅用于识别旧任务目录
DIR_VIDEO = "视频"         # 旧结构：段文件（下面再按镜头分）
DIR_IMAGE = "图片"         # 旧结构：抽帧图（下面再按镜头 / 段分）
DIR_META = "清单"          # 旧结构：manifest / state / 时间区间记录
DIR_LOGS = "logs"
DIR_RECORD = "_记录"       # 主目录版：记账文件（清单/日志/映射记录）集中地
DIR_PENDING = "_待调整"    # 时长不足的镜头单独隔离，人工修正后再复验
# 旧结构（<镜头>\分段|抽帧）：新批次不再写，仅用于认旧目录
DIR_SEGMENTS = "分段"
DIR_FRAMES = "抽帧"

# 目录/文件名里不能出现的字符（Windows 全平台通用）
_ILLEGAL_COMP = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def clean_component(text: str, limit: int = 48) -> str:
    """目录/文件名片段：替换非法字符，**保留首尾下划线**，去掉结尾的点与空格。

    不能用 safe_name()：它会 strip("._")，把「_地上停车场_晴天」削成「地上停车场_晴天」，
    而用户的任务名就是以下划线分段的。
    """
    name = _ILLEGAL_COMP.sub("_", str(text or "")).strip()
    name = re.sub(r"\s+", " ", name)
    name = name.rstrip(" .")
    if len(name) > limit:
        name = name[:limit].rstrip(" .")
    return name


_CAMERA_WORDS = {"F", "L", "R", "B", "T", "D", "U", "FL", "FR", "BL", "BR",
                 "FRONT", "BACK", "LEFT", "RIGHT", "TOP", "BOTTOM", "UP", "DOWN"}
_CAMERA_NUM_RE = re.compile(r"(?i)[_\- ]((?:cam|ch|video)\d{1,2})$")
_CAMERA_RE = re.compile(r"[_\- ]([A-Za-z]{1,6}|\d{1,2})$")


def make_batch_dir(output_root: str) -> str:
    """旧结构用：每次运行单独建一个「批次_时间戳」目录。

    当前版本已不再建这一层（任务文件夹直接挂输出根），保留函数仅供旧脚本复用。
    """
    os.makedirs(output_root, exist_ok=True)
    base = BATCH_PREFIX + time.strftime("%Y%m%d_%H%M%S")
    path = os.path.join(output_root, base)
    n = 2
    while os.path.exists(path):
        path = os.path.join(output_root, f"{base}_{n}")
        n += 1
    os.makedirs(path, exist_ok=True)
    return path


def camera_tag(source_path: str) -> str:
    """从文件名取镜头标识：008左.mp4 → 左；HIG_..._F.mp4 → F；取不到就用文件名。"""
    stem = os.path.splitext(os.path.basename(source_path))[0]
    m = _CAMERA_NUM_RE.search(stem)
    if m:
        return m.group(1).upper()
    m = _CAMERA_RE.search(stem)
    if m:
        tok = m.group(1).upper()
        if tok in _CAMERA_WORDS or len(tok) <= 2:
            return tok
    # 开头机位字（左_merged.mp4）：与机位分拣同一套规则，标签才短得下来
    _base, cam = split_camera(source_path)
    if cam:
        return cam
    return safe_name(stem, 24)


# 尾部机位字：中文机位字可直接跟在基底后（008左）；英文单字母要求前面不是
# 英文字母——「实验F」能认出，「左_merged」结尾的 d 不会误当机位 D。
_CAM_SUFFIX = re.compile(r"^(?P<base>.*?)[\s_\-]*(?P<cam>左|右|前|后|上|下)$"
                         r"|^(?P<base2>.*?)(?<![a-zA-Z])(?P<cam2>[FLRBTD])$",
                         re.IGNORECASE)
# 合并成品：062右_merged.mp4 / 左_merged.mp4 这种机位在中间、结尾是 _merged 的命名。
_CAM_MERGED = re.compile(
    r"^(?P<base>.+?)[\s_\-]*(?P<cam>左|右|前|后|上|下|F|L|R|B|T|D)[\s_\-]*_merged$",
    re.IGNORECASE)
# 机位字写在开头的形式：左_merged.mp4 → ("merged", "左")。
# 要求机位字后跟分隔符，避免误拆「前后对比」「左手」这类普通词。
_CAM_PREFIX = re.compile(r"^(?P<cam>左|右|前|后|上|下|F|L|R|B|T|D)[\s_\-]+(?P<base>.+)$",
                         re.IGNORECASE)


def split_camera(source_path: str) -> tuple[str, str]:
    """文件名拆成（基底, 镜头标识）：008左.mp4 → ("008", "左")。

    尾部机位字优先；其次合并成品（062右_merged → ("062", "右")、
    左_merged → ("merged", "左")）；都没有时再认开头的机位字。
    认不出时第二项为空串。
    """
    stem = os.path.splitext(os.path.basename(source_path))[0]
    m = _CAM_SUFFIX.match(stem)
    if m:
        base = (m.group("base") or m.group("base2") or "").strip(" _-")
        cam = m.group("cam") or m.group("cam2")
        if base:
            return base, cam.upper()
    m = _CAM_MERGED.match(stem)
    if m:
        base = m.group("base").strip(" _-")
        if base:
            return base, m.group("cam").upper()
    m = _CAM_PREFIX.match(stem)
    if m:
        base = m.group("base").strip(" _-")
        if base:
            return base, m.group("cam").upper()
    return stem, ""


def camera_short(source_path: str) -> str:
    """镜头名：优先取文件名尾部/开头的 左/右/前/后（中英文都认），认不出退回 camera_tag。

    目录名与清单里都用这个短名，和监控画面上的叫法一致。
    """
    _base, cam = split_camera(source_path)
    if cam:
        return cam
    return camera_tag(source_path)


def resolve_job_dir(output_root: str, source_path: str, params_hash: str,
                    require_params: bool = True) -> tuple[str, dict | None]:
    """找同源的既有任务目录以支持断点续跑；没有则新建。返回 (目录, 旧状态)。"""
    stem = safe_name(os.path.splitext(os.path.basename(source_path))[0])
    target = os.path.normcase(os.path.abspath(source_path))
    best: tuple[str, str, dict] | None = None
    if os.path.isdir(output_root):
        for name in os.listdir(output_root):
            if not name.startswith(stem + "_"):
                continue
            folder = os.path.join(output_root, name)
            state_path = os.path.join(folder, "state.json")
            if not os.path.isfile(state_path):
                continue
            try:
                with open(state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            src = (data.get("source") or {}).get("path", "")
            if not src or os.path.normcase(os.path.abspath(src)) != target:
                continue
            if require_params and data.get("params_hash") != params_hash:
                continue
            if best is None or name > best[0]:
                best = (name, folder, data)
    if best:
        return best[1], best[2]
    return build_job_dir(output_root, source_path), None


def load_payload(job_dir: str) -> dict | None:
    path = os.path.join(job_dir, "manifest.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def rows_from_payload(payload: dict) -> list[SegmentRow]:
    known = {f.name for f in fields(SegmentRow)}
    rows = []
    for item in payload.get("segments") or []:
        rows.append(SegmentRow(**{k: v for k, v in item.items() if k in known}))
    return rows


def frame_index_names(meta_dir: str, frames_dir: str, seg_idx: int) -> list[str] | None:
    """读取段级抽帧索引，兼容索引仍保存在图片目录的旧版本。"""
    for base in filter(None, (meta_dir, frames_dir)):
        path = os.path.join(base, f"_index_seg{seg_idx:04d}.csv")
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as stream:
                reader = csv.reader(stream)
                header = next(reader, [])
                col = header.index("文件名") if "文件名" in header else 0
                return [record[col] for record in reader
                        if len(record) > col and record[col]]
        except (OSError, UnicodeError, csv.Error):
            continue
    return None


def segments_from_payload(payload: dict):
    """从清单还原 Segment 列表，供「仅抽帧」复用。"""
    from .planner import Segment
    segs = []
    for item in payload.get("segments") or []:
        start = float(item.get("actual_start", 0.0))
        end = float(item.get("actual_end", start + float(item.get("duration", 0.0))))
        ts_end = float(item.get("ts_end", -1.0))
        # 旧清单只在明确少抽时恢复原画面区间，避免改变已完成的手选段。
        if ("ts_end" not in item and item.get("frames_expected", -1) > item.get("frames_extracted", 0)
                and item.get("clock_start") and item.get("clock_end")):
            from datetime import datetime
            try:
                span = (datetime.fromisoformat(item["clock_end"])
                        - datetime.fromisoformat(item["clock_start"])).total_seconds()
                if span > 0:
                    ts_end = float(item.get("ts_offset", -1.0)) + span
            except (TypeError, ValueError):
                pass
        segs.append(Segment(
            idx=int(item.get("seg_index", len(segs) + 1)),
            start=start, end=end,
            target_start=float(item.get("target_start", start)),
            target_end=float(item.get("target_end", end)),
            frames=int(item.get("frames", 0)),
            ts_offset=float(item.get("ts_offset", -1.0)),
            ts_end=ts_end, sample_span=float(item.get("sample_span", 0.0)),
        ))
    return segs


def update_frames(job_dir: str, rows: list[SegmentRow]) -> None:
    """抽帧完成后回写清单里的抽帧列，不动分段数据。"""
    payload = load_payload(job_dir)
    if payload is None:
        return
    by_idx = {r.seg_index: r for r in rows}
    for item in payload.get("segments") or []:
        r = by_idx.get(int(item.get("seg_index", -1)))
        if r is None:
            continue
        item["frames_extracted"] = r.frames_extracted
        item["excluded_samples"] = r.excluded_samples
        item["ts_end"] = r.ts_end
        item["sample_span"] = r.sample_span
        if r.frames_expected >= 0:
            item["frames_expected"] = r.frames_expected
        item["frames_dir"] = r.frames_dir
        item["status"] = r.status
        item["error"] = r.error
    _atomic_write(os.path.join(job_dir, "manifest.json"),
                  json.dumps(payload, ensure_ascii=False, indent=2))
    csv_path = os.path.join(job_dir, "manifest.csv")
    tmp = csv_path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV_HEADER)
        for item in payload.get("segments") or []:
            try:
                w.writerow(SegmentRow(**{k: v for k, v in item.items()
                                         if k in {fl.name for fl in fields(SegmentRow)}}).to_csv_row())
            except Exception:
                continue
    os.replace(tmp, csv_path)


def build_seg_name(action_prefix: str, seg: Segment, ext: str, variant: int = 0) -> str:
    """段文件名：<任务名>.mp4（平铺在镜头大文件夹里），不再带时间尾缀。

    action_prefix 由 worker 传（任务名/动作名）；镜头靠所在文件夹区分。
    名称冲突由用户负责；worker 不再自动追加 _2、_3 等编号。
    """
    name = f"{action_prefix}_{variant}" if variant > 0 else action_prefix
    return f"{name}.{ext}"


def build_frame_prefix(task_name: str) -> str:
    """图片名前缀为任务名，镜头由输出目录区分。"""
    return task_name


def task_segment_name(action: str, ext: str, index: int, total: int) -> str:
    """多段任务使用段号区分文件，单段保留原名称。"""
    stem = f"{action}_段{index:04d}" if total > 1 else action
    return f"{stem}.{ext}"


def numbered_task_names(jobs: list[dict], protected=()) -> list[str]:
    """按主轨、完整任务名分组。已编号的名称保留，后续同名任务接着分配。"""
    names = [clean_component(j.get("name") or "", 40) for j in jobs]
    groups = {}
    taken = set()
    numbered = set()
    for row, (job, name) in enumerate(zip(jobs, names)):
        if not name:
            continue
        master = job.get("master") or ""
        track = camera_short(master).casefold() if master else ""
        key = (track, name.casefold())
        taken.add(key)
        groups.setdefault(key, []).append(row)
        action, sep, tail = name.partition("_")
        base = re.sub(r"-[1-9]\d*$", "", action)
        if base != action:
            numbered.add((track, (base + sep + tail).casefold()))
    for key, rows in groups.items():
        if len(rows) == 1 and key not in numbered:
            continue
        index = 1
        for row in rows:
            if row in protected:
                index += 1
                continue
            action, sep, tail = names[row].partition("_")
            while True:
                suffix = f"-{index}"
                index += 1
                candidate = (action[:40-len(suffix)] + suffix + sep + tail)[:40].rstrip(" .")
                target = (key[0], candidate.casefold())
                if target not in taken:
                    break
            taken.add(target)
            names[row] = candidate
    return names


def task_storage_name(job: dict, no: int, ranges: str) -> str:
    name = clean_component(str(job.get("name") or "").strip(), 40)
    if name:
        return name
    label = str(job.get("label") or ranges)
    fallback = clean_component(label.replace("→", "__").replace(" ", ""), 34)
    return f"任务{no:02d}" + (f"_{fallback}" if fallback else "")


def task_identity(files: list[str], no: int, name: str, ranges: str, master: str) -> str:
    """分段与输出管理共用的任务身份，保持现有清单和状态可识别。"""
    sources = []
    for path in files:
        key = os.path.normcase(os.path.abspath(path))
        try:
            st = os.stat(path)
            sources.append([key, int(st.st_size), int(st.st_mtime)])
        except OSError:
            sources.append([key, -1, -1])
    payload = {
        "no": int(no),
        "name": name,
        "ranges": " ".join((ranges or "").replace("→", "-").split()),
        "master": os.path.normcase(os.path.abspath(master)) if master else "",
        "sources": sorted(sources),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


def frame_index_name(seg: Segment) -> str:
    """每段一份清单：平铺在同一目录里，靠段号区分，不打成一堆同名 _index.csv。"""
    return f"_index_seg{seg.idx:04d}.csv"


def write_manifest(job_dir: str, rows: list[SegmentRow], params: dict,
                   media: dict, stats: PlanStats, key_stats: dict,
                   root: str = "") -> None:
    """写 manifest.csv/json。

    job_dir 是**清单目录**（<任务>\清单\<镜头>），段文件的 rel_path 相对 root
    （任务目录）记录，所以清单放哪一层都不影响回查——verify 认 root 字段。
    """
    csv_path = os.path.join(job_dir, "manifest.csv")
    os.makedirs(job_dir, exist_ok=True)
    tmp = csv_path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV_HEADER)
        for r in rows:
            w.writerow(r.to_csv_row())
    os.replace(tmp, csv_path)

    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "root": os.path.abspath(root) if root else "",
        "params": params,
        "media": media,
        "plan_stats": asdict(stats),
        "keyframe_stats": key_stats,
        "segments": [asdict(r) for r in rows],
    }
    _atomic_write(os.path.join(job_dir, "manifest.json"),
                  json.dumps(payload, ensure_ascii=False, indent=2))


class RunState:
    """单次任务的执行状态，支撑断点续跑。"""

    def __init__(self, job_dir: str):
        self.path = os.path.join(job_dir, "state.json")
        self.data: dict = {"segments": {}, "frames": {}}
        self.load()

    def load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.data = data
                self.data.setdefault("segments", {})
                self.data.setdefault("frames", {})
        except Exception:
            pass

    def save(self) -> None:
        _atomic_write(self.path, json.dumps(self.data, ensure_ascii=False, indent=2))

    def reset_if_changed(self, plan_id: str, params_hash: str,
                         source_path: str, size: int, mtime: float,
                         job_identity: str = "") -> bool:
        """源文件、参数或任务身份变了就清空状态，返回是否发生了重置。"""
        key = f"{params_hash}|{size}|{int(mtime)}"
        same_task = (not job_identity
                     or self.data.get("job_identity") == job_identity)
        if self.data.get("source_key") == key and same_task:
            return False
        self.data = {
            "source_key": key,
            "plan_id": plan_id,
            "params_hash": params_hash,
            "job_identity": job_identity,
            "source": {"path": source_path, "size": size, "mtime": mtime},
            "segments": {},
            "frames": {},
        }
        self.save()
        return True

    def seg_entry(self, idx: int) -> dict:
        return self.data["segments"].get(str(idx), {})

    def is_seg_done(self, idx: int, abs_path: str,
                    expected_plan_id: str = "",
                    job_identity: str = "") -> bool:
        """只有同一任务、同一计划且文件大小一致时，旧段才允许跳过。"""
        if job_identity and self.data.get("job_identity") != job_identity:
            return False
        if expected_plan_id and self.data.get("plan_id") != expected_plan_id:
            return False
        e = self.seg_entry(idx)
        if e.get("status") != "done" or not os.path.exists(abs_path):
            return False
        try:
            return os.path.getsize(abs_path) == e.get("size", -1)
        except OSError:
            return False

    def mark_seg(self, idx: int, **kv) -> None:
        cur = self.data["segments"].setdefault(str(idx), {})
        cur.update(kv)
        self.save()

    def mark_frames(self, idx: int, **kv) -> None:
        cur = self.data["frames"].setdefault(str(idx), {})
        cur.update(kv)
        self.save()


def update_row_from_file(row: SegmentRow, abs_path: str) -> None:
    try:
        row.size_bytes = os.path.getsize(abs_path)
    except OSError:
        row.size_bytes = 0
