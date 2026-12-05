"""时间码的解析与格式化。

三种表示互相转换：
    秒（float）  ↔  HH:MM:SS.mmm（显示/清单）  ↔  HH-MM-SS-mmm（文件名，全 ASCII）
"""
from __future__ import annotations

import datetime as _dt
import math
import re

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# ---------------------------------------------------------------- 带单位写法
# 用户抄监控时间时经常写「18时03分30秒」「3分10秒」「90秒」，三种入口（起点/终点、
# 时间段文本、切点）都要认。单位优先于分隔符解析：「1.5分」是 90 秒，不能按 1 分 5 秒拆。
_UNIT_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*"
    r"(小时|毫秒|分钟|秒钟|点钟|ms|MS|时|時|点|分|秒|h|H|m|M|s|S)")
_UNIT_H = {"小时", "时", "時", "点", "点钟", "h", "H"}
_UNIT_M = {"分", "分钟", "m", "M"}
_UNIT_MS = {"毫秒", "ms", "MS"}
_UNIT_SEC = {"秒", "秒钟", "s", "S"}
_UNIT_JUNK = re.compile(r"[\s:：.．,，\-－—–_]+")


def _parse_units(s: str) -> "tuple[float, float, float] | None":
    """把带单位的写法拆成 (时, 分, 秒)；不含单位返回 None，交回分隔符解析。

    兼容：18时03分30秒 / 18点03分 / 3分30秒 / 90秒 / 1小时2分3秒 / 500毫秒 /
         1h2m3s / 5分10（省略「秒」，尾巴当秒）
    """
    items = _UNIT_RE.findall(s)
    if not items:
        return None
    hour = minute = second = 0.0
    for num, unit in items:
        value = float(num.replace(",", "."))
        if unit in _UNIT_H:
            hour += value
        elif unit in _UNIT_M:
            minute += value
        elif unit in _UNIT_MS:
            second += value / 1000.0
        else:
            second += value
    rest = _UNIT_JUNK.sub("", _UNIT_RE.sub(" ", s))
    if rest:
        has_sec = any(u in _UNIT_SEC for _n, u in items)
        if has_sec or not re.fullmatch(r"\d+(?:\.\d+)?", rest):
            return None                      # 有散落字符，不是纯单位写法
        second += float(rest)                # 「5分10」= 5 分 10 秒
    return hour, minute, second


def parse_timecode(value: str | float | int) -> float:
    """解析时间值，返回秒数。

    支持：'600' / '600.5'（纯数字按秒）/ '10:00' / '00:10:00' / '00:10:00.500' /
         '00-10-00-500' / '5分10秒' / '1小时2分3秒' / '90秒'
    """
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace("：", ":").replace("，", ",")
    if not s:
        raise ValueError("空的时间值")
    units = _parse_units(s)
    if units is not None:
        hour, minute, second = units
        return hour * 3600 + minute * 60 + second
    if ":" in s:
        parts = [p for p in s.split(":") if p != ""]
    elif s.count("-") >= 2:      # HH-MM-SS-mmm，文件名形式
        parts = [p for p in s.split("-") if p != ""]
    else:
        return float(s)
    if len(parts) == 4:  # HH:MM:SS:mmm
        h, m, sec, ms = parts
        return int(h) * 3600 + int(m) * 60 + float(sec) + float(ms) / 1000.0
    if len(parts) == 3:
        h, m, sec = parts
        return int(h) * 3600 + int(m) * 60 + float(sec)
    if len(parts) == 2:
        m, sec = parts
        return int(m) * 60 + float(sec)
    raise ValueError(f"无法解析的时间：{value}")


def split_tc(seconds: float) -> tuple[int, int, int, int]:
    """拆成 (时, 分, 秒, 毫秒)，四舍五入到毫秒且自动进位。"""
    if seconds < 0:
        seconds = 0.0
    total_ms = int(round(seconds * 1000.0))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    return total_s // 3600, (total_s % 3600) // 60, total_s % 60, ms


_MARK_SEP = re.compile(r"[\s:：.\-－—–~～,，;；至到]+")


def parse_mmss(value: str | float | int) -> float:
    """按「分秒」口径解析用户随手输入的时间。

    兼容：5.10 / 5-10 / 5：10 / 5:10 / 05:10 / 00:05:10 / 1:02:03 /
         5分10秒 / 5分10 / 1分30 / 90秒 / 1小时2分3秒 / 1h2m3s
         310（纯数字按秒）
    - 1 段 → 秒
    - 2 段 → 分*60 + 秒
    - 3 段 → 时*3600 + 分*60 + 秒
    """
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    s = str(value).strip()
    if not s:
        raise ValueError("时间为空")
    units = _parse_units(s)
    if units is not None:
        hour, minute, second = units
        return max(0.0, hour * 3600 + minute * 60 + second)
    parts = [p for p in _MARK_SEP.split(s) if p != ""]
    if not parts:
        raise ValueError(f"无法识别的时间：{value}")
    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(f"无法识别的时间：{value}") from exc
    if any(n < 0 for n in nums):
        raise ValueError(f"时间不能为负：{value}")
    if len(nums) == 1:
        return nums[0]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 4:  # 00:05:10:500
        return nums[0] * 3600 + nums[1] * 60 + nums[2] + nums[3] / 1000.0
    raise ValueError(f"无法识别的时间：{value}")


