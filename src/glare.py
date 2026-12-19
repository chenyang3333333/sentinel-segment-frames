"""片头强光时，仅为扫描提供辅助时钟。分段和抽帧仍独立核对原画面。"""
import datetime as dt
import os
import re
import subprocess

from . import clock


def _partial(text, reference):
    """日期、小时和可辨认的秒数必须相符，单帧残缺文本不能独立定时。"""
    text = clock._normalize(text)
    date = clock._DT_RE.search(text)
    if not date or tuple(map(int, date.groups())) != (reference.year, reference.month, reference.day):
        return False
    tail = text[date.end():].strip()
    if not tail.startswith(reference.strftime("%H")):
        return False
    full = clock.parse_osd_text(text)
    if full:
        return full == reference
    suffix = re.search(r"(\d{1,2})$", tail[2:])
    if not suffix:
        return False
    digits = suffix[1]
    if ":" not in tail and len(tail) == 4:
        return False
    return reference.strftime("%S").endswith(digits)


def _references(path, peers):
    """只使用调用者提供的同套镜头，拒绝重复路径或互相矛盾的读数。"""
    seen = {os.path.normcase(os.path.abspath(path))}
    refs = []
    for source in peers:
        key = os.path.normcase(os.path.abspath(source))
        if key in seen:
            continue
        seen.add(key)
        try:
            _, images = clock.grab_head_frames(source, 1)
            if not images:
                continue
            reader = clock._Ocr()
            value, score = reader.read_scored(images[0])
            if value and reader.roi and (score or 0) >= .8:
                refs.append((value, reader.roi, reader.size, source, reader))
        except (OSError, RuntimeError, subprocess.SubprocessError):
            continue
    if len(refs) < 2 or len({x[0] for x in refs}) != 1:
        return None
    return refs


class _LocalReader:
    """借用水印位置；每个时间值都从本路帧读取。"""
    def __init__(self, roi, size, refs):
        self.reader = clock._Ocr()
        self.roi, self.size = roi, size
        self.refs = [(path, reader, clock.load_cached_clock(path))
                     for _, _, _, path, reader in refs]
        self.checked = {}

    def confirm(self, pts, epoch):
        """大幅变时至少要有两路支持。只否决可疑时间，不替换本路时间。"""
        votes = 0
        for path, reader, anchor in self.refs:
            if (anchor and anchor.scanned and not anchor.assisted
                    and anchor.scan_version == clock._SCAN_VERSION):
                values = [anchor.osd_epoch_at(max(0., pts + shift)) for shift in (-2, 0, 2)]
            else:
                key = (path, round(pts))
                if key not in self.checked:
                    try:
                        pos, image = clock.grab_frame_at(path, key[1])
                        value, score = reader.read_scored(image)
                        self.checked[key] = (value.timestamp() - pos
                                             if value and (score or 0) >= .8 else None)
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        self.checked[key] = None
                offset = self.checked[key]
                values = [] if offset is None else [offset + pts]
            if any(abs(epoch - value) <= 3 for value in values):
                votes += 1
                if votes >= 2:
                    return True
        return False

    def text(self, png):
        image = clock._decode(png)
        if image is None:
            return ""
        h, w = image.shape[:2]
        sy, sx = h / self.size[0], w / self.size[1]
        if abs(sx - sy) > .01:
            return ""
        self.reader.roi = tuple(round(v * scale) for v, scale in
                                zip(self.roi, (sx, sy, sx, sy)))
        text, score = self.reader._rec_in_roi_scored(image)
        return text if (score or 0) >= .8 else ""

    def read(self, png):
        return clock.parse_osd_text(self.text(png))


def _transition(pts, frames, reader, base):
    """两侧均须多帧支持，变秒位置必须由本路相邻帧证明。"""
    after = base + dt.timedelta(seconds=1)
    matches = []
    for i, image in enumerate(frames[:len(pts)]):
        text = reader.text(image)
        if _partial(text, base):
            matches.append((i, 0))
        elif _partial(text, after):
            matches.append((i, 1))
    before = [i for i, value in matches if not value]
    later = [i for i, value in matches if value]
    if len(before) < 3 or len(later) < 3 or later[0] != before[-1] + 1:
        return None
    t = pts[later[0]]
    if not 0 < t - pts[before[-1]] <= .1 or t > 1.1:
        return None
    return clock.ClockAnchor(ok=True, assisted=True, first_osd=str(base), first_pts=pts[0],
                             offset=after.timestamp() - t, jump_pts=t,
                             jump_error=t - pts[before[-1]],
                             message=f"辅助校准：同套镜头核对日期时间，本路 {t:.3f} 秒变秒")


def _forward(path, duration, say):
    """寻找两处独立完整读数。反推值仅用于定位，之前的区间保留盲区。"""
    reader = clock._Ocr()
    probes = {2., 5., 15., 30., 60., 120., 300., 600., 900.}
    probes.update(duration * fraction for fraction in (.25, .5, .75, .9))
    for t in sorted(v for v in probes if 1.5 <= v < duration - 1.3):
        say(f"向后核对画面时间 {t:.1f} 秒")
        try:
            p, image = clock.grab_frame_at(path, t)
            first, score = reader.read_scored(image)
            if not first or (score or 0) < .85:
                continue
            q, image = clock.grab_frame_at(path, t + 1)
            second, score = reader.read_scored(image)
            if (second != first + dt.timedelta(seconds=1) or (score or 0) < .85
                    or abs(q - p - 1) > .1):
                continue
        except (OSError, RuntimeError, subprocess.SubprocessError):
            continue
        return clock.ClockAnchor(ok=True, assisted=True, first_osd=str(first),
                                 first_pts=p, offset=first.timestamp() - p, jump_error=1.,
                                 scan_blind_ranges=[[0., p]],
                                 message=f"辅助校准：从 {p:.2f} 秒反推，片头时间待核对"), reader
    return None


def recover_clock(path, duration, pts, frames, peers, say):
    refs = _references(path, peers)
    if refs:
        base, roi, size, _, _ = refs[0]
        reader = _LocalReader(roi, size, refs)
        anchor = _transition(pts, frames, reader, base)
        if anchor:
            return anchor, reader
    return _forward(path, duration, say)
