"""自绘控件：时间轴、视频预览、缩略图网格、可拖拽队列表。"""
from __future__ import annotations

import os
import threading

from PyQt6.QtCore import (QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt,
                          QThreadPool, QTimer, QUrl, QRunnable, pyqtSignal)
from PyQt6.QtGui import QColor, QFont, QIcon, QImage, QPainter, QPen, QPixmap, QTransform
from PyQt6.QtWidgets import (QAbstractItemView, QComboBox, QHBoxLayout, QLabel,
                             QLineEdit, QListWidget, QListWidgetItem, QPushButton,
                             QSizePolicy, QSlider, QStackedWidget, QStyle, QTableWidget,
                             QVBoxLayout, QWidget)

from ..paths import long_path
from ..timecode import format_tc, format_tc_short, parse_timecode

try:
    import cv2  # type: ignore
except Exception:  # pragma: no cover
    cv2 = None

try:
    from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
    from PyQt6.QtMultimediaWidgets import QVideoWidget
    HAS_MM = True
except Exception:  # pragma: no cover
    HAS_MM = False

IMG_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".ts", ".m2ts", ".mts", ".dav", ".flv", ".wmv"}


class TimecodeEdit(QLineEdit):
    """接受 '00:10:00' 或 '600' 的时间输入框。"""

    def __init__(self, seconds: float = 600.0, parent=None):
        super().__init__(parent)
        self.setPlaceholderText("HH:MM:SS 或 秒数")
        self.set_seconds(seconds)
        self.editingFinished.connect(self._normalize)

    def seconds(self) -> float:
        try:
            return max(0.0, parse_timecode(self.text()))
        except Exception:
            return 0.0

    def set_seconds(self, value: float) -> None:
        self.setText(format_tc_short(value))

    def _normalize(self) -> None:
        try:
            self.setText(format_tc_short(parse_timecode(self.text())))
        except Exception:
            pass


class MarkSlider(QSlider):
    """播放进度条：在轨道上画出标记片段的选中区间与首尾两个标记。"""

    IN_COLOR = QColor("#ffb020")
    OUT_COLOR = QColor("#7bdc8a")

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self._duration = 0.0
        self._marks: tuple[float, float] | None = None

    def set_duration(self, seconds: float) -> None:
        self._duration = max(0.0, float(seconds or 0.0))
        self.update()

    def set_marks(self, start: float | None, end: float | None) -> None:
        if (start is None or end is None or self._duration <= 0
                or end <= start):
            self._marks = None
        else:
            self._marks = (float(start), float(end))
        self.update()

    def _x_of(self, seconds: float) -> float:
        half = max(1.0, self.style().pixelMetric(
            QStyle.PixelMetric.PM_SliderLength, None, self) / 2.0)
        span = max(1.0, self.width() - 2 * half)
        t = max(0.0, min(seconds, self._duration))
        return half + (t / self._duration) * span

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if not self._marks or self._duration <= 0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        x0, x1 = self._x_of(self._marks[0]), self._x_of(self._marks[1])
        mid = self.height() / 2.0
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 176, 32, 95))
        p.drawRoundedRect(QRectF(x0, mid - 3.0, max(1.0, x1 - x0), 6.0), 3.0, 3.0)
        for x, color in ((x0, self.IN_COLOR), (x1, self.OUT_COLOR)):
            p.setPen(QPen(color, 2))
            p.drawLine(QPointF(x, mid - 6), QPointF(x, mid + 6))