def format_tc(seconds: float) -> str:
    """HH:MM:SS.mmm —— 给界面、清单、日志用。"""
    h, m, s, ms = split_tc(seconds)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def format_tc_short(seconds: float) -> str:
    """HH:MM:SS —— 给文件名里的时码段用。"""
    h, m, s, _ = split_tc(seconds)
    return f"{h:02d}:{m:02d}:{s:02d}"


def format_tc_file(seconds: float) -> str:
    """HH-MM-SS-mmm —— 文件名安全（不含冒号和点）。"""
    h, m, s, ms = split_tc(seconds)
    return f"{h:02d}-{m:02d}-{s:02d}-{ms:03d}"


def safe_name(text: str, limit: int = 40) -> str:
    """文件/目录安全名：去掉非法字符，压缩空白，限制长度。"""
    name = _ILLEGAL.sub("_", str(text)).strip()
    name = re.sub(r"\s+", "_", name)
    name = name.strip("._")
    if not name:
        name = "video"
    if len(name) > limit:
        name = name[:limit].rstrip("._")
    return name


def frame_index(seconds: float, fps: float) -> int:
    return int(round(seconds * fps))


def frame_time(index: int, fps: float) -> float:
    return index / fps if fps else 0.0


def parse_cut_lines(text: str) -> list[float]:
    """解析自定义切点文本，每行一个时间，允许逗号/分号分隔。返回升序去重列表。"""
    cuts: list[float] = []
    for raw in re.split(r"[\r\n,;，；]+", text or ""):
        raw = raw.strip()
        if not raw or raw.startswith("#"):
            continue
        cuts.append(parse_timecode(raw))
    cuts.sort()
    out: list[float] = []
    for c in cuts:
        if not out or abs(c - out[-1]) > 1e-6:
            out.append(c)
    return out


# ---------------------------------------------------------------- 画面内置时间
# 画面时间统一按「时:分:秒」口径解析，返回「当天 0 点起的秒数」以及可选的日期。
_DATE_HEAD = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?")
_CLOCK_SEP = re.compile(r"[:：.．\s]+")
_CLOCK_SEP_DASH = re.compile(r"[:：.．\s\-－]+")
# 时间码内部允许的分隔符（不含 -，因为 - 是区间的分隔符，且日期里也有 -）
_RANGE_SEPS = ("~", "～", "至", "到", "→", "—", "–", "－", "-")


def _tidy(text: str) -> str:
    s = str(text or "").strip()
    for src, dst in (("：", ":"), ("。", "."), ("．", "."), ("　", " ")):
        s = s.replace(src, dst)
    return s


def _clock_seconds(hour: float, minute: float, second: float, text: str) -> float:
    """校验时:分:秒的取值范围，返回当天秒数。"""
    if not (0 <= hour <= 23):
        raise ValueError(f"小时超出 0~23：{text}")
    if not (0 <= minute <= 59):
        raise ValueError(f"分钟超出 0~59：{text}")
    if not (0 <= second < 60):
        raise ValueError(f"秒数超出 0~59：{text}")
    return hour * 3600 + minute * 60 + second


