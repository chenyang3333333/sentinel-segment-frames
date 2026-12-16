"""逐帧画面检测。事件使用源视频本地 PTS，绝不据此推算丢失帧数。"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .ffmpeg_bin import ffmpeg_path, media_process, supervise

LABELS = {"jump": "疑似跳帧", "repeat": "重复帧", "freeze": "疑似冻结",
          "black": "黑屏", "corrupt": "疑似花屏", "decode": "解码异常",
          "sync": "不同步", "drift": "时钟漂移", "join": "接缝异常",
          "clock": "时间跳变", "drop": "码流丢帧", "dup": "时间戳重复", "sparse": "降帧"}
COLORS = {"jump": "#ff555f", "repeat": "#ffa34f", "freeze": "#ff912b",
          "black": "#808998", "corrupt": "#a2a9af", "decode": "#a2a9af",
          "sync": "#4baaff", "drift": "#4baaff", "join": "#ff6262", "clock": "#ffd34e"}
# 每种事件属于扫描设置里的哪个检测项，轨道显示按它筛选。
CHECK_OF = {"clock": "clock", "drop": "drop", "dup": "drop", "sparse": "drop",
            "decode": "drop",
            "jump": "jump", "freeze": "freeze", "repeat": "freeze",
            "black": "black", "corrupt": "black",
            "sync": "sync", "drift": "sync", "join": "join"}
DEFAULT_CHECKS = ("clock", "drop", "jump", "freeze", "black", "sync", "join")


def check_of(kind) -> str:
    """事件类型对应的检测项；未知类型按码流丢帧处理。"""
    return CHECK_OF.get(str(kind or ""), "drop")


@dataclass(frozen=True)
class Options:
    mode: str = "smart"
    sensitivity: str = "normal"
    checks: tuple = DEFAULT_CHECKS
    gpu: bool = True
    cache: bool = True
    freeze: float = 0.5
    encoder: str = "cpu"
    threads: int = 2
    sessions: int = 1
    automatic: bool = False

    @property
    def backend(self):
        if not self.gpu:
            return ""
        enc = self.encoder.lower()
        if "nvenc" in enc or "nvidia" in enc:
            return "cuda"
        if any(k in enc for k in ("qsv", "amf", "intel", "amd")):
            return "d3d11va"
        return ""

    @property
    def enabled(self):
        return self.mode != "fast" and bool(set(self.checks) & {"jump", "freeze", "black", "join"})


def event(kind, pts, span=0, level="复核", detail=""):
    return dict(kind=kind, pts=round(max(0., float(pts)), 5), span=round(max(0., float(span)), 5),
                level=level, detail=detail, visual=True)


def event_key(ev):
    return f"{ev.get('kind', 'drop')}:{float(ev.get('pts', 0)):.4f}"


def seams(path):
    from .joiner import join_report_path, _private_join_report
    report = join_report_path(path)
    if not os.path.isfile(report):
        report = _private_join_report(path, path)
    result = []
    try:
        with open(report, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                pos = float(row["接缝位置(s)"])
                if pos > 0:
                    result.append((pos, float(row.get("与前段间隔(s)") or 0),
                                   float(row.get("补黑帧(s)") or 0)))
    except (OSError, ValueError, KeyError, csv.Error, TypeError):
        pass
    return result


def clock_events(records, paths, options):
    """按相对起始偏移比较各路，保留原始起录时间差，不把晚开机当成漂移。"""
    anchors = [(p, records.get(p, {}).get("anchor")) for p in paths]
    anchors = [(p, a) for p, a in anchors if getattr(a, "ok", False)]
    result = {p: [] for p in paths}
    threshold = {"low": 1.5, "high": .5}.get(options.sensitivity, .8)
    for p, anchor in anchors:
        if "clock" in options.checks:
            for item in anchor.jump_events():
                result[p].append(event("clock", item["pts"], 0, "明确",
                                       f"画面时间变化 {item['delta']:+.2f} 秒"))
        if "sync" not in options.checks:
            continue
        for item in anchor.slow_drift_events(threshold):
            result[p].append(event("drift", item["pts"], detail=f"累计偏移 {item['delta']:+.2f} 秒"))
        ref, master = anchors[0]
        if p != ref:
            for item in anchor.relative_drift_events(master, threshold):
                result[p].append(event("sync", item["pts"], level="疑似",
                                       detail=f"相对 {os.path.basename(ref)} 偏移变化 {item['delta']:+.2f} 秒"))
    return result


def findings(data):
    ignored = set(data.get("scan_ignored") or [])
    for ev in (data.get("visual") or []) + (data.get("timing") or []):
        if event_key(ev) not in ignored:
            yield ev
    for d in data.get("defects") or []:
        if not isinstance(d, dict) or "pts" not in d:
            continue
        ev = event(d.get("kind", "drop"), d["pts"], d.get("span", 0), "明确",
                   f"估算缺 {d.get('missing', 0)} 帧" if d.get("kind") != "dup" else "时间戳重复")
        if event_key(ev) not in ignored:
            yield ev


class Detector:
    """低成本全帧筛查，运动突变才计算局部光流，保留前后两秒的运动统计。"""
    def __init__(self, options, fps, joins=()):
        self.opt = options
        self.fps = max(1, fps or 30)
        self.factor = {"high": .7, "low": 1.5}.get(options.sensitivity, 1.)
        self.motion = deque(maxlen=max(6, min(480, int(2 * self.fps))))
        self.pending = deque()
        self.events = []
        self.last = self.before = None
        self.prev_pts = 0.
        self.still = self.black = None
        self.joins = deque(joins if "join" in options.checks else [])
        self.last_by_kind = {}
        self.truncated = False

    def add(self, ev):
        last = self.last_by_kind.get(ev["kind"])
        end = ev["pts"] + ev["span"]
        if last and 0 <= ev["pts"] - last["pts"] <= last["span"] + .12:
            last["span"] = max(last["span"], end - last["pts"])
            return
        if len(self.events) >= 4000:
            self.truncated = True
            return
        self.events.append(ev)
        self.last_by_kind[ev["kind"]] = ev

    def _flow(self, image):
        import cv2
        import numpy as np
        if self.before is None:
            return False
        points = cv2.goodFeaturesToTrack(self.last, 100, .015, 6)
        if points is None or len(points) < 5:
            return False
        opts = dict(winSize=(15, 15), maxLevel=2)
        a, good, _ = cv2.calcOpticalFlowPyrLK(self.last, self.before, points, None, **opts)
        b, valid, _ = cv2.calcOpticalFlowPyrLK(self.last, image, points, None, **opts)
        keep = (valid & good).ravel().astype(bool)
        if keep.sum() < 5:
            return False
        old, new = (points-a)[keep, 0], (b-points)[keep, 0]
        # 只有特征分布覆盖背景时才减去相机整体运动。否则中值就是主体运动。
        spread = np.ptp(points[keep, 0], axis=0)
        if spread[0] > .55*image.shape[1] and spread[1] > .45*image.shape[0]:
            old -= np.median(old, axis=0)
            new -= np.median(new, axis=0)
        speed = np.linalg.norm(old, axis=1)
        moving = ((speed > .45) & (np.sum(old*new, axis=1) > 0)
                  & (np.linalg.norm(new, axis=1) > np.maximum(1.6, speed*1.65)))
        return int(moving.sum()) >= 3

    def _confirm(self, t, final=False):
        while self.pending and (final or t - self.pending[0][0] >= 2):
            pos, score, baseline, flow, seam = self.pending.popleft()
            following = [v for p, v in self.motion if pos < p <= pos+2]
            normal = max(baseline, sum(following)/max(1, len(following)), .001)
            if flow or score > max(.035, normal*3.5*self.factor) or (seam and score > .02):
                self.add(event("join" if seam else "jump", pos, 1/self.fps,
                               "疑似" if flow else "复核",
                               "局部运动轨迹突变" if flow else "相邻画面变化异常，需排除遮挡或切镜"))

    def feed(self, t, frame):
        import cv2
        import numpy as np
        h, w = frame.shape
        # 避开上下方时间水印；缩小后抑制暗光噪点。
        image = cv2.GaussianBlur(frame[h//10:h-h//10], (3, 3), 0)
        mean, std = (float(v[0, 0]) for v in cv2.meanStdDev(image))
        dark = mean < 12 and std < 7
        if "black" in self.opt.checks:
            if dark and self.black is None:
                self.black = t
            elif not dark and self.black is not None:
                self.add(event("black", self.black, t-self.black, "疑似", "低亮度且缺少纹理"))
                self.black = None
        if self.last is not None:
            delta = mean - self.last_mean
            adjusted = cv2.add(self.last, round(delta)) if abs(delta) > 2 else self.last
            diff = cv2.absdiff(image, adjusted)
            score = cv2.countNonZero(cv2.threshold(diff, 14*self.factor, 255, cv2.THRESH_BINARY)[1])/diff.size
            baseline = self.average
            while self.joins and self.joins[0][0] < t-2:
                self.joins.popleft()
            seam = bool(self.joins and abs(self.joins[0][0]-t) <= 2)
            if "freeze" in self.opt.checks:
                if not dark and abs(delta) < 1 and cv2.mean(diff)[0] < .6*self.factor and score < .0002:
                    if self.still is None:
                        self.still = (self.prev_pts, baseline)
                elif self.still is not None:
                    start, previous = self.still
                    span = self.prev_pts - start
                    if previous > .002 and score > .002 and span > .4/self.fps:
                        kind = "freeze" if span >= self.opt.freeze-.1/self.fps else "repeat"
                        self.add(event(kind, start, span, "疑似" if kind == "freeze" else "复核",
                                       "运动中出现连续近似帧"))
                    self.still = None
            if not dark and abs(delta) < 28 and self.before is not None:
                if "black" in self.opt.checks and score > .12:
                    # 周期性块边界能量突增才提示，普通高纹理场景不直接判花屏。
                    raw = frame[h//10:h-h//10]
                    edges = cv2.absdiff(raw[:, 1:], raw[:, :-1])
                    if cv2.mean(edges[:, 7::8])[0] > 4 * max(4, cv2.mean(edges)[0]):
                        self.add(event("corrupt", t, 1/self.fps, detail="异常块边界"))
                ratio = 1.15 if self.opt.mode == "deep" else 1.30
                if ("jump" in self.opt.checks or seam) and score > max(.002*self.factor, baseline*ratio):
                    flow = self._flow(image) if baseline > .0005 else False
                    self.pending.append((t, score, baseline, flow, seam))
            self._confirm(t)
            self.motion.append((t, score))
            self.average = .83*baseline + .17*score
        else:
            self.average = 0.
        self.before, self.last, self.last_mean, self.prev_pts = self.last, image, mean, t

    def finish(self):
        self._confirm(self.prev_pts, True)
        end = self.prev_pts + 1/self.fps
        if self.black is not None:
            self.add(event("black", self.black, end-self.black, "疑似", "低亮度且缺少纹理"))
        if self.still and self.still[1] > .002 and end-self.still[0] >= self.opt.freeze:
            self.add(event("freeze", self.still[0], end-self.still[0], detail="运动后静止至片尾"))
        return self.events


def fingerprint(path):
    st = os.stat(path)
    with open(path, "rb") as f:
        head = f.read(65536)
        f.seek(max(0, st.st_size - 65536))
        content = hashlib.blake2b(head + f.read(65536), digest_size=12).hexdigest()
    return [os.path.normcase(os.path.abspath(path)), st.st_size, st.st_mtime_ns, content]


def _decode(path, opts, backend, start, cancel, detector, on_frame):
    import numpy as np
    from queue import Queue, Empty
    w, h = (480, 270) if opts.mode == "deep" else (320, 180)
    cmd = [ffmpeg_path(), "-nostdin", "-hide_banner", "-nostats", "-loglevel", "info",
           "-threads", str(opts.threads), "-filter_threads", "1"]
    if backend:
        cmd += ["-hwaccel", backend]
    if start:
        cmd += ["-ss", f"{start:.6f}"]
    cmd += ["-i", path, "-map", "0:v:0", "-an", "-sn",
            "-vf", f"scale={w}:{h}:flags=area,format=gray,showinfo=checksum=0",
            "-fps_mode", "passthrough", "-c:v", "rawvideo", "-threads", "1",
            "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"]
    pts = Queue()
    errors = deque(maxlen=6)
    pattern = re.compile(rb"pts_time:\s*([-+.\deE]+)")
    with media_process(cmd, cancel=cancel, kind="gpu" if backend else "heavy",
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       stdin=subprocess.DEVNULL, bufsize=w*h*2) as proc:
        def read_log():
            try:
                for line in proc.stderr:
                    if b"showinfo" in line:
                        match = pattern.search(line)
                        if match:
                            pts.put(start + float(match[1]))
                    elif any(term in line.lower() for term in (b"error", b"corrupt", b"invalid", b"failed")):
                        errors.append(line.decode("utf-8", "replace").strip()[:180])
            except (OSError, ValueError):
                return

        drain = threading.Thread(target=read_log, daemon=True)
        drain.start()
        beat = [time.monotonic()]
        threading.Thread(target=supervise, args=(proc, beat, cancel, 90, 0, beat[0],
                                                "画面扫描"), daemon=True).start()
        count = 0
        while not cancel.is_set():
            data = proc.stdout.read(w*h)
            if not data:
                break
            if len(data) != w*h:
                raise RuntimeError("解码输出不完整")
            try:
                t = pts.get(timeout=3)
            except Empty:
                raise RuntimeError("没有读到解码帧时间戳")
            if errors:
                detector.add(event("decode", t, level="疑似", detail=errors[-1]))
                errors.clear()
            beat[0] = time.monotonic()
            detector.feed(t, np.frombuffer(data, np.uint8).reshape(h, w))
            count += 1
            on_frame(t, beat)
        if cancel.is_set():
            raise InterruptedError("画面扫描已停止")
        rc = proc.wait(timeout=12)
        drain.join(2)
        if rc or not count:
            raise RuntimeError(errors[-1] if errors else f"视频解码失败，退出码 {rc}")
        if errors:
            detector.add(event("decode", detector.prev_pts, level="疑似", detail=errors[-1]))
    return count


def scan_video(path, duration, fps, options, progress, cancel, paused, force=False,
               cache_root=None, current=None):
    """按源时间保存检查点。恢复时回读运动上下文；硬解失败后从头用 CPU 核验。"""
    from .paths import cache_dir
    from dataclasses import asdict
    if not options.enabled:
        return [], "快速模式"
    joins = seams(path) if "join" in options.checks else []
    signature = fingerprint(path)
    parameters = asdict(options)
    for field in ("threads", "sessions", "automatic"):
        parameters.pop(field)
    key = hashlib.sha256(json.dumps([5, signature, parameters, joins, fps],
                                    sort_keys=True).encode()).hexdigest()
    target = Path(cache_root or cache_dir(), "visual", key + ".json")
    saved = {}
    if options.cache and not force:
        try:
            saved = json.loads(target.read_text(encoding="utf8"))
            if not isinstance(saved, dict) or not isinstance(saved.get("events"), list):
                saved = {}
        except (OSError, ValueError):
            pass
        if saved.get("complete"):
            progress(1., "画面缓存")
            return saved["events"], "画面缓存 · " + saved.get("engine", "")
    start = max(0., float(saved.get("position", 0))-4)
    previous = [e for e in saved.get("events", []) if e["pts"] < start+2] if start else []
    def write(result, position, complete, engine):
        if not options.cache:
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(dict(complete=complete, position=position, events=result,
                                           engine=engine), ensure_ascii=False), encoding="utf8")
            os.replace(tmp, target)
        except OSError:
            pass

    backend = "" if options.automatic and 0 < duration <= 10 else options.backend
    reason = ""
    while True:
        detector = Detector(options, fps, joins)
        engine = backend.upper() if backend else "CPU" + reason
        checkpoint = start
        last = -1.
        def merged(events):
            return previous + [e for e in events if not start or e["pts"] >= start+2]
        def tick(t, beat):
            nonlocal last, checkpoint
            if paused.is_set() or t-last >= .5:
                while paused.is_set():
                    beat[0] = time.monotonic()
                    if cancel.wait(.15):
                        raise InterruptedError("画面扫描已停止")
                if current is not None and current() != options:
                    raise InterruptedError("扫描参数已变化")
                last = t
                progress(min(.99, t/max(.1, duration)), engine)
                if t-checkpoint >= 30:
                    checkpoint = t
                    safe = min(t, detector.black if detector.black is not None else t,
                               detector.still[0] if detector.still else t)
                    write(merged(detector.events), safe, False, engine)
        try:
            count = _decode(path, options, backend, start, cancel, detector, tick)
            if backend and (any(e["kind"] == "decode" for e in detector.events)
                            or duration and detector.prev_pts < duration-max(2, duration*.01)):
                raise RuntimeError("硬解提前结束")
            break
        except InterruptedError:
            raise
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            if not backend:
                raise
            reason = f"（{backend} 不可用，已回退：{str(exc)[:80]}）"
            backend, start, previous = "", 0., []
            progress(0., "硬解失败，CPU 重扫")
    if fingerprint(path) != signature:
        raise RuntimeError("素材扫描期间发生变化，结果未保存")
    result = merged(detector.finish())
    if duration and detector.prev_pts < duration-max(2, duration*.01):
        result.append(event("decode", detector.prev_pts, duration-detector.prev_pts,
                            "疑似", "解码提前结束，需核对文件时长"))
    for pos, gap, fill in joins:
        if abs(gap) > .04 or fill:
            result.append(event("join", pos, fill, "明确" if fill else "复核",
                                f"合并接缝间隔 {gap:+.3f} 秒，补画面 {fill:.3f} 秒"))
    if detector.truncated:
        engine += "（异常过多，明细已截断）"
    result.sort(key=lambda e: e["pts"])
    write(result, duration, True, engine)
    progress(1., engine)
    return result, f"{engine} · 本次解码 {count} 帧"


def saved_findings(root, files):
    """只把文件签名一致的本套结果用于输出控制。"""
    from .session_backup import load_session_snapshot, with_scan_records
    from .clock import ClockAnchor
    records = (with_scan_records(root, load_session_snapshot(batch_dir=root)) or {}).get("scan_records", {})
    out = {}
    for path in files:
        data = records.get(path) or {}
        if not data.get("scan_signature"):
            continue
        try:
            if data["scan_signature"] != fingerprint(path):
                continue
            anchor = ClockAnchor.from_dict(data["anchor"]) if data.get("anchor") else None
            out[path] = (anchor, data.get("duration") or 0., list(findings(data)))
        except (OSError, TypeError, ValueError, KeyError):
            continue
    return out


def serious_overlap(job, records):
    from .timecode import marked_master_range, job_clock_ranges
    from .clock import clock_ranges_to_pts
    selected = marked_master_range(job)
    for path, (anchor, duration, events) in records.items():
        if selected and selected[0] == path:
            ranges = [selected[1]]
        elif anchor and anchor.ok and duration:
            ranges = clock_ranges_to_pts(job_clock_ranges(job), anchor, duration)[0]
        else:
            continue
        for ev in events:
            if ev["level"] == "明确" and any(
                    ev["pts"] < b and ev["pts"]+ev["span"] >= a for a, b in ranges):
                return f"{os.path.basename(path)} {ev['pts']:.3f}s {LABELS.get(ev['kind'], '异常')}"
    return ""


def excluded_samples(events, pairs, start, fps):
    """记录原采样序号和跳过原因，时间区间使用左闭右开。"""
    excluded = []
    for seq, off in pairs:
        t = start + off
        for ev in events:
            if ev["pts"] <= t < ev["pts"] + max(ev["span"], 1/max(1., fps)):
                excluded.append({"seq": seq, "pts": t, "reason": LABELS.get(ev["kind"], "异常")})
                break
    return excluded
