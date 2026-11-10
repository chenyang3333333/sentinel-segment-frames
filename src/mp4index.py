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

    @property
    def samples(self) -> int:
        return sum(n for n, _d in self.entries)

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
    """读第一条视频轨的 stts。不是 MP4、没有 moov、没有视频轨都返回 None。"""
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
                return TrackIndex(timescale=timescale, entries=entries)
    except OSError:
        return None
    return None