def parse_clock_value(text: str | float | int,
                      dash: bool = False) -> tuple[float, "_dt.date | None"]:
    """解析画面上的日期时间，返回 (当天秒数, 日期或 None)。

    兼容：18:03:30 / 18：03：30 / 18.03.30 / 18 03 30 / 18:03（按时:分）/ 18:03:30.500
         18时03分30秒 / 18点03分 / 180330（时分秒连写）/ 1803（时分连写）
         2026-11-08 18:03:30 / 2026/11/08 18:03:30 / 2026年11月8日 18:03:30
         20261108180330（日期时间连写）

    dash=True 时 18-03-30 也按时间解析（起点/终点是单个值，不会和时间段冲突）；
    时间段文本不能开：那里的 - 是「起-止」的分隔符。
    纯数字但位数不合法（如 183）仍报错，避免把秒数误当画面时间。
    """
    if isinstance(text, (int, float)):
        raise ValueError("画面时间请写成 时:分:秒 形式，不能只写一个数字")
    s = _tidy(text)
    if not s:
        raise ValueError("时间为空")

    day: "_dt.date | None" = None
    head = _DATE_HEAD.search(s)
    if head:
        try:
            day = _dt.date(int(head.group(1)), int(head.group(2)), int(head.group(3)))
        except ValueError as exc:
            raise ValueError(f"日期不合法：{text}") from exc
        s = (s[:head.start()] + " " + s[head.end():]).strip()

    # 1) 带单位：18时03分30秒 / 18点03分 / 3分30秒
    units = _parse_units(s)
    if units is not None:
        return _clock_seconds(*units, text), day

    # 2) 紧凑纯数字：20261108180330 / 180330 / 1803
    digits = re.sub(r"\s+", "", s)
    m14 = re.fullmatch(r"(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?:[.,](\d{1,3}))?",
                       digits)
    if m14:
        year, month, dd, hh, mm, ss = (int(g) for g in m14.groups()[:6])
        frac = m14.group(7) or ""
        try:
            day = day or _dt.date(year, month, dd)
        except ValueError as exc:
            raise ValueError(f"日期不合法：{text}") from exc
        return _clock_seconds(hh, mm, ss + (float("0." + frac) if frac else 0.0),
                              text), day
    m6 = re.fullmatch(r"(\d{2})(\d{2})(\d{2})(?:[.,](\d{1,3}))?", digits)
    if m6:
        frac = m6.group(4) or ""
        return _clock_seconds(int(m6.group(1)), int(m6.group(2)),
                              int(m6.group(3)) + (float("0." + frac) if frac else 0.0),
                              text), day
    m4 = re.fullmatch(r"(\d{2})(\d{2})", digits)
    if m4:
        return _clock_seconds(int(m4.group(1)), int(m4.group(2)), 0.0, text), day

    parts = [p for p in (_CLOCK_SEP_DASH if dash else _CLOCK_SEP).split(s)
             if p.strip() != ""]
    if not parts:
        raise ValueError(f"无法识别的时间：{text}")
    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(f"无法识别的时间：{text}") from exc
    if any(n < 0 for n in nums):
        raise ValueError(f"时间不能为负：{text}")

    if len(nums) == 2:                 # 时:分
        hour, minute, second = nums[0], nums[1], 0.0
    elif len(nums) == 3:               # 时:分:秒
        hour, minute, second = nums
    elif len(nums) == 4:               # 时:分:秒.小数（按小数位数判断精度）
        frac = parts[3].strip()
        hour, minute = nums[0], nums[1]
        second = nums[2] + nums[3] / (10 ** len(frac)) if frac else nums[2]
    elif len(nums) == 1:
        raise ValueError(f"「{text}」缺少分隔符，请写成 时:分:秒（如 18:03:30）")
    else:
        raise ValueError(f"无法识别的时间：{text}")

    return _clock_seconds(hour, minute, second, text), day


def format_clock(seconds: float) -> str:
    """秒数（当天）→ HH:MM:SS。"""
    total = int(round(seconds)) % 86400
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def _parse_one_range(line: str) -> tuple[float, float]:
    """解析单条 `起-止`。逐字符试探切分点，只有两半都能解析成时间才算数。"""
    for i in range(1, len(line)):
        for sep in _RANGE_SEPS:
            if not line.startswith(sep, i):
                continue
            left = line[:i].strip()
            right = line[i + len(sep):].strip()
            if not left or not right:
                continue
            try:
                a, _ = parse_clock_value(left)
                b, _ = parse_clock_value(right)
            except ValueError:
                continue
            if b <= a:
                raise ValueError(f"时间段「{line}」的结束时间必须晚于开始时间")
            return a, b
    raise ValueError(
        f"无法解析时间段「{line}」，请写成 起-止。"
        "时间支持 18:03:30 / 180330 / 18时03分30秒（如 18:03:30-18:04:00）")


def parse_clock_ranges(text: str) -> list[tuple[float, float]]:
    """解析「画面时间」时间段，每行 `起-止`；多段可以用换行、分号或逗号隔开。

    起点和终点都是时:分:秒（或其它支持的写法），因此短横线不会再与时间码冲突；
    但日期里也有短横线，所以逐字符试探切分点，只有两半都能解析成时间才算数。
    """
    out: list[tuple[float, float]] = []
    for raw in re.split(r"[\r\n;；]+", text or ""):
        line = _tidy(raw).strip()
        if not line or line.startswith("#"):
            continue
        try:
            out.append(_parse_one_range(line))
            continue
        except ValueError:
            chunks = [c.strip() for c in re.split(r"[,，]", line) if c.strip()]
            if len(chunks) < 2:
                raise
        # 整行不是单条区间，才按逗号拆（时间内部的小数点/单位不受影响）
        out.extend(_parse_one_range(chunk) for chunk in chunks)

    out.sort()
    for (s1, e1), (s2, _e2) in zip(out, out[1:]):
        if s2 < e1 - 1e-6:
            raise ValueError(
                f"时间段重叠：{format_clock(s1)}-{format_clock(e1)} 与 {format_clock(s2)} 之后")
    return out


def marked_master_range(job: dict):
    """读取任务快照里的主镜头选区，允许画面时钟在 PTS 区间内回拨。"""
    selection = job.get("master_selection")
    if not isinstance(selection, dict) or not isinstance(selection.get("source"), str):
        return None
    try:
        start, end = map(float, selection["pts"])
        clock_start, clock_end = map(float, selection["clock"])
        day = float(selection["day"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if (not selection["source"] or not all(map(math.isfinite, (start, end, clock_start, clock_end, day)))
            or not 0 <= start < end):
        return None
    return selection["source"], (start, end), (clock_start, clock_end), day


def job_clock_ranges(job: dict, fallback: str = "") -> list[tuple[float, float]]:
    selection = marked_master_range(job)
    return [selection[2]] if selection else parse_clock_ranges(job.get("ranges") or fallback)
