"""只读 MP4 索引（moov/stts），毫秒级拿到每一帧的显示时长。

为什么不直接用 ffprobe：`-show_packets` 要把整个 mdat 顺序走一遍，实测 6.9GB /
41 分钟的现场素材需要 80 秒；现场四路镜头来回切换时完全不可接受。而 MP4 把每帧的
显示时长记在 moov→trak→mdia→minf→stbl→stts 里，moov 通常只有 1~2MB 并位于文件
末尾，按 box 结构跳读即可，实测 0.0 秒。
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass

from .paths import long_path

_MAX_ENTRIES = 8_000_000          # stts 条目上限，防止坏文件把内存吃光


@dataclass
class TrackIndex:
    """视频轨的 stts 表。(sample_count, delta_ticks) 列表，delta 为每帧占多少 tick。"""

    timescale: int
    entries: list[tuple[int, int]]
    sync_samples: list[int] | None = None    # stss：同步样本（关键帧）的 1 基序号

    @property
    def samples(self) -> int:
        return sum(n for n, _d in self.entries)

    def keyframe_times(self, offset: float = 0.0,
                       fps_hint: float = 0.0) -> list[float]:
        """关键帧的显示时间（秒），与 ffprobe 的 packet=pts_time 里 flags=K 等价。

        stss 里存的是「哪几个样本是同步样本」，配合 stts 的累计时长即可反算出时间，
        不必把 6.9GB 的 mdat 走一遍。没有 stss 说明整条轨都是同步样本（MP4 规范如此），
        这时按每帧返回——实际不会发生，但能让调用方拿到可用结果。
        """
        ts = self.timescale
        if ts <= 0 or not self.entries:
            return []
        total = self.samples
        marks = self.sync_samples
        if marks is None:                    # 规范：无 stss 表示所有样本都是同步样本
            step = 1.0 / (fps_hint or 30.0)
            return [offset + i * step for i in range(total)]

        wanted = set(m for m in marks if 1 <= m <= total)
        if not wanted:
            return []
        out: list[float] = []
        ticks = 0
        index = 0                            # 已经走过的样本数（0 基）
        for count, delta in self.entries:
            first, last = index + 1, index + count     # 本段覆盖的 1 基序号
            if delta <= 0:
                index = last
                continue
            hits = [m for m in wanted if first <= m <= last]
            if not hits:
                ticks += count * delta
                index = last
                continue
            for m in sorted(hits):
                out.append(offset + (ticks + (m - first) * delta) / ts)
            ticks += count * delta
            index = last
        out.sort()
        return out

    @property
    def duration(self) -> float:
        return sum(n * d for n, d in self.entries) / (self.timescale or 1)

    @property
    def base_delta(self) -> int:
        """权重最大的 delta，即这一轨的“一帧”。"""
        weight: dict[int, int] = {}
        for n, d in self.entries:
            weight[d] = weight.get(d, 0) + n
        return max(weight.items(), key=lambda kv: kv[1])[0] if weight else 0

    @property
    def frame_seconds(self) -> float:
        base = self.base_delta
        return base / self.timescale if base and self.timescale else 0.0


def _iter_boxes(f, start: int, end: int):
    """按 box 头跳读，只读 8/16 字节头部，不碰 box 内容。"""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        head = f.read(8)
        if len(head) < 8:
            return
        size = struct.unpack(">I", head[:4])[0]
        typ = head[4:8]
        body = pos + 8
        if size == 1:                       # 64 位长度（mdat 超过 4GB 时必用）
            ext = f.read(8)
            if len(ext) < 8:
                return
            size = struct.unpack(">Q", ext)[0]
            body = pos + 16
        elif size == 0:                     # 一直到文件尾
            size = end - pos
        if size < (body - pos) or pos + size > end:
            return
        yield typ, body, pos + size
        pos += size


def _find(f, start: int, end: int, path: tuple[bytes, ...]):
    for typ, body, stop in _iter_boxes(f, start, end):
        if typ != path[0]:
            continue
        if len(path) == 1:
            return body, stop
        found = _find(f, body, stop, path[1:])
        if found:
            return found
    return None


def _read_mdhd_timescale(f, body: int) -> int:
    f.seek(body)
    head = f.read(32)
    if len(head) < 20:
        return 0
    version = head[0]
    offset = 20 if version == 1 else 12
    if len(head) < offset + 4:
        return 0
    return struct.unpack(">I", head[offset:offset + 4])[0]


def _read_handler(f, body: int) -> bytes:
    f.seek(body)
    head = f.read(12)
    if len(head) < 12:
        return b""
    return head[8:12]


def read_track_index(path: str) -> TrackIndex | None:
    """读第一条视频轨的 stts（必要时连 stss 一起读）。不是 MP4 或没有视频轨返回 None。"""
    try:
        size = os.path.getsize(path)
        with open(long_path(path), "rb") as f:
            moov = None
            for typ, body, stop in _iter_boxes(f, 0, size):
                if typ == b"moov":
                    moov = (body, stop)
                    break
            if moov is None:
                return None

            for typ, body, stop in _iter_boxes(f, *moov):
                if typ != b"trak":
                    continue
                hdlr = _find(f, body, stop, (b"mdia", b"hdlr"))
                if hdlr is None or _read_handler(f, hdlr[0]) != b"vide":
                    continue
                mdhd = _find(f, body, stop, (b"mdia", b"mdhd"))
                stts = _find(f, body, stop, (b"mdia", b"minf", b"stbl", b"stts"))
                if mdhd is None or stts is None:
                    continue
                timescale = _read_mdhd_timescale(f, mdhd[0])
                if timescale <= 0:
                    continue

                f.seek(stts[0])
                head = f.read(8)
                if len(head) < 8:
                    continue
                count = struct.unpack(">I", head[4:8])[0]
                if count <= 0 or count > _MAX_ENTRIES:
                    continue
                raw = f.read(count * 8)
                if len(raw) < count * 8:
                    continue
                entries = [(struct.unpack(">II", raw[i:i + 8])[0],
                            struct.unpack(">II", raw[i:i + 8])[1])
                           for i in range(0, count * 8, 8)]
                if not entries:
                    continue
                stss = _find(f, body, stop, (b"mdia", b"minf", b"stbl", b"stss"))
                return TrackIndex(timescale=timescale, entries=entries,
                                  sync_samples=_read_stss(f, stss))
    except OSError:
        return None
    return None


def _read_stss(f, stss: "tuple[int, int] | None") -> list[int] | None:
    """stss 同步样本表（1 基序号）。没有或读不出来就返回 None（= 全是同步样本）。"""
    if stss is None:
        return None
    try:
        f.seek(stss[0])
        head = f.read(8)
        if len(head) < 8:
            return None
        count = struct.unpack(">I", head[4:8])[0]
        if count <= 0 or count > _MAX_ENTRIES:
            return None
        raw = f.read(count * 4)
        if len(raw) < count * 4:
            return None
        return list(struct.unpack(f">{count}I", raw))
    except OSError:
        return None


def list_keyframe_times(path: str, offset: float = 0.0,
                        fps_hint: float = 0.0) -> list[float] | None:
    """从 MP4 索引直接算关键帧时间；不是 MP4 或读不到索引时返回 None。"""
    index = read_track_index(path)
    if index is None:
        return None
    times = index.keyframe_times(offset=offset, fps_hint=fps_hint)
    return times or None
