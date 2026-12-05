"""自绘控件：时间轴、视频预览、缩略图网格、可拖拽队列表。"""
from __future__ import annotations

import os
import threading
import time
import datetime as _dt

from PyQt6.QtCore import (QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt,
                          QThreadPool, QTimer, QUrl, QRunnable, QVariantAnimation, pyqtSignal)
from PyQt6.QtGui import QColor, QFont, QIcon, QImage, QPainter, QPen, QPixmap, QTransform
from PyQt6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QGridLayout, QHBoxLayout, QLabel,
                             QLineEdit, QListWidget, QListWidgetItem, QProgressBar, QPushButton,
                             QSizePolicy, QSlider, QStackedWidget, QStyle, QStyleOptionProgressBar, QTableWidget,
                             QVBoxLayout, QWidget)

from ..paths import long_path
from ..preview_frames import FrameWindow, load_frame_window
from ..preview_proxy import QUALITY_CHOICES, ready as proxy_ready
from ..timecode import format_tc, format_tc_short, parse_timecode


class SmoothProgressBar(QProgressBar):
    """只过渡进度条填充，数值、文字和完成状态始终使用实际进度。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._paint_value = 0
        self._fill_animation = QVariantAnimation(self)
        self._fill_animation.setDuration(120)
        self._fill_animation.valueChanged.connect(self._update_fill)
        self.valueChanged.connect(self._set_fill_target)

    def _update_fill(self, value) -> None:
        self._paint_value = int(value)
        self.update()

    def _set_fill_target(self, value: int) -> None:
        self._fill_animation.stop()
        if not self.isVisible() or value <= self._paint_value:
            self._update_fill(value)
        else:
            self._fill_animation.setStartValue(self._paint_value)
            self._fill_animation.setEndValue(value)
            self._fill_animation.start()

    def paintEvent(self, event) -> None:  # noqa: N802
        option = QStyleOptionProgressBar()
        self.initStyleOption(option)
        option.progress = max(self.minimum(), min(self.maximum(), self._paint_value))
        painter = QPainter(self)
        self.style().drawControl(QStyle.ControlElement.CE_ProgressBar, option, painter, self)
        painter.end()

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
    """播放进度条：在轨道上画出标记片段的选中区间与首尾两个标记。

    悬停/拖动时通过 hoverMoved 报出光标下的秒数（进度条很窄，时间牌画不下，
    由 VideoPlayer 放进旁边的时间标签里显示，视频时间和画面内置时间一起）。
    """

    hoverMoved = pyqtSignal(object)         # float 秒 / None 离开

    IN_COLOR = QColor("#ffb020")
    OUT_COLOR = QColor("#7bdc8a")

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self._duration = 0.0
        self._marks: tuple[float, float] | None = None
        self.setMouseTracking(True)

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

    # ---- 悬停：把光标下的秒数报出去（拖动时 QSlider 自己的 move 事件也走这里）
    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._duration > 0:
            self.hoverMoved.emit(self._t_at(int(event.position().x())))
        super().mouseMoveEvent(event)

    def enterEvent(self, event) -> None:  # noqa: N802
        self.hoverMoved.emit(self._t_at(int(event.position().x())))
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self.hoverMoved.emit(None)
        super().leaveEvent(event)

    def _t_at(self, x: int) -> float:
        half = max(1.0, self.style().pixelMetric(
            QStyle.PixelMetric.PM_SliderLength, None, self) / 2.0)
        span = max(1.0, self.width() - 2 * half)
        t = (x - half) / span * self._duration
        return max(0.0, min(self._duration, t))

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


class TimelineTrack:
    """一条轨道 = 一路镜头。四路并排时每条轨道各自带段块、跳变与丢帧标记。"""

    __slots__ = ("key", "label", "sub", "duration", "keyframes", "segments",
                 "segment_indices",
                 "jumps", "drift", "defects", "clock_errors", "marks", "badges",
                 "master", "state")

    def __init__(self, key: str = "", label: str = "主镜头",
                 duration: float = 0.0):
        self.key = key
        self.label = label
        self.sub = ""          # 名字下面一行小字：画面时间起点或状态
        self.duration = float(duration or 0.0)
        self.keyframes: list[float] = []
        self.segments: list = []
        self.segment_indices: list[int] = []
        self.jumps: list[dict] = []
        self.drift: list[dict] = []
        self.defects: list[dict] = []
        self.clock_errors: list[dict] = []
        self.marks: list[dict] = []
        # 每个段块左上角的小牌子（主镜头这路写任务列编号），与 segments 一一对应
        self.badges: list[str] = []
        self.master = False    # 这一路是不是主镜头：名字旁加「主」，段块上写编号
        self.state = ""        # "" 未读 / "loading" / "ok" / "bad"


class TimelineWidget(QWidget):
    """整片时间轴：单路时和原来一样，多路时纵向叠成多条轨道共用一把横轴刻度。

    set_tracks() 传入两条以上时自动切成多轨：左侧一列镜头名（当前镜头高亮，
    双击切换——单点不换，免得四条轨道挨太近点偏就换片），右侧每条轨道各画自己的段块、时钟跳变与码流丢帧；
    播放头与起止标记贯穿全部轨道，方便看四路画面在同一时刻对不对得上。
    """

    seekRequested = pyqtSignal(float)
    anomalyRequested = pyqtSignal(str, float)
    markMoved = pyqtSignal(str, float)      # "in"/"out", 视频内秒数（拖动中）
    markReleased = pyqtSignal(str, float)   # 松手时再发一次，用于提交区间
    trackActivated = pyqtSignal(str)        # 双击另一条轨道（传该轨道的 key）
    trackHintRequested = pyqtSignal(str)    # 单点了别的轨道：提示要双击，接日志用
    segmentClicked = pyqtSignal(int)        # 点了某一段（段序号，0 基）
    segmentDeleteRequested = pyqtSignal(int)  # 选中段落后按 Delete
    segmentMenuRequested = pyqtSignal(int)  # 右键某一段（主窗口弹菜单）
    viewChanged = pyqtSignal()  # 缩放视窗变了（主窗口据此同步下方滚动条）

    PAD = 10
    LEFT = 72                               # 多轨时左侧镜头名栏的宽度
    JUMP_FORWARD = QColor("#ff6b5a")        # 画面时钟前跳：那段时间的画面不存在
    JUMP_BACKWARD = QColor("#ffb020")       # 画面时钟回退：那段时间的画面会重复
    DEFECT = QColor("#c07bff")              # 码流丢帧：这几帧真的没录上
    SEL_TINT = "#477ed2"                    # 蓝色强调当前片段

    def __init__(self, parent=None):
        super().__init__(parent)
        self.tracks: list[TimelineTrack] = []
        self.active = 0
        self.playhead = 0.0
        self.view_start = 0.0                 # 缩放视窗：0 + view_span=0 表示看整片
        self.view_span = 0.0
        self._axis_duration = 0.0             # 主镜头 PTS 轴；0 = 沿用当前轨时长
        self.mark_in: float | None = None
        self.mark_out: float | None = None
        self._drag: str | None = None
        self._hover_x: int | None = None
        self.sel_segment: int | None = None   # 当前选中的段块（段序号）
        self._follow = True                   # 播放头跑出视野要不要跟过去；手动缩放/平移后就别再抢视野
        self._pan_drag: tuple[int, float] | None = None   # 中键拖平移：(按下时的 x, 当时的视野起点)
        self._clock = None                     # ClockAnchor：算画面内置时间用
        self._axis_epoch: float | None = None   # 无主镜头时钟时的线性轴 OSD 起点
        self._axis_clock = None                 # 主镜头锚点：横轴是主镜头真实 PTS
        self._mouse: tuple[int, int] | None = None        # 光标位置：画时间徽标用
        self._scrub = False                    # 按住空白拖动 = 拖着播放头走
        self._last_scrub_ms = 0.0              # 上次真正向播放器发 seek 的时刻（限流）
        self._tip = ""                         # 上次 setToolTip 的内容，变了才调（拖动卡顿主因）
        self._switch_hint_done = False         # 「双击才切轨道」的提示只弹一次
        self._cur()                          # 至少留一条轨道
        self.setMinimumHeight(96)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    # -------------------------------------------------- 轨道与代理字段
    def _cur(self) -> TimelineTrack:
        if not self.tracks:
            self.tracks.append(TimelineTrack())
        self.active = max(0, min(self.active, len(self.tracks) - 1))
        return self.tracks[self.active]

    @property
    def duration(self) -> float:
        return self._axis_duration or self._cur().duration

    @duration.setter
    def duration(self, value) -> None:
        self._cur().duration = max(0.0, float(value or 0.0))

    @property
    def keyframes(self) -> list:
        return self._cur().keyframes

    @keyframes.setter
    def keyframes(self, value) -> None:
        self._cur().keyframes = list(value or [])

    @property
    def segments(self) -> list:
        return self._cur().segments

    @segments.setter
    def segments(self, value) -> None:
        self._cur().segments = list(value or [])

    @property
    def jumps(self) -> list:
        return self._cur().jumps

    @jumps.setter
    def jumps(self, value) -> None:
        self._cur().jumps = list(value or [])

    @property
    def defects(self) -> list:
        return self._cur().defects

    @defects.setter
    def defects(self, value) -> None:
        self._cur().defects = list(value or [])

    @property
    def clock_errors(self) -> list:
        return self._cur().clock_errors

    @clock_errors.setter
    def clock_errors(self, value) -> None:
        self._cur().clock_errors = list(value or [])

    @property
    def _marks(self) -> list:
        return self._cur().marks

    @_marks.setter
    def _marks(self, value) -> None:
        self._cur().marks = value

    # -------------------------------------------------- 对外接口
    def set_axis_duration(self, duration: float) -> None:
        """设置四轨共用的主镜头 PTS 轴长度。"""
        self._axis_duration = max(0.0, float(duration or 0.0))
        if self._axis_duration:
            self.playhead = min(self.playhead, self._axis_duration)
            start, span = self._view()
            if span >= self._axis_duration - 1e-6:
                self._set_view(0.0, 0.0)
            else:
                self._set_view(start, min(span, self._axis_duration))
        self.update()

    def clear_axis(self) -> None:
        self._axis_duration = 0.0
        self._axis_epoch = None
        self._axis_clock = None
        self.update()

    def set_tracks(self, tracks: list | None) -> None:
        """整体替换轨道表；key 不变则保持当前选中的那条。"""
        keep = self._cur().key
        self.tracks = [t for t in (tracks or []) if isinstance(t, TimelineTrack)]
        if not self.tracks:
            self.tracks = [TimelineTrack()]
        self.active = next((i for i, t in enumerate(self.tracks)
                            if t.key == keep), 0)
        for t in self.tracks:
            self._rebuild_track_marks(t)
        start, span = self._view()
        if span >= self.duration - 1e-6 or self.duration <= 0:
            self._set_view(0.0, 0.0)
        else:                                  # 换了片子，旧的视窗可能整块落在新片外面
            self._set_view(start, min(span, self.duration))
        self.setMinimumHeight(self._want_height())
        self.update()

    def set_active_key(self, key: str) -> None:
        i = next((i for i, t in enumerate(self.tracks) if t.key == key), None)
        if i is not None and i != self.active:
            self.active = i
            self.update()

    def track_count(self) -> int:
        return len(self.tracks)

    def set_media(self, duration: float, keyframes: list[float] | None = None,
                  keep_position: bool = False) -> None:
        """换当前轨道的片子。

        keep_position=True：切换镜头（另一路轨道）时用——播放头停在原位置、
        缩放视野也不复位，换个机位接着看同一时刻；换新片子才整片复位。
        """
        t = self._cur()
        t.duration = max(0.0, float(duration or 0.0))
        t.keyframes = list(keyframes or [])
        t.jumps = []
        t.defects = []
        t.marks = []
        if duration <= 0 and not keep_position:
            self._axis_duration = 0.0
            self._axis_epoch = None
            self._axis_clock = None
        if keep_position:
            if self.duration > 0:
                self.playhead = min(self.playhead, self.duration)
            self.update()
            return
        self.playhead = 0.0
        self._set_view(0.0, 0.0)               # 换片子回到整片视野（滚动条也跟着藏起来）
        self.update()

    def set_segments(self, segments: list) -> None:
        self._cur().segments = list(segments or [])
        self._cur().segment_indices = list(range(len(self.segments)))
        if (self.sel_segment is not None
                and not (0 <= self.sel_segment < len(self.segments))):
            self.sel_segment = None
        self.update()

    def set_selected_segment(self, index: int | None) -> None:
        """外部指定选中的段（全局段索引；-1 / None = 取消选中）。"""
        if index is None or index < 0:
            self.sel_segment = None
        else:
            self.sel_segment = int(index)
        self.update()

    def _global_segment_index(self, local_index: int) -> int:
        track = self._cur()
        if 0 <= local_index < len(track.segment_indices):
            return int(track.segment_indices[local_index])
        return int(local_index)

    def segment_at(self, x: int, row: int | None = None) -> int | None:
        """点击位置落在哪一段上（只在当前轨道上认）。"""
        if self.duration <= 0 or not self.segments:
            return None
        if row is not None and len(self.tracks) > 1 and row != self.active:
            return None
        for i, seg in enumerate(self.segments):
            x1 = self._x(seg.start)
            x2 = max(self._x(seg.end), x1 + 1)
            if x1 <= x <= x2:
                return i
        return None

    def set_jumps(self, events: list | None) -> None:
        """画面时钟跳变事件（来自 ClockAnchor.jump_events）。"""
        if len(self.tracks) > 1:
            # 多轨时只动当前这条，其他轨道的数据由主窗口整体下发
            self._cur().jumps = [e for e in (events or []) if isinstance(e, dict)]
        else:
            self._cur().jumps = [e for e in (events or []) if isinstance(e, dict)]
        self._rebuild_track_marks(self._cur())
        self.update()

    def set_defects(self, events: list | None) -> None:
        """码流丢帧事件（来自 IntegrityReport.defects 转成的 dict）。"""
        self._cur().defects = [e for e in (events or []) if isinstance(e, dict)]
        self._rebuild_track_marks(self._cur())
        self.update()

    def set_marks(self, start: float | None, end: float | None) -> None:
        self.mark_in = None if start is None else float(start)
        self.mark_out = None if end is None else float(end)
        self.update()

    def set_clock(self, anchor, axis_epoch: float | None = None) -> None:
        """传入主镜头 ClockAnchor；横轴坐标是主镜头真实 PTS，刻度显示其 OSD。"""
        self._clock = anchor
        self._axis_epoch = axis_epoch
        self._axis_clock = anchor if (anchor is not None
                                     and getattr(anchor, "ok", False)) else None
        self.update()

    def _axis_osd_epoch(self, seconds: float) -> float | None:
        """横轴秒数 → 主镜头画面 epoch；没有主镜头锚点时退回线性轴。"""
        try:
            if self._axis_clock is not None:
                return float(self._axis_clock.osd_epoch_at(seconds))
            if self._axis_epoch is not None:
                return float(self._axis_epoch) + float(seconds)
        except (OverflowError, OSError, TypeError, ValueError):
            return None
        return None

    def set_playhead(self, seconds: float, follow: bool | None = None) -> None:
        """移动播放头。

        follow=True 表示这是用户主动定位（点时间轴/缩略图/跳转），重新接管视野；
        默认 None 是播放过程中的跟随回调——**用户刚手动缩放/平移过就不抢视野**，
        否则「双击段块放大到这一段」会被下一帧的播放回调瞬间拽回播放头所在的位置。
        """
        if follow is True:
            self._follow = True
        self.playhead = max(0.0, min(seconds, self.duration or seconds))
        if follow is not False and self._follow and self.zoomed():
            start, span = self._view()
            if not (start <= self.playhead <= start + span):
                # 放大后播放头跑出视野就跟过去：贴边放到 85% 处，前面留点画面
                self._set_view(self.playhead - span * 0.85, span)
        self.update()

    ROW_GAP = 5                              # 多轨时轨道之间的空隙：留够才不会看成一整条
    ZOOM_MIN_SPAN = 1.0                      # 最多放大到 1 秒一屏（30fps 也有 30 帧可看）

    def _want_height(self) -> int:
        n = len(self.tracks)
        return 96 if n <= 1 else 20 + 30 * n

    # -------------------------------------------------- 缩放视窗
    def _view(self) -> tuple[float, float]:
        """当前可见的时间窗 (起点, 跨度)。没缩放过就是整片。"""
        dur = self.duration
        if dur <= 0:
            return 0.0, 1.0
        span = self.view_span if self.view_span > 0 else dur
        span = min(max(self.ZOOM_MIN_SPAN, span), dur)
        start = min(max(0.0, self.view_start), max(0.0, dur - span))
        return start, span

    def _set_view(self, start: float, span: float) -> None:
        """视窗唯一写入口：统一钳制、重画并广播 viewChanged（下方滚动条跟着同步）。"""
        dur = self.duration
        if dur <= 0 or span >= dur - 1e-6 or span <= 0:
            start, span = 0.0, 0.0
        else:
            span = min(max(self.ZOOM_MIN_SPAN, span), dur)
            start = min(max(0.0, start), max(0.0, dur - span))
        self.view_start, self.view_span = start, span
        self.update()
        self.viewChanged.emit()

    def set_view_start(self, start: float) -> None:
        """拖下方滚动条：跨度不变，只挪视野起点。"""
        _start, span = self._view()
        if span > 0:
            self._set_view(start, span)

    def zoomed(self) -> bool:
        start, span = self._view()
        return span < self.duration - 1e-6 or start > 1e-6

    def zoom_scale(self) -> float:
        _start, span = self._view()
        return (self.duration / span) if span > 0 else 1.0

    def reset_zoom(self) -> None:
        """回到整片视野，并恢复播放头跟随。"""
        self._follow = True
        if self.view_start or self.view_span:
            self._set_view(0.0, 0.0)

    def zoom_to(self, start: float, end: float, pad_ratio: float = 0.06) -> None:
        """把视窗挪到 [start, end] 并放大到刚好装下（留一点边）。"""
        if self.duration <= 0:
            return
        self._follow = False                  # 用户要看这一段，别让播放头把视野拽走
        a, b = float(min(start, end)), float(max(start, end))
        span = max(self.ZOOM_MIN_SPAN, (b - a) * (1.0 + 2 * pad_ratio))
        pad = (span - (b - a)) / 2.0
        self._set_view(a - pad, span)

    def _zoom_at(self, x: int, factor: float) -> None:
        """以鼠标下的那个时间为锚点放大/缩小，锚点始终停在原来的像素位置。"""
        if self.duration <= 0 or factor <= 0:
            return
        start, span = self._view()
        left, pad = self._left(), self.PAD
        span_px = max(1, self.width() - left - 2 * pad)
        if x < left:                          # 光标在左侧镜头名栏：居中缩放
            frac, anchor = 0.5, start + span / 2.0
        else:
            frac = min(max(0.0, (x - left - pad) / span_px), 1.0)
            anchor = start + frac * span
        new_span = span / factor
        self._follow = False
        self._set_view(anchor - frac * new_span, new_span)

    def _pan(self, seconds: float) -> None:
        start, span = self._view()
        if span >= self.duration - 1e-6:
            return
        self._follow = False
        self._set_view(start + seconds, span)

    # -------------------------------------------------- 坐标换算
    def _left(self) -> int:
        return 0 if len(self.tracks) <= 1 else self.LEFT

    def _x(self, t: float) -> int:
        left = self._left()
        if self.duration <= 0:
            return left + self.PAD
        start, span = self._view()
        span_px = max(1, self.width() - left - 2 * self.PAD)
        return int(left + self.PAD + (t - start) / span * span_px)

    def _t(self, x: int) -> float:
        left = self._left()
        start, span = self._view()
        span_px = max(1, self.width() - left - 2 * self.PAD)
        value = start + (x - left - self.PAD) / span_px * span
        return max(start, min(start + span, value))

    def _rows(self) -> list[tuple[int, int]]:
        """每条轨道的上下边界。顶部留刻度，底部留秒数标签。

        轨道之间留 ROW_GAP 的缝：四路各自都有跳变时，色带贴着画会连成一条
        贯穿所有轨道的大竖线，看不出标的是哪一路。
        """
        top = 24 if len(self.tracks) <= 1 else 20
        bottom = self.height() - 18
        n = max(1, len(self.tracks))
        if n == 1:
            return [(top, bottom)]
        gap = self.ROW_GAP if n > 1 else 0
        th = max(12.0, (bottom - top) / n)
        return [(int(top + i * th), int(top + (i + 1) * th) - gap)
                for i in range(n)]

    def _row_at(self, y: int) -> int | None:
        for i, (y0, y1) in enumerate(self._rows()):
            if y0 - 1 <= y <= y1 + 1:
                return i
        return None

    # -------------------------------------------------- 标记构建
    def _rebuild_track_marks(self, track: TimelineTrack) -> None:
        """把两类事件统一成可绘制的标记：时钟跳变（9px 竖带）与码流丢帧（紫色区间）。

        按严重程度排序后再决定谁先占标签道——跳变永远优先，丢帧只给缺 6 帧以上
        的、且最多 12 个标出帧数，否则几百处碎丢帧会把轨道写成一片。
        """
        marks: list[dict] = []
        for ev in track.jumps:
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

        for ev in track.drift:
            try:
                pts = float(ev.get("pts") or 0.0)
                delta = float(ev.get("delta") or 0.0)
            except (TypeError, ValueError):
                continue
            realign = bool(ev.get("realign"))
            marks.append({
                "pts": pts, "span": 0.0, "anchor": "center",
                "width": 9 if realign else 7,
                "alpha": 78 if realign else 66, "dash": True,
                "color": QColor("#19d7ff"),
                "text": "重对齐" if realign else f"漂移{delta:+.1f}s",
                "rank": 1.5e9, "kind": "jump",
                "tip": (("四条轨道从此处开始按慢轨内置时间重新对齐\n"
                         if realign else
                         f"本轨道累计时间漂移 {delta:+.2f} 秒\n")
                        + f"码流位置 {format_tc(pts)}\n"
                        + "建议从该标记附近避开或重新对齐时间"),
            })

        for ev in track.clock_errors:
            try:
                pts = float(ev.get("start") or 0.0)
                span = max(0.0, float(ev.get("end") or pts) - pts)
            except (TypeError, ValueError):
                continue
            reason = str(ev.get("reason") or "曝光过重，画面时间不可读")
            if ev.get("join_gap"):
                filled = bool(ev.get("filled"))
                marks.append({
                    "pts": pts, "span": span, "anchor": "start", "width": 1,
                    "alpha": 150, "dash": False,
                    "color": QColor("#e44c57" if filled else "#cf9749"),
                    "text": "", "tip": reason + ("\n分段将跳过该区间" if filled else ""),
                    "rank": 3e9, "kind": "join_gap" if filled else "jump",
                })
                continue
            marks.append({
                "pts": pts, "span": span, "anchor": "start", "width": 4,
                "alpha": 72, "dash": True, "color": QColor("#ff4fa3"),
                "text": "OSD不可读", "tip": reason + "\n该段已跳过，其他段继续",
                "rank": 2e9, "kind": "jump",
            })

        for ev in track.defects:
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
        track.marks = marks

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

    def _mark_at(self, x: int, track: TimelineTrack | None = None
                 ) -> dict | None:
        """鼠标落在哪条轨道的哪个标记上（7px 热区）。"""
        track = track or self._cur()
        if self.duration <= 0 or not track.marks:
            return None
        best, dist = None, 8
        for m in track.marks:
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

    def _hit(self, x: int) -> str | None:
        """判断鼠标是否压在首/尾标记上（6px 热区）。"""
        if self.duration <= 0:
            return None
        for name, value in (("in", self.mark_in), ("out", self.mark_out)):
            if value is not None and abs(self._x(value) - x) <= 6:
                return name
        return None

    def _tick_step(self) -> float:
        _start, span = self._view()
        px = max(1, self.width() - self._left() - 2 * self.PAD)
        for step in (0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60,
                     120, 300, 600, 900, 1800, 3600, 7200):
            if span / step * 70 <= px or step >= span:
                return float(step)
        return 7200.0

    # -------------------------------------------------- 绘制
    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        p.fillRect(self.rect(), QColor("#1b222c"))
        if self.duration <= 0:
            p.setPen(QColor("#6b737b"))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "载入视频后显示时间轴")
            return

        left = self._left()
        rows = self._rows()
        multi = len(self.tracks) > 1

        for i, (y0, y1) in enumerate(rows):
            track = self.tracks[i]
            active = i == self.active
            if multi:
                self._paint_name(p, track, y0, y1, active)
            p.save()
            # 严格裁进本轨道：标记只在自己那一条里画，绝不越界盖到邻轨
            p.setClipRect(QRect(left, y0, w - left, max(1, y1 - y0 + 1)))
            self._paint_track_body(p, track, y0, y1, active)
            p.restore()

        if multi:
            # 轨道之间的细分隔线，让人一眼看出是四路
            p.setPen(QPen(QColor("#283341"), 1))
            for y0, _y1 in rows[1:]:
                p.drawLine(left + 4, y0 - 4, w - 4, y0 - 4)

        self._paint_ruler(p, w, h)
        self._paint_playhead(p, w, h)
        self._paint_time_badge(p)

    def _paint_name(self, p: QPainter, track: TimelineTrack,
                    y0: int, y1: int, active: bool) -> None:
        """左侧镜头名栏：当前镜头高亮，状态用一个小圆点表示。"""
        if active:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#232c38"))
            p.drawRoundedRect(QRectF(1, y0 - 2, self.LEFT - 6, y1 - y0 + 6), 4, 4)
            p.setBrush(QColor("#3d8bfd"))
            p.drawRoundedRect(QRectF(1, y0 - 2, 3, y1 - y0 + 6), 1.5, 1.5)

        cx = 12
        cy = (y0 + y1) // 2 - (5 if track.sub else 0)
        color = {"ok": QColor("#7bdc8a"), "warn": QColor("#ffb020"),
                 "bad": QColor("#c07bff"), "loading": QColor("#5a8fd0")}.get(
                     track.state, QColor("#5a6169"))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawEllipse(QPointF(cx, cy), 3.2, 3.2)

        p.setPen(QColor("#e6ebf0") if active else QColor("#98a2ac"))
        f = QFont()
        f.setPointSize(8)
        f.setBold(active)
        p.setFont(f)
        name_width = self.LEFT - 22 - (19 if track.master else 0)
        name = p.fontMetrics().elidedText(track.label, Qt.TextElideMode.ElideRight, name_width)
        p.drawText(QRect(cx + 7, cy - 8, name_width, 16),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   name)
        if track.master:
            # 主镜头标记：段块上的任务编号只写在这一路，名字旁挂个「主」字眼
            badge = QRectF(self.LEFT - 19, cy - 6, 15, 12)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#ffb020"))
            p.drawRoundedRect(badge, 3, 3)
            p.setPen(QColor("#14171a"))
            fm = QFont()
            fm.setPointSize(6)
            p.setFont(fm)
            p.drawText(badge, Qt.AlignmentFlag.AlignCenter, "主")

        if track.sub:
            p.setPen(QColor("#6b737b"))
            f2 = QFont("Consolas", 7)
            p.setFont(f2)
            p.drawText(QRect(cx - 2, cy + 6, self.LEFT - 12, 12),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       track.sub)

    def _in_view(self, t0: float, t1: float | None = None) -> bool:
        """这一段（或这一点）在当前缩放视窗里露不露脸。"""
        start, span = self._view()
        end = start + span
        t1 = t0 if t1 is None else t1
        return t1 >= start - 1e-6 and t0 <= end + 1e-6

    def _paint_track_body(self, p: QPainter, track: TimelineTrack,
                          top: int, bottom: int, active: bool) -> None:
        # 轨道底条：不管有没有段都画一条，四条轨道才看得出是四条轨道
        # （之前只在没段时画，排了任务轨道就黑成一片，看不出这路在哪）
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#2e3946") if active else QColor("#262f3a"))
        p.drawRoundedRect(QRectF(self._left() + self.PAD, top + 1,
                                 max(1, self.width() - self._left() - 2 * self.PAD),
                                 bottom - top - 2), 3, 3)
        # 段块：选中区用半透明蓝色叠在轨道上。
        if track.segments:
            for i, seg in enumerate(track.segments):
                if not self._in_view(seg.start, seg.end):
                    continue                      # 放大后只画视野里这几段
                s = min(seg.start, self.duration)
                e = min(seg.end, self.duration)
                x1, x2 = self._x(s), max(self._x(e), self._x(s) + 1)
                x1c = max(x1, self._left() - 8)
                x2c = min(x2, self.width() + 8)
                # 十几秒任务在整片视图里往往只有 2~6 像素，至少保留一块
                # 可辨认的颜色；真实端点仍由起止线和清单记录。
                x2c = max(x2c, min(self.width() + 8, x1c + 12))
                # 选中的段：四条轨道同一位置一起亮起（四路切的是同一段时间），
                # 选中期间颜色恒定——不随播放头走、不加描边或别的装饰，只提一档亮度
                global_i = (track.segment_indices[i]
                            if i < len(track.segment_indices) else i)
                chosen = global_i == self.sel_segment
                if active:
                    color = QColor("#2c4a6e") if i % 2 == 0 else QColor("#273f5c")
                    if seg.start <= self.playhead < seg.end:
                        color = QColor("#34465b")
                else:
                        color = QColor("#34465b")
                p.setPen(Qt.PenStyle.NoPen)
                if chosen:
                    color = QColor(self.SEL_TINT)
                    color.setAlpha(184)
                p.setBrush(color)
                p.drawRoundedRect(QRectF(x1c, top + 1, max(1, x2c - x1c - 1),
                                         bottom - top - 2), 3, 3)
        # 码流丢帧：大缺口铺紫区，零散的一两帧只在轨道下缘点一道刻度。
        if track.marks:
            cols: dict[int, int] = {}
            ticks: list[int] = []
            for m in track.marks:
                if m["kind"] != "defect":
                    continue
                if not self._in_view(m["pts"], m["pts"] + max(0.0, m["span"])):
                    continue
                left = min(max(self._left() + self.PAD, self._x(m["pts"])),
                           self.width() - self.PAD)
                right = left
                if m["span"] > 0:
                    right = min(max(left, self._x(m["pts"] + m["span"])),
                                self.width() - self.PAD)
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
                p.setOpacity(0.42 if active else 0.34)
                for a, b in runs:
                    p.drawRect(QRect(a, top + 1, b - a + 1, max(1, bottom - top - 1)))
                p.setOpacity(1.0)
                p.setPen(QPen(QColor(192, 123, 255, 210 if active else 140), 1))
                for a, b in runs:
                    p.drawLine(a, top + 1, a, bottom)
                    p.drawLine(b, top + 1, b, bottom)
            if ticks:
                tail = bottom - max(7, (bottom - top) // 3)
                p.setPen(QPen(QColor(192, 123, 255, 165 if active else 150), 1))
                for x in ticks:
                    p.drawLine(x, tail, x, bottom)

        # 画面时钟跳变：本轨道内的 9px 竖带 + 虚线；标签只给当前轨道，免得四条都在写字
        if track.marks:
            mark_x = [self._x(v) for v in (self.mark_in, self.mark_out)
                      if v is not None] if active else []
            lanes: list[list[tuple[float, float]]] = [
                [(x - 16, x + 2) for x in mark_x], [], []]
            lane_y = (top + 2, top + 18, top + 34)
            old_font = p.font()
            p.setFont(QFont("Consolas", 7))
            for m in track.marks:
                if not self._in_view(m["pts"], m["pts"] + max(0.0, m["span"])):
                    continue
                x = self._x(m["pts"])
                left = x - m["width"] // 2 if m["anchor"] == "center" else x
                right = left + m["width"]
                if m["span"] > 0:
                    right = max(right, self._x(m["pts"] + m["span"]))
                if m["kind"] == "join_gap":
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(m["color"])
                    p.drawRect(QRectF(left, bottom - 4, max(1.0, right - left), 3))
                elif m["kind"] == "jump":
                    # 色带只在本轨内画（上下各缩 2px）：四路同一处跳变时，四条带子
                    # 各自独立，不会被看成一整条贯穿全屏的长竖线
                    multi = len(self.tracks) > 1
                    inset = 2 if multi else 1
                    rect = QRectF(left, top + inset, max(1.0, right - left),
                                  max(2.0, bottom - top - 2 * inset))
                    fill = QColor(m["color"])
                    fill.setAlpha(m["alpha"] if active else 85)
                    p.setBrush(fill)
                    p.setPen(QPen(QColor(m["color"]), 1) if multi
                             else Qt.PenStyle.NoPen)
                    p.drawRoundedRect(rect, 2, 2)
                    if not multi:
                        # 单轨：再用一条虚线挂到刻度上，方便对准位置
                        p.setBrush(Qt.BrushStyle.NoBrush)
                        p.setPen(QPen(m["color"], 1,
                                      Qt.PenStyle.DashLine if m["dash"]
                                      else Qt.PenStyle.SolidLine))
                        p.drawLine(x, top + inset, x, bottom - inset)
                text = m["text"] if active else ""
                if not text:
                    continue
                tw = p.fontMetrics().horizontalAdvance(text) + 8
                mid = (left + right) // 2
                lx = min(max(self._left() + self.PAD, mid - tw // 2),
                         max(self._left() + self.PAD,
                             self.width() - self.PAD - tw))
                lane = next((i for i, used in enumerate(lanes)
                             if not any(lx < b and lx + tw > a for a, b in used)), None)
                if lane is None:                      # 三条道都占满了就不写字，只留色带
                    continue
                if lane_y[lane] + 12 > bottom:        # 多轨时轨道矮，放不下就不写
                    continue
                lanes[lane].append((lx - 2, lx + tw + 2))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(m["color"])
                p.drawRoundedRect(QRectF(lx, lane_y[lane], tw, 12), 3, 3)
                p.setPen(QColor("#14171a"))
                p.drawText(QRect(lx, lane_y[lane], tw, 12),
                           Qt.AlignmentFlag.AlignCenter, text)
            p.setFont(old_font)

        # 切点
        if track.segments and active:
            p.setPen(QPen(QColor("#ff7a66"), 1))
            for seg in track.segments[1:]:
                if self._in_view(seg.start):
                    p.drawLine(self._x(seg.start), top + 1, self._x(seg.start), bottom)

        # 关键帧刻度（按像素列抽稀）
        if track.keyframes and active:
            p.setPen(QPen(QColor("#4d7ea8"), 1))
            seen: set[int] = set()
            for k in track.keyframes:
                if not self._in_view(k):
                    continue
                x = self._x(k)
                if x in seen:
                    continue
                seen.add(x)
                p.drawLine(x, bottom - 5, x, bottom)

        if active:
            self._paint_marks(p, top, bottom)
        self._paint_task_badges(p, track, top, bottom)

    def _paint_task_badges(self, p: QPainter, track: TimelineTrack,
                           top: int, bottom: int) -> None:
        """编号最后绘制，保证窄段和跳变标签重叠时仍能看清。"""
        if not track.segments or not track.badges:
            return
        old_font = p.font()
        font = QFont("Consolas", 7)
        font.setBold(True)
        p.setFont(font)
        for i, seg in enumerate(track.segments):
            badge = track.badges[i] if i < len(track.badges) else ""
            if not badge or not self._in_view(seg.start, seg.end):
                continue
            width = p.fontMetrics().horizontalAdvance(badge) + 8
            x = self._x(seg.start)
            lx = min(max(self._left() + self.PAD, x),
                     max(self._left() + self.PAD, self.width() - self.PAD - width))
            lane = i % max(1, int((bottom - top - 2) // 12))
            ly = top + 2 + lane * 11
            if ly + 11 > bottom:
                ly = top + 2
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#f0f5fb"))
            p.drawRoundedRect(QRectF(lx, ly, width, 11), 3, 3)
            p.setPen(QColor("#12161b"))
            p.drawText(QRectF(lx, ly, width, 11),
                       Qt.AlignmentFlag.AlignCenter, badge)
        p.setFont(old_font)

    def _paint_marks(self, p: QPainter, top: int, bottom: int) -> None:
        """当前轨道的起止标记：区间淡黄底 + 两条实线 + 「起」「止」方块。"""
        mi = self._x(self.mark_in) if self.mark_in is not None else None
        mo = self._x(self.mark_out) if self.mark_out is not None else None
        if mi is not None and mo is not None and mo > mi:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 176, 32, 58))
            p.drawRect(QRect(mi, top, mo - mi, bottom - top))
        for x, value, color, text in ((mi, self.mark_in, QColor("#ffb020"), "起"),
                                      (mo, self.mark_out, QColor("#7bdc8a"), "止")):
            if x is None or value is None:
                continue
            p.setPen(QPen(color, 2))
            p.drawLine(x, top - 4, x, bottom + 2)
            if not self._in_view(value):
                continue                          # 放大后标记在视野外：只留线，不贴方块
            p.setBrush(color)
            p.setPen(Qt.PenStyle.NoPen)
            lx = min(max(1, x - 14), max(1, self.width() - 15))
            ly = top + 2
            p.drawRoundedRect(QRect(lx, ly, 14, 14), 3, 3)
            p.setPen(QColor("#14171a"))
            p.drawText(QRect(lx, ly, 14, 14), Qt.AlignmentFlag.AlignCenter, text)

    def _paint_ruler(self, p: QPainter, w: int, h: int) -> None:
        left = self._left()
        top = 24 if len(self.tracks) <= 1 else 20
        start, span = self._view()
        step = self._tick_step()
        p.setPen(QPen(QColor("#3d434a"), 1))
        p.drawLine(left + self.PAD, top - 6, w - self.PAD, top - 6)
        p.setFont(QFont("Consolas", 8))
        p.setPen(QColor("#9aa3ad"))
        t = start - (start % step) if start > 1e-6 else 0.0
        while t <= start + span + 1e-6:
            if t >= start - 1e-6:
                x = self._x(t)
                p.drawLine(x, top - 6, x, top - 1)
                p.drawText(x + 3, top - 9, self._tick_label(t, span))
            t += step
        self._paint_zoom_badge(p, w, top, span)

    def _tick_label(self, t: float, span: float) -> str:
        """放大到几十秒时 mm:ss 会重复，改用带小数的秒。"""
        epoch = self._axis_osd_epoch(t)
        if epoch is not None:
            try:
                moment = _dt.datetime.fromtimestamp(epoch)
                if span < 20:
                    return moment.strftime("%H:%M:%S.%f")[:-4]
                return moment.strftime("%H:%M:%S")
            except (OverflowError, OSError, ValueError):
                pass
        if span < 20:
            return f"{t:.1f}s"
        return format_tc_short(t) if span >= 60 else f"{t:.1f}s"

    def _paint_zoom_badge(self, p: QPainter, w: int, top: int, span: float) -> None:
        """右上角标出放大倍数，顺手把「怎么退出」写在旁边。"""
        if span >= self.duration - 1e-6:
            return
        text = f"×{self.duration / span:.1f}"
        p.setFont(QFont("Consolas", 8))
        tw = p.fontMetrics().horizontalAdvance(text) + 10
        x = w - self.PAD - tw
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(47, 111, 208, 210))
        p.drawRoundedRect(QRectF(x, 2, tw, 14), 3, 3)
        p.setPen(QColor("#ffffff"))
        p.drawText(QRectF(x, 2, tw, 14), Qt.AlignmentFlag.AlignCenter, text)
        hint = "双击空白复原"
        hw = p.fontMetrics().horizontalAdvance(hint)
        if x - hw - 12 > self._left() + self.PAD:
            p.setPen(QColor("#6b737b"))
            p.drawText(QRectF(x - hw - 8, 2, hw, 14),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                       hint)

    def _paint_playhead(self, p: QPainter, w: int, h: int) -> None:
        top = 24 if len(self.tracks) <= 1 else 20
        bottom = h - 18
        start, span = self._view()
        if not (start - 1e-6 <= self.playhead <= start + span + 1e-6):
            return                              # 播放头在视野外就不画，免得贴边误导
        px = self._x(self.playhead)
        p.setPen(QPen(QColor("#3d8bfd"), 2))
        p.drawLine(px, top - 8, px, bottom + 2)
        epoch = self._axis_osd_epoch(self.playhead)
        if epoch is not None:
            try:
                label = _dt.datetime.fromtimestamp(epoch).strftime("%H:%M:%S")
            except (OverflowError, OSError, ValueError):
                label = format_tc(self.playhead)
        else:
            label = format_tc(self.playhead)
        p.setFont(QFont("Consolas", 8))
        tw = p.fontMetrics().horizontalAdvance(label) + 10
        lx = min(max(self._left() + self.PAD, px - tw // 2), w - tw - self.PAD)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#2f6fd0"))
        p.drawRoundedRect(QRectF(lx, bottom + 2, tw, 16), 4, 4)
        p.setPen(QColor("#ffffff"))
        p.drawText(QRect(lx, bottom + 2, tw, 16), Qt.AlignmentFlag.AlignCenter, label)

    # -------------------------------------------------- 鼠标
    def wheelEvent(self, event) -> None:  # noqa: N802
        """剪映式滚轮：Ctrl+滚轮＝缩放（光标处为锚点）；普通滚轮＝放大后前后平移。

        没放大时普通滚轮不缩放（交给外层），免得一上手就误把轨道缩没。
        """
        if self.duration <= 0:
            return
        delta = event.angleDelta()
        mods = event.modifiers()
        if delta.x() and not delta.y():               # 触控板横向滚动 = 平移
            _start, span = self._view()
            self._pan(delta.x() / 120.0 * span * 0.15)
            event.accept()
            return
        dy = delta.y()
        if not dy:
            event.ignore()
            return
        if mods & Qt.KeyboardModifier.ControlModifier:
            self._zoom_at(int(event.position().x()), 1.35 ** (dy / 120.0))
            event.accept()
            return
        # 普通滚轮：只在放大后用来前后挪视野（上滚＝往前看，下滚＝往后看）
        if self.zoomed():
            _start, span = self._view()
            self._pan(-dy / 120.0 * span * 0.2)
            event.accept()
            return
        event.ignore()                       # 整片视野下普通滚轮不动，别误触发缩放

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        """双击别的轨道＝切到那一路；双击段块＝放大到这一段；双击空白＝回到整片视野。"""
        if event.button() != Qt.MouseButton.LeftButton or self.duration <= 0:
            return
        x = int(event.position().x())
        row = self._row_at(int(event.position().y()))
        if len(self.tracks) > 1 and row is not None and row != self.active:
            key = self.tracks[row].key
            if key:
                self.trackActivated.emit(key)
            event.accept()
            return
        seg = self.segment_at(x, row)
        if seg is not None:
            item = self.segments[seg]
            global_seg = self._global_segment_index(seg)
            self.set_selected_segment(global_seg)
            self.zoom_to(item.start, item.end)
            self.segmentClicked.emit(global_seg)
            event.accept()
            return
        if self.zoomed():
            self.reset_zoom()
            event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        x = int(event.position().x())
        y = int(event.position().y())
        row = self._row_at(y)

        if event.button() == Qt.MouseButton.MiddleButton:
            # 中键按住拖动 = 平移视野（放大后最顺手的挪法）
            start, _span = self._view()
            self._pan_drag = (x, start)
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton:
            seg = self.segment_at(x, row)
            if seg is not None:
                global_seg = self._global_segment_index(seg)
                self.set_selected_segment(global_seg)
                self.segmentMenuRequested.emit(global_seg)
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return

        if row is not None and x >= self._left() and self._hit(x) is None:
            track = self.tracks[row]
            mark = self._mark_at(x, track)
            if mark is not None and (mark["kind"] != "join_gap"
                                     or y >= self._rows()[row][1] - 9):
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                self.anomalyRequested.emit(track.key, mark["pts"])
                event.accept()
                return

        if len(self.tracks) > 1 and row is not None and row != self.active:
            # 单点不切换：四条轨道上下紧挨着，一下点偏就把播放器换走了。
            # 改成双击才切（见 mouseDoubleClickEvent），第一次点偏时给一句提示。
            if not self._switch_hint_done:
                self._switch_hint_done = True
                name = getattr(self.tracks[row], "label", "") or ""
                self.trackHintRequested.emit(
                    f"双击「{name}」这条轨道才会切过去，单点不换片（防误触）")
            event.accept()
            return
        if x < self._left() or self.duration <= 0:
            return
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        # 点段块＝选中这一段（不移动播放头，免得一跳就把标好的位置冲掉）
        seg = self.segment_at(x, row)
        if seg is not None:
            global_seg = self._global_segment_index(seg)
            self.set_selected_segment(global_seg)
            self.segmentClicked.emit(global_seg)
            return
        self.sel_segment = None
        self.update()
        hit = self._hit(x)
        if hit is not None:
            self._drag = hit
            self.setCursor(Qt.CursorShape.SizeHorCursor)
            return
        # 按住空白处拖动 = 拖着播放头走：先立刻定位一次，之后 move 里限流跟进
        self._scrub = True
        self._last_scrub_ms = 0.0              # 允许第一条 move 立刻发 seek
        self.seekRequested.emit(self._t(x))

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        if key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace) and self.sel_segment is not None:
            self.segmentDeleteRequested.emit(self.sel_segment)
            event.accept()
            return
        if key == Qt.Key.Key_Escape and self.sel_segment is not None:
            self.sel_segment = None
            self.update()
            event.accept()
            return
        super().keyPressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self.duration <= 0:
            return
        x = int(event.position().x())
        y = int(event.position().y())
        self._mouse = (x, y)                   # 徽标跟着光标走
        if self._pan_drag is not None:
            x0, start0 = self._pan_drag
            _s, span = self._view()
            px = max(1, self.width() - self._left() - 2 * self.PAD)
            self._follow = False
            self._set_view(start0 + (x0 - x) / px * span, span)
            return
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
        if self._scrub:
            # 拖着播放头走：播放头和徽标立刻动，真正 seek 限流 90ms 一条
            t = self._t(x)
            self.playhead = t
            now = time.monotonic() * 1000.0
            if now - self._last_scrub_ms >= 90.0:
                self._last_scrub_ms = now
                self.seekRequested.emit(t)
            self.update()
            return
        self._hover_x = x
        if x < self._left():
            row = self._row_at(y)
            if row is not None:
                t = self.tracks[row]
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                tip = f"{t.label}　点击切到这一路"
                if t.sub:
                    tip += f"\n{t.sub}"
                self._set_tip(tip)
            return
        row = self._row_at(y)
        track = self.tracks[row] if row is not None else self._cur()
        mark = self._mark_at(x, track) if self._hit(x) is None else None
        if mark is not None:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            tip = mark["tip"] + "\n点击定位到异常前"
            if len(self.tracks) > 1:
                tip = f"【{track.label}】\n{tip}"
            self._set_tip(tip)
            return
        self.setCursor(Qt.CursorShape.SizeHorCursor if self._hit(x) is not None
                       else Qt.CursorShape.PointingHandCursor)
        prefix = f"{track.label}　" if len(self.tracks) > 1 else ""
        seg = self.segment_at(x, row)
        if seg is not None and row in (None, self.active):
            item = self.segments[seg]
            global_seg = self._global_segment_index(seg)
            self._set_tip(
                f"{prefix}第 {global_seg + 1} 段　{format_tc(item.start)} → {format_tc(item.end)}"
                f"（{item.dur:.2f}s）\n点击选中这一段，按 Delete 从任务里撤掉；右键也有菜单")
            return
        self._set_tip("")                      # 悬停位置：时间直接画在徽标里，不再弹 tooltip
        super().mouseMoveEvent(event)

    def _set_tip(self, text: str) -> None:
        """setToolTip 只有内容真变了才调——每次 move 都设会让 Qt 反复弹 tooltip 窗口。"""
        if text != self._tip:
            self._tip = text
            self.setToolTip(text)

    def _badge_text(self, t: float) -> tuple[str, str]:
        """悬停/拖动位置的两行时间：视频时间精确到 0.1s，画面内置时间到秒。"""
        epoch = self._axis_osd_epoch(t)
        if epoch is not None:
            line1 = f"主轨 {format_tc_short(t)}.{int(t * 10) % 10}"
            try:
                line2 = _dt.datetime.fromtimestamp(epoch).strftime("画面 %H:%M:%S")
            except (OverflowError, OSError, ValueError):
                line2 = ""
            return line1, line2
        line1 = f"视频 {format_tc_short(t)}.{int(t * 10) % 10}"
        line2 = ""
        if self._clock is not None and getattr(self._clock, "ok", False):
            line2 = f"画面 {self._clock.osd_text_at(t, with_date=False)}"
        return line1, line2

    def _paint_time_badge(self, p: QPainter) -> None:
        """光标旁的小时间牌：拖动时也能看到正落在哪一秒（含内置时间）。"""
        if self.duration <= 0 or self._mouse is None:
            return
        x, y = self._mouse
        if x < self._left():
            return
        t = self.playhead if self._scrub else self._t(x)
        line1, line2 = self._badge_text(t)
        p.setFont(QFont("Consolas", 8))
        fm = p.fontMetrics()
        w1 = fm.horizontalAdvance(line1)
        w2 = fm.horizontalAdvance(line2)
        bw = max(w1, w2) + 14
        bh = (fm.height() + 2) * (2 if line2 else 1) + 8
        bx = min(max(self._left() + 2, x - bw // 2), self.width() - bw - 2)
        by = y - bh - 10
        if by < 2:
            by = min(y + 12, self.height() - bh - 2)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(23, 27, 32, 235))
        p.drawRoundedRect(QRectF(bx, by, bw, bh), 4, 4)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor("#4a525b"), 1))
        p.drawRoundedRect(QRectF(bx + 0.5, by + 0.5, bw - 1, bh - 1), 4, 4)
        p.setPen(QColor("#dfe6ee"))
        ty = by + 4
        p.drawText(QRect(bx + 7, ty, w1 + 4, fm.height()),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, line1)
        if line2:
            p.setPen(QColor("#ffd479"))
            p.drawText(QRect(bx + 7, ty + fm.height() + 2, w2 + 4, fm.height()),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, line2)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._pan_drag is not None:
            self._pan_drag = None
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            event.accept()
            return
        if self._scrub:
            self._scrub = False
            # 松手时按最终位置补一次 seek：拖动中限流省掉的最后一跳在这里落定
            self.seekRequested.emit(self._t(int(event.position().x())))
            self.update()
            event.accept()
            return
        if self._drag is None:
            return
        name, value = self._drag, (self.mark_in if self._drag == "in"
                                   else self.mark_out)
        self._drag = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        if value is not None:
            self.markReleased.emit(name, value)

    def leaveEvent(self, event) -> None:  # noqa: N802
        """光标离开：徽标消失、悬停提示清掉。"""
        self._mouse = None
        self._hover_x = None
        self._set_tip("")
        self.update()
        super().leaveEvent(event)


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

    def open(self, path: str, fps: float, rotation: int = 0,
             start: float = 0.0) -> None:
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
        self.seek(max(0.0, float(start or 0.0)))

    def close_capture(self) -> None:
        with self._lock:
            if self.cap is not None:
                try:
                    self.cap.release()
                except Exception:
                    pass
                self.cap = None

    def stop(self) -> None:
        self._timer.stop()
        self._pending = None
        self.path = ""
        self.close_capture()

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


class _FrameStepTask(QRunnable):
    def __init__(self, token: int, path: str, pos: float, steps: int, fps: float,
                 height: int, cancel: threading.Event):
        super().__init__()
        self.token = token
        self.args = (path, pos, steps, fps, height, cancel)
        self.steps = steps
        self.signals = _FrameStepSignals()

    def run(self) -> None:
        try:
            window = load_frame_window(*self.args)
        except Exception:
            window = None
        self.signals.ready.emit(self.token, self.steps, window)


class _FrameStepSignals(QObject):
    ready = pyqtSignal(int, int, object)


class VideoPlayer(QWidget):
    """真播放器：QMediaPlayer + QVideoWidget，带进度、倍速、音量。
    无可用多媒体后端时自动降级为 cv2 静帧预览，界面不崩。"""

    positionChanged = pyqtSignal(float)
    durationChanged = pyqtSignal(float)
    backendFailed = pyqtSignal(str)
    proxyRequested = pyqtSignal(str, int)     # 源路径, 目标高度：主窗口后台转代理
    qualityChanged = pyqtSignal(int)          # 预览画质档位变了（0 原画）

    SPEEDS = (("0.5×", 0.5), ("1×", 1.0), ("1.5×", 1.5), ("2×", 2.0), ("4×", 4.0))

    def __init__(self, parent=None):
        super().__init__(parent)
        self.path = ""
        self.play_path = ""                   # 实际播的文件：选了低画质时是代理
        self.rotation = 0
        self.clock = None                     # ClockAnchor：进度条悬停时显示内置时间
        self._dragging = False
        self._resume_after_drag = False
        self._drag_target_ms = 0
        self._want_first = False
        self._degraded = False
        self._ignore_positions = False         # 换片/seek 时屏蔽中间的 0 位置回调
        self._fps = 25.0
        self._start_at = 0.0                  # 打开后要落到的位置（切轨道时保持进度）
        self._frame_mode = False
        self._frame_pos = 0.0
        self._rendered_pos: float | None = None
        self._frame_window: FrameWindow | None = None
        self._frame_shown = False
        self._frame_pending = 0
        self._frame_token = 0
        self._frame_cancel: threading.Event | None = None
        self._frame_repeat = False
        self._deferred_proxy = ""
        self._play_when_loaded = False
        # seek 合并：110ms 内的连续 seek（快进键连点）只解最后一次，
        # 长视频每次 seek 都要从关键帧解到目标帧，连点会叠加成解码风暴
        self._pending_seek: float | None = None
        self._seek_timer = QTimer(self)
        self._seek_timer.setSingleShot(True)
        self._seek_timer.setInterval(110)
        self._seek_timer.timeout.connect(self._flush_seek)
        self._drag_seek_timer = QTimer(self)
        self._drag_seek_timer.setSingleShot(True)
        self._drag_seek_timer.setInterval(45)
        self._drag_seek_timer.timeout.connect(self._flush_drag_seek)
        self._seek_inflight = False
        self._seek_inflight_target = 0
        self._seek_ack_timer = QTimer(self)
        self._seek_ack_timer.setSingleShot(True)
        self._seek_ack_timer.setInterval(220)
        self._seek_ack_timer.timeout.connect(self._seek_ack_timeout)

        self.fallback = PreviewPane(self)
        self.stack = QStackedWidget(self)
        self._idle_preview = QWidget()
        self._idle_preview.setObjectName("previewIdle")
        idle_layout = QVBoxLayout(self._idle_preview)
        idle_layout.setSpacing(7)
        idle_layout.addStretch(1)
        frame = QLabel("▭")
        frame.setObjectName("previewIdleGlyph")
        frame.setAlignment(Qt.AlignmentFlag.AlignCenter)
        idle_layout.addWidget(frame)
        self._idle_message = QLabel("拖入视频开始")
        self._idle_message.setObjectName("previewIdleMessage")
        self._idle_message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        idle_layout.addWidget(self._idle_message)
        idle_layout.addStretch(1)
        self.stack.addWidget(self._idle_preview)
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
        self._frame_view = QLabel()
        self._frame_view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._frame_view.setStyleSheet("background:#000000")
        self._frame_view.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.stack.addWidget(self._frame_view)
        self.stack.setCurrentWidget(self._idle_preview)

        # ---- 控制条
        transport = QWidget()
        transport.setObjectName("previewTransport")
        grid = QGridLayout(transport)
        grid.setContentsMargins(6, 3, 6, 4)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(2, 1)
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.btn_play = QPushButton("▶")
        self.btn_play.setFixedSize(44, 30)
        self.btn_play.setObjectName("primary")
        self.btn_play.setProperty("previewPlay", True)
        self.btn_play.setAccessibleName("播放")
        self.btn_play.setToolTip("播放（空格）")
        self.slider = MarkSlider()
        self.slider.setObjectName("previewSeek")
        self.slider.setRange(0, 0)
        self.lbl_time = QLabel("00:00:00 / 00:00:00")
        self.lbl_time.setMinimumWidth(190)
        self.lbl_time.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_time.setObjectName("previewTimecode")
        self.cmb_speed = QComboBox()
        for text, val in self.SPEEDS:
            self.cmb_speed.addItem(text, val)
        self.cmb_speed.setCurrentIndex(1)
        self.cmb_speed.setFixedWidth(66)
        self.cmb_speed.setAccessibleName("播放倍速")
        self.cmb_speed.setToolTip(
            "播放倍速。超过 1× 自动静音（音频变调费 CPU，是卡顿源之一）。\n"
            "倍速仍卡时可用 Ctrl + 左右方向键每次跳 5 秒，"
            "比连续 4× 播放流畅得多。")
        # 预览画质：低画质 = 播一份低分辨率代理，解码压力小很多；切段/抽帧仍用原片
        self.cmb_quality = QComboBox()
        for text, h in QUALITY_CHOICES:
            self.cmb_quality.addItem(text, h)
        self.cmb_quality.setFixedWidth(124)
        self.cmb_quality.setAccessibleName("预览画质")
        self.cmb_quality.setToolTip(
            "预览画质。选低画质时，程序会在后台按目标高度转一份小文件用来播放，"
            "4K 素材的 seek 与倍速会明显更顺。\n"
            "代理只在预览里用：切段、抽帧、导出、读画面时钟一律用原片，产物不受影响。\n"
            "首次切换需要转码（几分钟素材约十几秒），转好会缓存，下次直接秒开。")
        self.sld_vol = QSlider(Qt.Orientation.Horizontal)
        self.sld_vol.setRange(0, 100)
        self.sld_vol.setValue(80)
        self.sld_vol.setFixedWidth(76)

        bar.addWidget(self.btn_play)
        self.btn_prev_frame = QPushButton("上一帧")
        self.btn_prev_frame.setToolTip("向前看一帧（←）")
        self.btn_next_frame = QPushButton("下一帧")
        self.btn_next_frame.setToolTip("向后看一帧（→）")
        for button in (self.btn_prev_frame, self.btn_next_frame):
            button.setFixedSize(58, 30)
            button.setProperty("frameStep", True)
            bar.addWidget(button)
        self.btn_prev_frame.clicked.connect(lambda: self.step_frame(-1))
        self.btn_next_frame.clicked.connect(lambda: self.step_frame(1))
        bar.addStretch(1)
        grid.addWidget(self.slider, 0, 0, 1, 3)
        grid.addLayout(bar, 1, 0)
        grid.addWidget(self.lbl_time, 1, 1)
        self._transport_grid = grid
        self._preview_options = QWidget()
        options = QHBoxLayout(self._preview_options)
        options.setContentsMargins(0, 0, 0, 0)
        options.setSpacing(6)
        self._preview_settings = QWidget()
        settings = QHBoxLayout(self._preview_settings)
        settings.setContentsMargins(0, 0, 0, 0)
        settings.setSpacing(6)
        speed_label = QLabel("倍速")
        quality_label = QLabel("画质")
        for control in (speed_label, self.cmb_speed, quality_label, self.cmb_quality):
            settings.addWidget(control)
        options.addWidget(self._preview_settings)
        volume_label = QLabel("音量")
        options.addWidget(volume_label)
        options.addWidget(self.sld_vol)
        self._preview_bar = QHBoxLayout()
        self._preview_bar.addStretch(1)
        self._preview_bar.addWidget(self._preview_options)
        grid.addLayout(self._preview_bar, 1, 2)
        self._options_button = QPushButton("更多 ▾")
        self._options_button.setObjectName("previewMore")
        self._options_button.setToolTip("调整音量")
        self._options_button.clicked.connect(self._open_preview_options)
        self._options_button.hide()
        self._preview_bar.addWidget(self._options_button)
        self._options_popup = QDialog(self, Qt.WindowType.Popup)
        self._options_popup.setObjectName("previewOptions")
        popup_layout = QVBoxLayout(self._options_popup)
        popup_layout.setContentsMargins(12, 10, 12, 10)
        # 预览选项需要能移到弹窗，行内尺寸由可用宽度决定。
        self._preview_options.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._secondary_controls = (
            speed_label, self.cmb_speed, quality_label, self.cmb_quality, volume_label, self.sld_vol)
        for control in self._secondary_controls:
            control.setProperty("previewSecondary", True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.stack, 1)
        lay.addWidget(transport)

        self.btn_play.clicked.connect(self.toggle)
        self.slider.sliderPressed.connect(self._on_press)
        self.slider.sliderMoved.connect(self._on_move)
        self.slider.sliderReleased.connect(self._on_release)
        self.slider.hoverMoved.connect(self._on_hover)
        self.cmb_speed.currentIndexChanged.connect(self._on_speed)
        self.cmb_quality.currentIndexChanged.connect(self._on_quality)
        self.sld_vol.valueChanged.connect(self._on_volume)

        if HAS_MM:
            self.player = QMediaPlayer(self)
            self.audio = QAudioOutput(self)
            self.audio.setVolume(0.8)
            self.player.setAudioOutput(self.audio)
            self.player.setVideoOutput(self.video)
            self.video.videoSink().videoFrameChanged.connect(self._on_rendered_frame)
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

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        bar = self._preview_bar
        options = self._preview_options
        settings = self._preview_settings
        options_layout = options.layout()
        inline_width = options.sizeHint().width()
        if settings.parentWidget() is not options:
            inline_width += settings.sizeHint().width() + options_layout.spacing()
        required = 2 * inline_width + self.lbl_time.minimumWidth() + 24
        compact = event.size().width() < required
        self._options_button.setVisible(compact)
        if compact:
            if options.parentWidget() is not self._options_popup:
                options_layout.removeWidget(settings)
                self._transport_grid.addWidget(settings, 2, 0, 1, 3, Qt.AlignmentFlag.AlignRight)
                settings.show()
                bar.removeWidget(options)
                self._options_popup.layout().addWidget(options)
                options.show()
        elif options.parentWidget() is self._options_popup:
            self._options_popup.hide()
            self._transport_grid.removeWidget(settings)
            options_layout.insertWidget(0, settings)
            settings.show()
            self._options_popup.layout().removeWidget(options)
            bar.insertWidget(bar.indexOf(self._options_button), options)
            options.show()

    def _open_preview_options(self) -> None:
        popup = self._options_popup
        margins = popup.layout().contentsMargins()
        width = self._preview_options.sizeHint().width() + margins.left() + margins.right()
        height = self._preview_options.sizeHint().height() + margins.top() + margins.bottom()
        popup.resize(width, height)
        anchor = self._options_button.mapToGlobal(QPoint(self._options_button.width(), 0))
        screen = self._options_button.screen().availableGeometry()
        popup.move(max(screen.left(), anchor.x() - width),
                   max(screen.top(), anchor.y() - height - 4))
        popup.show()

    # ---------------------------------------------------------------- 对外
    def show_probe_pending(self) -> None:
        if self.stack.currentWidget() is self._idle_preview:
            self._idle_message.setText("正在探测…")

    def set_clock(self, anchor) -> None:
        """传入 ClockAnchor：进度条悬停/拖动的时间标签才带上画面内置时间。"""
        self.clock = anchor

    # ------------------------------------------------------------ 预览画质
    def quality_height(self) -> int:
        """当前预览画质（短边高度）；0 表示原画。"""
        return int(self.cmb_quality.currentData() or 0)

    def set_quality(self, height: int) -> None:
        """外部设置画质（启动恢复设置用），不触发 proxyRequested。"""
        i = self.cmb_quality.findData(int(height or 0))
        if i < 0:
            i = 0
        self.cmb_quality.blockSignals(True)
        self.cmb_quality.setCurrentIndex(i)
        self.cmb_quality.blockSignals(False)

    def _on_quality(self, _index: int) -> None:
        self.qualityChanged.emit(self.quality_height())

    def open(self, path: str, fps: float = 25.0, rotation: int = 0,
             start: float = 0.0, src_height: int = 0) -> None:
        """打开视频。start：切到另一路轨道时保持当前进度，别退回片头。

        src_height：源画面上限高度。选了低画质且源比目标高时，改为播代理；
        代理还没转好就先播原片，同时请主窗口后台转，转好再无缝切过去。
        """
        # stop() 可能先回调 position=0；从这一刻起屏蔽中间位置，
        # 等新视频真正到 start 后再让时间轴跟随，避免切轨时来回跳。
        self._ignore_positions = True
        self.stop()
        self.path = path
        self.rotation = rotation
        self._fps = max(1.0, float(fps or 25.0))
        self._start_at = max(0.0, float(start or 0.0))
        self._degraded = self.player is None
        self.play_path = path
        want = self.quality_height()
        if want and (src_height <= 0 or src_height > want):
            cached = proxy_ready(path, want)
            if cached:
                self.play_path = cached
            else:
                self.proxyRequested.emit(path, want)
        if self.player is None:
            self.stack.setCurrentWidget(self.fallback)
            self.fallback.open(path, self._fps, rotation, start=self._start_at)
            self.lbl_time.setText(f"{format_tc(self._start_at)} / 00:00:00")
            return
        self._set_transport_enabled(True)
        self._want_first = True
        self.stack.setCurrentWidget(self.video)
        self.player.setSource(QUrl.fromLocalFile(os.path.abspath(self.play_path)))
        self.player.setPosition(int(self._start_at * 1000))
        self.lbl_time.setText("加载中…")

    def stop(self) -> None:
        self._leave_frame_mode()
        self._frame_window = None
        self._deferred_proxy = ""
        self._want_first = False
        self._play_when_loaded = False
        self._rendered_pos = None
        self.fallback.stop()
        self._pending_seek = None
        self._seek_timer.stop()
        if self.player is not None:
            self.player.stop()
            self.player.setSource(QUrl())
        self._on_state(QMediaPlayer.PlaybackState.StoppedState)
        self.slider.setRange(0, 0)
        self.slider.setValue(0)
        self.lbl_time.setText("00:00:00 / 00:00:00")
        self._idle_message.setText("拖入视频开始")
        self.stack.setCurrentWidget(self._idle_preview)

    def toggle(self) -> None:
        if self.player is None:
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.play()

    def play(self) -> None:
        """继续播放（切代理后保持原播放状态用）。"""
        if self.player is None or self._degraded:
            return
        was_stepping = self._frame_mode
        pos = self.current_seconds()
        self._leave_frame_mode()
        if self._deferred_proxy:
            self.play_path, self._deferred_proxy = self._deferred_proxy, ""
            self._start_at = pos
            self._ignore_positions = True
            self._want_first = True
            self._play_when_loaded = True
            self.player.setSource(QUrl.fromLocalFile(os.path.abspath(self.play_path)))
            return
        if was_stepping:
            self.seek(pos, immediate=True)
        if self._want_first:
            self._play_when_loaded = True
        else:
            self.player.play()

    def defer_proxy(self, path: str) -> bool:
        """逐帧时推迟切换代理，恢复播放时再使用。"""
        if not self._frame_mode:
            return False
        self._deferred_proxy = path
        return True

    def is_playing(self) -> bool:
        return (self.player is not None and self.player.playbackState()
                == QMediaPlayer.PlaybackState.PlayingState)

    def seek(self, seconds: float, immediate: bool = False) -> None:
        if not self.path:
            return
        self._leave_frame_mode()
        self._rendered_pos = None
        if self._degraded:
            self._start_at = max(0.0, float(seconds))
            if self.fallback.path:
                self.fallback.seek(seconds)
            else:
                self.fallback.open(self.path, self._fps, self.rotation, start=self._start_at)
            self.lbl_time.setText(format_tc(seconds))
            return
        self._start_at = max(0.0, float(seconds))
        self._ignore_positions = True
        if immediate:
            self._pending_seek = None
            self._seek_timer.stop()
            if self.player is not None:
                self.player.setPosition(int(self._start_at * 1000))
        else:
            self._pending_seek = self._start_at
            self._seek_timer.start()

    def _flush_seek(self) -> None:
        """把合并后的最终 seek 位置交给播放器。"""
        if self._pending_seek is None or self.player is None:
            return
        target, self._pending_seek = self._pending_seek, None
        self.player.setPosition(int(target * 1000))

    def step(self, delta: float) -> None:
        if self.player is None:
            return
        # 连点快进键时以已累计的待跳位置为基准，别从原地反复 +5s
        base = (self._pending_seek if self._pending_seek is not None
                else self.current_seconds())
        pos = base + delta
        self.seek(max(0.0, min(pos, self.player.duration() / 1000.0)))

    def current_seconds(self) -> float:
        if self._frame_mode:
            return self._frame_pos
        if self._degraded or self.player is None:
            return self._start_at
        return self.player.position() / 1000.0

    def _on_rendered_frame(self, frame) -> None:
        if frame.isValid() and frame.startTime() >= 0:
            self._rendered_pos = frame.startTime() / 1_000_000.0

    def step_frame(self, steps: int, *, repeat: bool = False) -> None:
        if not self.path or not steps:
            return
        if not self._frame_mode:
            pos = self._pending_seek if self._pending_seek is not None else self.current_seconds()
            if self._want_first:
                pos = self._start_at
            rendered = self._rendered_pos
            if not self._ignore_positions and rendered is not None and abs(rendered - pos) <= 0.25:
                pos = rendered
            self._frame_pos = max(0.0, pos)
            self._frame_mode = True
            self._frame_shown = False
            self._pending_seek = None
            self._seek_timer.stop()
            self._play_when_loaded = False
            if self.player is not None:
                self.player.pause()
        if repeat and self._frame_cancel is not None:
            return
        self._frame_pending += steps
        self._dispatch_frame_step(repeat=repeat)

    def _dispatch_frame_step(self, *, repeat: bool = False) -> None:
        if not self._frame_mode or not self._frame_pending or self._frame_cancel is not None:
            return
        steps, self._frame_pending = self._frame_pending, 0
        window = self._frame_window
        if window is not None:
            idx = window.target(self._frame_pos, steps)
            if idx is not None:
                self._show_frame(window, idx)
                return
        self._frame_cancel = threading.Event()
        self._frame_repeat = repeat
        height = 360 if 0 < self.quality_height() <= 540 else 540
        task = _FrameStepTask(self._frame_token, self.path, self._frame_pos, steps,
                              self._fps, height, self._frame_cancel)
        task.signals.ready.connect(self._on_frame_step)
        QThreadPool.globalInstance().start(task)

    def _on_frame_step(self, token: int, steps: int, window: FrameWindow | None) -> None:
        self._frame_cancel = None
        self._frame_repeat = False
        if self._frame_mode and token == self._frame_token:
            idx = window.target(self._frame_pos, steps) if window is not None else None
            if idx is not None:
                self._frame_window = window
                self._show_frame(window, idx)
            else:
                self.lbl_time.setText(f"无法定位原片帧 · {format_tc(self._frame_pos)}")
        self._dispatch_frame_step()

    def _show_frame(self, window: FrameWindow, idx: int) -> None:
        pos = window.pts[idx]
        if self._frame_shown and pos == self._frame_pos:
            return
        img = QImage.fromData(window.images[idx], "PNG")
        if img.isNull():
            return
        self.stack.setCurrentWidget(self._frame_view)
        self._frame_view.setPixmap(QPixmap.fromImage(img).scaled(
            self._frame_view.size(), Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation))
        self._frame_pos = pos
        self._frame_shown = True
        self.slider.setValue(round(pos * 1000))
        self.lbl_time.setText(self._hover_text(pos, precise=True))
        self.positionChanged.emit(pos)

    def stop_frame_repeat(self) -> None:
        if self._frame_repeat and self._frame_cancel is not None:
            self._frame_token += 1
            self._frame_cancel.set()

    def _leave_frame_mode(self) -> None:
        if not self._frame_mode:
            return
        self._frame_mode = False
        self._frame_pending = 0
        self._frame_token += 1
        if self._frame_cancel is not None:
            self._frame_cancel.set()
        self._frame_view.clear()
        self.stack.setCurrentWidget(self.fallback if self._degraded else self.video)

    # ------------------------------------------------------------ 播放器回调
    def _on_pos(self, ms: int) -> None:
        if self._frame_mode:
            return
        seconds = ms / 1000.0
        if self._seek_inflight:
            tolerance = max(0.15, 2.5 / self._fps)
            if abs(ms - self._seek_inflight_target) / 1000.0 <= tolerance:
                self._seek_inflight = False
                self._seek_ack_timer.stop()
                if (self._dragging
                        and self._drag_target_ms != self._seek_inflight_target):
                    self._drag_seek_timer.start()
        if self._ignore_positions:
            tolerance = max(0.15, 2.5 / self._fps)
            if abs(seconds - self._start_at) > tolerance:
                total = self.player.duration() or 0
                self.lbl_time.setText(
                    f"{format_tc(seconds)} / {format_tc(total / 1000.0)}")
                return
            self._ignore_positions = False
        if not self._dragging:
            self.slider.setValue(ms)
            self.positionChanged.emit(seconds)
        total = self.player.duration() or 0
        self.lbl_time.setText(f"{format_tc(seconds)} / {format_tc(total / 1000.0)}")

    def _on_dur(self, ms: int) -> None:
        self.slider.setRange(0, max(0, ms))
        self.slider.set_duration(ms / 1000.0)
        if ms > 0:
            self.durationChanged.emit(ms / 1000.0)
            if not self._frame_mode:
                self.lbl_time.setText(
                    f"{format_tc(self.player.position() / 1000.0)} / {format_tc(ms / 1000.0)}")

    def _on_state(self, state) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        action = "暂停" if playing else "播放"
        self.btn_play.setText("Ⅱ" if playing else "▶")
        self.btn_play.setAccessibleName(action)
        self.btn_play.setToolTip(f"{action}（空格）")
        for control in self._secondary_controls:
            if bool(control.property("previewPlaying")) != playing:
                control.setProperty("previewPlaying", playing)
                control.style().unpolish(control)
                control.style().polish(control)

    def _on_status(self, status) -> None:
        if status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._degrade("无法解码该文件，已切换静帧预览")
            return
        if self._want_first and status in (
                QMediaPlayer.MediaStatus.LoadedMedia,
                QMediaPlayer.MediaStatus.BufferedMedia):
            self._want_first = False
            # 解出目标位置那一帧用于显示（切轨道时停在原进度，不退回片头），不自动播放
            self.player.setPosition(int(self._start_at * 1000))
            if self._play_when_loaded:
                self._play_when_loaded = False
                self.player.play()
            else:
                self.player.pause()

    def _on_error(self, error, message: str) -> None:
        if error == QMediaPlayer.Error.NoError:
            return
        self._degrade(message or "播放器不可用，已切换静帧预览")

    def _degrade(self, message: str) -> None:
        if self._degraded:
            return
        self._start_at = self.current_seconds() or self._start_at
        self._degraded = True
        if not self._frame_mode:
            self.stack.setCurrentWidget(self.fallback)
            if self.path:
                self.fallback.open(self.path, self._fps, self.rotation, start=self._start_at)
        self.backendFailed.emit(message)
        self._disable_transport()

    def _disable_transport(self) -> None:
        self._set_transport_enabled(False)

    def _set_transport_enabled(self, enabled: bool) -> None:
        for w in (self.btn_play, self.cmb_speed, self.sld_vol, self.slider):
            w.setEnabled(enabled)

    def _on_press(self) -> None:
        self._leave_frame_mode()
        self._rendered_pos = None
        self._dragging = True
        self._resume_after_drag = self.is_playing()
        if self._resume_after_drag and self.player is not None:
            self.player.pause()

    def _on_move(self, value: int) -> None:
        self.lbl_time.setText(self._hover_text(value / 1000.0))
        self._drag_target_ms = int(value)
        if not self._drag_seek_timer.isActive():
            self._drag_seek_timer.start()

    def _flush_drag_seek(self) -> None:
        """拖动期间以约 20fps 的节流频率更新真实画面，而不是等松手才跳。"""
        if not self._dragging or self.player is None:
            return
        if self._seek_inflight:
            return
        self._start_at = max(0.0, self._drag_target_ms / 1000.0)
        self._ignore_positions = True
        self._seek_inflight = True
        self._seek_inflight_target = self._drag_target_ms
        self._seek_ack_timer.start()
        self.player.setPosition(self._drag_target_ms)

    def _seek_ack_timeout(self) -> None:
        self._seek_inflight = False
        if self._dragging and self._drag_target_ms != self._seek_inflight_target:
            self._drag_seek_timer.start()

    def _on_hover(self, seconds) -> None:
        """悬停/拖动进度条：时间标签直接报出落点（视频时间 0.1s + 内置时间到秒）。"""
        if seconds is None or self._dragging:
            if not self._dragging:
                self._reset_time_label()
            return
        self.lbl_time.setText(self._hover_text(seconds))

    def _hover_text(self, seconds: float, *, precise: bool = False) -> str:
        seconds = max(0.0, seconds)
        time_text = (format_tc(seconds) if precise
                     else f"{format_tc_short(seconds)}.{int(seconds * 10) % 10}")
        text = f"视频 {time_text}"
        if self.clock is not None and getattr(self.clock, "ok", False):
            text += f"｜画面 {self.clock.osd_text_at(seconds, with_date=False)}"
        return text

    def _reset_time_label(self) -> None:
        if self._frame_mode and self._frame_shown:
            self.lbl_time.setText(self._hover_text(self._frame_pos, precise=True))
            return
        if self.player is None:
            self.lbl_time.setText("00:00:00 / 00:00:00")
            return
        total = self.player.duration() or 0
        self.lbl_time.setText(
            f"{format_tc(self.player.position() / 1000.0)} / {format_tc(total / 1000.0)}")

    def _on_release(self) -> None:
        self._dragging = False
        self._drag_seek_timer.stop()
        self._seek_ack_timer.stop()
        self._seek_inflight = False
        if self.player is not None:
            self._start_at = max(0.0, self.slider.value() / 1000.0)
            self._ignore_positions = True
            self.player.setPosition(self.slider.value())
            if self._resume_after_drag:
                self.player.play()
        self._resume_after_drag = False
        self._reset_time_label()

    def _on_speed(self) -> None:
        if self.player is not None:
            rate = float(self.cmb_speed.currentData())
            self.player.setPlaybackRate(rate)
            # 倍速播放自动静音：音频变调处理又费 CPU 又是噪声，
            # 回到 1× 恢复（音量滑块原值不变）
            if self.audio is not None:
                self.audio.setMuted(rate > 1.0)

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
