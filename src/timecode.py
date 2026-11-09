"""时间码的解析与格式化。

三种表示互相转换：
    秒（float）  ↔  HH:MM:SS.mmm（显示/清单）  ↔  HH-MM-SS-mmm（文件名，全 ASCII）
"""
from __future__ import annotations

import datetime as _dt
import re

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def parse_timecode(value: str | float | int) -> float:
    """解析时间值。支持 '600' / '600.5' / '10:00' / '00:10:00' / '00:10:00.500' / '00-10-00-500'。"""
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace("：", ":")
    if not s:
        raise ValueError("空的时间值")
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

    兼容：5.10 / 5-10 / 5：10 / 5:10 / 05:10 / 00:05:10 / 1:02:03 / 310（纯数字按秒）
    - 1 段 → 秒
    - 2 段 → 分*60 + 秒
    - 3 段 → 时*3600 + 分*60 + 秒
    """
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    s = str(value).strip()
    if not s:
        raise ValueError("时间为空")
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
_CLOCK_SEP = re.compile(r"[:：.．]")
_CLOCK_STRIP = re.compile(r"[\s　]+")
# 时间码内部允许的分隔符（不含 -，因为 - 是区间的分隔符，且日期里也有 -）
_RANGE_SEPS = ("~", "～", "至", "到", "→", "—", "–", "－", "-")


def _tidy(text: str) -> str:
    s = str(text or "").strip()
    for src, dst in (("：", ":"), ("。", "."), ("．", "."), ("　", " ")):
        s = s.replace(src, dst)
    return s


def parse_clock_value(text: str | float | int) -> tuple[float, "_dt.date | None"]:
    """解析画面上的日期时间，返回 (当天秒数, 日期或 None)。

    兼容：18:03:30 / 18：03：30 / 18.03.30 / 18:03（按时:分）/ 18:03:30.500
         2026-11-08 18:03:30 / 2026/11/08 18:03:30 / 2026年11月8日 18:03:30
    纯数字不当作画面时间（无时:分:秒结构时歧义太大，直接报错）。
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

    parts = [p for p in _CLOCK_SEP.split(s) if p.strip() != ""]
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
        raise ValueError(f"「{text}」缺少分隔符，请写成 时:分:秒")
    else:
        raise ValueError(f"无法识别的时间：{text}")

    if not (0 <= hour <= 23):
        raise ValueError(f"小时超出 0~23：{text}")
    if not (0 <= minute <= 59):
        raise ValueError(f"分钟超出 0~59：{text}")
    if not (0 <= second < 60):
        raise ValueError(f"秒数超出 0~59：{text}")
    return hour * 3600 + minute * 60 + second, day


def format_clock(seconds: float) -> str:
    """秒数（当天）→ HH:MM:SS。"""
    total = int(round(seconds)) % 86400
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def parse_clock_ranges(text: str) -> list[tuple[float, float]]:
    """解析「画面时间」时间段，每行 `起-止`。

    起点和终点都是时:分:秒，因此短横线不会再与时间码冲突；
    但日期里也有短横线，所以逐字符试探切分点，只有两半都能解析成时间才算数。
    """
    out: list[tuple[float, float]] = []
    for raw in re.split(r"[\r\n;；]+", text or ""):
        line = _tidy(raw).strip()
        if not line or line.startswith("#"):
            continue

        pair: tuple[float, float] | None = None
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
                pair = (a, b)
                break
            if pair is not None:
                break

        if pair is None:
            raise ValueError(
                f"无法解析时间段「{line}」，请写成 起-止，时间用 时:分:秒（如 18:03:30-18:04:00）")
        out.append(pair)

    out.sort()
    for (s1, e1), (s2, _e2) in zip(out, out[1:]):
        if s2 < e1 - 1e-6:
            raise ValueError(
                f"时间段重叠：{format_clock(s1)}-{format_clock(e1)} 与 {format_clock(s2)} 之后")
    return out