class TimelineWidget(QWidget):
    """整片时间轴：段块、关键帧刻度、切点、标记首尾、画面时钟跳变、码流丢帧。"""

    seekRequested = pyqtSignal(float)
    markMoved = pyqtSignal(str, float)      # "in"/"out", 视频内秒数（拖动中）
    markReleased = pyqtSignal(str, float)   # 松手时再发一次，用于提交区间

    PAD = 10
    JUMP_FORWARD = QColor("#ff6b5a")        # 画面时钟前跳：那段时间的画面不存在
    JUMP_BACKWARD = QColor("#ffb020")       # 画面时钟回退：那段时间的画面会重复
    DEFECT = QColor("#c07bff")              # 码流丢帧：这几帧真的没录上

    def __init__(self, parent=None):
        super().__init__(parent)
        self.duration = 0.0
        self.keyframes: list[float] = []
        self.segments: list = []
        self.jumps: list[dict] = []
        self.defects: list[dict] = []
        self._marks: list[dict] = []
        self.playhead = 0.0
        self.mark_in: float | None = None
        self.mark_out: float | None = None
        self._drag: str | None = None
        self._hover_x: int | None = None
        self.setMinimumHeight(96)
        self.setMouseTracking(True)

    def set_media(self, duration: float, keyframes: list[float] | None = None) -> None:
        self.duration = max(0.0, duration)
        self.keyframes = list(keyframes or [])
        self.playhead = 0.0
        self.jumps = []
        self.defects = []
        self._marks = []
        self.update()

    def set_segments(self, segments: list) -> None:
        self.segments = list(segments or [])
        self.update()

    def set_jumps(self, events: list | None) -> None:
        """画面时钟跳变事件（来自 ClockAnchor.jump_events）。"""
        self.jumps = [e for e in (events or []) if isinstance(e, dict)]
        self._rebuild_marks()
        self.update()

    def set_defects(self, events: list | None) -> None:
        """码流丢帧事件（来自 IntegrityReport.defects 转成的 dict）。"""
        self.defects = [e for e in (events or []) if isinstance(e, dict)]
        self._rebuild_marks()
        self.update()

    def set_marks(self, start: float | None, end: float | None) -> None:
        self.mark_in = None if start is None else float(start)
        self.mark_out = None if end is None else float(end)
        self.update()

    def set_playhead(self, seconds: float) -> None:
        self.playhead = max(0.0, min(seconds, self.duration or seconds))
        self.update()

    def _x(self, t: float) -> int:
        if self.duration <= 0:
            return self.PAD
        span = max(1, self.width() - 2 * self.PAD)
        return int(self.PAD + (t / self.duration) * span)

    def _t(self, x: int) -> float:
        span = max(1, self.width() - 2 * self.PAD)
        return max(0.0, min(self.duration, (x - self.PAD) / span * self.duration))

    def _hit(self, x: int) -> str | None:
        """判断鼠标是否压在首/尾标记上（6px 热区）。"""
        if self.duration <= 0:
            return None
        for name, value in (("in", self.mark_in), ("out", self.mark_out)):
            if value is not None and abs(self._x(value) - x) <= 6:
                return name
        return None

    def _rebuild_marks(self) -> None:
        """把两类事件统一成可绘制的标记：时钟跳变（9px 竖带）与码流丢帧（紫色区间）。

        按严重程度排序后再决定谁先占标签道——跳变永远优先，丢帧只给缺 2 帧以上
        的、且最多 12 个标出帧数，否则几百处碎丢帧会把轨道写成一片。
        """
        marks: list[dict] = []
        for ev in self.jumps:
            try:
                pts = float(ev.get("pts") or 0.0)
                delta = float(ev.get("delta") or 0.0)
            except (TypeError, ValueError):
                continue
            marks.append({
                "pts": pts, "span": 0.0, "anchor": "center", "width": 9,
                "alpha": 58, "dash": True,
                "color": self.JUMP_FORWARD if delta >= 0 else self.JUMP_BACKWARD,
                "text": ("+" if delta >= 0 else "-") + f"{abs(delta):.0f}s",
                "tip": self._jump_tip(ev), "rank": 1e9, "kind": "jump",
            })

        for ev in self.defects:
            try:
                pts = float(ev.get("pts") or 0.0)
                missing = int(ev.get("missing") or 0)
                span = float(ev.get("span") or 0.0)
            except (TypeError, ValueError):
                continue
            marks.append({
                "pts": pts, "span": max(0.0, span), "anchor": "start", "width": 2,
                "alpha": 78, "dash": False, "color": self.DEFECT,
                "text": f"缺{missing}帧" if missing >= 6 else "",
                "tip": self._defect_tip(ev), "rank": float(missing), "kind": "defect",
                "missing": missing,
            })

        marks.sort(key=lambda m: (-m["rank"], m["pts"]))
        labelled = 0
        for m in marks:
            if m["kind"] != "defect" or not m["text"]:
                continue
            labelled += 1
            if labelled > 12:
                m["text"] = ""
        self._marks = marks

    @staticmethod
    def _defect_tip(ev: dict) -> str:
        missing = int(ev.get("missing") or 0)
        span = float(ev.get("span") or 0.0)
        pts = float(ev.get("pts") or 0.0)
        kind = str(ev.get("kind") or "drop")
        if kind == "dup":
            body = ["时间戳重复：这一帧的显示时长为 0",
                    f"码流位置 {format_tc(pts)}",
                    "播放时可能在这里卡一下；切段不受影响"]
        else:
            head = ("帧率不足" if kind == "sparse" else "丢帧")
            body = [f"{head} {missing} 帧" + (f"，持续 {span:.2f} 秒" if span > 0 else ""),
                    f"码流位置 {format_tc(pts)}"]
            body.append("这一段画面码流里没有，切开后画面会直接跳到后面；"
                        "要连续画面请避开这里" if kind != "sparse" else
                        "这一段帧率低于标称，动作会一顿一顿的")
        return "\n".join(body)

    def _mark_at(self, x: int) -> dict | None:
        """鼠标落在哪个标记上（7px 热区）。"""
        if self.duration <= 0 or not self._marks:
            return None
        best, dist = None, 8
        for m in self._marks:
            left = self._x(m["pts"])
            right = left + 2
            if m["span"] > 0:
                right = max(right, self._x(m["pts"] + m["span"]))
            elif m["anchor"] == "center":
                left, right = left - 4, left + 5
            d = 0 if left <= x <= right else min(abs(x - left), abs(x - right))
            if d <= dist:
                best, dist = m, d
        return best

    @staticmethod
    def _jump_tip(ev: dict) -> str:
        delta = float(ev.get("delta") or 0.0)
        pts = float(ev.get("pts") or 0.0)
        before = str(ev.get("before") or "")[-8:]
        after = str(ev.get("after") or "")[-8:]
        head = "画面时钟前跳" if delta >= 0 else "画面时钟回退"
        body = [f"{head} {abs(delta):.0f} 秒",
                f"{before} → {after}",
                f"码流位置 {format_tc(pts)}"]
        body.append("被跳过的这几秒画面在码流里并不存在，跨跳变的段会按真实内容收短"
                    if delta >= 0 else
                    "画面时间被拨回，这几秒内容会重复出现一次")
        return "\n".join(body)

    def _tick_step(self) -> float:
        for step in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200):
            if self.duration / step * 70 <= max(1, self.width() - 2 * self.PAD) or step >= self.duration:
                return float(step)
        return 3600.0

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        # 底色按圆角画，外面一圈细边，和分组框区分开
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#191c20"))
        p.drawRoundedRect(QRectF(0, 0, w, h), 6, 6)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor("#2e333a"), 1))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), 6, 6)

        top, bottom = 24, h - 18
        if self.duration <= 0:
            p.setPen(QColor("#6b737b"))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "载入视频后显示时间轴")
            return

        # 段块
        p.setPen(Qt.PenStyle.NoPen)
        for i, seg in enumerate(self.segments):
            x1, x2 = self._x(seg.start), max(self._x(seg.end), self._x(seg.start) + 1)
            color = QColor("#2c4a6e") if i % 2 == 0 else QColor("#273f5c")
            if seg.start <= self.playhead < seg.end:
                color = QColor("#3a6a99")
            p.setBrush(color)
            p.drawRoundedRect(QRectF(x1, top + 1, max(1, x2 - x1 - 1),
                                     bottom - top - 2), 3, 3)

        # 码流丢帧：明显的缺口铺紫色区域，零散的一两帧只在轨道下缘点一道刻度。
        # 都在像素列上合并，几百处碎丢帧也不会把段块刷成一片紫。
        if self._marks:
            cols: dict[int, int] = {}
            ticks: list[int] = []
            for m in self._marks:
                if m["kind"] != "defect":
                    continue
                left = min(max(self.PAD, self._x(m["pts"])), w - self.PAD)
                right = left
                if m["span"] > 0:
                    right = min(max(left, self._x(m["pts"] + m["span"])), w - self.PAD)
                if right - left >= 3 and m.get("missing", 0) >= 6:
                    for cx in range(left, right + 1):
                        cols[cx] = 1
                else:
                    ticks.append(left)
            if cols:
                runs: list[list[int]] = []
                for cx in sorted(cols):
                    if runs and cx == runs[-1][1] + 1:
                        runs[-1][1] = cx
                    else:
                        runs.append([cx, cx])
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(self.DEFECT))
                p.setOpacity(0.42)
                for a, b in runs:
                    p.drawRect(QRect(a, top, b - a + 1, bottom - top))
                p.setOpacity(1.0)
                p.setPen(QPen(QColor(192, 123, 255, 210), 1))
                for a, b in runs:
                    p.drawLine(a, top, a, bottom)
                    p.drawLine(b, top, b, bottom)
            if ticks:
                tail = bottom - max(7, (bottom - top) // 3)
                p.setPen(QPen(QColor(192, 123, 255, 165), 1))
                for x in ticks:
                    p.drawLine(x, tail, x, bottom)

        # 画面时钟跳变：9px 竖带 + 虚线；两类标记共用下面的标签道
        if self._marks:
            mark_x = [self._x(v) for v in (self.mark_in, self.mark_out)
                      if v is not None]
            # 标签三条道：第一道与「起」「止」方块同高，撞上了就往下挪一道
            lanes: list[list[tuple[float, float]]] = [
                [(x - 16, x + 2) for x in mark_x], [], []]
            lane_y = (top + 2, top + 20, top + 38)
            old_font = p.font()
            p.setFont(QFont("Consolas", 7))
            for m in self._marks:
                x = self._x(m["pts"])
                left = x - m["width"] // 2 if m["anchor"] == "center" else x
                right = left + m["width"]
                if m["span"] > 0:
                    right = max(right, self._x(m["pts"] + m["span"]))
                if m["kind"] == "jump":
                    fill = QColor(m["color"])
                    fill.setAlpha(m["alpha"])
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(fill)
                    p.drawRect(QRect(left, top, max(1, right - left), bottom - top))
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.setPen(QPen(m["color"], 1,
                                  Qt.PenStyle.DashLine if m["dash"]
                                  else Qt.PenStyle.SolidLine))
                    p.drawLine(x, top - 5, x, bottom + 1)
                text = m["text"]
                if not text:
                    continue
                tw = p.fontMetrics().horizontalAdvance(text) + 8
                mid = (left + right) // 2
                lx = min(max(self.PAD, mid - tw // 2), max(self.PAD, w - self.PAD - tw))
                lane = next((i for i, used in enumerate(lanes)
                             if not any(lx < b and lx + tw > a for a, b in used)), None)
                if lane is None:                      # 三条道都占满了就不写字，只留色带
                    continue
                lanes[lane].append((lx - 2, lx + tw + 2))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(m["color"])
                p.drawRoundedRect(QRectF(lx, lane_y[lane], tw, 12), 3, 3)
                p.setPen(QColor("#14171a"))
                p.drawText(QRect(lx, lane_y[lane], tw, 12),
                           Qt.AlignmentFlag.AlignCenter, text)
            p.setFont(old_font)

        # 关键帧刻度（按像素列抽稀）
        if self.keyframes and self.duration > 0:
            p.setPen(QPen(QColor("#4d7ea8"), 1))
            seen: set[int] = set()
            for k in self.keyframes:
                x = self._x(k)
                if x in seen:
                    continue
                seen.add(x)
                p.drawLine(x, h - 14, x, h - 8)

        # 切点
        if self.segments:
            p.setPen(QPen(QColor("#ff7a66"), 1))
            for seg in self.segments[1:]:
                x = self._x(seg.start)
                p.drawLine(x, top - 4, x, bottom)

        # 标记首尾（进度条上的起止标记）
        mi = self._x(self.mark_in) if self.mark_in is not None else None
        mo = self._x(self.mark_out) if self.mark_out is not None else None
        if mi is not None and mo is not None and mo > mi:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 176, 32, 58))
            p.drawRect(QRect(mi, top, mo - mi, bottom - top))
        for x, color, text in ((mi, QColor("#ffb020"), "起"),
                               (mo, QColor("#7bdc8a"), "止")):
            if x is None:
                continue
            p.setPen(QPen(color, 2))
            p.drawLine(x, top - 6, x, bottom + 2)
            p.setBrush(color)
            p.setPen(Qt.PenStyle.NoPen)
            lx = min(max(0, x - 14), max(0, w - 15))
            ly = top + 2
            p.drawRoundedRect(QRect(lx, ly, 14, 14), 3, 3)
            p.setPen(QColor("#14171a"))
            p.drawText(QRect(lx, ly, 14, 14), Qt.AlignmentFlag.AlignCenter, text)

        # 标尺
        step = self._tick_step()
        p.setPen(QPen(QColor("#3d434a"), 1))
        p.drawLine(self.PAD, top - 6, w - self.PAD, top - 6)
        font = QFont("Consolas", 8)
        p.setFont(font)
        p.setPen(QColor("#9aa3ad"))
        t = 0.0
        while t <= self.duration + 1e-6:
            x = self._x(t)
            p.drawLine(x, top - 6, x, top - 1)
            label = format_tc_short(t) if self.duration >= 60 else f"{t:.1f}s"
            p.drawText(x + 3, top - 9, label)
            t += step

        # 播放头
        px = self._x(self.playhead)
        p.setPen(QPen(QColor("#3d8bfd"), 2))
        p.drawLine(px, top - 8, px, bottom + 4)
        label = format_tc(self.playhead)
        tw = p.fontMetrics().horizontalAdvance(label) + 10
        lx = min(max(self.PAD, px - tw // 2), w - tw - self.PAD)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#2f6fd0"))
        p.drawRoundedRect(QRectF(lx, bottom + 2, tw, 16), 4, 4)
        p.setPen(QColor("#ffffff"))
        p.drawText(QRect(lx, bottom + 2, tw, 16), Qt.AlignmentFlag.AlignCenter, label)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if self.duration <= 0 or event.button() != Qt.MouseButton.LeftButton:
            return
        x = int(event.position().x())
        hit = self._hit(x)
        if hit is not None:
            self._drag = hit
            self.setCursor(Qt.CursorShape.SizeHorCursor)
            return
        self.seekRequested.emit(self._t(x))

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self.duration <= 0:
            return
        x = int(event.position().x())
        if self._drag is not None:
            t = self._t(x)
            if self._drag == "in":
                t = min(t, self.mark_out if self.mark_out is not None
                        else self.duration)
                self.mark_in = t
            else:
                t = max(t, self.mark_in if self.mark_in is not None else 0.0)
                self.mark_out = t
            self.update()
            self.markMoved.emit(self._drag, t)
            return
        self._hover_x = x
        mark = self._mark_at(x) if self._hit(x) is None else None
        if mark is not None:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip(mark["tip"])
            return
        self.setCursor(Qt.CursorShape.SizeHorCursor if self._hit(x) is not None
                       else Qt.CursorShape.PointingHandCursor)
        self.setToolTip(format_tc(self._t(x)))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._drag is None:
            return
        name, value = self._drag, (self.mark_in if self._drag == "in"
                                   else self.mark_out)
        self._drag = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        if value is not None:
            self.markReleased.emit(name, value)


class _GrabSignals(QObject):
    ready = pyqtSignal(object, float)      # QImage, 秒
    failed = pyqtSignal(float)


class _GrabTask(QRunnable):
    def __init__(self, pane: "PreviewPane", seconds: float):
        super().__init__()
        self.pane = pane
        self.seconds = seconds

    def run(self) -> None:
        img = self.pane.grab(self.seconds)
        if img is None:
            self.pane.signals.failed.emit(self.seconds)
        else:
            self.pane.signals.ready.emit(img, self.seconds)


class PreviewPane(QWidget):
    """基于 cv2 的按需抓帧预览，失败时降级到 ffmpeg 管道。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.path = ""
        self.fps = 25.0
        self.rotation = 0
        self.cap = None
        self._lock = threading.Lock()
        self._pending: float | None = None
        self.signals = _GrabSignals(self)
        self.signals.ready.connect(self._on_ready)
        self.signals.failed.connect(self._on_failed)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(110)
        self._timer.timeout.connect(self._dispatch)

        self.image_label = QLabel("未载入视频", self)
        self.image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_label.setMinimumSize(420, 260)
        self.image_label.setStyleSheet("background:#101215; border:1px solid #2e333a; border-radius:8px; color:#5d646c;")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.image_label)

    def open(self, path: str, fps: float, rotation: int = 0) -> None:
        self.close_capture()
        self.path = path
        self.fps = fps or 25.0
        self.rotation = rotation
        if cv2 is not None:
            try:
                self.cap = cv2.VideoCapture(long_path(path))
                if not self.cap.isOpened():
                    self.cap.release()
                    self.cap = None
            except Exception:
                self.cap = None
        self.image_label.setText("载入中…")
        self.seek(0.0)

    def close_capture(self) -> None:
        with self._lock:
            if self.cap is not None:
                try:
                    self.cap.release()
                except Exception:
                    pass
                self.cap = None

    def seek(self, seconds: float) -> None:
        if not self.path:
            return
        self._pending = max(0.0, seconds)
        self._timer.start()

    def _dispatch(self) -> None:
        if self._pending is None:
            return
        task = _GrabTask(self, self._pending)
        self._pending = None
        QThreadPool.globalInstance().start(task)

    def grab(self, seconds: float) -> QImage | None:
        img = None
        if self.cap is not None:
            try:
                with self._lock:
                    self.cap.set(cv2.CAP_PROP_POS_MSEC, seconds * 1000.0)
                    ok, frame = self.cap.read()
                if ok and frame is not None:
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    h, w, ch = rgb.shape
                    # 必须 copy：QImage 只引用 numpy 内存，函数返回后会被回收
                    img = QImage(rgb.data, w, h, ch * w,
                                 QImage.Format.Format_RGB888).copy()
            except Exception:
                img = None
        if img is None:
            img = self._grab_via_ffmpeg(seconds)
        if img is not None and self.rotation:
            img = img.transformed(QTransform().rotate(-self.rotation))
        return img

    def _grab_via_ffmpeg(self, seconds: float) -> QImage | None:
        if not self.path:
            return None
        try:
            import subprocess

            from ..ffmpeg_bin import _CREATE_NO_WINDOW, ffmpeg_path
            cp = subprocess.run(
                [ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-ss", f"{seconds:.3f}",
                 "-i", long_path(self.path), "-frames:v", "1", "-f", "image2pipe",
                 "-vcodec", "png", "-"],
                capture_output=True, timeout=30, creationflags=_CREATE_NO_WINDOW,
            )
            if cp.returncode == 0 and cp.stdout:
                img = QImage.fromData(cp.stdout, "PNG")
                return img if not img.isNull() else None
        except Exception:
            pass
        return None

    def _on_ready(self, img, seconds: float) -> None:
        size = self.image_label.size()
        pix = QPixmap.fromImage(img).scaled(
            max(1, size.width() - 4), max(1, size.height() - 4),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation)
        self.image_label.setPixmap(pix)

    def _on_failed(self, seconds: float) -> None:
        self.image_label.setText(f"无法预览 {format_tc(seconds)}")


class VideoPlayer(QWidget):
    """真播放器：QMediaPlayer + QVideoWidget，带进度、倍速、音量。
    无可用多媒体后端时自动降级为 cv2 静帧预览，界面不崩。"""

    positionChanged = pyqtSignal(float)
    durationChanged = pyqtSignal(float)
    backendFailed = pyqtSignal(str)

    SPEEDS = (("0.5×", 0.5), ("1×", 1.0), ("1.5×", 1.5), ("2×", 2.0), ("4×", 4.0))

    def __init__(self, parent=None):
        super().__init__(parent)
        self.path = ""
        self.rotation = 0
        self._dragging = False
        self._want_first = False
        self._degraded = False

        self.fallback = PreviewPane(self)
        self.stack = QStackedWidget(self)
        if HAS_MM:
            self.video = QVideoWidget(self)
            self.video.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
            self.video.setStyleSheet("background:#000000;")
            self.video.setMinimumSize(480, 270)
            self.video.setSizePolicy(QSizePolicy.Policy.Expanding,
                                     QSizePolicy.Policy.Expanding)
            self.stack.addWidget(self.video)
        else:
            self.video = None
        self.stack.addWidget(self.fallback)
        self.stack.setCurrentWidget(self.fallback if not HAS_MM else self.video)

        # ---- 控制条
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(6)
        self.btn_back = QPushButton("◀ 5s")
        self.btn_back.setFixedSize(58, 28)
        self.btn_play = QPushButton("▶ 播放")
        self.btn_play.setFixedSize(76, 28)
        self.btn_play.setObjectName("primary")
        self.btn_fwd = QPushButton("5s ▶")
        self.btn_fwd.setFixedSize(58, 28)
        self.slider = MarkSlider()
        self.slider.setRange(0, 0)
        self.lbl_time = QLabel("00:00:00 / 00:00:00")
        self.lbl_time.setMinimumWidth(176)
        self.lbl_time.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_time.setStyleSheet(
            "color:#c9ced4; font-family:'Cascadia Mono',Consolas,monospace;"
            " font-size:10pt;")
        self.cmb_speed = QComboBox()
        for text, val in self.SPEEDS:
            self.cmb_speed.addItem(text, val)
        self.cmb_speed.setCurrentIndex(1)
        self.cmb_speed.setFixedWidth(66)
        self.sld_vol = QSlider(Qt.Orientation.Horizontal)
        self.sld_vol.setRange(0, 100)
        self.sld_vol.setValue(80)
        self.sld_vol.setFixedWidth(76)

        bar.addWidget(self.btn_back)
        bar.addWidget(self.btn_play)
        bar.addWidget(self.btn_fwd)
        bar.addWidget(self.slider, 1)
        bar.addWidget(self.lbl_time)
        bar.addWidget(self.cmb_speed)
        bar.addWidget(QLabel("音量"))
        bar.addWidget(self.sld_vol)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(self.stack, 1)
        lay.addLayout(bar)

        self.btn_play.clicked.connect(self.toggle)
        self.btn_back.clicked.connect(lambda: self.step(-5.0))
        self.btn_fwd.clicked.connect(lambda: self.step(5.0))
        self.slider.sliderPressed.connect(self._on_press)
        self.slider.sliderMoved.connect(self._on_move)
        self.slider.sliderReleased.connect(self._on_release)
        self.cmb_speed.currentIndexChanged.connect(self._on_speed)
        self.sld_vol.valueChanged.connect(self._on_volume)

        if HAS_MM:
            self.player = QMediaPlayer(self)
            self.audio = QAudioOutput(self)
            self.audio.setVolume(0.8)
            self.player.setAudioOutput(self.audio)
            self.player.setVideoOutput(self.video)
            self.player.positionChanged.connect(self._on_pos)
            self.player.durationChanged.connect(self._on_dur)
            self.player.playbackStateChanged.connect(self._on_state)
            self.player.mediaStatusChanged.connect(self._on_status)
            self.player.errorOccurred.connect(self._on_error)
        else:
            self.player = None
            self.audio = None
            self._degraded = True
            self._disable_transport()

    # ---------------------------------------------------------------- 对外
    def open(self, path: str, fps: float = 25.0, rotation: int = 0) -> None:
        self.stop()
        self.path = path
        self.rotation = rotation
        self.fallback.open(path, fps, rotation)
        if self.player is None:
            return
        self._want_first = True
        self.stack.setCurrentWidget(self.video)
        self.player.setSource(QUrl.fromLocalFile(os.path.abspath(path)))
        self.player.setPosition(0)
        self.lbl_time.setText("加载中…")

    def stop(self) -> None:
        if self.player is not None:
            self.player.stop()
            self.player.setSource(QUrl())
        self.btn_play.setText("▶ 播放")
        self.slider.setRange(0, 0)
        self.slider.setValue(0)

    def toggle(self) -> None:
        if self.player is None:
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def seek(self, seconds: float) -> None:
        if not self.path:
            return
        if self._degraded:
            self.fallback.seek(seconds)
            self.lbl_time.setText(format_tc(seconds))
            return
        self.player.setPosition(int(max(0.0, seconds) * 1000))

    def step(self, delta: float) -> None:
        if self.player is None:
            return
        pos = self.player.position() / 1000.0 + delta
        self.seek(max(0.0, min(pos, self.player.duration() / 1000.0)))

    def current_seconds(self) -> float:
        if self.player is None:
            return 0.0
        return self.player.position() / 1000.0

    # ------------------------------------------------------------ 播放器回调
    def _on_pos(self, ms: int) -> None:
        if not self._dragging:
            self.slider.setValue(ms)
            self.positionChanged.emit(ms / 1000.0)
        total = self.player.duration() or 0
        self.lbl_time.setText(f"{format_tc(ms / 1000.0)} / {format_tc(total / 1000.0)}")

    def _on_dur(self, ms: int) -> None:
        self.slider.setRange(0, max(0, ms))
        self.slider.set_duration(ms / 1000.0)
        if ms > 0:
            self.durationChanged.emit(ms / 1000.0)
            self.lbl_time.setText(
                f"{format_tc(self.player.position() / 1000.0)} / {format_tc(ms / 1000.0)}")

    def _on_state(self, state) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.btn_play.setText("⏸ 暂停" if playing else "▶ 播放")

    def _on_status(self, status) -> None:
        if status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._degrade("无法解码该文件，已切换静帧预览")
            return
        if self._want_first and status in (
                QMediaPlayer.MediaStatus.LoadedMedia,
                QMediaPlayer.MediaStatus.BufferedMedia):
            self._want_first = False
            # 触发解出首帧用于显示，不自动播放
            self.player.setPosition(0)
            self.player.pause()

    def _on_error(self, error, message: str) -> None:
        if error == QMediaPlayer.Error.NoError:
            return
        self._degrade(message or "播放器不可用，已切换静帧预览")

    def _degrade(self, message: str) -> None:
        self._degraded = True
        self.stack.setCurrentWidget(self.fallback)
        self.fallback.seek(self.current_seconds())
        self.backendFailed.emit(message)
        self._disable_transport()

    def _disable_transport(self) -> None:
        for w in (self.btn_play, self.btn_back, self.btn_fwd,
                  self.cmb_speed, self.sld_vol, self.slider):
            w.setEnabled(False)

    def _on_press(self) -> None:
        self._dragging = True

    def _on_move(self, value: int) -> None:
        self.lbl_time.setText(
            f"{format_tc(value / 1000.0)} / {format_tc((self.player.duration() or 0) / 1000.0)}")

    def _on_release(self) -> None:
        self._dragging = False
        if self.player is not None:
            self.player.setPosition(self.slider.value())

    def _on_speed(self) -> None:
        if self.player is not None:
            self.player.setPlaybackRate(float(self.cmb_speed.currentData()))

    def _on_volume(self, value: int) -> None:
        if self.audio is not None:
            self.audio.setVolume(value / 100.0)


class ThumbGrid(QListWidget):
    """抽帧缩略图网格，分批加载避免一次读上千张图卡顿。"""

    frameActivated = pyqtSignal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setViewMode(QListWidget.ViewMode.IconMode)
        self.setIconSize(QSize(176, 99))
        self.setGridSize(QSize(190, 132))
        self.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.setMovement(QListWidget.Movement.Static)
        self.setUniformItemSizes(True)
        self.setWordWrap(True)
        self.setSpacing(3)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.itemDoubleClicked.connect(self._on_double_click)
        self._queue: list[tuple[str, float]] = []
        self._timer = QTimer(self)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._load_batch)

    def clear_frames(self) -> None:
        self._timer.stop()
        self._queue.clear()
        self.clear()

    def add_frames(self, items: list[tuple[str, float]]) -> None:
        self._queue.extend(items)
        if not self._timer.isActive():
            self._timer.start()

    def _load_batch(self) -> None:
        batch, self._queue = self._queue[:48], self._queue[48:]
        for path, sec in batch:
            if not os.path.exists(path):
                continue
            item = QListWidgetItem(QIcon(path), f"{os.path.basename(path)[:18]}\n{format_tc(sec)}")
            item.setData(Qt.ItemDataRole.UserRole, sec)
            item.setToolTip(path)
            self.addItem(item)
        if not self._queue:
            self._timer.stop()

    def _on_double_click(self, item: QListWidgetItem) -> None:
        sec = item.data(Qt.ItemDataRole.UserRole)
        if sec is not None:
            self.frameActivated.emit(float(sec))


class DropTable(QTableWidget):
    """支持把视频文件/文件夹拖进来的队列表格。"""

    filesDropped = pyqtSignal(list)

    def __init__(self, rows: int, cols: int, parent=None):
        super().__init__(rows, cols, parent)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DropOnly)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        files: list[str] = []
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if not path:
                continue
            if os.path.isdir(path):
                for name in sorted(os.listdir(path)):
                    full = os.path.join(path, name)
                    if os.path.isfile(full) and os.path.splitext(name)[1].lower() in IMG_EXTS:
                        files.append(full)
            elif os.path.splitext(path)[1].lower() in IMG_EXTS:
                files.append(path)
        if files:
            self.filesDropped.emit(files)
            event.acceptProposedAction()
