"""主窗口：队列、参数、预览、时间轴、日志与任务调度。"""
from __future__ import annotations

import datetime as _dt
import html
import json
import os
import time
from dataclasses import replace

from PyQt6.QtCore import QEvent, QObject, QRunnable, Qt, QThreadPool, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QCursor, QDesktopServices, QKeySequence, QShortcut
from PyQt6.QtCore import QUrl
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox,
                             QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog,
                             QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView,
                             QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
                             QMainWindow, QMenu, QMessageBox, QProgressBar,
                             QPushButton, QScrollBar, QSpinBox, QSplitter,
                             QTabWidget, QTableWidget, QTableWidgetItem, QTextEdit,
                             QToolButton,
                             QVBoxLayout, QWidget)

from .. import sampling
from ..config import Settings, load_settings, sampling_arg, save_settings, set_sampling_arg
from ..clock import clock_ranges_to_pts, clock_stamp, read_clock
from ..integrity import describe_defect, scan_integrity
from ..joblist import export_tasks, read_task_names
from ..manifest import (camera_short, camera_tag, load_payload,
                        rows_from_payload, split_camera)
from ..paths import allow_run, logs_dir, output_root
from ..planner import parse_ranges, plan, plan_ranges, resolve_targets
from ..probe import keyframe_stats, list_keyframes, probe_media
from ..preview_proxy import build as build_proxy, ready as proxy_ready
from ..quality import pct_to_qv
from ..report import from_segments, write_report
from ..session_backup import load_session_snapshot, save_session_snapshot
from ..timecode import (format_clock, format_tc, format_tc_short, parse_clock_ranges,
                        parse_clock_value, parse_mmss)
from ..verify import manifest_dirs, verify_task
from ..worker import JobWorker
from .styles import dark_qss
from .widgets import DropTable, TimelineTrack, TimelineWidget, VideoPlayer

LEVEL_COLOR = {"info": "#b8bec5", "ok": "#7bdc8a", "warn": "#ffb020", "error": "#ff8a80"}

# 镜头标识与显示顺序（四路并排时按 前/左/右/后 排，切来切去不会跳位）
_CAM_ORDER = {"前": 0, "F": 0, "左": 1, "L": 1, "右": 2, "R": 2, "后": 3, "B": 3}

# 任务名上限：与 worker 里 clean_component(name, 40) 的口径一致，超了会被截断
JOB_NAME_LIMIT = 40
# 同时跑的扫描任务上限：一组四路正好铺满，四条能一起扫完；
# 扫描走独立线程池，不跟预读/探针抢线程，切视频、播放都不受影响
RESCAN_LIMIT = 4


def _elapsed_text(seconds: float) -> str:
    """耗时显示：不到 1 秒用毫秒，免得界面上全是 0.00s。"""
    return f"{seconds * 1000:.0f}ms" if seconds < 1.0 else f"{seconds:.1f}s"


class _NamePickDialog(QDialog):
    """从拍摄表里勾选任务名：勾选顺序＝任务序列号的顺序，确定后一次性批量命名。

    名称只有一个来源（拍摄表），所以这里不给任何手输框：只能勾、只能按勾选先后排。
    """

    def __init__(self, parent, names: list[str], targets: list[tuple[int, str]],
                 sheet: str, scope: str):
        super().__init__(parent)
        self.setWindowTitle("从拍摄表取名")
        self._names = list(names)
        self._targets = list(targets)            # [(任务序列号, 时间段文本)]
        self._order: list[int] = []              # 勾选顺序（存候选下标）
        self.resize(600, 540)

        v = QVBoxLayout(self)
        tip = QLabel(
            f"表格：{sheet}　｜　目标：{scope}\n"
            f"勾选要用的名称——<b>第 1 个勾的给任务 "
            f"{targets[0][0]:02d}</b>，第 2 个给下一个，依此类推"
            f"（取消再勾会排到末尾）。名称只从这张表来，不能手输。")
        tip.setWordWrap(True)
        v.addWidget(tip)

        self.lst = QListWidget()
        for i, name in enumerate(self._names):
            item = QListWidgetItem(name)
            item.setData(Qt.ItemDataRole.UserRole, i)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            self.lst.addItem(item)
        self.lst.itemChanged.connect(self._on_item_changed)
        v.addWidget(self.lst, 3)

        self.lbl_map = QLabel()
        self.lbl_map.setObjectName("hint")
        self.lbl_map.setWordWrap(True)
        self.lbl_map.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v.addWidget(self.lbl_map, 2)

        self.btn = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                    | QDialogButtonBox.StandardButton.Cancel)
        self.btn.button(QDialogButtonBox.StandardButton.Ok).setText("确定并批量命名")
        self.btn.accepted.connect(self.accept)
        self.btn.rejected.connect(self.reject)
        v.addWidget(self.btn)
        self._render()

    # ------------------------------------------------------------------ 勾选
    def _on_item_changed(self, item) -> None:
        idx = item.data(Qt.ItemDataRole.UserRole)
        checked = item.checkState() == Qt.CheckState.Checked
        if checked and idx not in self._order:
            self._order.append(idx)
        elif not checked and idx in self._order:
            self._order.remove(idx)
        self._render()

    def _render(self) -> None:
        """列表前缀打上勾选序号，底部实时显示「第几个 → 哪条任务」。"""
        self.lst.blockSignals(True)
        for i in range(self.lst.count()):
            it = self.lst.item(i)
            idx = it.data(Qt.ItemDataRole.UserRole)
            pos = self._order.index(idx) + 1 if idx in self._order else 0
            it.setText(f"{pos}. {self._names[idx]}" if pos else f"     {self._names[idx]}")
        self.lst.blockSignals(False)

        need, got = len(self._targets), len(self._order)
        lines = []
        for k, (no, label) in enumerate(self._targets):
            if k < got:
                lines.append(f"任务 {no:02d}  ←  {self._names[self._order[k]]}"
                             + (f"　（{label}）" if label else ""))
            else:
                lines.append(f"任务 {no:02d}  ←  未分配"
                             + (f"　（{label}）" if label else ""))
        if got == need and need:
            head = f"已勾 {got} / 需要 {need}　→ 可以确定"
        elif got < need:
            head = f"已勾 {got} / 需要 {need}　→ 还差 {need - got} 个"
        else:
            head = f"已勾 {got} / 需要 {need}　→ 多了 {got - need} 个，请取消勾选"
        self.lbl_map.setText(head + "\n" + "\n".join(lines))
        self.btn.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
            need > 0 and got == need)

    def picked_names(self) -> list[str]:
        """按勾选顺序返回名称（长度 = 勾选数量）。"""
        return [self._names[i] for i in self._order]


class _TaskSignals(QObject):
    done = pyqtSignal(str, object)
    error = pyqtSignal(str, str)
    progress = pyqtSignal(str, str)      # (路径, 进度文字)：长任务要能看到还在动


class _ProbeTask(QRunnable):
    """后台探测媒体信息与关键帧表。"""

    def __init__(self, path: str, want_keys: bool):
        super().__init__()
        self.path = path
        self.want_keys = want_keys
        self.signals = _TaskSignals()

    def run(self) -> None:
        try:
            info = probe_media(self.path)
            keys = (list_keyframes(self.path, info.fps_float if info else 0.0)
                    if self.want_keys else [])
            self.signals.done.emit(self.path, {"info": info, "keys": keys})
        except Exception as exc:  # noqa: BLE001
            self.signals.error.emit(self.path, str(exc))


class _VerifyTask(QRunnable):
    """校验一个任务目录：四个镜头的清单各查一遍，汇总成一份结果。"""

    def __init__(self, job_dir: str):
        super().__init__()
        self.job_dir = job_dir
        self.signals = _TaskSignals()

    def run(self) -> None:
        try:
            self.signals.done.emit(self.job_dir, verify_task(self.job_dir))
        except Exception as exc:  # noqa: BLE001
            self.signals.error.emit(self.job_dir, str(exc))


class _ProxyTask(QRunnable):
    """后台把源视频转一份预览代理（低分辨率），供播放器预览用。

    转码只在用户选了非原画画质时发生，产物按「源路径+修改时间+大小+档位」缓存，
    失败就静默退回原画——预览卡一点总比打不开强。
    """

    def __init__(self, path: str, height: int):
        super().__init__()
        self.path = path
        self.height = int(height)
        self.signals = _TaskSignals()

    def run(self) -> None:
        try:
            out = build_proxy(self.path, self.height)
            if not out:
                raise RuntimeError("ffmpeg 未能生成预览代理（源文件可能正被占用）")
            self.signals.done.emit(self.path, {"height": self.height, "proxy": out})
        except Exception as exc:  # noqa: BLE001
            self.signals.error.emit(self.path, str(exc))


class _ClockTask(QRunnable):
    """后台读画面内置时间（OCR 首次约数秒，不能卡界面）。

    force=True 时忽略缓存重读 + 重扫全片（界面上「重扫时钟」用）。
    """

    def __init__(self, path: str, duration: float, force: bool = False):
        super().__init__()
        self.path = path
        self.duration = duration
        self.force = force
        self.signals = _TaskSignals()

    def run(self) -> None:
        try:
            self.signals.done.emit(
                self.path,
                read_clock(self.path, self.duration, force=self.force,
                           on_progress=lambda text: self.signals.progress.emit(self.path, text)))
        except Exception as exc:  # noqa: BLE001
            self.signals.error.emit(self.path, str(exc))


class _DefectTask(QRunnable):
    """后台做素材完整性检测：MP4 读索引毫秒级，其他封装要通读码流。

    时长/帧率未知时（批量重扫里还没 probe 过的视频）先探一下再用。
    """

    def __init__(self, path: str, duration: float, fps: float):
        super().__init__()
        self.path = path
        self.duration = duration
        self.fps = fps
        self.signals = _TaskSignals()

    def run(self) -> None:
        duration, fps = self.duration, self.fps
        if not duration:
            try:
                info = probe_media(self.path)
                if info is not None:
                    duration, fps = info.duration, info.fps_float
            except Exception:  # noqa: BLE001
                pass
        try:
            self.signals.done.emit(
                self.path, scan_integrity(self.path, duration, fps))
        except Exception as exc:  # noqa: BLE001
            self.signals.error.emit(self.path, str(exc))


class _TrackTask(QRunnable):
    """预读同组其他镜头：画面时间（含跳变）+ 码流丢帧，一次拿全。

    四路并排时要让另外三路也带上跳变与丢帧标记，而读时钟很贵（每路 10~30 秒），
    所以只在切到某一路时后台补读，读过的结果由主窗口缓存，切回来不再重读。
    """

    def __init__(self, path: str, duration: float = 0.0, fps: float = 0.0):
        super().__init__()
        self.path = path
        self.duration = duration
        self.fps = fps
        self.signals = _TaskSignals()

    def run(self) -> None:
        payload: dict = {"jumps": [], "defects": [], "sub": "", "state": "ok",
                         "duration": self.duration, "fps": self.fps}
        try:
            if not self.duration:
                info = probe_media(self.path)
                if info is not None:
                    payload["duration"] = info.duration
                    payload["fps"] = info.fps_float
        except Exception:  # noqa: BLE001
            pass
        # 先出快的：读 MP4 索引查丢帧只要几毫秒，轨道立刻能标紫色
        try:
            report = scan_integrity(self.path, payload["duration"], payload["fps"])
            payload["defects"] = [d.to_dict() for d in report.defects]
            payload["integrity"] = report.message
            payload["stage"] = "fast"
            self.signals.done.emit(self.path, dict(payload))
        except Exception as exc:  # noqa: BLE001
            payload["defect_error"] = str(exc)
        # 再慢慢读画面时间（要逐帧 OCR，10~30 秒），顺带拿到全片跳变
        try:
            anchor = read_clock(self.path, payload["duration"])
            if anchor.ok:
                payload["jumps"] = anchor.jump_events()
                payload["sub"] = anchor.osd_text_at(0.0, with_date=False)
        except Exception as exc:  # noqa: BLE001
            payload["clock_error"] = str(exc)
        if payload["defects"]:
            payload["state"] = "bad"
        elif payload["jumps"]:
            payload["state"] = "warn"
        payload["stage"] = "full"
        self.signals.done.emit(self.path, payload)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.settings: Settings = load_settings()
        self.files: list[str] = []
        self.rows: dict[str, int] = {}
        self.cache: dict[str, dict] = {}
        self.cur_path = ""
        self.cur_info = None
        self.cur_keys: list[float] = []
        self.cur_segments: list = []
        self.cur_clock = None
        self._open_start = 0.0        # 切轨道时要落到的位置（探完再打开文件时用）
        self._keep_position = False   # 换镜头保持进度；换另一组素材才从片头
        self._cur_clock_pairs: list = []
        self.mark_in: float | None = None
        self.mark_out: float | None = None
        self._summary: dict[str, list] = {}
        self._problems: list[tuple[str, str]] = []   # (类型, 说明) 本次运行的不合格条目
        self._jobs: list[dict] = []
        self._history: list[dict] = []          # 撤销栈：每步前的首尾标记与任务快照          # 本次要跑的任务：{ranges, master, label}
        self._logged_jumps: set[tuple[str, float]] = set()   # 跳变日志去重（换镜头再切回来不重复刷）
        self._seg_owner: list[int] = []                      # 每个段块来自第几条任务（-1=查不到）
        self._defect_cache: dict[str, object] = {}           # 素材检测结果（内存，重测才刷新）
        self._logged_defects: set[tuple[str, float, int]] = set()
        # 四路轨道：每路的跳变 / 丢帧 / 画面时间起点，作为时间轴四条轨道的唯一数据源
        self._track_data: dict[str, dict] = {}
        self._track_pending: set[str] = set()
        # 批量重扫：待扫队列 + 正在跑的任务（path → "clock"/"defects"），并发受 RESCAN_LIMIT 限制
        self._rescan_queue: list[tuple[str, str]] = []   # (路径, "clock"/"defects")
        self._rescan_inflight: dict[str, str] = {}       # 正在扫的路径 → 类型（同一文件不重复起任务）
        self._batch_running: set[str] = set()            # 批量扫描自己起的任务，只它们占并发额度
        self._rescan_total = 0
        self._rescan_done = 0
        self._rescan_stats = [0, 0]                      # [跳变处数合计, 丢帧处数合计]
        self._rescan_at: dict[str, float] = {}           # 路径 → 本次会话上次强制重扫时刻
        self._rescan_mtime: dict[str, float] = {}        # 路径 → 重扫时的文件 mtime
        # 扫描专属线程池：单扫切走后台继续，四路并行也不挤占预读/探针
        self._scan_pool = QThreadPool(self)
        self._scan_pool.setMaxThreadCount(RESCAN_LIMIT)
        self._track_pool = QThreadPool(self)                 # 预读最多两路并行，免把 CPU 吃满
        self._track_pool.setMaxThreadCount(2)
        self._proxy_building: set[tuple[str, int]] = set()    # 正在转的预览代理，防重复排队
        self._quality_hinted: set[str] = set()                # 高分辨率素材的画质提示只提一次
        self._hint_shown: set[str] = set()                   # 同目录还有几路没加入，只提示一次
        self._last_batch: str = ""
        self._last_run_id: str = ""
        self.worker: JobWorker | None = None
        self.last_job_dir = ""
        self._replan_timer = QTimer(self)
        self._replan_timer.setSingleShot(True)
        self._replan_timer.setInterval(280)
        self._replan_timer.timeout.connect(self.replan)

        self.setWindowTitle("哨兵分段抽帧")
        self.setMinimumSize(1120, 700)
        avail = QApplication.primaryScreen().availableGeometry()
        self.resize(min(max(self.settings.window_w, 1660), max(1120, avail.width() - 40)),
                    min(max(self.settings.window_h, 980), max(700, avail.height() - 60)))
        self.setStyleSheet(dark_qss())
        self._build_ui()
        self._apply_settings()
        self._install_shortcuts()
        self.log("info", "就绪。添加视频后可预览切点，点「开始处理」一次完成切分与抽帧。")
        self.log("info", "键盘：I/O 标起止（排完自动接下一段）｜空格播放｜←→ 逐帧、Shift 1 秒、"
                         "Ctrl 5 秒｜1-4 切轨道｜Tab 跳段｜点右下「键位」看全部。")
        self.log("info", "轨道：Ctrl+滚轮以光标处缩放；放大后滚轮前后平移，"
                         "下方出现滚动条可拖动；双击段块放大到该段、双击空白复原。")

    def _install_shortcuts(self) -> None:
        """撤销 / 删除的键盘入口：标错一段不用再拿鼠标去点按钮。"""
        QShortcut(QKeySequence("Ctrl+Z"), self, self.undo_job)
        # 只绑在任务列表上：绑成窗口级会把时间轴的 Delete 抢走，轨道上就删不了段了
        for key in ("Delete", "Backspace"):
            sc = QShortcut(QKeySequence(key), self.tbl_jobs, self.del_job)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.tbl_jobs.itemSelectionChanged.connect(self._on_job_selected)
        self.tbl_jobs.customContextMenuRequested.connect(self._jobs_context_menu)
        # 文件表右键：指定机位（把文件名改成 基底+左/右/前/后，四路才能归成一组轨道）
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._files_context_menu)
        # 打点键盘入口走应用级事件过滤器：用 QShortcut 绑 Space/1/2/3/4 会把输入框里的
        # 数字和空格全吃掉（时间段根本打不进去），所以这里先看焦点在不在输入框再决定接不接管
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

    # ---------------------------------------------------------- 键盘打点
    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() != QEvent.Type.KeyPress:
            return super().eventFilter(obj, event)
        if QApplication.activeModalWidget() is not None:
            return super().eventFilter(obj, event)
        if self._text_focus():
            return super().eventFilter(obj, event)
        try:
            if self._handle_hotkey(event):
                return True
        except Exception:  # noqa: BLE001  快捷键出错不能把主界面带崩
            self.log("warn", "快捷键处理出错，已忽略这一次按键")
        return super().eventFilter(obj, event)

    @staticmethod
    def _text_focus() -> bool:
        """焦点在输入框里就一律不接管按键（时间段、名称都要能正常打字）。"""
        fw = QApplication.focusWidget()
        if fw is None:
            return False
        for name in ("QTextEdit", "QPlainTextEdit"):
            if fw.inherits(name):
                # 日志框是只读的：点进去看日志后，快捷键还得能用
                return not fw.isReadOnly()
        for name in ("QLineEdit", "QAbstractSpinBox"):
            if fw.inherits(name):
                return True
        return bool(fw.inherits("QComboBox") and fw.isEditable())

    @staticmethod
    def _item_focus() -> bool:
        """焦点在表格/列表里：方向键归它翻行，别被拿去做逐帧。"""
        fw = QApplication.focusWidget()
        return bool(fw is not None and fw.inherits("QAbstractItemView"))

    @staticmethod
    def _editing_focus() -> bool:
        """表格正在编辑格子里（例如改任务名称）：这时数字键要留给输入。"""
        fw = QApplication.focusWidget()
        if fw is None or not fw.inherits("QAbstractItemView"):
            return False
        try:
            return fw.state() == QAbstractItemView.State.EditingState
        except AttributeError:
            return False

    def _handle_hotkey(self, event) -> bool:
        """播放/打点/定位的键：返 True 表示这一下已经吃掉。"""
        key = event.key()
        mod = event.modifiers()
        ctrl = bool(mod & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mod & Qt.KeyboardModifier.ShiftModifier)
        if ctrl and key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            self._nudge(-5.0 if key == Qt.Key.Key_Left else 5.0)
            return True
        if ctrl and key == Qt.Key.Key_Tab:
            return self._switch_track(self.timeline.active + 1)
        if key == Qt.Key.Key_Space:
            self.vplayer.toggle()
            return True
        if key == Qt.Key.Key_I:
            self.set_mark("in")
            return True
        if key == Qt.Key.Key_O:
            self.set_mark("out")
            return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.mark_in is not None and self.mark_out is not None:
                self.commit_mark_range()
                return True
            return False
        if key == Qt.Key.Key_Escape:
            if self.mark_in is None and self.mark_out is None:
                return False
            self.clear_marks()
            self.lbl_mark.setText("已清掉起止标记（任务列表不受影响，Ctrl+Z 可撤销）")
            return True
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            if self._item_focus() or self.cur_info is None:
                return False
            fps = getattr(self.cur_info, "fps_float", 0.0) or 25.0
            step = 1.0 if shift else 1.0 / fps
            self._nudge(-step if key == Qt.Key.Key_Left else step)
            return True
        if key in (Qt.Key.Key_Home, Qt.Key.Key_End):
            if self._item_focus() or self.cur_info is None:
                return False
            self.seek_preview(0.0 if key == Qt.Key.Key_Home else self.cur_info.duration)
            return True
        digit = {Qt.Key.Key_1: 0, Qt.Key.Key_2: 1, Qt.Key.Key_3: 2, Qt.Key.Key_4: 3}
        if key in digit:
            if self._editing_focus():
                return False
            return self._switch_track(digit[key])
        if key == Qt.Key.Key_Tab:
            # 只在预览区/时间轴上抢 Tab（那里本来也没有需要 Tab 切换的控件）
            fw = QApplication.focusWidget()
            if fw is not None and fw in (self.timeline, self.vplayer):
                return self._jump_segment(not shift)
        return False

    def _nudge(self, delta: float) -> None:
        """播放头前后挪 delta 秒（逐帧/1 秒/5 秒都用它）。"""
        if self.cur_info is None:
            return
        target = max(0.0, min(self.timeline.playhead + delta, self.cur_info.duration))
        self.seek_preview(target)

    def _switch_track(self, index: int) -> bool:
        """按序号切到第几路轨道（0 基），主镜头跟着换。只有一路时不动。"""
        tracks = self.timeline.tracks
        if len(tracks) < 2:
            return False
        index %= len(tracks)
        if index == self.timeline.active:
            return True
        key = tracks[index].key
        if not key:
            return False
        self._on_track_clicked(key)
        return True

    def _jump_segment(self, forward: bool) -> bool:
        """跳到下一个/上一个段块的开头；没有段就在整片里不动。"""
        segs = sorted(self.timeline.segments or [], key=lambda s: s.start)
        if not segs:
            return False
        t = self.timeline.playhead
        if forward:
            target = next((s.start for s in segs if s.start > t + 0.05), segs[0].start)
        else:
            back = [s.start for s in segs if s.start < t - 0.05]
            target = back[-1] if back else segs[-1].start
        self.seek_preview(target)
        return True

    def show_shortcuts(self) -> None:
        """键位表：不占界面地方，需要时弹一下。"""
        QMessageBox.information(
            self, "键位",
            "空格        播放 / 暂停\n"
            "I           设为起点\n"
            "O           设为终点（自动排进任务，接着标下一段）\n"
            "回车        把当前起止排进任务\n"
            "Esc         清掉起止标记（任务不动）\n"
            "← →         逐帧前后挪（Shift 为 1 秒，Ctrl 为 5 秒）\n"
            "Home / End  跳到片头 / 片尾\n"
            "1 2 3 4     直接切到第几路轨道（主镜头跟着换）\n"
            "Ctrl+Tab    切到下一路轨道\n"
            "Tab         跳到下一个段块开头（Shift+Tab 跳上一个）\n"
            "Ctrl+Z      撤销一步（标记与任务列表一起回退）\n"
            "Ctrl+滚轮   缩放时间轴；放大后滚轮前后平移\n"
            "Delete      删掉轨道上选中的段（也在任务表里删选中行）")

    def _on_job_selected(self) -> None:
        """任务列表选中某条时，把它的第一段在轨道上点亮，两边对得上号。"""
        self._resync_selection()

    def _resync_selection(self) -> None:
        """表格选中哪条，轨道上就点亮哪条任务的第一段；没选中就一起清掉。

        两边只认「表格选中行 → 段块」这一个方向，段块点了也是先改表格选中行，
        所以不会出现表格选 A、轨道亮 B 的情况。
        """
        rows = {i.row() for i in self.tbl_jobs.selectedIndexes()}
        if not rows:
            if self.timeline.sel_segment is not None:
                self.timeline.set_selected_segment(None)
            return
        row = min(rows)
        first = next((i for i, owner in enumerate(self._seg_owner) if owner == row), None)
        self.timeline.set_selected_segment(first)

    def _select_job(self, row: int | None) -> None:
        """选中任务列表第 row 条（顺带点亮它对应的段块）；None / 越界 = 全清。"""
        if row is None or not (0 <= row < len(self._jobs)):
            self.tbl_jobs.clearSelection()
            self.timeline.set_selected_segment(None)
            return
        self.tbl_jobs.selectRow(row)

    def _sync_jobs(self) -> None:
        """任务列表改动后只走这一个口：表格、轨道段块、选中态一次对齐。"""
        self._refresh_jobs()
        self.replan()
        self._schedule_session_save()

    # ------------------------------------------------------------ 崩溃恢复快照
    def _schedule_session_save(self) -> None:
        """任务/标记一变就排队落盘（防抖 800ms）：连标 20 段只写一次盘。"""
        if not hasattr(self, "_session_timer"):
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(800)
            timer.timeout.connect(self._save_session)
            self._session_timer = timer
        self._session_timer.start()

    def _save_session(self, clean: bool = False) -> None:
        """任务快照落盘：原子写 + .bak 兜底，失败只记日志，绝不打断使用。

        clean=True 仅在正常退出时传：下次启动不再恢复，任务列表从空开始；
        平时（编辑中/开跑前）保持 False，异常退出后启动才会自动恢复。
        """
        jobs = []
        for j in self._jobs:
            if not j.get("ranges"):
                continue
            jobs.append({"no": self._job_no(j), "name": j.get("name") or "",
                         "ranges": j.get("ranges") or "",
                         "master": j.get("master") or "",
                         "label": j.get("label") or "",
                         "count": int(j.get("count") or 0)})
        ok, msg = save_session_snapshot(
            jobs,
            {"in": self.mark_in, "out": self.mark_out},
            list(self.files), clean=clean)
        if not ok:
            self.log("warn", f"任务快照保存失败（不影响当前使用，重启后可能"
                             f"少最近几步改动）：{msg}")

    def _restore_session(self) -> None:
        """启动时恢复崩溃前的任务/标记/队列。逐条校验，坏的丢弃并说明原因。

        只在上次会话**没有正常退出**时恢复（快照带 clean 标记）：正常关过的
        程序，下次启动任务列表从空开始，不把上次的任务又端出来。
        """
        data = load_session_snapshot()
        if not data or data.get("clean"):
            return
        restored, dropped, missing_master = [], 0, 0
        for j in data.get("jobs") or []:
            if not isinstance(j, dict):
                dropped += 1
                continue
            text = str(j.get("ranges") or "").strip()
            try:
                pairs = parse_clock_ranges(text)
            except ValueError:
                dropped += 1
                continue
            if not pairs:
                dropped += 1
                continue
            master = str(j.get("master") or "")
            if master and not os.path.exists(master):
                master = ""                       # 主镜头文件没了 → 回退「自动」
                missing_master += 1
            no = j.get("no")
            restored.append({"ranges": text, "master": master,
                             "no": int(no) if str(no).isdigit() else len(restored) + 1,
                             "name": str(j.get("name") or ""),
                             "label": str(j.get("label") or ""),
                             "count": len(pairs)})
        files = [p for p in (data.get("files") or [])
                 if isinstance(p, str) and os.path.exists(p)]
        dropped_files = len(data.get("files") or []) - len(files)
        marks = data.get("marks") or {}
        mi = marks.get("in")
        mo = marks.get("out")
        self.mark_in = float(mi) if isinstance(mi, (int, float)) and mi >= 0 else None
        self.mark_out = float(mo) if isinstance(mo, (int, float)) and mo >= 0 else None
        if self.mark_in is None or (self.mark_out is not None
                                    and self.mark_out <= self.mark_in):
            self.mark_out = None
            if self.mark_in is None:
                self.mark_in = None
        self._jobs = restored
        if files:
            self.add_paths(files)
        if self.mark_in is not None or self.mark_out is not None:
            self.ed_mark_in.setText(
                self._mark_text(self.mark_in) if self.mark_in is not None else "")
            self.ed_mark_out.setText(
                self._mark_text(self.mark_out) if self.mark_out is not None else "")
        self._sync_jobs()
        self._sync_marks()
        bits = [f"恢复了 {len(restored)} 条任务"]
        if dropped:
            bits.append(f"{dropped} 条时间段无效已跳过")
        if missing_master:
            bits.append(f"{missing_master} 条的主镜头文件不在了（已改为自动）")
        if dropped_files:
            bits.append(f"{dropped_files} 个队列文件不在了")
        self.log("info", "上次会话：" + "｜".join(bits))
        # 立刻重写一份健康快照：坏文件/旧格式在这里被治愈
        self._save_session()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # 顶部工具栏
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.btn_add = QPushButton("添加文件")
        self.btn_add_dir = QPushButton("添加文件夹")
        self.btn_remove = QPushButton("移除选中")
        self.btn_clear = QPushButton("清空")
        self.btn_start = QPushButton("开始处理")
        self.btn_start.setObjectName("primary")
        self.btn_start.setToolTip("一次跑完：按时间段切分 + 按段抽帧（抽帧页可关掉抽帧）")
        self.btn_pause = QPushButton("暂停")
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setObjectName("danger")
        self.btn_open = QPushButton("打开输出")
        self.btn_verify = QPushButton("校验结果")
        self.btn_table = QPushButton("导出表格")
        self.btn_table.setToolTip("把当前视频的切分时间区间导出成 Excel / CSV")
        for b in (self.btn_add, self.btn_add_dir, self.btn_remove, self.btn_clear,
                  self.btn_start, self.btn_pause, self.btn_stop,
                  self.btn_open, self.btn_verify, self.btn_table):
            b.setFixedHeight(30)

        def vline() -> QFrame:
            f = QFrame()
            f.setFrameShape(QFrame.Shape.VLine)
            f.setFixedSize(1, 20)
            f.setStyleSheet("background:#3d434c; border:none;")
            return f

        for b in (self.btn_add, self.btn_add_dir, self.btn_remove, self.btn_clear):
            bar.addWidget(b)
        bar.addSpacing(4)
        bar.addWidget(vline())
        bar.addSpacing(4)
        for b in (self.btn_start, self.btn_pause, self.btn_stop):
            bar.addWidget(b)
        bar.addStretch(1)
        bar.addWidget(vline())
        bar.addSpacing(4)
        for b in (self.btn_table, self.btn_open, self.btn_verify):
            bar.addWidget(b)
        root.addLayout(bar)

        self.btn_add.clicked.connect(self.add_files)
        self.btn_add_dir.clicked.connect(self.add_folder)
        self.btn_remove.clicked.connect(self.remove_selected)
        self.btn_clear.clicked.connect(self.clear_queue)
        self.btn_start.clicked.connect(self.start_job)
        self.btn_pause.clicked.connect(self.toggle_pause)
        self.btn_stop.clicked.connect(self.stop_job)
        self.btn_open.clicked.connect(self.open_output_dir)
        self.btn_verify.clicked.connect(self.verify_result)
        self.btn_table.clicked.connect(self.export_table)

        body = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(body, 1)
        self.split_body = body

        # -------------------------------------------------- 左栏：队列 + 参数
        # 队列与参数用可拖动分隔：默认各占一半，窗口矮时也不会把参数区压没
        left = QSplitter(Qt.Orientation.Vertical)
        left.setChildrenCollapsible(False)
        left.setMinimumWidth(470)
        left.setMaximumWidth(760)
        self.split_left = left

        box_queue = QGroupBox("输入队列")
        box_queue.setToolTip("可把视频或文件夹直接拖进来；只读文件名与秒数，不改源文件")
        lq = QVBoxLayout(box_queue)
        lq.setContentsMargins(8, 6, 8, 8)
        self.table = DropTable(0, 3)
        self.table.setHorizontalHeaderLabels(["文件", "时长", "分辨率"])
        self.table.setSelectionBehavior(DropTable.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(DropTable.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i, w in ((1, 96), (2, 112)):
            hh.setSectionResizeMode(i, QHeaderView.ResizeMode.Fixed)
            self.table.setColumnWidth(i, w)
        self.table.itemSelectionChanged.connect(self.on_select)
        self.table.filesDropped.connect(self.add_paths)
        lq.addWidget(self.table)
        left.addWidget(box_queue)

        # 左栏下部：参数
        self.tabs = QTabWidget()
        self.tabs.addTab(self._tab_segment(), "分段")
        self.tabs.addTab(self._tab_frames(), "抽帧")
        self.tabs.addTab(self._tab_output(), "输出")
        left.addWidget(self.tabs)
        left.setSizes([280, 500])
        left.setStretchFactor(0, 1)
        left.setStretchFactor(1, 2)
        body.addWidget(left)

        # -------------------------------------------- 右栏：播放器 + 时间轴
        right = QSplitter(Qt.Orientation.Vertical)
        self.split_right = right

        box_play = QGroupBox("预览与时间轴")
        # 视频 | 轨道 上下用可拖动分隔条分开：各自高度随意调，状态持久化
        inner = QSplitter(Qt.Orientation.Vertical)
        inner.setChildrenCollapsible(False)
        inner.setHandleWidth(6)
        self.split_right_inner = inner

        w_video = QWidget()
        lv = QVBoxLayout(w_video)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(6)
        self.vplayer = VideoPlayer()
        self.vplayer.positionChanged.connect(self.timeline_follow)
        self.vplayer.backendFailed.connect(self._on_backend_failed)
        self.vplayer.proxyRequested.connect(self._build_preview_proxy)
        self.vplayer.qualityChanged.connect(self._on_preview_quality)
        lv.addWidget(self.vplayer, 1)
        inner.addWidget(w_video)

        w_track = QWidget()
        lp = QVBoxLayout(w_track)
        lp.setContentsMargins(0, 0, 0, 0)
        lp.setSpacing(6)

        # 标记首尾：播放到位置直接点按钮，起止同时标在进度条与时间轴上
        mark = QHBoxLayout()
        mark.setSpacing(6)
        cap = QLabel("标记片段")
        cap.setObjectName("hint")
        mark.addWidget(cap)

        self.ed_mark_in = QLineEdit()
        self.ed_mark_in.setPlaceholderText("起点")
        self.ed_mark_in.setFixedWidth(128)
        self.ed_mark_in.setToolTip(
            "当前起点。可直接输入后回车，写法都认：\n"
            "18:03:30 / 18：03：30 / 18.03.30 / 18-03-30 / 18 03 30\n"
            "180330（时分秒连写）/ 18时03分30秒 / 18点03分 / 18:03（按时:分）\n"
            "2026-11-08 18:03:30 / 20261108180330（带日期也认）")
        self.btn_set_in = QPushButton("设为起点")
        self.btn_set_in.setFixedSize(84, 28)
        self.btn_set_in.setToolTip("把播放器当前画面设为这一段起点；时间轴上的「起」标记也能拖")
        mark.addWidget(self.ed_mark_in)
        mark.addWidget(self.btn_set_in)

        arrow = QLabel("→")
        arrow.setObjectName("hint")
        mark.addWidget(arrow)

        self.ed_mark_out = QLineEdit()
        self.ed_mark_out.setPlaceholderText("终点")
        self.ed_mark_out.setFixedWidth(128)
        self.ed_mark_out.setToolTip(
            "当前终点。可直接输入后回车，写法都认：\n"
            "18:04:00 / 18：04：00 / 18.04.00 / 18-04-00 / 18 04 00\n"
            "180400（时分秒连写）/ 18时04分 / 18点04分 / 18:04（按时:分）\n"
            "2026-11-08 18:04:00 / 20261108180400（带日期也认）")
        self.btn_set_out = QPushButton("设为终点")
        self.btn_set_out.setFixedSize(84, 28)
        self.btn_set_out.setToolTip("设为终点，这一段直接排进任务列表")
        mark.addWidget(self.ed_mark_out)
        mark.addWidget(self.btn_set_out)

        self.btn_mark_undo = QPushButton("撤销")
        self.btn_mark_undo.setFixedSize(56, 28)
        self.btn_mark_undo.setToolTip(
            "撤销上一步：首尾标记与任务列表一起回退（快捷键 Ctrl+Z）。\n"
            "在轨道上点错段块按 Delete 撤掉的那一条，也走这里回退。")
        self.btn_mark_undo.clicked.connect(self.undo_job)
        mark.addWidget(self.btn_mark_undo)

        self.btn_mark_reset = QPushButton("重置")
        self.btn_mark_reset.setFixedSize(56, 28)
        self.btn_mark_reset.setToolTip(
            "一键清空：轨道上的段块、任务列表、首尾标记和选中态全部清掉（可 Ctrl+Z 撤销）")
        self.btn_mark_reset.clicked.connect(self.reset_jobs)
        mark.addWidget(self.btn_mark_reset)

        self.lbl_mark = QLabel("")
        self.lbl_mark.setObjectName("hint")
        mark.addWidget(self.lbl_mark, 1)
        lp.addLayout(mark)

        self.timeline = TimelineWidget()
        self.timeline.seekRequested.connect(self.seek_preview)
        self.timeline.markMoved.connect(self.on_mark_moved)
        self.timeline.markReleased.connect(self.on_mark_released)
        self.timeline.trackActivated.connect(self._on_track_clicked)
        self.timeline.trackHintRequested.connect(self.log_info_hint)
        self.timeline.segmentClicked.connect(self._on_segment_clicked)
        self.timeline.segmentDeleteRequested.connect(self._on_segment_delete)
        self.timeline.segmentMenuRequested.connect(self._on_segment_menu)
        self.timeline.setMinimumHeight(96)
        # 轨道用法一行提示（缩放按钮上一版文字挤不下，这版撤掉，只认 Ctrl+滚轮）
        zbar = QHBoxLayout()
        zbar.setSpacing(6)
        zhint = QLabel("I/O 标起止 · 空格播放 · ←→ 逐帧 · 双击轨道切换（主镜头跟着换）"
                       "｜Ctrl+滚轮缩放、双击段块放大")
        zhint.setObjectName("hint")
        zbar.addWidget(zhint, 1)
        self.btn_keys = QPushButton("键位")
        self.btn_keys.setFixedSize(54, 24)
        self.btn_keys.setToolTip("所有快捷键：空格播放 · I/O 标起止 · ←→ 逐帧 · 1~4 切轨道 · Tab 跳段")
        self.btn_keys.clicked.connect(self.show_shortcuts)
        zbar.addWidget(self.btn_keys)
        lp.addLayout(zbar)
        # 剪映式底部滚动条：放大后出现，滑块长度=可见占比，拖动=平移视野
        self.hscroll = QScrollBar(Qt.Orientation.Horizontal)
        self.hscroll.setObjectName("timelineScroll")
        self.hscroll.setFixedHeight(12)
        self.hscroll.hide()
        self.hscroll.valueChanged.connect(self._on_hscroll)
        self.timeline.viewChanged.connect(self._sync_hscroll)
        lp.addWidget(self.hscroll)
        lp.addWidget(self.timeline, 1)   # 吸收 pane 多余高度：轨道行变高，不留夹缝空白

        self.btn_set_in.clicked.connect(lambda: self.set_mark("in"))
        self.btn_set_out.clicked.connect(lambda: self.set_mark("out"))
        self.ed_mark_in.returnPressed.connect(lambda: self.apply_typed_mark("in"))
        self.ed_mark_out.returnPressed.connect(lambda: self.apply_typed_mark("out"))
        inner.addWidget(w_track)
        inner.setSizes([480, 320])
        inner.setStretchFactor(0, 3)
        inner.setStretchFactor(1, 2)
        lpw = QVBoxLayout(box_play)
        lpw.setContentsMargins(8, 6, 8, 8)
        lpw.addWidget(inner)
        right.addWidget(box_play)

        # -------------------------------------------- 右栏下部：运行日志
        # 抽出的图片直接在输出文件夹里看（原图、可归档），缩略图网格冗余已移除；
        # 释放的整行空间给视频/轨道与日志
        box_log = QGroupBox("运行日志")
        ll = QVBoxLayout(box_log)
        ll.setContentsMargins(8, 6, 8, 8)
        ll.setSpacing(4)
        # 当前文件的小段进度：纯数字百分比，就跟日志放一处，长任务不用去猜跑到几成；
        # 右下角那条进度条仍然只表示整批文件的总体进度
        lhead = QHBoxLayout()
        lhead.setSpacing(6)
        cap_seg = QLabel("当前段进度")
        cap_seg.setObjectName("hint")
        cap_seg.setToolTip("当前文件里已跑完的段数占比（纯数字）\n"
                           "右下角进度条是整批文件的总体进度，两者互不影响")
        lhead.addWidget(cap_seg)
        lhead.addStretch(1)
        self.lbl_seg_pct = QLabel("0%")
        self.lbl_seg_pct.setObjectName("segPct")
        self.lbl_seg_pct.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.lbl_seg_pct.setFixedWidth(62)
        self.lbl_seg_pct.setToolTip("当前文件已完成的段数占比")
        lhead.addWidget(self.lbl_seg_pct)
        ll.addLayout(lhead)
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.document().setMaximumBlockCount(5000)
        self.log_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.log_view.customContextMenuRequested.connect(self._log_menu)
        ll.addWidget(self.log_view)
        right.addWidget(box_log)

        right.setChildrenCollapsible(False)
        right.setHandleWidth(6)
        right.setSizes([640, 300])
        right.setStretchFactor(0, 3)
        right.setStretchFactor(1, 1)
        body.addWidget(right)
        body.setSizes([540, 1120])
        body.setStretchFactor(0, 0)
        body.setStretchFactor(1, 1)

        self.setCentralWidget(central)

        self.progress = QProgressBar()
        self.progress.setFixedWidth(240)
        self.progress.setRange(0, 100)
        self.lbl_now = QLabel("")
        self.lbl_now.setObjectName("hint")
        self.lbl_now.setToolTip("当前播放位置：视频内时间 + 画面上烧录的内置时间")
        self._now_ms = 0.0
        self.status_label = QLabel("空闲")
        self.statusBar().addPermanentWidget(self.lbl_now)
        self.statusBar().addPermanentWidget(self.status_label)
        self.statusBar().addPermanentWidget(self.progress)

    FIELD_W = 76

    def _field(self, text: str) -> QLabel:
        """参数页统一宽度的标签，让各页控件左边缘对齐成一条线。"""
        lb = QLabel(text)
        lb.setFixedWidth(self.FIELD_W)
        lb.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        lb.setStyleSheet("color:#9aa3ad;")
        return lb

    def _tab_segment(self) -> QWidget:
        """本次任务列表：预览区标记好起止点，点「设为终点」就直接排进来。"""
        w = QWidget()
        g = QVBoxLayout(w)
        g.setContentsMargins(8, 8, 8, 8)
        g.setSpacing(6)

        box = QGroupBox("本次任务")
        box.setToolTip(
            "每条任务 = 一个时间段 + 一个主镜头；点「开始处理」按顺序一次跑完。\n"
            "在预览区标好起点和终点，点「设为终点」即排进这里；换主镜头再标一段就多一条。")
        bv = QVBoxLayout(box)
        bv.setContentsMargins(8, 6, 8, 6)
        bv.setSpacing(6)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self._field("主镜头"))
        self.cmb_master = QComboBox()
        self.cmb_master.setToolTip(
            "只对这一次运行生效：主镜头定下画面内置时间（如 18:03:30-18:03:40），"
            "其余镜头各自读自己的画面时间，在各自的视频里找同一段内置时间再切，"
            "因此每段画面上的秒数与主镜头一致；读不到本镜头画面时间时改按主镜头的切点切。\n"
            "双击时间轴上的某条轨道，这里会自动跟着换成那一路。")
        self._refresh_master_combo()
        # 换主镜头后编号与「主」字标要立刻换到那一路，别等下次重排
        self.cmb_master.currentIndexChanged.connect(self._on_master_changed)
        row.addWidget(self.cmb_master, 1)
        bv.addLayout(row)

        self.lbl_clock = QLabel("选择视频后自动读取画面上的时间")
        self.lbl_clock.setObjectName("hint")
        self.lbl_clock.setWordWrap(True)
        bv.addWidget(self.lbl_clock)

        # 画面时钟跳变：全片扫描出的跳变点直接标在下面的时间轴轨道上
        row_j = QHBoxLayout()
        row_j.setSpacing(6)
        self.lbl_jumps = QLabel("画面时钟跳变：选择视频后自动检测")
        self.lbl_jumps.setObjectName("hint")
        self.lbl_jumps.setWordWrap(True)
        self.lbl_jumps.setToolTip(
            "录像机中途对时，画面上的时间会瞬间跳几十秒到几分钟。\n"
            "跳变点会画在时间轴上：红色＝画面时间前跳（这段画面不存在），\n"
            "橙色＝画面时间回退（这段画面会重复）。鼠标停在标记上可看详情。")
        row_j.addWidget(self.lbl_jumps, 1)
        self.btn_jumps = QPushButton("重扫时钟")
        self.btn_jumps.setFixedSize(84, 26)
        self.btn_jumps.setToolTip(
            "查的是「画面左上角烧录的时间」有没有跳（录像机中途对时）。\n"
            "忽略缓存重读 + 把全片每约 90 秒采一点重扫，约 10~30 秒。\n"
            "选视频时会自动做一次；这里用于换过时间段或怀疑漏检时重扫。\n"
            "右侧▾里可以选「单扫」（只扫当前这条）或「全部扫」（整个队列）。")
        self.btn_jumps.clicked.connect(self.scan_clock_jumps)
        row_j.addWidget(self.btn_jumps)
        self.btn_jumps_menu = QToolButton()
        self.btn_jumps_menu.setText("▾")
        self.btn_jumps_menu.setFixedSize(18, 26)
        self.btn_jumps_menu.setToolTip(
            "两个范围：\n单扫＝只扫当前选中的这一条；\n全部扫＝队列里所有视频。\n"
            "串行逐条进行，刚扫过且文件没变的自动跳过。")
        m_j = QMenu(self.btn_jumps_menu)
        m_j.addAction("单扫：当前这条", lambda: self.scan_clock_jumps("cur"))
        m_j.addAction("全部扫：队列里所有视频", lambda: self.scan_clock_jumps("all"))
        self.btn_jumps_menu.setMenu(m_j)
        self.btn_jumps_menu.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        row_j.addWidget(self.btn_jumps_menu)
        bv.addLayout(row_j)

        # 素材完整性：丢帧 / 帧率骤降 / 时间戳异常，同样标在下面的轨道上
        row_d = QHBoxLayout()
        row_d.setSpacing(6)
        self.lbl_defects = QLabel("码流检测：选择视频后自动检测丢帧")
        self.lbl_defects.setObjectName("hint")
        self.lbl_defects.setWordWrap(True)
        self.lbl_defects.setToolTip(
            "看码流里的帧是否真的少了（画面上的时间照样一秒秒走，看不出异常）：\n"
            "丢帧、整段帧率骤降、时间戳重复。\n"
            "紫色标记＝这一段画面码流里没有，切开后会直接跳到后面；"
            "鼠标停在标记上看缺了几帧。\nMP4 读索引约 1 秒，其他封装要通读码流。")
        row_d.addWidget(self.lbl_defects, 1)
        self.btn_defects = QPushButton("重查码流")
        self.btn_defects.setFixedSize(84, 26)
        self.btn_defects.setToolTip(
            "查的是「码流里的帧」有没有少（画面上的时间照样走，肉眼看不出来）：\n"
            "丢帧 / 整段帧率骤降 / 时间戳重复。MP4 读索引是毫秒级。\n"
            "选视频时会自动检测一次，这里用于强制重测。\n"
            "右侧▾里可以选「单扫」（只查当前这条）或「全部扫」（整个队列）。")
        self.btn_defects.clicked.connect(self.scan_defects)
        row_d.addWidget(self.btn_defects)
        self.btn_defects_menu = QToolButton()
        self.btn_defects_menu.setText("▾")
        self.btn_defects_menu.setFixedSize(18, 26)
        self.btn_defects_menu.setToolTip(
            "两个范围：\n单扫＝只查当前选中的这一条；\n全部扫＝队列里所有视频。\n"
            "串行逐条进行，刚查过且文件没变的自动跳过。")
        m_d = QMenu(self.btn_defects_menu)
        m_d.addAction("单扫：当前这条", lambda: self.scan_defects("cur"))
        m_d.addAction("全部扫：队列里所有视频", lambda: self.scan_defects("all"))
        self.btn_defects_menu.setMenu(m_d)
        self.btn_defects_menu.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        row_d.addWidget(self.btn_defects_menu)
        bv.addLayout(row_d)

        self.lbl_plan = QLabel("在预览区标一段起止，点「设为终点」即加入任务")
        self.lbl_plan.setObjectName("hint")
        self.lbl_plan.setWordWrap(True)
        bv.addWidget(self.lbl_plan)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.btn_del_job = QPushButton("删除选中")
        self.btn_del_job.setToolTip("删掉选中的任务行（可按住 Ctrl 多选）")
        self.btn_del_job.clicked.connect(self.del_job)
        self.btn_clear_jobs = QPushButton("清空")
        self.btn_clear_jobs.setToolTip("清掉任务列表里的全部任务")
        self.btn_clear_jobs.clicked.connect(self.clear_jobs)
        self.btn_pick_names = QPushButton("从拍摄表取名")
        self.btn_pick_names.setToolTip(
            "任务命的唯一入口：读拍摄表格里的任务名（表头「任务名称」那一列，\n"
            "或重命名表 C 列的新文件名），弹窗里勾选要用的名称，\n"
            "勾选顺序＝任务序列号的顺序（第 1 个勾的给 01，第 2 个给 02…），确定后一次性批量命名。\n"
            "名称就是输出文件夹名：输出根\\<名称>\\视频|图片|清单\\<镜头>")
        self.btn_pick_names.clicked.connect(self.pick_task_names)
        self.btn_export_tasks = QPushButton("导出任务表")
        self.btn_export_tasks.setToolTip(
            "把任务列表导出成 Excel（存档、核对用）：每行一条任务，带固定编号。\n"
            "名称只能在「从拍摄表取名」里定，程序不提供手输或按编号回填。\n"
            "名称就是输出目录名：输出根\\<名称>\\视频|图片|清单\\<镜头>")
        self.btn_export_tasks.clicked.connect(self.export_task_sheet)
        bar.addWidget(self.btn_del_job)
        bar.addWidget(self.btn_clear_jobs)
        bar.addSpacing(6)
        bar.addWidget(self.btn_pick_names)
        bar.addWidget(self.btn_export_tasks)
        bar.addStretch(1)
        bv.addLayout(bar)

        self.tbl_jobs = QTableWidget(0, 5)
        self.tbl_jobs.setHorizontalHeaderLabels(
            ["编号", "名称（从拍摄表取名）", "时间段（双击可改）", "主镜头", "段数"])
        self.tbl_jobs.verticalHeader().setVisible(False)
        self.tbl_jobs.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_jobs.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        # 一律不许在格子里就地编辑：命名只走「单次命名 / 复制已有名称」两个受控入口
        # （就地编辑能粘贴任意文本、绕过非法字符与长度校验，等于第三条命名途径）
        self.tbl_jobs.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_jobs.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_jobs.itemDoubleClicked.connect(self._on_job_double_clicked)
        self.tbl_jobs.setMinimumHeight(108)
        jh = self.tbl_jobs.horizontalHeader()
        jh.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.tbl_jobs.setColumnWidth(0, 44)
        jh.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.tbl_jobs.setColumnWidth(1, 170)
        jh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        jh.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.tbl_jobs.setColumnWidth(3, 80)
        jh.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.tbl_jobs.setColumnWidth(4, 52)
        bv.addWidget(self.tbl_jobs, 1)
        g.addWidget(box, 1)

        return w

    def _tab_frames(self) -> QWidget:
        w = QWidget()
        g = QGridLayout(w)
        g.setContentsMargins(10, 10, 10, 10)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)

        self.ck_extract = QCheckBox("同时抽帧（关掉只切分）")
        self.ck_extract.setChecked(True)
        g.addWidget(self.ck_extract, 0, 0, 1, 2)

        g.addWidget(self._field("抽帧方式"), 1, 0)
        row_m = QHBoxLayout()
        self.cmb_sampling = QComboBox()
        for key in sampling.MODES:
            self.cmb_sampling.addItem(sampling.MODE_LABELS[key], key)
        self.cmb_sampling.setToolTip("四种口径：每 N 秒 / 每秒 N 张 / 每 N 帧 / 每段指定张数")
        self.cmb_sampling.currentIndexChanged.connect(self._on_sampling_changed)
        row_m.addWidget(self.cmb_sampling)
        self.lbl_sampling_hint = QLabel(sampling.MODE_HINTS["time"])
        self.lbl_sampling_hint.setObjectName("hint")
        self.lbl_sampling_hint.setWordWrap(True)
        row_m.addWidget(self.lbl_sampling_hint, 1)
        g.addLayout(row_m, 1, 1)

        g.addWidget(self._field("抽样参数"), 2, 0)
        row_v = QHBoxLayout()
        self.sp_sampling = QDoubleSpinBox()
        self.sp_sampling.setRange(0.2, 3600)
        self.sp_sampling.setValue(5.0)
        self.sp_sampling.setDecimals(1)
        self.sp_sampling.setSuffix(" 秒/张")
        row_v.addWidget(self.sp_sampling)
        row_v.addStretch(1)
        g.addLayout(row_v, 2, 1)

        g.addWidget(self._field("图片质量"), 3, 0)
        row2 = QHBoxLayout()
        self.sp_quality = QSpinBox()
        self.sp_quality.setRange(1, 100)
        self.sp_quality.setValue(92)
        self.sp_quality.setToolTip("1~100，数值越大越清晰、文件越大；"
                                   "92 约等于 ffmpeg -q:v 4，100 约等于 -q:v 2")
        row2.addWidget(self.sp_quality)
        self.lbl_quality = QLabel("1~100，越大越清晰")
        self.lbl_quality.setObjectName("hint")
        row2.addWidget(self.lbl_quality)
        row2.addStretch(1)
        g.addLayout(row2, 3, 1)

        g.addWidget(self._field("图片格式"), 4, 0)
        self.cmb_format = QComboBox()
        for text, val in (("JPG（体积小）", "jpg"), ("PNG（无损）", "png")):
            self.cmb_format.addItem(text, val)
        g.addWidget(self.cmb_format, 4, 1)

        g.addWidget(self._field("长边尺寸"), 5, 0)
        self.cmb_scale = QComboBox()
        for text, val in (("原始尺寸", 0), ("1920", 1920), ("1280", 1280), ("640", 640)):
            self.cmb_scale.addItem(text, val)
        g.addWidget(self.cmb_scale, 5, 1)

        g.addWidget(self._field("密集阈值"), 6, 0)
        row_d = QHBoxLayout()
        self.sp_dense = QSpinBox()
        self.sp_dense.setRange(20, 20000)
        self.sp_dense.setValue(240)
        self.sp_dense.setSuffix(" 张")
        self.sp_dense.setToolTip("单段张数超过该值时改用一次解码批量取帧（更快）；\n"
                                 "段太短或张数少时仍逐张精确 seek")
        row_d.addWidget(self.sp_dense)
        row_d.addStretch(1)
        g.addLayout(row_d, 6, 1)

        g.addWidget(self._field("失败重试"), 7, 0)
        row_r = QHBoxLayout()
        self.sp_retries = QSpinBox()
        self.sp_retries.setRange(0, 3)
        self.sp_retries.setValue(1)
        self.sp_retries.setSuffix(" 次")
        self.sp_retries.setToolTip("单张抽不出来时同参数再试几次；之后还会自动换两种取帧方式，"
                                   "再不行就用邻近帧或段文件补上（备注写进 _index.csv）")
        row_r.addWidget(self.sp_retries)
        row_r.addStretch(1)
        g.addLayout(row_r, 7, 1)

        self.ck_skip_first = QCheckBox("跳过每段首帧（相邻段首尾重复时使用）")
        g.addWidget(self.ck_skip_first, 8, 0, 1, 2)
        g.setRowStretch(9, 1)
        return w

    _SAMPLING_SPIN = {
        "time": (0.2, 3600.0, 1, " 秒/张"),
        "fps": (0.01, 60.0, 2, " 张/秒"),
        "frame": (1, 100000, 0, " 帧/张"),
        "count": (1, 100000, 0, " 张/段"),
    }

    def _on_sampling_changed(self) -> None:
        """换口径时把参数框的量纲与提示一起换掉，旧值记在 _mode_values 里。"""
        mode = self.cmb_sampling.currentData() or "time"
        prev = getattr(self, "_mode_values", {})
        prev[getattr(self, "_mode_shown", mode)] = self.sp_sampling.value()
        self._mode_values = prev
        self._mode_shown = mode
        lo, hi, dec, suffix = self._SAMPLING_SPIN[mode]
        self.sp_sampling.blockSignals(True)
        self.sp_sampling.setDecimals(dec)
        self.sp_sampling.setRange(lo, hi)
        self.sp_sampling.setSuffix(suffix)
        self.sp_sampling.setValue(prev.get(mode, {"time": 5.0, "fps": 1.0,
                                                  "frame": 25.0, "count": 20.0}[mode]))
        self.sp_sampling.blockSignals(False)
        self.lbl_sampling_hint.setText(sampling.MODE_HINTS[mode])

    def _sync_sampling_from_settings(self, s: Settings) -> None:
        mode = s.sampling_mode if s.sampling_mode in sampling.MODES else "time"
        self._mode_values = {mode: sampling_arg(s)}
        self._mode_shown = mode
        self.cmb_sampling.blockSignals(True)
        self.cmb_sampling.setCurrentIndex(max(0, self.cmb_sampling.findData(mode)))
        self.cmb_sampling.blockSignals(False)
        self._on_sampling_changed()

    def _tab_output(self) -> QWidget:
        w = QWidget()
        g = QGridLayout(w)
        g.setContentsMargins(10, 10, 10, 10)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)

        g.addWidget(self._field("输出根目录"), 0, 0)
        row = QHBoxLayout()
        self.ed_out = QLineEdit()
        self.ed_out.setPlaceholderText(output_root())
        btn = QPushButton("浏览…")
        btn.clicked.connect(self.choose_output)
        row.addWidget(self.ed_out, 1)
        row.addWidget(btn)
        g.addLayout(row, 0, 1)

        g.addWidget(self._field("输出容器"), 1, 0)
        self.cmb_container = QComboBox()
        for text, val in (("跟随源格式", "auto"), ("MP4", "mp4"), ("MKV", "mkv"), ("TS", "ts")):
            self.cmb_container.addItem(text, val)
        g.addWidget(self.cmb_container, 1, 1)

        g.addWidget(self._field("并发段数"), 2, 0)
        row3 = QHBoxLayout()
        self.sp_conc = QSpinBox()
        self.sp_conc.setRange(1, 4)
        self.sp_conc.setValue(2)
        row3.addWidget(self.sp_conc)
        row3.addWidget(QLabel("重编码模式固定串行"))
        row3.addStretch(1)
        g.addLayout(row3, 2, 1)

        g.addWidget(self._field("重编码质量"), 3, 0)
        row4 = QHBoxLayout()
        self.sp_crf = QSpinBox()
        self.sp_crf.setRange(16, 32)
        self.sp_crf.setValue(20)
        row4.addWidget(self.sp_crf)
        self.cmb_preset = QComboBox()
        for p in ("veryfast", "fast", "medium", "slow"):
            self.cmb_preset.addItem(p, p)
        self.cmb_preset.setCurrentText("medium")
        row4.addWidget(self.cmb_preset)
        row4.addWidget(QLabel("CRF 越小越清晰；预设越慢画质越好"))
        row4.addStretch(1)
        g.addLayout(row4, 3, 1)

        g.addWidget(self._field("基准墙钟"), 4, 0)
        self.ed_wallclock = QLineEdit()
        self.ed_wallclock.setPlaceholderText("可选，视频 0 点对应的真实时间，如 2026-11-09 08:00:00")
        g.addWidget(self.ed_wallclock, 4, 1)

        self.ck_verify = QCheckBox("每段落盘后自动校验时长、帧数与首帧时间戳")
        self.ck_verify.setChecked(True)
        g.addWidget(self.ck_verify, 5, 0, 1, 2)

        self.ck_keep_pts = QCheckBox("段文件保留画面时间轴（部分播放器打不开，默认关闭）")
        self.ck_keep_pts.setToolTip(
            "打开后段文件时间戳从当天秒数开始（如 18:03:18），在本软件里播放时\n"
            "进度条直接对应画面时间；但「电影和电视」等播放器可能打不开。\n"
            "关闭（默认）时段文件从 00:00 开始，任何播放器都能正常播放。")
        g.addWidget(self.ck_keep_pts, 6, 0, 1, 2)

        self.ck_land = QCheckBox("按画面时间逐帧校正切点（抵消录像机对时跳变、丢帧）")
        self.ck_land.setChecked(True)
        self.ck_land.setToolTip(
            "监控录像的画面时钟中途被对时会瞬间跳几十秒到几分钟，码流丢帧也会让\n"
            "相邻两帧差出好几秒。打开后，每段切之前会在画面里二分查找「目标那一秒」\n"
            "的真实帧再切，四路镜头的段仍保持相同帧数。\n"
            "代价：每个镜头多花几秒 OCR 时间；关掉则按线性锚点估算，可能差 1~2 秒。")
        g.addWidget(self.ck_land, 7, 0, 1, 2)

        self.ck_scan = QCheckBox("全片扫描画面时钟跳变（录像机对时会让时间不连续）")
        self.ck_scan.setChecked(True)
        self.ck_scan.setToolTip(
            "监控录像如果中途对时，画面上的时间会瞬间跳几十秒到几分钟，而视频本身\n"
            "是连续的。打开后，读时钟时会沿全片每约 90 秒采一点（5 秒以内的小对时也会\n"
            "定位出来），把所有跳变位置找出来，之后时间换算按跳变分段进行，跳几次都不会偏；\n"
            "跨跳变的段也会按真实内容收短。\n"
            "代价：每个镜头多花约 20~60 秒 OCR 时间；结果会缓存，同一文件不再重算。")
        g.addWidget(self.ck_scan, 8, 0, 1, 2)
        g.setRowStretch(9, 1)
        return w

    # ------------------------------------------------------------ 设置同步
    def _apply_settings(self) -> None:
        s = self.settings
        # 任务列表不再从设置恢复（那是旧素材时代存下的遗留，会造成「默认三条任务」
        # 的假象）；启动默认为空，崩溃恢复走 _restore_session 的快照。
        self._restore_session()
        self.ed_mark_in.setPlaceholderText("起点 18:03:30")
        self.ed_mark_out.setPlaceholderText("终点 18:04:00")
        self.ck_extract.setChecked(s.extract_frames)
        self.ck_skip_first.setChecked(s.skip_first_frame)
        self.sp_quality.setValue(max(1, min(100, s.quality_pct)))
        self.cmb_format.setCurrentIndex(max(0, self.cmb_format.findData(s.image_format)))
        self.sp_dense.setValue(max(20, min(20000, s.dense_threshold)))
        self.sp_retries.setValue(max(0, min(3, s.frame_retries)))
        self._sync_sampling_from_settings(s)
        self.cmb_scale.setCurrentIndex(max(0, self.cmb_scale.findData(s.scale_long)))
        self.ed_out.setText(s.output_root)
        self.cmb_container.setCurrentIndex(max(0, self.cmb_container.findData(s.container_mode)))
        self.sp_conc.setValue(s.concurrency)
        self.sp_crf.setValue(s.crf)
        self.cmb_preset.setCurrentText(s.preset)
        self.ed_wallclock.setText(s.base_wallclock)
        self.ck_verify.setChecked(s.verify_after)
        self.ck_keep_pts.setChecked(s.keep_pts)
        self.ck_land.setChecked(s.land_frames)
        self.ck_scan.setChecked(s.scan_jumps)
        self.vplayer.set_quality(s.preview_quality)
        self._restore_splitters(s.ui_split)
        self._schedule_replan()

    def collect_settings(self) -> Settings:
        s = self.settings
        # 只保留「按画面内置时间 + 时间段列表 + 精确重编码」这一条路径
        s.time_base = "clock"
        s.segment_mode = "ranges"
        s.precision_mode = "encode"
        s.snap_policy = "floor"
        # 任务列表就是唯一的时间段来源，顺带存进设置里，下次启动自动恢复
        keep = [j for j in self._jobs if j.get("ranges")]
        s.custom_ranges = "\n".join(j.get("ranges", "") for j in keep)
        # 编号与名称跟着存：下次启动列表还是同一套号，之前填的 Excel 不会错位
        s.job_nos = [self._job_no(j, i) for i, j in enumerate(keep, 1)]
        s.job_names = [j.get("name", "") or "" for j in keep]
        s.extract_frames = self.ck_extract.isChecked()
        s.sampling_mode = self.cmb_sampling.currentData() or "time"
        set_sampling_arg(s, self.sp_sampling.value())
        s.skip_first_frame = self.ck_skip_first.isChecked()
        s.quality_pct = self.sp_quality.value()
        s.image_format = self.cmb_format.currentData() or "jpg"
        s.dense_threshold = self.sp_dense.value()
        s.frame_retries = self.sp_retries.value()
        s.scale_long = self.cmb_scale.currentData()
        s.output_root = self.ed_out.text().strip()
        s.container_mode = self.cmb_container.currentData()
        s.concurrency = self.sp_conc.value()
        s.crf = self.sp_crf.value()
        s.preset = self.cmb_preset.currentText()
        s.base_wallclock = self.ed_wallclock.text().strip()
        s.verify_after = self.ck_verify.isChecked()
        s.keep_pts = self.ck_keep_pts.isChecked()
        s.land_frames = self.ck_land.isChecked()
        s.scan_jumps = self.ck_scan.isChecked()
        s.preview_quality = self.vplayer.quality_height()
        s.window_w, s.window_h = self.width(), self.height()
        s.ui_split = self._splitter_state()
        return s

    def _refresh_master_combo(self) -> None:
        """主镜头下拉：列出本次队列里的镜头，默认「自动」。"""
        if not hasattr(self, "cmb_master"):
            return
        keep = self.cmb_master.currentData() or ""
        self.cmb_master.blockSignals(True)
        self.cmb_master.clear()
        self.cmb_master.addItem("自动（各镜头各读自己的画面时间）", "")
        for p in self.files:
            self.cmb_master.addItem(f"{camera_tag(p)}（{os.path.basename(p)}）", p)
        i = self.cmb_master.findData(keep)
        self.cmb_master.setCurrentIndex(max(0, i))
        self.cmb_master.blockSignals(False)

    def clock_mode(self) -> bool:
        """始终按画面内置时间切分（其余口径已下线）。"""
        return True

    def _schedule_replan(self) -> None:
        self._replan_timer.start()

    # ------------------------------------------------------------ 队列操作
    def add_files(self) -> None:
        if not allow_run("add_files"):
            return
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择视频", self.settings.last_input_dir or "",
            "视频 (*.mp4 *.mov *.mkv *.avi *.ts *.m2ts *.mts *.dav *.flv *.wmv);;所有文件 (*.*)")
        if paths:
            self.settings.last_input_dir = os.path.dirname(paths[0])
            self.add_paths(paths)

    def add_folder(self) -> None:
        if not allow_run("add_folder"):
            return
        folder = QFileDialog.getExistingDirectory(self, "选择文件夹", self.settings.last_input_dir or "")
        if not folder:
            return
        self.settings.last_input_dir = folder
        found = [os.path.join(folder, n) for n in sorted(os.listdir(folder))
                 if os.path.splitext(n)[1].lower() in
                 {".mp4", ".mov", ".mkv", ".avi", ".ts", ".m2ts", ".mts", ".dav", ".flv", ".wmv"}]
        self.add_paths(found)

    def add_paths(self, paths: list[str]) -> None:
        if not allow_run("add_paths"):
            return
        added = 0
        for p in paths:
            p = os.path.abspath(p)
            if p in self.rows:
                continue
            row = self.table.rowCount()
            self.table.insertRow(row)
            item = QTableWidgetItem(os.path.basename(p))
            item.setToolTip(p)
            item.setData(Qt.ItemDataRole.UserRole, p)
            self.table.setItem(row, 0, item)
            for col in (1, 2):
                self.table.setItem(row, col, QTableWidgetItem("—"))
            self.files.append(p)
            self.rows[p] = row
            added += 1
            self._start_probe(p)
        if added:
            self._refresh_master_combo()
            self.log("info", f"已加入 {added} 个文件")
            if self.table.currentRow() < 0:
                self.table.selectRow(0)

    def _start_probe(self, path: str) -> None:
        task = _ProbeTask(path, want_keys=True)
        task.signals.done.connect(self._on_probe_done)
        task.signals.error.connect(self._on_probe_error)
        QThreadPool.globalInstance().start(task)

    def _on_probe_done(self, path: str, payload: object) -> None:
        data = payload or {}
        info = data.get("info")
        keys = data.get("keys") or []
        self.cache[path] = {"info": info, "keys": keys}
        row = self.rows.get(path)
        if row is None:
            return
        if info is not None:
            self.table.item(row, 1).setText(format_tc_short(info.duration))
            self.table.item(row, 2).setText(f"{info.width}×{info.height}")
        if path == self.cur_path:
            self.cur_info = info
            self.cur_keys = keys
            start = getattr(self, "_open_start", 0.0)
            keep = bool(getattr(self, "_keep_position", False))
            self.vplayer.open(path, info.fps_float, info.rotation, start=start,
                              src_height=info.height)
            self._hint_quality(path, info)
            self.timeline.set_media(info.duration, keys, keep_position=keep)
            if keep:
                self.timeline.set_playhead(start, follow=False)
            self._sync_tracks()
            self.replan()
            self._load_defects(path)
            if self.clock_mode() and self.cur_clock is None:
                self._load_clock(path)
            self._prefetch_siblings()
            self._sibling_hint(path)
        else:
            self._sync_tracks()      # 同组里其他路的时长到了，轨道刻度跟着更新

    def _on_probe_error(self, path: str, message: str) -> None:
        row = self.rows.get(path)
        if row is not None and self.table.item(row, 1) is not None:
            self.table.item(row, 1).setText("不可用")
            if self.table.item(row, 2) is not None:
                self.table.item(row, 2).setText("—")
        text = str(message or "").strip()
        # 底层已经写过「关键帧探测失败：…」，别叠成「探测失败：关键帧探测失败：…」
        prefix = "" if "失败" in text else "探测失败："
        self.log("error", f"{os.path.basename(path)} {prefix}{text}")

    def remove_selected(self) -> None:
        if not allow_run("remove_selected"):
            return
        rows = sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True)
        for row in rows:
            path = self.table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            self.table.removeRow(row)
            self.files = [f for f in self.files if f != path]
            self.rows.pop(path, None)
            self.cache.pop(path, None)
        self.rows = {self.table.item(r, 0).data(Qt.ItemDataRole.UserRole): r
                     for r in range(self.table.rowCount())}
        self._refresh_master_combo()
        if self.table.rowCount() and self.table.currentRow() < 0:
            self.table.selectRow(0)

    def clear_queue(self) -> None:
        if not allow_run("clear_queue"):
            return
        self.table.setRowCount(0)
        self.files.clear()
        self.rows.clear()
        self.cache.clear()
        self.cur_path = ""
        self.cur_info = None
        self.cur_keys = []
        self.cur_segments = []
        self._track_data.clear()
        self._track_pending.clear()
        self.clear_marks()
        self.timeline.set_media(0, [])
        self.timeline.set_tracks([])
        self.timeline.set_segments([])
        self._seg_owner = []
        self.lbl_jumps.setText("画面时钟跳变：选择视频后自动检测")
        self.lbl_defects.setText("码流检测：选择视频后自动检测丢帧")
        self._refresh_scan_buttons()
        self.vplayer.stop()
        self.vplayer.fallback.image_label.setText("未载入视频")
        self._refresh_master_combo()

    def _same_group(self, a: str, b: str) -> bool:
        """两个文件是不是同一组镜头（同目录、同基底名）——切轨道保持进度只认这种。"""
        if not a or not b:
            return False
        if os.path.dirname(os.path.abspath(a)) != os.path.dirname(os.path.abspath(b)):
            return False
        ba, ca = split_camera(a)
        bb, cb = split_camera(b)
        return bool(ca and cb and ba == bb)

    def on_select(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            return
        item = self.table.item(row, 0)
        if item is None:
            return
        path = item.data(Qt.ItemDataRole.UserRole)
        if path == self.cur_path:
            return
        # 同组换镜头（点轨道/点队列）：接着看当前这一刻，别退回片头；
        # 换到另一组素材才从片头开始。
        keep = self._same_group(self.cur_path, path)
        start = self.timeline.playhead if keep else 0.0
        self._open_start = start
        self._keep_position = keep
        self.cur_path = path
        self.cur_clock = None
        self.timeline.set_clock(None)          # 换片子先把徽标里的内置时间撤掉
        self.vplayer.set_clock(None)
        self._refresh_scan_buttons()
        self.lbl_jumps.setText("画面时钟跳变：正在检测…")
        self.lbl_defects.setText("码流检测：正在检测…")
        self.clear_marks()
        cached = self.cache.get(path)
        if cached and cached.get("info") is not None:
            info = cached["info"]
            self.cur_info = info
            self.cur_keys = cached.get("keys") or []
            self.vplayer.open(path, info.fps_float, info.rotation, start=start,
                              src_height=info.height)
            self._hint_quality(path, info)
            self.timeline.set_media(info.duration, self.cur_keys,
                                    keep_position=keep)
            if keep:
                self.timeline.set_playhead(start, follow=False)
            self._sync_tracks()          # 先把四条轨道换到这一组，再补检测结果
            self.replan()
            self._load_defects(path)
            if self.clock_mode():
                self._load_clock(path)
            self._prefetch_siblings()
        else:
            self.cur_info = None
            self.cur_keys = []
            self.timeline.set_media(0, [], keep_position=keep)
            self._sync_tracks()
            self._prefetch_siblings()
            self._sibling_hint(path)
            self.vplayer.fallback.image_label.setText("正在探测…")

    # ------------------------------------------------------------ 四路轨道
    def _files_context_menu(self, pos) -> None:
        """文件表右键：指定机位、移除选中。

        哈希名/导出名认不出 左/右/前/后 时，四路归不成一组、时间轴只剩单轨；
        在这里给每个文件指一下机位，文件名改成 基底+机位 后轨道就齐了。
        """
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        if not rows:
            return
        menu = QMenu(self)
        act_cam = menu.addAction(f"指定机位…（选中 {len(rows)} 个文件）")
        menu.addSeparator()
        act_del = menu.addAction("从列表移除")
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is act_del:
            self.remove_selected()
        elif chosen is act_cam:
            paths = [self.table.item(r, 0).data(Qt.ItemDataRole.UserRole) for r in rows]
            self._assign_cameras([p for p in paths if p])

    def _assign_cameras(self, paths: list[str]) -> None:
        """弹窗给每个文件选机位，确定后把磁盘文件名改成 <基底><机位>.mp4。

        基底名可改：同批四路共用一个基底名（如 008），程序靠它把四路归成一组。
        改的是磁盘上的文件本身（重命名，不复制）；正被预览的文件要先停止播放，
        Windows 不让改名被占用的文件。
        """
        if not paths:
            return
        cams = ("左", "右", "前", "后")
        parsed: list[tuple[str, str]] = []      # (路径, 已识别机位或空)
        for p in paths:
            _b, cam = split_camera(p)
            parsed.append((p, cam))
        # 默认基底：都能认出机位就取共同基底，否则用第一个文件去掉机位后的名字
        stems = [split_camera(p)[0] for p, _c in parsed]
        base_default = stems[0] if len(set(stems)) == 1 else os.path.splitext(
            os.path.basename(paths[0]))[0]

        dlg = QDialog(self)
        dlg.setWindowTitle("指定机位")
        v = QVBoxLayout(dlg)
        tip = QLabel("给每个文件选机位，文件名会改成「基底+机位」（磁盘上直接重命名）。"
                     "四路用同一个基底名，时间轴才能并排成四条轨道。")
        tip.setWordWrap(True)
        v.addWidget(tip)
        grid = QGridLayout()
        grid.addWidget(QLabel("共用基底名"), 0, 0)
        ed_base = QLineEdit(base_default)
        ed_base.setToolTip("如 008 → 008左.mp4 / 008右.mp4 …")
        grid.addWidget(ed_base, 0, 1)
        combos: list[QComboBox] = []
        for i, (p, cam) in enumerate(parsed, 1):
            grid.addWidget(QLabel(os.path.basename(p)), i, 0)
            box = QComboBox()
            box.addItems(cams)
            if cam in cams:
                box.setCurrentText(cam)
            combos.append(box)
            grid.addWidget(box, i, 1)
        v.addLayout(grid)
        btn = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                               | QDialogButtonBox.StandardButton.Cancel)
        btn.accepted.connect(dlg.accept)
        btn.rejected.connect(dlg.reject)
        v.addWidget(btn)
        dlg.resize(460, dlg.sizeHint().height())
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        base = ed_base.text().strip().strip(" _-")
        if not base:
            QMessageBox.warning(self, "指定机位", "基底名不能为空")
            return
        # 预检：目标名有没有撞车（两路选了同一个机位、或目标名已被占用）
        targets: dict[str, str] = {}
        for (p, _c), box in zip(parsed, combos):
            new_path = os.path.join(os.path.dirname(p),
                                    f"{base}{box.currentText()}"
                                    + os.path.splitext(p)[1])
            if os.path.normcase(new_path) != os.path.normcase(p):
                targets[p] = new_path
        clash = None
        seen: set[str] = set()
        for old, new in targets.items():
            key = os.path.normcase(new)
            if key in seen or (os.path.exists(new) and key != os.path.normcase(old)):
                clash = os.path.basename(new)
                break
            seen.add(key)
        if clash:
            QMessageBox.warning(self, "指定机位",
                                f"目标名重复或已存在：{clash}\n请换基底名或检查机位选择")
            return
        done, failed = 0, []
        playing = {self.cur_path} if self.cur_path else set()
        for old, new in targets.items():
            if old in playing:
                try:
                    self.vplayer.stop()          # 占用中的文件先停预览再改名
                except Exception:  # noqa: BLE001
                    pass
            try:
                os.rename(old, new)
            except OSError as exc:
                failed.append(f"{os.path.basename(old)}：{exc}")
                continue
            self._repath(old, new)
            done += 1
        if done:
            self.log("info", f"已改机位名 {done} 个：基底「{base}」"
                             + ("，文件列表已刷新" if done else ""))
            self._refresh_master_combo()
            if self.cur_path:
                self._sync_tracks()
        for msg in failed:
            self.log("error", f"改名失败：{msg}")
        if failed:
            QMessageBox.warning(
                self, "部分失败",
                "有 {n} 个文件改名失败（多半正被占用）：\n{m}".format(
                    n=len(failed), m="\n".join(failed[:6])))

    def _repath(self, old: str, new: str) -> None:
        """文件改名后同步内存里的路径：列表、行号、缓存、当前镜头。"""
        self.files = [new if p == old else p for p in self.files]
        row = self.rows.pop(old, None)
        if row is not None:
            self.rows[new] = row
            item = self.table.item(row, 0)
            item.setText(os.path.basename(new))
            item.setData(Qt.ItemDataRole.UserRole, new)
            item.setToolTip(new)
        if old in self.cache:
            self.cache[new] = self.cache.pop(old)
        if getattr(self, "_track_data", None) and old in self._track_data:
            self._track_data[new] = self._track_data.pop(old)
        if self.cur_path == old:
            self.cur_path = new

    def _sibling_tracks(self, path: str) -> list[str]:
        """同一目录、同一基底名的镜头文件（最多四路），按 前/左/右/后 排序。

        例如 003左.mp4 / 003右.mp4 / 003前.mp4 / 003后.mp4 归为一组，
        机位字在开头的（左_merged.mp4）同样能认出；
        文件名没有镜头标识时自己一组，时间轴就退回单轨。
        """
        if not path:
            return []
        folder = os.path.dirname(os.path.abspath(path))
        base, cam = split_camera(path)
        if not cam:
            return [path]
        found = []
        for p in self.files:
            if os.path.dirname(os.path.abspath(p)) != folder:
                continue
            b, c = split_camera(p)
            if c and b == base:
                found.append((_CAM_ORDER.get(c, 9), c, p))
        found.sort(key=lambda x: (x[0], x[1]))
        paths = [p for _o, _c, p in found][:4]
        if path not in paths:
            paths.append(path)
        return paths

    def _track_state(self, path: str) -> tuple[str, str]:
        """(名字下方小字, 状态点)：小字放画面时间起点，状态决定圆点颜色。"""
        data = self._track_data.get(path) or {}
        sub = str(data.get("sub") or "")
        if data.get("defects"):
            return sub, "bad"
        if data.get("jumps"):
            return sub, "warn"
        if path in self._track_pending:
            return sub, "loading"
        if data.get("done"):
            return sub, "ok"
        return sub, ""

    def _sync_tracks(self) -> None:
        """把当前镜头所在的一组镜头整理成轨道表，交给时间轴并排显示。"""
        if not self.cur_path:
            self.timeline.set_tracks([])
            return
        paths = self._sibling_tracks(self.cur_path)
        segs = list(self.cur_segments or [])
        # 主镜头那一路：段块上要写任务列编号，其它三路一律不写（免得四条轨道都在刷数字）。
        # 选的镜头不属于这一组时不算数，按「自动」处理。
        master = self.cmb_master.currentData() if hasattr(self, "cmb_master") else ""
        if not master or master not in paths:
            master = self._auto_master(paths)
        badges = self._task_badges(len(segs))
        tracks = []
        for p in paths:
            active = p == self.cur_path
            if active and self.cur_info is not None:
                dur = self.cur_info.duration
            else:
                info = (self.cache.get(p) or {}).get("info")
                dur = info.duration if info else float(
                    (self._track_data.get(p) or {}).get("duration") or 0.0)
            t = TimelineTrack(key=p, label=camera_tag(p), duration=dur)
            data = self._track_data.get(p) or {}
            t.jumps = list(data.get("jumps") or [])
            t.defects = list(data.get("defects") or [])
            # 四路切的是同一段时间：段块一律照当前任务列表画，四条轨道看到的一致
            t.segments = segs
            t.master = p == master
            t.badges = list(badges) if t.master else []
            t.sub, t.state = self._track_state(p)
            tracks.append(t)
        self.timeline.set_tracks(tracks)
        self.timeline.set_active_key(self.cur_path)

    def _on_master_changed(self, _index: int = -1) -> None:
        """换了主镜头：编号与「主」字标马上换到对应那一路。"""
        if self.cur_path:
            self._sync_tracks()

    def _auto_master(self, paths: list[str]) -> str:
        """「自动」时哪一路算主镜头：跟后台一致，取队列里第一个属于这一组的文件。

        worker 里是 lens_master = master or order[0]，order 就是队列顺序；
        界面若只取同组第一路，编号会标到实际没当基准的那一路上去。
        """
        keys = {os.path.normcase(os.path.abspath(p)) for p in (paths or [])}
        for f in self.files:
            if os.path.normcase(os.path.abspath(f)) in keys:
                return f
        return paths[0] if paths else ""

    def _task_badges(self, count: int) -> list[str]:
        """每个段块对应的任务列编号（如 "01"），只在主镜头轨道上画成小牌子。"""
        out: list[str] = []
        for i in range(count):
            owner = self._owner_of_segment(i)
            if 0 <= owner < len(self._jobs):
                out.append(f"{self._job_no(self._jobs[owner], owner + 1):02d}")
            else:
                out.append("")
        return out

    def _prefetch_siblings(self) -> None:
        """后台补读同组其他镜头（画面时间 + 跳变 + 丢帧），读完刷新轨道。"""
        if not self.cur_path:
            return
        todo = []
        for p in self._sibling_tracks(self.cur_path):
            if p == self.cur_path or p in self._track_pending:
                continue
            if p in self._rescan_inflight:
                continue                     # 这一路正在扫，别重复读
            if (self._track_data.get(p) or {}).get("done"):
                continue
            todo.append(p)
        for p in todo:
            self._track_pending.add(p)
            info = (self.cache.get(p) or {}).get("info")
            task = _TrackTask(p, info.duration if info else 0.0,
                              info.fps_float if info else 0.0)
            task.signals.done.connect(self._on_track_done)
            task.signals.error.connect(self._on_track_error)
            self._track_pool.start(task)
        if todo:
            names = "、".join(camera_tag(p) for p in todo)
            self.log("info", f"同组还有 {len(todo)} 路（{names}），"
                             "后台读取画面时间与丢帧…")
        self._sync_tracks()

    def _on_track_done(self, path: str, payload: object) -> None:
        data = dict(payload or {})
        stage = str(data.get("stage") or "full")
        cur = self._track_data.setdefault(path, {})
        if stage == "fast":
            # 第一阶段只有丢帧结果：先让轨道亮出紫色，画面时间还在后台读
            for k in ("defects", "duration", "fps", "integrity"):
                if k in data:
                    cur[k] = data[k]
            self._sync_tracks()
            return
        self._track_pending.discard(path)
        merged = {**cur, **data}
        merged["done"] = True
        self._track_data[path] = merged
        bits = [camera_tag(path)]
        if merged.get("sub"):
            bits.append(f"{merged['sub']} 起")
        else:
            bits.append("未读到画面时间")
        n_def = len(merged.get("defects") or [])
        n_jump = len(merged.get("jumps") or [])
        if n_def:
            bits.append(f"丢帧 {n_def} 处")
        elif n_jump:
            bits.append(f"跳变 {n_jump} 处")
        else:
            bits.append("无跳变、码流完整")
        self.log("info", "　".join(bits))
        self._sync_tracks()

    def _on_track_error(self, path: str, message: str) -> None:
        self._track_pending.discard(path)
        self._track_data.setdefault(path, {})["done"] = True
        self.log("warn", f"{camera_tag(path)} 预读失败：{message}")
        self._sync_tracks()

    # ------------------------------------------------------------ 段块选中与撤销
    def _plan_range_owners(self) -> list[int]:
        """每条时间段来自第几条任务（与 parse_clock_ranges 的排序结果一致）。"""
        items: list[tuple[float, float, int]] = []
        for idx, job in enumerate(self._jobs):
            try:
                pairs = parse_clock_ranges(job.get("ranges") or "")
            except ValueError:
                continue
            for a, b in pairs:
                items.append((a, b, idx))
        items.sort(key=lambda it: (it[0], it[1]))
        return [idx for _a, _b, idx in items]

    def _owners_for(self, ranges: list, segs: list) -> list[int]:
        """把规划出来的每个段块对回到任务行，撤销时才知道删哪一条。"""
        owners = self._plan_range_owners()
        if len(owners) != len(ranges):
            return [-1] * len(segs)
        out: list[int] = []
        for seg in segs:
            hit = -1
            for j, (a, b) in enumerate(ranges):
                if a - 1e-6 <= seg.start < b:
                    hit = owners[j]
                    break
            out.append(hit)
        return out

    def _owner_of_segment(self, index: int) -> int:
        if 0 <= index < len(self._seg_owner):
            return self._seg_owner[index]
        return -1

    def _segment_text(self, index: int) -> str:
        """「第 3 段 00:03:30 → 00:03:45」这种给提示用的一句话。"""
        if not (0 <= index < len(self.cur_segments)):
            return ""
        seg = self.cur_segments[index]
        a = self._mark_text(seg.start)
        b = self._mark_text(seg.end)
        return f"第 {index + 1} 段 {a} → {b}"

    def _on_segment_clicked(self, index: int) -> None:
        """点了轨道上的某一段：高亮对应任务行，并提示可以 Delete 撤掉。"""
        owner = self._owner_of_segment(index)
        text = self._segment_text(index)
        if owner >= 0:
            self.tbl_jobs.selectRow(owner)         # 会顺带点亮该任务第一段，下面再点回真正点的那段
            self.tbl_jobs.scrollToItem(
                self.tbl_jobs.item(owner, 0),
                QAbstractItemView.ScrollHint.EnsureVisible)
            self.timeline.set_selected_segment(index)
            self.lbl_mark.setText(
                f"已选中{text}（任务 #{owner + 1}）；按 Delete 或右键可撤掉这一段")
        else:
            self.lbl_mark.setText(f"已选中{text}；这一段找不到对应任务")
        self.status_label.setText(f"选中第 {index + 1} 段")

    def _on_segment_delete(self, index: int) -> None:
        """Delete：把这一段所属的任务整条撤掉（带撤销，点「撤销」或 Ctrl+Z 回退）。"""
        owner = self._owner_of_segment(index)
        text = self._segment_text(index)
        if owner < 0 or owner >= len(self._jobs):
            self.lbl_mark.setText(f"{text} 找不到对应任务，未删除")
            return
        job = self._jobs[owner]
        self._snapshot()
        self._jobs.pop(owner)
        self._sync_jobs()                     # 任务栏与轨道段块同时更新（不靠 280ms 防抖）
        self._select_job(min(owner, len(self._jobs) - 1) if self._jobs else None)
        label = job.get("label") or job.get("ranges") or ""
        self.lbl_mark.setText(f"已撤掉任务 #{owner + 1}（{label}）；点「撤销」或 Ctrl+Z 可回退")
        self.status_label.setText(f"已排 {len(self._jobs)} 条任务" if self._jobs else "空闲")
        self.log("info", f"撤掉任务 #{owner + 1}：{label}（点的是{text}），"
                         f"剩 {len(self._jobs)} 条")

    def _on_segment_menu(self, index: int) -> None:
        owner = self._owner_of_segment(index)
        text = self._segment_text(index)
        menu = QMenu(self)
        act_del = menu.addAction(f"撤掉这一段（{text}）")
        act_del.setEnabled(owner >= 0)
        act_marks = menu.addAction("把这一段设成起止标记")
        act_seek = menu.addAction("跳到这一段开头")
        act_zoom = menu.addAction("放大到这一段")
        if owner >= 0:
            menu.addSeparator()
            act_job = menu.addAction(f"选中任务列表第 {owner + 1} 条")
        else:
            act_job = None
        chosen = menu.exec(QCursor.pos())
        if chosen is None:
            return
        if chosen is act_del:
            self._on_segment_delete(index)
        elif chosen is act_seek:
            seg = self.cur_segments[index]
            self.seek_preview(seg.start)
        elif chosen is act_zoom:
            seg = self.cur_segments[index]
            self.timeline.zoom_to(seg.start, seg.end)
            self.timeline.set_selected_segment(index)
            self.log("info", f"轨道放大到第 {index + 1} 段"
                             f"（{self._mark_text(seg.start)} ~ {self._mark_text(seg.end)}）；"
                             "双击时间轴空白处回到整片")
        elif chosen is act_marks:
            seg = self.cur_segments[index]
            self._snapshot()
            self.mark_in = seg.start
            self.mark_out = seg.end
            self.ed_mark_in.setText(self._mark_text(seg.start))
            self.ed_mark_out.setText(self._mark_text(seg.end))
            self._sync_marks()
            self.lbl_mark.setText(f"起止标记已改为{text}")
        elif act_job is not None and chosen is act_job:
            self._select_job(owner)

    def log_info_hint(self, text: str) -> None:
        """轨道给的轻提示：只写日志，不弹窗、不打断操作。"""
        self.log("info", text)

    def _on_track_clicked(self, path: str) -> None:
        """双击了另一条轨道：切到那一路，轨道高亮、播放器、主镜头一起换过去。"""
        row = self.rows.get(path)
        if row is None:
            return
        self.table.selectRow(row)
        self._follow_master_to(path)

    def _follow_master_to(self, path: str) -> None:
        """主镜头跟着切到的轨道走：切到哪一路，主镜头就选哪一路。"""
        if not hasattr(self, "cmb_master"):
            return
        i = self.cmb_master.findData(path)
        if i < 0 or i == self.cmb_master.currentIndex():
            return
        self.cmb_master.blockSignals(True)
        self.cmb_master.setCurrentIndex(i)
        self.cmb_master.blockSignals(False)
        self.log("info", f"主镜头跟着换成 {camera_tag(path)}"
                         "（此后排进任务的时间段都按它的画面时间切）")

    def _sibling_hint(self, path: str) -> None:
        """队列里只有一路、但同目录还有其余几路时提一句，免得用户以为没有四轨。"""
        base, cam = split_camera(path)
        if not cam or base in self._hint_shown:
            return
        if len(self._sibling_tracks(path)) > 1:
            self._hint_shown.add(base)
            return
        folder = os.path.dirname(os.path.abspath(path))
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return
        extra = []
        for n in names:
            stem, ext = os.path.splitext(n)
            if ext.lower() not in {".mp4", ".mov", ".mkv", ".avi", ".ts",
                                   ".m2ts", ".mts", ".dav", ".flv", ".wmv"}:
                continue
            b, c = split_camera(n)
            p = os.path.join(folder, n)
            if c and b == base and p not in self.files:
                extra.append(n)
        if not extra:
            return
        self._hint_shown.add(base)
        shown = "、".join(extra[:3]) + ("…" if len(extra) > 3 else "")
        self.log("info", f"同目录还有 {len(extra)} 路没加进队列（{shown}），"
                         "用「添加文件夹」一起加入，时间轴就会并排显示四路")

    # ------------------------------------------------------------ 画面内置时间
    def _load_clock(self, path: str, force: bool = False) -> None:
        if not allow_run("load_clock"):
            return
        if path in self._rescan_inflight:
            # 这条正在后台扫（比如单扫后切走了）：别再起第二个任务，
            # 扫完会自己回填；切回来时先沿用现有结果
            self.lbl_clock.setText("画面时钟正在后台扫描这一条…")
            return
        if not force:
            self.cur_clock = None
        self.lbl_clock.setText("正在重新扫描画面时钟（全片采样，约 10~30 秒）…"
                               if force else
                               "正在读取画面内置时间（首次约需数秒，之后走缓存）…")
        task = _ClockTask(path, self.cur_info.duration if self.cur_info else 0.0,
                          force=force)
        task.signals.done.connect(self._on_clock_done)
        task.signals.error.connect(self._on_clock_error)
        task.signals.progress.connect(self._on_clock_progress)
        self._rescan_inflight[path] = "clock"
        self._refresh_scan_buttons()
        self._scan_pool.start(task)

    def scan_clock_jumps(self, scope: str = "cur") -> None:
        """「重扫时钟」：忽略缓存重读画面时间并重扫全片跳变。

        scope 只有两个：cur=当前条（按钮单击/菜单「单扫」）；all=整个队列（菜单「全部扫」）。
        """
        if not allow_run("scan_jumps"):
            return
        if scope == "cur" and (not self.cur_path or self.cur_info is None):
            QMessageBox.information(self, "提示", "先在左侧队列里选一个视频。")
            return
        paths = self._rescan_targets(scope)
        if not paths:
            QMessageBox.information(self, "提示", "队列里没有视频。")
            return
        if scope == "cur":
            age = self._recently_rescanned(self.cur_path)
            if age is not None:
                btn = QMessageBox.question(
                    self, "刚扫过",
                    f"{age:.0f} 秒前刚重扫过「{os.path.basename(self.cur_path)}」"
                    "且文件未变化，结果不会不同。\n仍要重扫吗？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)
                if btn != QMessageBox.StandardButton.Yes:
                    return
        self._start_batch(paths, "clock")

    # ------------------------------------------------------------ 批量重扫
    def _rescan_targets(self, scope: str) -> list[str]:
        """重扫范围：cur=当前条；all=整个队列。"""
        if scope == "all":
            return [p for p in self.files if p]
        return [self.cur_path] if self.cur_path else []

    def _recently_rescanned(self, path: str) -> float | None:
        """会话内刚强制重扫过且文件未变化 → 返回距今秒数；否则 None。"""
        t = self._rescan_at.get(path)
        if t is None:
            return None
        if self._file_mtime(path) != self._rescan_mtime.get(path):
            return None
        return max(0.0, time.monotonic() - t)

    @staticmethod
    def _file_mtime(path: str) -> float:
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0

    def _start_batch(self, paths: list[str], kind: str) -> None:
        """开一批扫描：最多 RESCAN_LIMIT 条同时跑（四路一组正好铺满）。

        刚扫过且文件未变的跳过；正在扫的文件不重复起任务。
        """
        todo = []
        for p in paths:
            if p in self._rescan_inflight:
                self.log("info", f"跳过 {os.path.basename(p)}：这条正在扫描中")
                continue
            age = self._recently_rescanned(p)
            if age is not None:
                self.log("info", f"跳过 {os.path.basename(p)}："
                                 f"{age:.0f} 秒前刚扫过，文件未变化")
                continue
            todo.append(p)
        if not todo:
            self.log("info", "没有需要重扫的视频（都刚扫过或正在扫描）")
            return
        self._rescan_queue = [(p, kind) for p in todo]
        self._rescan_total = len(todo)
        self._rescan_done = 0
        self._rescan_stats = [0, 0]
        self._refresh_scan_buttons()
        self._pump_rescan()

    def _pump_rescan(self) -> None:
        """把待扫队列填进扫描池：在跑的不超过池大小，剩下的排队等位。"""
        limit = max(1, self._scan_pool.maxThreadCount())
        while self._rescan_queue and len(self._batch_running) < limit:
            path, kind = self._rescan_queue.pop(0)
            self._launch_scan(path, kind)
        self._update_scan_labels()

    def _launch_scan(self, path: str, kind: str) -> None:
        """起一条扫描任务（走专属线程池：切视频、播放都不等它）。"""
        self._rescan_inflight[path] = kind
        self._batch_running.add(path)
        self._track_pending.add(path)
        self._sync_tracks()
        info = (self.cache.get(path) or {}).get("info")
        if kind == "clock":
            if path == self.cur_path:
                self.lbl_clock.setText("正在重新扫描画面时钟（全片采样，约 10~30 秒）…")
            task = _ClockTask(path, info.duration if info else 0.0, force=True)
            task.signals.done.connect(self._on_rescan_clock)
            task.signals.error.connect(self._on_rescan_error)
            task.signals.progress.connect(self._on_clock_progress)
        else:
            task = _DefectTask(path, info.duration if info else 0.0,
                               info.fps_float if info else 0.0)
            task.signals.done.connect(self._on_rescan_defects)
            task.signals.error.connect(self._on_rescan_error)
        self._scan_pool.start(task)

    def _scan_text(self, verb: str, paths: list[str]) -> str:
        """进度标签：一条写名字，多条写「N 条（前、左、右、后）已完成 x/总」。"""
        total = max(1, self._rescan_total)
        done = self._rescan_done
        if len(paths) == 1:
            head = f"正在{verb} {min(done + 1, total)}/{total}：{os.path.basename(paths[0])}"
        else:
            names = "、".join(camera_tag(p) for p in paths[:4])
            head = f"正在{verb} {len(paths)} 条（{names}），已完成 {done}/{total}"
        if self._rescan_queue:
            head += f"，{len(self._rescan_queue)} 条排队"
        return head + ("（每条约 10~30 秒）…" if verb == "重扫" else "…")

    def _update_scan_labels(self) -> None:
        """按实际在跑的任务刷新左右两个进度标签（时钟 / 码流分开算）。"""
        clocks = [p for p, k in self._rescan_inflight.items() if k == "clock"]
        defects = [p for p, k in self._rescan_inflight.items() if k == "defects"]
        if clocks:
            self.lbl_jumps.setText(self._scan_text("重扫", clocks))
        if defects:
            self.lbl_defects.setText(self._scan_text("重查", defects))

    def _refresh_scan_buttons(self) -> None:
        """扫描期间关掉重扫按钮，避免边扫边点越堆越多；结束即恢复。"""
        busy = bool(self._rescan_inflight or self._rescan_queue)
        for b in (self.btn_jumps, self.btn_defects,
                  self.btn_jumps_menu, self.btn_defects_menu):
            b.setEnabled(not busy)

    def _rescan_step_done(self, path: str) -> None:
        """一条扫完：腾出位置补下一条；全空了就收尾汇总。"""
        self._rescan_inflight.pop(path, None)
        self._batch_running.discard(path)
        self._rescan_done += 1
        self._pump_rescan()
        if self._rescan_queue or self._rescan_inflight:
            return
        self._refresh_scan_buttons()
        n_jump, n_def = self._rescan_stats
        self.log("info", f"重扫完成：共 {self._rescan_total} 条"
                         f"（跳变合计 {n_jump} 处，丢帧合计 {n_def} 处）")

    def _on_rescan_clock(self, path: str, anchor) -> None:
        self._rescan_at[path] = time.monotonic()
        self._rescan_mtime[path] = self._file_mtime(path)
        self._track_pending.discard(path)
        n = 0
        if anchor.ok:
            data = self._track_data.setdefault(path, {})
            data["jumps"] = anchor.jump_events()
            data["sub"] = anchor.osd_text_at(0.0, with_date=False)
            data["done"] = True
            n = len(data["jumps"])
            self.log("info", f"{os.path.basename(path)}：{n} 处跳变" if n
                             else f"{os.path.basename(path)}：画面时钟连续")
        else:
            data = self._track_data.setdefault(path, {})
            data["jumps"] = []
            data["done"] = True
            self.log("warn", f"{os.path.basename(path)}：未读到画面时间"
                             f"（{anchor.message}）")
        self._rescan_stats[0] += max(0, n)
        if path == self.cur_path:
            self._on_clock_done(path, anchor)   # 当前条顺带刷新主界面
        self._sync_tracks()
        self._rescan_step_done(path)

    def _on_rescan_defects(self, path: str, report) -> None:
        self._rescan_at[path] = time.monotonic()
        self._rescan_mtime[path] = self._file_mtime(path)
        self._track_pending.discard(path)
        self._defect_cache[path] = report
        data = self._track_data.setdefault(path, {})
        data["defects"] = [d.to_dict() for d in report.defects]
        data["integrity"] = report.message
        data["done"] = True
        self._rescan_stats[1] += len(report.defects)
        self.log("info", f"{os.path.basename(path)}：{report.message}")
        if path == self.cur_path:
            self._on_defect_done(path, report)   # 当前条顺带刷新主界面
        self._sync_tracks()
        self._rescan_step_done(path)

    def _on_rescan_error(self, path: str, message: str) -> None:
        self._track_pending.discard(path)
        self.log("error", f"重扫失败：{os.path.basename(path)}：{message}")
        self._sync_tracks()
        self._rescan_step_done(path)

    def _on_clock_progress(self, path: str, text: str) -> None:
        """读时钟的分步进度：长片要扫 20~30 秒，不显示进度会被当成卡死。"""
        if path != self.cur_path or not self.clock_mode():
            return
        self.lbl_clock.setText(
            f"画面时间：{html.escape(text)}"
            f"　<span style='color:#6b737b'>（长片约 20~30 秒，可先干别的）</span>")

    def _on_clock_done(self, path: str, anchor) -> None:
        self._rescan_inflight.pop(path, None)
        self._refresh_scan_buttons()
        if path != self.cur_path or not self.clock_mode():
            return
        self.cur_clock = anchor
        self.timeline.set_clock(anchor if anchor.ok else None)
        self.vplayer.set_clock(anchor if anchor.ok else None)
        if not anchor.ok:
            self._track_data.setdefault(path, {})["jumps"] = []
            self.lbl_clock.setText(
                f"<span style='color:#ff8a80'>未读到画面时间：{html.escape(anchor.message)}"
                f"；请换一个画面时间清晰的视频</span>")
        else:
            dur = self.cur_info.duration if self.cur_info else 0.0
            self.lbl_clock.setText(
                f"画面时间 <b>{anchor.osd_text_at(0)}</b> → <b>{anchor.osd_text_at(dur)}</b>"
                f"　<span style='color:#8ab4f8'>{html.escape(anchor.message)}</span>")
            data = self._track_data.setdefault(path, {})
            data["jumps"] = anchor.jump_events()
            data["sub"] = anchor.osd_text_at(0.0, with_date=False)
            data["done"] = True
        self._apply_jumps(anchor)
        self._sync_tracks()
        self._schedule_replan()

    def _apply_jumps(self, anchor) -> None:
        """把全片扫描到的画面时钟跳变画到时间轴上，并写一行摘要 + 逐条日志。"""
        events = anchor.jump_events() if (anchor is not None and anchor.ok) else []
        self.timeline.set_jumps(events)
        if anchor is None or not anchor.ok:
            self.lbl_jumps.setText("画面时钟跳变：未读到画面时间，无法检测")
            return
        if not anchor.scanned:
            self.lbl_jumps.setText(
                "<span style='color:#8ab4f8'>本片未做全片扫描</span>"
                "（输出页勾选「全片扫描画面时钟跳变」后点「重扫时钟」）")
            return
        if not events:
            self.lbl_jumps.setText(
                f"<span style='color:#7bdc8a'>画面时钟连续</span>"
                f"（全片 {len(anchor.samples)} 个采样点，无跳变）")
            return
        parts = []
        for ev in events:
            d = float(ev.get("delta") or 0.0)
            parts.append(f"{format_tc_short(float(ev.get('pts') or 0.0))} "
                         f"{'+' if d >= 0 else '-'}{abs(d):.0f}s")
        self.lbl_jumps.setText(
            f"<span style='color:#ff8a80'>{len(events)} 处跳变</span>："
            + "；".join(parts)
            + "　<span style='color:#6b737b'>已标在时间轴</span>")
        for ev in events:
            key = (self.cur_path, round(float(ev.get("pts") or 0.0), 1))
            if key in self._logged_jumps:
                continue
            self._logged_jumps.add(key)
            d = float(ev.get("delta") or 0.0)
            self.log("warn",
                     f"画面时钟{'前跳' if d >= 0 else '回退'} {abs(d):.0f} 秒：码流 "
                     f"{format_tc(float(ev.get('pts') or 0.0))} 处，画面 "
                     f"{str(ev.get('before') or '')[-8:]} → "
                     f"{str(ev.get('after') or '')[-8:]}")
            if d > 0:
                self.log("warn", "　└ 这段时间的画面在码流里不存在，跨跳变的段会按真实内容收短")

    def _on_clock_error(self, path: str, message: str) -> None:
        self._rescan_inflight.pop(path, None)
        self._refresh_scan_buttons()
        if path != self.cur_path:
            return
        self.lbl_clock.setText(
            f"<span style='color:#ff8a80'>读取画面时间失败：{html.escape(message)}</span>")
        self.lbl_jumps.setText("画面时钟跳变：读取失败，未能检测")

    # ------------------------------------------------------------ 素材完整性
    def scan_defects(self, scope: str = "cur") -> None:
        """「重查码流」：强制重测码流完整性（cur=当前条 / all=整个队列）。"""
        if not allow_run("scan_defects"):
            return
        if scope == "cur" and (not self.cur_path or self.cur_info is None):
            QMessageBox.information(self, "提示", "先在左侧队列里选一个视频。")
            return
        paths = self._rescan_targets(scope)
        if not paths:
            QMessageBox.information(self, "提示", "队列里没有视频。")
            return
        if scope == "cur":
            age = self._recently_rescanned(self.cur_path)
            if age is not None:
                btn = QMessageBox.question(
                    self, "刚查过",
                    f"{age:.0f} 秒前刚重查过「{os.path.basename(self.cur_path)}」"
                    "且文件未变化，结果不会不同。\n仍要重查吗？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)
                if btn != QMessageBox.StandardButton.Yes:
                    return
        self._start_batch(paths, "defects")

    def _load_defects(self, path: str, force: bool = False) -> None:
        if not allow_run("load_defects"):
            return
        if not force:
            cached = self._defect_cache.get(path)
            if cached is not None:
                self._apply_defects(path, cached)
                return
        if path in self._rescan_inflight:
            self.lbl_defects.setText("码流检测正在后台扫描这一条…")
            return
        info = (self.cache.get(path) or {}).get("info") or self.cur_info
        fast = os.path.splitext(path)[1].lower() in {".mp4", ".mov", ".m4v"}
        self.lbl_defects.setText(
            "正在读 MP4 索引检测丢帧（通常不到 1 秒）…" if fast else
            "正在通读码流检测丢帧（非 MP4，几 GB 的片子要几十秒）…")
        # 帧率未知时传 0，免得拿 25 去比 30 得出「探测值 25.00fps」这种误导提示
        task = _DefectTask(path, info.duration if info else 0.0,
                           info.fps_float if info else 0.0)
        task.signals.done.connect(self._on_defect_done)
        task.signals.error.connect(self._on_defect_error)
        self._rescan_inflight[path] = "defects"
        self._refresh_scan_buttons()
        self._scan_pool.start(task)

    def _on_defect_done(self, path: str, report) -> None:
        self._rescan_inflight.pop(path, None)
        self._refresh_scan_buttons()
        if path != self.cur_path:
            return
        self._defect_cache[path] = report
        self._apply_defects(path, report)

    def _on_defect_error(self, path: str, message: str) -> None:
        self._rescan_inflight.pop(path, None)
        self._refresh_scan_buttons()
        if path != self.cur_path:
            return
        self.lbl_defects.setText(
            f"<span style='color:#ff8a80'>码流检测失败：{html.escape(message)}</span>")
        self.log("error", f"码流检测失败：{message}")

    @staticmethod
    def _defect_head(count: int, worst, report) -> str:
        """一行摘要：只有一处时直说这一处，多处时报总数 + 最严重的那处。"""
        where = format_tc_short(worst.pts)
        if count == 1:
            if worst.kind == "dup":
                body = f"1 处时间戳重复：{where}（该帧时长为 0）"
            elif worst.kind == "sparse":
                body = f"1 段帧率骤降：{where} 起 {worst.span:.1f} 秒内共缺 {worst.missing} 帧"
            else:
                body = f"1 处丢帧：{where} 起缺 {worst.missing} 帧"
                if worst.span > 0:
                    body += f"（约 {worst.span:.1f} 秒没有画面）"
            return f"<span style='color:#d9a3ff'>{body}</span>"
        head = (f"{count} 处异常，共缺 {report.missing} 帧" if report.missing > 0
                else f"{count} 处时间戳异常")
        return (f"<span style='color:#d9a3ff'>{head}</span>："
                f"最严重 {where} 缺 {worst.missing} 帧")

    def _apply_defects(self, path: str, report) -> None:
        """丢帧事件画到时间轴 + 一行摘要 + 明细写日志（同一处只记一次）。"""
        data = self._track_data.setdefault(path, {})
        data["defects"] = [d.to_dict() for d in report.defects]
        data["done"] = True
        self.timeline.set_defects([d.to_dict() for d in report.defects])
        self._sync_tracks()

        if report.frames <= 0:
            self.lbl_defects.setText(
                f"<span style='color:#ff8a80'>码流检测："
                f"{html.escape(report.message)}</span>")
            return

        if not report.defects:
            self.lbl_defects.setText(
                f"<span style='color:#7bdc8a'>码流完整</span>　"
                f"{report.frames} 帧 / {report.fps:.2f}fps，未发现丢帧"
                f"　<span style='color:#6b737b'>{_elapsed_text(report.elapsed)}</span>")
            key = (path, 0.0, 0)
            if key not in self._logged_defects:
                self._logged_defects.add(key)
                self.log("ok", f"码流检测：{report.message}"
                               f"（{_elapsed_text(report.elapsed)}）")
            return

        worst = max(report.defects, key=lambda d: d.missing)
        self.lbl_defects.setText(
            self._defect_head(len(report.defects), worst, report))
        self.log("warn", f"码流检测：{report.message}"
                         f"（{_elapsed_text(report.elapsed)}）")

        shown = 0
        for d in sorted(report.defects, key=lambda d: -d.missing):
            key = (path, round(d.pts, 1), d.missing)
            if key in self._logged_defects:
                continue
            self._logged_defects.add(key)
            if shown >= 30:          # 只是记账，不再刷屏
                continue
            shown += 1
            self.log("warn", describe_defect(d, report.fps))
        if len(report.defects) > shown:
            self.log("warn", f"　└ 其余 {len(report.defects) - shown} 处略"
                             f"（都已在时间轴上标出）")
        if report.truncated:
            self.log("warn", f"　└ 异常点过多，只保留了最严重的 {len(report.defects)} 处")

    # ------------------------------------------------------------ 规划预览
    def _mark_range_text(self) -> str:
        """当前首尾标记 → 「起-止」文本；画面时间按整秒（与落地口径一致）。"""
        if self.mark_in is None or self.mark_out is None:
            return ""
        if self.mark_out <= self.mark_in:
            return ""
        if self.clock_mode() and self.cur_clock is not None and self.cur_clock.ok:
            def _tod(pts: float) -> int:
                ep = self.cur_clock.osd_epoch_at(pts)
                return int(round(ep - self._day_base(ep))) % 86400
            return f"{format_clock(_tod(self.mark_in))}-{format_clock(_tod(self.mark_out))}"
        return f"{format_tc_short(self.mark_in)}-{format_tc_short(self.mark_out)}"

    def _plan_ranges_text(self) -> str:
        """切段口径：任务列表里排的全部时间段（轨道段块与任务栏一一对应）。

        以前这里优先返回「正在标的那一段」，于是轨道上永远只剩最后标的一段，
        任务栏里排了好几条却只看到一个段块，两边对不上。
        """
        return "\n".join(j.get("ranges", "") for j in self._jobs if j.get("ranges"))

    def replan(self) -> None:
        """重算切段预览；算完把段块同步到四条轨道（四路切的是同一段时间）。"""
        self._replan()
        self._sync_tracks()
        self._resync_selection()

    def _replan(self) -> None:
        if not allow_run("replan"):
            return
        info = self.cur_info
        if info is None:
            if self.cur_segments or self._seg_owner:
                self.cur_segments = []
                self._seg_owner = []
                self.timeline.set_segments([])
            self.lbl_plan.setText("在预览区标一段起止，点「设为终点」即加入任务")
            return
        fps = info.fps_float
        anchor = self.cur_clock
        if anchor is None:
            self.cur_segments = []
            self._seg_owner = []
            self.timeline.set_segments([])
            self.lbl_plan.setText("正在读取画面内置时间…")
            return
        if not anchor.ok:
            self.cur_segments = []
            self._seg_owner = []
            self.timeline.set_segments([])
            self.lbl_plan.setText(
                "<span style='color:#ff8a80'>未读到画面时间水印，无法按画面时间切分</span>")
            return
        try:
            ranges_osd = parse_clock_ranges(self._plan_ranges_text())
        except ValueError as exc:
            self.cur_segments = []
            self._seg_owner = []
            self.timeline.set_segments([])
            self.lbl_plan.setText(f"<span style='color:#ff8a80'>{html.escape(str(exc))}</span>")
            return
        if not ranges_osd:
            self.cur_segments = []
            self._seg_owner = []
            self.timeline.set_segments([])
            n = len(self._jobs)
            self.lbl_plan.setText(
                "<span style='color:#ffb020'>用「设为起点」「设为终点」标一段，点完终点就排进任务列表"
                + (f"（已排 {n} 条）" if n else "") + "</span>")
            return
        # 输入时间四舍五入到最近整秒，段长按帧数固定（四个镜头帧数一致）
        ranges, clock_notes, day0, clock_pairs = clock_ranges_to_pts(
            ranges_osd, anchor, info.duration, fps)
        if not ranges:
            self.cur_segments = []
            self._seg_owner = []
            self.timeline.set_segments([])
            self.lbl_plan.setText(
                "<span style='color:#ff8a80'>时间段全部落在视频画面时间范围之外（"
                f"{anchor.osd_text_at(0)} ~ {anchor.osd_text_at(info.duration)}）</span>")
            return
        segs, stats = plan_ranges(ranges, self.cur_keys, info.duration, fps, "floor", "encode")
        if len(clock_pairs) == len(segs):
            segs = [replace(seg, ts_offset=pair[0])
                    for seg, pair in zip(segs, clock_pairs)]
            self._cur_clock_pairs = clock_pairs
        else:
            segs = [replace(seg, ts_offset=round(anchor.osd_epoch_at(seg.start) - day0))
                    for seg in segs]
            self._cur_clock_pairs = []
        self.cur_segments = segs
        self._seg_owner = self._owners_for(ranges, segs)
        self.timeline.set_segments(segs)
        total = sum(seg.dur for seg in segs)
        parts = [f"<b>{len(segs)}</b> 段｜按画面时间切｜总时长 <b>{total:.3f}s</b>｜精确重编码（严格等长）"]
        if segs:
            if self._cur_clock_pairs:
                parts.append("首段画面时间 <b>"
                             + clock_stamp(day0, self._cur_clock_pairs[0][0]) + "</b>")
            else:
                parts.append("首段画面时间 <b>" + anchor.osd_text_at(segs[0].start) + "</b>")
        counts = sorted({seg.frames for seg in segs})
        if counts:
            # 只显示一个数字就说明每段帧数完全一致（四个镜头也是同一套数）
            parts.append("段帧数 <b>" + "、".join(str(c) for c in counts) + "</b>")
        if clock_notes:
            calib = [n for n in clock_notes if "校准" in n]
            rest = [n for n in clock_notes if "校准" not in n]
            if calib:
                parts.append("<span style='color:#8ab4f8'>" + "；".join(calib) + "</span>")
            if rest:
                parts.append("<span style='color:#ffb020'>" + "；".join(rest) + "</span>")
        self.lbl_plan.setText("<br>".join(parts))

    def seek_preview(self, seconds: float) -> None:
        if not allow_run("seek_preview"):
            return
        self.timeline.set_playhead(seconds, follow=True)   # 主动定位才接管视野
        if self.cur_path:
            self.vplayer.seek(seconds)
        self._update_now_label(seconds, force=True)

    def timeline_follow(self, seconds: float) -> None:
        """播放时让时间轴播放头跟着走。"""
        self.timeline.set_playhead(seconds)
        self._update_now_label(seconds)

    # ------------------------------------------------------------ 状态栏时间
    def _now_text(self, seconds: float) -> str:
        """「视频 00:18:14.4｜画面 18:21:32」：不用把鼠标移到轨道上也知道现在在哪。"""
        total = max(0.0, float(seconds))
        whole = int(total)
        tenth = min(9, int(round((total - whole) * 10)))
        h, rem = divmod(whole, 3600)
        m, s = divmod(rem, 60)
        text = f"视频 {h:02d}:{m:02d}:{s:02d}.{tenth}"
        clock = self.cur_clock
        if clock is not None and getattr(clock, "ok", False):
            try:
                text += f"｜画面 {clock.osd_text_at(total, with_date=False)}"
            except Exception:  # noqa: BLE001
                pass
        return text

    def _update_now_label(self, seconds: float, force: bool = False) -> None:
        """状态栏时间：播放时 100ms 刷一次就够（positionChanged 每秒几十条）。"""
        if not hasattr(self, "lbl_now"):
            return
        now = time.monotonic() * 1000.0
        if not force and now - self._now_ms < 100.0:
            return
        self._now_ms = now
        self.lbl_now.setText(self._now_text(seconds))

    # ------------------------------------------------------------ 日志导出
    def _log_menu(self, pos) -> None:
        menu = QMenu(self)
        a_copy = menu.addAction("复制全部日志")
        a_save = menu.addAction("日志另存为…")
        chosen = menu.exec(self.log_view.viewport().mapToGlobal(pos))
        if chosen is a_copy:
            QApplication.clipboard().setText(self.log_view.toPlainText())
            self.status_label.setText("日志已复制")
        elif chosen is a_save:
            default = os.path.join(
                os.path.expanduser("~"), f"哨兵日志_{time.strftime('%Y%m%d_%H%M')}.txt")
            path, _ = QFileDialog.getSaveFileName(self, "保存日志", default, "文本文件 (*.txt)")
            if not path:
                return
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(self.log_view.toPlainText())
            except OSError as exc:
                QMessageBox.warning(self, "保存失败", str(exc))
                return
            self.log("info", f"日志已保存：{path}")

    # ------------------------------------------------------------ 分栏记忆
    def _splitter_state(self) -> str:
        try:
            return json.dumps({"body": self.split_body.sizes(), "left": self.split_left.sizes(),
                               "right": self.split_right.sizes(),
                               "right_inner": self.split_right_inner.sizes()})
        except Exception:  # noqa: BLE001
            return ""

    def _restore_splitters(self, text: str) -> None:
        try:
            data = json.loads(text or "{}")
        except Exception:  # noqa: BLE001
            return
        for name, sp in (("body", getattr(self, "split_body", None)),
                         ("left", getattr(self, "split_left", None)),
                         ("right", getattr(self, "split_right", None)),
                         ("right_inner", getattr(self, "split_right_inner", None))):
            sizes = data.get(name) if isinstance(data, dict) else None
            if sp is None or not isinstance(sizes, list):
                continue
            if len(sizes) != len(sp.sizes()):
                continue
            try:
                sp.setSizes([max(1, int(x)) for x in sizes])
            except (TypeError, ValueError):
                continue

    # ------------------------------------------------------------ 轨道滚动条
    def _sync_hscroll(self) -> None:
        """轨道视窗变了（缩放/平移/换片）：同步下方滚动条的位置与滑块长度。"""
        tl = self.timeline
        start, span = tl._view()
        dur = tl.duration
        if dur <= 0 or not tl.zoomed():
            if not self.hscroll.isHidden():
                self.hscroll.hide()
            return
        self.hscroll.blockSignals(True)
        total_ms = int(dur * 1000)
        span_ms = max(1, int(span * 1000))
        self.hscroll.setRange(0, max(0, total_ms - span_ms))
        self.hscroll.setPageStep(span_ms)
        self.hscroll.setSingleStep(max(1, span_ms // 10))
        self.hscroll.setValue(int(start * 1000))
        if self.hscroll.isHidden():
            self.hscroll.show()
        self.hscroll.blockSignals(False)

    def _on_hscroll(self, value: int) -> None:
        """拖底部滚动条：轨道视野跟着挪（毫秒 → 秒）。"""
        self.timeline.set_view_start(value / 1000.0)

    def _hint_quality(self, path: str, info) -> None:
        """高分辨率素材 + 原画：提一句可以降预览画质（只影响预览，不影响产物）。"""
        if info is None or self.vplayer.quality_height() != 0:
            return
        if not getattr(info, "height", 0) or info.height < 1440:
            return
        key = os.path.normcase(os.path.abspath(path))
        if key in self._quality_hinted:
            return
        self._quality_hinted.add(key)
        self.log("info", f"{info.width}×{info.height} 原画预览：拖动或倍速卡顿时，"
                          "把播放器上的「画质」调到 720p（只影响预览，切段/抽帧仍用原片）")

    def _on_backend_failed(self, message: str) -> None:
        self.log("warn", f"{message}（切分与抽帧在后台进行，不受影响）")

    # ------------------------------------------------------------ 预览画质
    def _build_preview_proxy(self, path: str, height: int) -> None:
        """播放器要一份低画质代理：后台转，转好再无缝切过去。"""
        height = int(height or 0)
        if height <= 0 or not path:
            return
        if proxy_ready(path, height):
            return
        key = (os.path.normcase(os.path.abspath(path)), height)
        if key in self._proxy_building:
            return
        self._proxy_building.add(key)
        self.log("info", f"预览画质 {height}p：后台转码一次（切段、抽帧仍用原片）…")
        task = _ProxyTask(path, height)
        task.signals.done.connect(self._on_proxy_done)
        task.signals.error.connect(
            lambda p, msg, h=height: self._on_proxy_failed(p, h, msg))
        QThreadPool.globalInstance().start(task)

    def _on_proxy_done(self, src: str, payload: object) -> None:
        data = payload or {}
        height = int(data.get("height") or 0)
        self._proxy_building.discard((os.path.normcase(os.path.abspath(src)), height))
        out = data.get("proxy") or ""
        if not out:
            return
        same = (self.cur_path
                and os.path.normcase(os.path.abspath(self.cur_path))
                == os.path.normcase(os.path.abspath(src)))
        if not same or self.vplayer.quality_height() != height:
            return                     # 人已经换片子或换档位了，这份代理留着下次用
        info = self.cur_info
        pos = self.vplayer.current_seconds() or self.timeline.playhead
        playing = self.vplayer.is_playing()
        self.vplayer.open(src, info.fps_float if info else 25.0,
                          info.rotation if info else 0, start=pos,
                          src_height=info.height if info else 0)
        if playing:
            self.vplayer.play()
        self.log("ok", f"已切到 {height}p 预览代理（原片不动，切段/抽帧/画面时间仍读原片）")

    def _on_proxy_failed(self, src: str, height: int, message: str) -> None:
        self._proxy_building.discard((os.path.normcase(os.path.abspath(src)), height))
        self.log("warn", f"{height}p 预览代理转码失败，继续用原画播放：{message}")

    def _on_preview_quality(self, height: int) -> None:
        """换了预览画质：记住设置，当前片子按新档位重新打开（保持进度）。"""
        self.settings.preview_quality = int(height or 0)
        if not self.cur_path or self.cur_info is None:
            return
        pos = self.vplayer.current_seconds() or self.timeline.playhead
        playing = self.vplayer.is_playing()
        self.vplayer.open(self.cur_path, self.cur_info.fps_float, self.cur_info.rotation,
                          start=pos, src_height=self.cur_info.height)
        if playing:
            self.vplayer.play()
        self.log("info", f"预览画质：{self.vplayer.cmb_quality.currentText()}")

    # ------------------------------------------------------------ 标记首尾
    @staticmethod
    def _day_base(epoch: float) -> float:
        """某个时刻所在「本地零点」的 epoch。

        画面时间是本地时间，不能直接拿 epoch % 86400 取时分秒（那是 UTC）。
        """
        d = _dt.datetime.fromtimestamp(epoch)
        return _dt.datetime.combine(d.date(), _dt.time()).timestamp()

    def _mark_text(self, seconds: float) -> str:
        """标记显示文本：按画面时间切分时显示画面上烧录的时间。"""
        if self.clock_mode() and self.cur_clock is not None and self.cur_clock.ok:
            return self.cur_clock.osd_text_at(seconds, with_date=False)
        return format_tc_short(seconds)

    def _sync_marks(self) -> None:
        """把首尾同步到时间轴与播放进度条上的标记。"""
        self.timeline.set_marks(self.mark_in, self.mark_out)
        self.vplayer.slider.set_marks(self.mark_in, self.mark_out)
        self._schedule_session_save()

    def set_mark(self, which: str) -> None:
        """把播放器当前画面设为起点/终点；终点设好即自动加入时间段。"""
        if not allow_run("mark_point"):
            return
        if not self.cur_path or self.cur_info is None:
            QMessageBox.information(self, "提示", "先在左侧队列里选一个视频。")
            return
        seconds = self.vplayer.current_seconds()
        self._snapshot()
        if which == "in":
            if self.mark_out is not None and seconds >= self.mark_out - 1e-3:
                self.mark_out = None
                self.ed_mark_out.clear()
            self.mark_in = seconds
            self.ed_mark_in.setText(self._mark_text(seconds))
            self.lbl_mark.setText(f"起点 {self._mark_text(seconds)}，再点「设为终点」"
                                  if self.mark_out is None else
                                  f"起点改为 {self._mark_text(seconds)}")
        else:
            if self.mark_in is None:
                QMessageBox.information(
                    self, "还没有起点", "先点「设为起点」，或者拖动时间轴上的「起」标记。")
                return
            if seconds <= self.mark_in + 1e-3:
                QMessageBox.warning(self, "终点有误", "终点要在起点之后。")
                return
            self.mark_out = seconds
            self.ed_mark_out.setText(self._mark_text(seconds))
        self._sync_marks()
        if which == "out":
            before = len(self._jobs)
            self.commit_mark_range(snapshot=False)
            if len(self._jobs) > before:      # 真排进去了才接着标下一段
                self._chain_next()

    def _chain_next(self) -> None:
        """排完一段就接着标下一段：播放头跳到终点，起点接到终点，终点留空。

        连标 11 段时不用反复把播放器拖回去；标错了 Ctrl+Z 一步退回。
        """
        if self.mark_out is None:
            return
        end = self.mark_out
        self.seek_preview(end)
        self.mark_in, self.mark_out = end, None
        self.ed_mark_in.setText(self._mark_text(end))
        self.ed_mark_out.clear()
        self._sync_marks()
        self.lbl_mark.setText(
            f"已排 {len(self._jobs)} 条｜起点接到 {self._mark_text(end)}，接着标终点")

    def on_mark_moved(self, which: str, seconds: float) -> None:
        """在时间轴上拖动「起」/「止」标记。"""
        if which == "in":
            self.mark_in = seconds
        else:
            self.mark_out = seconds
        self.ed_mark_in.setText(
            self._mark_text(self.mark_in) if self.mark_in is not None else "")
        self.ed_mark_out.setText(
            self._mark_text(self.mark_out) if self.mark_out is not None else "")
        self.vplayer.slider.set_marks(self.mark_in, self.mark_out)

    def on_mark_released(self, which: str, seconds: float) -> None:
        self.on_mark_moved(which, seconds)
        if (self.mark_in is not None and self.mark_out is not None
                and self.mark_out - self.mark_in >= 1.0):
            self.commit_mark_range()
        else:
            self.lbl_mark.setText("区间不足 1 秒，未加入时间段")

    def apply_typed_mark(self, which: str) -> None:
        """回车提交手输时间（保留原来的 5.10 / 18:03:30 等写法）。"""
        widget = self.ed_mark_in if which == "in" else self.ed_mark_out
        seconds = self._parse_mark_text(widget.text())
        if seconds is None:
            old = self.mark_in if which == "in" else self.mark_out
            widget.setText(self._mark_text(old) if old is not None else "")
            return
        self._snapshot()
        if which == "in":
            # 新起点越过旧终点时顺手清掉终点，和「设为起点」按钮一个行为
            if self.mark_out is not None and seconds >= self.mark_out - 1e-3:
                self.mark_out = None
                self.ed_mark_out.clear()
            self.mark_in = seconds
        else:
            self.mark_out = seconds
        self._sync_marks()
        if self.mark_in is not None and self.mark_out is not None:
            if self.mark_out <= self.mark_in:
                QMessageBox.warning(self, "时间段有误", "终点必须大于起点。")
                return
            self.commit_mark_range(snapshot=False)

    def _parse_mark_text(self, text: str) -> float | None:
        text = (text or "").strip()
        if not text:
            return None
        try:
            if self.clock_mode():
                tod = parse_clock_value(text, dash=True)[0]
                if self.cur_clock is None or not self.cur_clock.ok:
                    raise ValueError("这个视频的画面时间还没读出来")
                first = self.cur_clock.osd_epoch_at(0.0)
                target = self._day_base(first) + tod
                if target < first - 43200:      # 视频跨零点
                    target += 86400.0
                return self.cur_clock.pts_of_epoch(target)
            return parse_mmss(text)
        except ValueError as exc:
            hint = ("支持 18:03:30 / 18：03：30 / 18.03.30 / 18-03-30 / 180330 / "
                    "18时03分30秒 / 18:03（按时:分）/ 2026-11-08 18:03:30") \
                if self.clock_mode() else \
                   "支持：5.10 / 5-10 / 5:10 / 00:05:10 / 5分10秒 / 90秒，纯数字按秒（如 310）。"
            QMessageBox.warning(self, "时间格式有误", f"{exc}\n\n{hint}")
            return None

    def clear_marks(self) -> None:
        self.mark_in = None
        self.mark_out = None
        self.ed_mark_in.clear()
        self.ed_mark_out.clear()
        self.lbl_mark.clear()
        self._sync_marks()

    def commit_mark_range(self, snapshot: bool = True) -> None:
        """把当前首尾直接排进任务列表（画面时间吸附到整秒，四镜头才切出同样帧数）。"""
        if not allow_run("mark_range"):
            return
        if self.mark_in is None or self.mark_out is None:
            return
        if self.mark_out <= self.mark_in:
            QMessageBox.warning(self, "时间段有误", "终点必须大于起点。")
            return
        if self.clock_mode():
            if self.cur_clock is None or not self.cur_clock.ok:
                QMessageBox.warning(
                    self, "还没有画面时间",
                    "这个视频的画面时间还没读出来，等状态栏显示画面时间后再标记。")
                return
            first = self.cur_clock.osd_epoch_at(0.0)
            base = self._day_base(first)
            ei = self.cur_clock.osd_epoch_at(self.mark_in)
            eo = self.cur_clock.osd_epoch_at(self.mark_out)
            start = round(ei - self._day_base(ei)) % 86400
            end = round(eo - self._day_base(eo)) % 86400
            if end <= start:
                QMessageBox.information(
                    self, "这一段跨了零点",
                    "时间段是「当天时:分:秒」口径，跨零点请分两次各标一段。")
                return
            # 标记也吸附到整秒，进度条上看得到实际会切的位置
            d_in = int((ei - base) // 86400)
            d_out = int((eo - base) // 86400)
            self.mark_in = self.cur_clock.pts_of_epoch(base + d_in * 86400 + start)
            self.mark_out = self.cur_clock.pts_of_epoch(base + d_out * 86400 + end)
            self.ed_mark_in.setText(format_clock(start))
            self.ed_mark_out.setText(format_clock(end))
            line = f"{format_clock(start)}-{format_clock(end)}"
        else:
            start, end = self.mark_in, self.mark_out
            if self.cur_info is not None and end > self.cur_info.duration + 0.05:
                self.log("warn", f"终点 {format_tc_short(end)} 超出视频时长 "
                                 f"{format_tc_short(self.cur_info.duration)}，超出部分会被截断")
            line = f"{format_tc_short(start)}-{format_tc_short(end)}"
        self._sync_marks()
        self._push_job(line, snapshot=snapshot)
        self._schedule_replan()

    # ------------------------------------------------------------ 撤销
    def _snapshot(self) -> None:
        """记下当前首尾标记与任务列表，供「撤销」整步回退。"""
        self._history.append({
            "in": self.mark_in,
            "out": self.mark_out,
            "jobs": [dict(j) for j in self._jobs],
        })
        if len(self._history) > 60:
            self._history.pop(0)

    def _restore(self, snap: dict) -> None:
        self.mark_in = snap["in"]
        self.mark_out = snap["out"]
        self.ed_mark_in.setText(
            self._mark_text(self.mark_in) if self.mark_in is not None else "")
        self.ed_mark_out.setText(
            self._mark_text(self.mark_out) if self.mark_out is not None else "")
        self._jobs = [dict(j) for j in snap["jobs"]]
        self._sync_jobs()
        self._sync_marks()

    # ------------------------------------------------------------ 任务列表
    def _job_no(self, job: dict, fallback: int = 1) -> int:
        """取任务编号；旧配置里可能是字符串或缺失，一律兜成整数。"""
        try:
            return int(job.get("no") or fallback)
        except (TypeError, ValueError):
            return fallback

    def _next_job_no(self) -> int:
        """下一个任务编号：取现有最大号 +1。

        删了中间一条也不重排——编号是给 Excel 配对用的，重排会让填好的表错位。
        """
        return max((self._job_no(j, 0) for j in self._jobs), default=0) + 1

    def _push_job(self, text: str, master: str | None = None, snapshot: bool = True) -> bool:
        """把一段「起-止」排进任务列表；同一段 + 同一主镜头不重复加。"""
        if not allow_run("add_job"):
            return False
        text = (text or "").strip()
        try:
            pairs = parse_clock_ranges(text)
        except ValueError as exc:
            QMessageBox.warning(self, "时间段有误", str(exc))
            return False
        if not pairs:
            return False
        master = (self.cmb_master.currentData() or "") if master is None else master
        if any(j.get("ranges") == text and (j.get("master") or "") == master
               for j in self._jobs):
            self.lbl_mark.setText(f"{text} 已在任务列表里（换个终点或换主镜头会另排一条）")
            return False
        head = f"{format_clock(round(pairs[0][0]))} → {format_clock(round(pairs[0][1]))}"
        label = head + (f" 等 {len(pairs)} 段" if len(pairs) > 1 else "")
        if snapshot:
            self._snapshot()
        no = self._next_job_no()
        self._jobs.append({"ranges": text, "master": master, "no": no, "name": "",
                           "label": label, "count": len(pairs)})
        self._sync_jobs()                     # 表格 + 轨道段块一起更新，别只更新一半
        self._select_job(len(self._jobs) - 1)
        self.tbl_jobs.scrollToBottom()
        who = camera_tag(master) if master else "自动（各镜头各读自己的画面时间）"
        self.log("info", f"已排任务 {len(self._jobs)}：{text}｜编号 {no:02d}｜主镜头 {who}")
        return True

    def _restore_jobs_from_text(self, text: str, nos: list | None = None,
                                names: list | None = None) -> None:
        """上次保存的时间段 → 任务列表（主镜头一律按「自动」）。"""
        self._jobs = []
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        nos = list(nos or [])
        names = list(names or [])
        for i, line in enumerate(lines):
            try:
                pairs = parse_clock_ranges(line)
            except ValueError:
                continue
            if not pairs:
                continue
            head = f"{format_clock(round(pairs[0][0]))} → {format_clock(round(pairs[0][1]))}"
            no = int(nos[i]) if i < len(nos) and str(nos[i]).isdigit() else i + 1
            self._jobs.append({
                "ranges": line, "master": "", "no": no,
                "name": (names[i] if i < len(names) else "") or "",
                "label": head + (f" 等 {len(pairs)} 段" if len(pairs) > 1 else ""),
                "count": len(pairs)})
        self._refresh_jobs()

    def del_job(self) -> None:
        rows = sorted({i.row() for i in self.tbl_jobs.selectedIndexes()}, reverse=True)
        if not rows:
            QMessageBox.information(self, "提示", "先在任务列表里选一行（可按住 Ctrl 多选）。")
            return
        self._snapshot()
        for r in rows:
            if 0 <= r < len(self._jobs):
                self._jobs.pop(r)
        self._sync_jobs()                     # 删完立刻重算段块，轨道上不留已删任务的残影
        self._select_job(min(rows[-1], len(self._jobs) - 1) if self._jobs else None)
        self.log("info", f"已删除 {len(rows)} 条任务，剩 {len(self._jobs)} 条")

    def clear_jobs(self) -> None:
        if not self._jobs:
            self._clear_track_selection()
            return
        self._snapshot()
        self._jobs.clear()
        self._sync_jobs()                       # 立刻把轨道上的段块也清掉，别留残影
        self._clear_track_selection()
        self.log("info", "已清空任务列表")

    # ------------------------------------------------------ 任务表：改时间 / 批量主镜头 / 复制行
    def edit_job_ranges(self, row: int) -> None:
        """双击「时间段」列：直接改内置时间，校验通过后重排轨道段块。"""
        if not (0 <= row < len(self._jobs)):
            return
        job = self._jobs[row]
        raw = job.get("ranges") or ""
        text, ok = QInputDialog.getText(
            self, f"改第 {row + 1} 条的时间段",
            "内置时间（起-止），多段用逗号或换行隔开：\n"
            "例：18:03:30-18:03:40 或 18:03:30-18:03:40,18:04:00-18:04:10",
            text=raw)
        if not ok:
            return
        text = " ".join((text or "").replace("→", "-").replace("—", "-").split())
        if not text or text == raw.strip():
            return
        try:
            pairs = parse_clock_ranges(text)
        except ValueError as exc:
            QMessageBox.warning(self, "时间段有误", str(exc))
            return
        if not pairs:
            QMessageBox.warning(self, "时间段有误", "没读到有效的时间段。")
            return
        self._snapshot()
        job["ranges"] = text
        job["label"] = self._range_label(text, True)
        job["count"] = len(pairs)
        self._sync_jobs()
        self.log("info", f"任务 {self._job_no(job, row + 1):02d} 时间段改为 {job['label']}")

    def _jobs_context_menu(self, pos) -> None:
        """任务表右键：把主镜头换掉、复制一行、删除选中。

        这里刻意没有「改名」项：名称只有「从拍摄表取名」一个来源，避免出现第二条命名途径。
        """
        rows = sorted({i.row() for i in self.tbl_jobs.selectedIndexes()})
        if not rows:
            return
        menu = QMenu(self)
        sub = menu.addMenu(f"选中 {len(rows)} 条：主镜头设为")
        cams = [p for p in self.files]
        seen: set[str] = set()
        for p in cams:
            tag = camera_tag(p)
            if tag in seen:
                continue
            seen.add(tag)
            act = sub.addAction(f"{tag}（{os.path.basename(p)}）")
            act.setData(p)
        act_auto = sub.addAction("自动（各镜头各读自己的画面时间）")
        act_auto.setData("")
        menu.addSeparator()
        act_copy = menu.addAction("复制选中行")
        act_del = menu.addAction("删除选中行")
        chosen = menu.exec(self.tbl_jobs.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is act_del:
            self.del_job()
            return
        if chosen is act_copy:
            self.duplicate_jobs(rows)
            return
        if chosen in sub.actions():
            self.set_jobs_master(rows, chosen.data() or "")

    def set_jobs_master(self, rows: list[int], master: str) -> None:
        """把选中几条任务的主镜头一次性设成同一路。"""
        n = 0
        self._snapshot()
        for r in rows:
            if 0 <= r < len(self._jobs):
                self._jobs[r]["master"] = master
                n += 1
        self._sync_jobs()
        who = camera_tag(master) if master else "自动"
        self.log("info", f"{n} 条任务的主镜头设为 {who}")

    def duplicate_jobs(self, rows: list[int]) -> None:
        """复制选中的任务（时间段一样、主镜头另设，排完一条再复制一份很省事）。

        名称不跟着复制：否则点一下「复制选中行」就等于给新任务命了名，会绕过
        「单次命名 / 复制已有名称」这两个受控入口，还会跟原任务撞同一个输出文件夹。
        复制出来的任务名称留空（输出按时间段命名），需要时再单独命名。
        """
        add = []
        dropped = 0
        for r in rows:
            if 0 <= r < len(self._jobs):
                j = dict(self._jobs[r])
                j["no"] = self._next_job_no()
                if (j.get("name") or "").strip():
                    j["name"] = ""
                    dropped += 1
                add.append(j)
        if not add:
            return
        self._snapshot()
        self._jobs.extend(add)
        self._sync_jobs()
        self._select_job(len(self._jobs) - 1)
        self.log("info", f"已复制 {len(add)} 条任务，共 {len(self._jobs)} 条")
        if dropped:
            self.log("info", f"复制过来的任务已清空名称（{dropped} 条）："
                             "名称只走单次命名/复制已有名称，避免和原任务撞同一个输出文件夹")

    def _clear_track_selection(self) -> None:
        """轨道上的段块选中态、任务表选中行一起清掉。"""
        self.tbl_jobs.clearSelection()
        self.timeline.set_selected_segment(None)
        self.timeline.reset_zoom()

    def reset_jobs(self) -> None:
        """重置：任务列表、轨道上的段块、首尾标记、选中态一起清空。"""
        n = len(self._jobs)
        self._snapshot()
        self._jobs.clear()
        self.clear_marks()
        self._sync_jobs()                    # 表格与四条轨道一起清，不等重算
        self._clear_track_selection()
        self.lbl_mark.setText("已重置：轨道段块、任务列表与首尾标记都已清空")
        self.lbl_plan.setText("在预览区标一段起止，点「设为终点」即加入任务")
        self.status_label.setText("空闲")
        self.log("info", f"已重置（清掉 {n} 条任务、轨道段块与首尾标记）")

    def undo_job(self) -> None:
        """撤销上一步：首尾标记与任务列表一起回到操作前。"""
        if not self._history:
            self.lbl_mark.setText("没有可撤销的操作")
            self.status_label.setText(f"已排 {len(self._jobs)} 条任务" if self._jobs else "空闲")
            return
        self._restore(self._history.pop())
        mark = "无标记"
        if self.mark_in is not None and self.mark_out is not None:
            mark = f"{self._mark_text(self.mark_in)}~{self._mark_text(self.mark_out)}"
        elif self.mark_in is not None:
            mark = f"起点 {self._mark_text(self.mark_in)}"
        self.lbl_mark.setText(
            f"已撤销一步：标记 {mark}｜任务 {len(self._jobs)} 条")
        self.status_label.setText(f"已排 {len(self._jobs)} 条任务" if self._jobs else "空闲")
        self.log("info", f"撤销一步：标记 {mark}，任务剩 {len(self._jobs)} 条")

    def _refresh_jobs(self) -> None:
        self.tbl_jobs.blockSignals(True)          # 重填期间别触发选中联动
        try:
            self.tbl_jobs.setRowCount(len(self._jobs))
            for i, job in enumerate(self._jobs):
                values = [f"{self._job_no(job, i + 1):02d}",
                          job.get("name", ""),
                          job.get("label", ""),
                          camera_tag(job["master"]) if job.get("master") else "自动",
                          str(job.get("count", 1))]
                for j, v in enumerate(values):
                    item = QTableWidgetItem(v)
                    if j == 1:
                        item.setToolTip("名称只能从拍摄表取名：点上方按钮，勾选后按勾选顺序\n"
                                        "对到任务序列号一次性命名（不支持就地编辑/手输）。\n"
                                        "名称就是输出目录名：输出根\\<名称>\\视频|图片|清单\\<镜头>")
                    elif j == 2:
                        item.setToolTip("双击改时间段（带校验，改完轨道段块立刻重排）。\n"
                                        "右键任务表还能批量设主镜头、复制一行。")
                    # 全部列都不允许就地编辑：命名只能走两个受控入口
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if j in (0, 3, 4):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    self.tbl_jobs.setItem(i, j, item)
        finally:
            self.tbl_jobs.blockSignals(False)

    def _on_job_double_clicked(self, item) -> None:
        """双击：时间段列 → 改时间段；名称列只提示入口（名称不在这里改）。"""
        if item is None:
            return
        if item.column() == 1:
            self.lbl_mark.setText("名称只能从拍摄表取名：点上方「从拍摄表取名」按钮，"
                                  "勾选后按勾选顺序对到任务序列号一次性命名")
            self.log("info", "名称不支持就地编辑：请用「从拍摄表取名」（勾选顺序＝任务序列号顺序）")
            return
        if item.column() == 2:
            self.edit_job_ranges(item.row())

    # ------------------------------------------------------------ 任务命名
    # 唯一的命名入口：从拍摄表取名（pick_task_names）。
    # 名称只能在那个弹窗里按勾选顺序批量定下来，程序不提供就地编辑、单条手输、
    # Excel 按编号回填、复制任务行连名带抄等其它途径，保证「名称」只有一个来源。
    def _check_job_name(self, text: str) -> tuple[str, str]:
        """校验并规范化任务名，返回 (名称, 错误说明)。错误说明非空表示不能用。

        名称会原样变成输出目录名（输出根\\<名称>\\…），所以按目录名的规则卡：
        非法字符、结尾的点与空格、长度（与 worker 的 clean_component(name, 40) 同口径）。
        """
        name = (text or "").strip()
        name = " ".join(name.split())              # 内部连续空白压成一个空格
        name = name.rstrip(" .")
        if not name:
            return "", "空名称"
        bad = sorted({ch for ch in name if ch in '\\/:*?"<>|' or ord(ch) < 32})
        if bad:
            shown = " ".join("?" if ord(ch) < 32 else ch for ch in bad)
            return "", f"不能有字符 {shown}"
        if len(name) > JOB_NAME_LIMIT:
            return "", f"超过 {JOB_NAME_LIMIT} 字"
        return name, ""

    def _apply_picked_names(self, rows: list[int], names: list[str], sheet: str) -> int:
        """把勾好的名称按顺序一次性写进 rows（整批只记一次撤销点、只刷一次表格）。"""
        if len(rows) != len(names):
            return 0
        pairs = [(r, n) for r, n in zip(rows, names) if 0 <= r < len(self._jobs)]
        real = [(r, n) for r, n in pairs if (self._jobs[r].get("name") or "") != n]
        if not real:
            self.log("info", "勾选的名称和现在一样，没有改动")
            return 0
        self._snapshot()
        for row, name in real:
            self._jobs[row]["name"] = name
        self._sync_jobs()
        self._resync_selection()
        for row, name in real:
            self.log("info", f"任务 {self._job_no(self._jobs[row], row + 1):02d} ← {name}")
        self.log("ok", f"已按勾选顺序命名 {len(real)} 条任务（来源：{sheet}）")
        self.status_label.setText(f"已命名 {len(real)} 条任务")
        return len(real)

    def pick_task_names(self) -> None:
        """从拍摄表取名：唯一的命名入口。

        流程：选拍摄表 → 弹窗勾选名称 → 确定后一次性批量写入。
        · 勾选顺序 = 分配顺序：第 1 个勾的给序列号最小的任务，第 2 个给下一个，依此类推
        · 目标任务是「选中的行」，没选中就是全部任务（按序列号升序对应）
        · 勾选数量必须与目标任务数一致，否则不能确定（不会只改一半）
        · 名称只能来自这张表，弹窗里不给手输
        """
        if not self._jobs:
            QMessageBox.information(self, "提示", "任务列表是空的，先排任务再取名。")
            return
        rows = sorted({i.row() for i in self.tbl_jobs.selectedIndexes()})
        if rows:
            scope = f"选中的 {len(rows)} 条任务"
        else:
            rows = list(range(len(self._jobs)))
            scope = f"全部 {len(rows)} 条任务"
        root = (self.settings.last_input_dir or self.ed_out.text().strip()
                or output_root())
        path, _ = QFileDialog.getOpenFileName(
            self, "选择拍摄表格", root, "表格 (*.xlsx *.xlsm *.csv)")
        if not path:
            return
        try:
            names, notes = read_task_names(path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "读不了这个表", f"{exc}")
            return
        for note in notes[:6]:
            self.log("info", note)
        if not names:
            QMessageBox.information(self, "没读到任务名", "\n".join(notes) or "")
            return
        # 先过一遍名称规则：不合规/表里重复的直接标灰，不让人勾（省得批量写一半才发现）
        usable: list[str] = []
        rejected: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw in names:
            clean, err = self._check_job_name(raw)
            if err:
                rejected.append((str(raw), err))
                continue
            key = clean.casefold()
            if key in seen:
                rejected.append((clean, "表里重名"))
                continue
            seen.add(key)
            usable.append(clean)
        if rejected:
            for raw, err in rejected[:6]:
                self.log("warn", f"名称「{raw}」跳过：{err}")
        if not usable:
            QMessageBox.information(
                self, "没有可用的名称",
                "表里读到的名称都不能用作文件夹名：\n"
                + "\n".join(f"· {raw}：{err}" for raw, err in rejected[:8]))
            return
        targets = [(self._job_no(self._jobs[r], r + 1),
                    self._jobs[r].get("label") or self._jobs[r].get("ranges") or "")
                   for r in rows]
        dlg = _NamePickDialog(self, usable, targets, os.path.basename(path), scope)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        picked = dlg.picked_names()
        if len(picked) != len(rows):
            return
        self._apply_picked_names(rows, picked, os.path.basename(path))

    # ------------------------------------------------------------ 任务表（Excel）
    def export_task_sheet(self) -> None:
        """导出任务表（存档/核对用）：只读导出，不参与命名回填。"""
        if not self._jobs:
            QMessageBox.information(self, "提示", "任务列表还是空的，先标几段再导出。")
            return
        root = self.ed_out.text().strip() or output_root()
        default = os.path.join(root, f"任务清单_{time.strftime('%Y%m%d_%H%M')}.xlsx")
        path, _ = QFileDialog.getSaveFileName(
            self, "导出任务表", default, "Excel 表格 (*.xlsx);;CSV 表格 (*.csv)")
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += ".xlsx"
        try:
            files = export_tasks(path, self._jobs,
                                 getattr(self, "_last_run_id", "") or "",
                                 camera_tag)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "导出失败", f"{exc}")
            return
        self.log("info", f"任务表已导出：{files[0]}")
        self.log("info", "任务表只作存档核对；名称请在列表里改（双击＝单次命名，右键＝复制已有名称）")
        QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(os.path.abspath(files[0]))))
        self.status_label.setText(f"已导出 {len(self._jobs)} 条任务")

    def start_job(self) -> None:
        """一个按钮跑完整流程：分段 → 抽帧（抽帧可在「抽帧」页关掉）。"""
        if not allow_run("start_job"):
            return
        self._start_task("both")

    def _range_label(self, text: str, clock: bool) -> str:
        """时间段文本 → 显示用标签（内置时间口径）。"""
        try:
            pairs = parse_clock_ranges(text) if clock else parse_ranges(text)
        except ValueError:
            return ""
        if not pairs:
            return ""
        if clock:
            head = f"{format_clock(round(pairs[0][0]))} → {format_clock(round(pairs[0][1]))}"
        else:
            head = f"{format_tc_short(pairs[0][0])} → {format_tc_short(pairs[0][1])}"
        return head + (f" 等 {len(pairs)} 段" if len(pairs) > 1 else "")

    def _start_task(self, task: str) -> None:
        if not self.files:
            QMessageBox.information(self, "提示", "队列为空，请先添加视频。")
            return
        # 每条任务在输出根下各占一个文件夹，处理过的文件也允许再跑（同名目录复用）
        pending = list(self.files)
        s = self.collect_settings()
        clock = True

        jobs = [dict(j) for j in self._jobs]
        if not jobs:
            # 任务列表空但标记还在：按当前标记的这一段跑一条
            text = self._mark_range_text()
            if text:
                jobs = [{"ranges": text, "master": self.cmb_master.currentData() or "",
                         "no": 1, "name": "",
                         "label": self._range_label(text, clock), "count": 0}]
                self.log("info", "任务列表为空，按当前标记的这段时间跑一条任务")
        if not jobs:
            QMessageBox.information(self, "提示", "还没有任务：先在预览区标好起点和终点，"
                                            "点「设为终点」就会排进任务列表。")
            return

        for job in jobs:
            text = job.get("ranges") or ""
            if not text:
                QMessageBox.warning(self, "提示", "任务里的时间段是空的，请先填入时间。")
                return
            try:
                pairs = parse_clock_ranges(text)
            except ValueError as exc:
                QMessageBox.warning(self, "时间段有误",
                                    f"{job.get('label') or text}\n{exc}")
                return
            if not pairs:
                QMessageBox.warning(self, "提示",
                                    "请先填入时间段，例如 18:03:30-18:03:45")
                return
            job["count"] = len(pairs)
            if not job.get("label"):
                job["label"] = self._range_label(text, clock)

        save_settings(s)
        self._save_session()             # 开跑前立刻存快照，崩溃也能从这恢复
        root = s.output_root or output_root()
        os.makedirs(root, exist_ok=True)
        # 不再建「批次_时间戳」：每条任务在输出根下各占一个文件夹（任务名即文件夹名）
        self._last_batch = root
        self._last_run_id = time.strftime("%Y%m%d_%H%M%S")
        heads = [(job.get("name") or f"任务{self._job_no(job, i):02d}")
                 for i, job in enumerate(jobs, 1)]
        show = "、".join(heads[:4]) + (f" 等 {len(heads)} 个" if len(heads) > 4 else "")
        self.log("info", f"输出根：{root}｜{len(jobs)} 条任务，各占一个文件夹（{show}）")
        for i, job in enumerate(jobs, 1):
            master = job.get("master") or ""
            no = self._job_no(job, i)
            title = job.get("name") or ""
            self.log("info", f"任务 {no:02d}" + (f"「{title}」" if title else "")
                             + f"：{job.get('label') or '按设置'}｜主镜头 "
                             f"{camera_tag(master) if master else '自动（各镜头各读自己的画面时间）'}")

        self.worker = JobWorker(pending, s, root, task=task, batch_dir=root,
                                jobs=jobs, parent=self)
        self.worker.log_signal.connect(self.log)
        self.worker.file_started.connect(self._on_file_started)
        self.worker.plan_ready.connect(self._on_plan_ready)
        self.worker.seg_progress.connect(self._on_seg_progress)
        self.worker.seg_done.connect(self._on_seg_done)
        self.worker.file_done.connect(self._on_file_done)
        self.worker.overall.connect(self._on_overall)
        self.worker.finished_all.connect(self._on_finished)
        self.worker.start()

        self._summary = {}
        self._problems = []
        self.lbl_seg_pct.setText("0%")
        self.btn_start.setEnabled(False)
        self.btn_pause.setEnabled(True)
        for b in (self.btn_del_job, self.btn_clear_jobs,
                  self.btn_mark_reset, self.btn_mark_undo):
            b.setEnabled(False)
        self.status_label.setText("分段 + 抽帧中")

    def toggle_pause(self) -> None:
        if not allow_run("pause_job"):
            return
        if not self.worker:
            return
        if self.btn_pause.text() == "暂停":
            self.worker.pause()
            self.btn_pause.setText("继续")
            self.status_label.setText("已暂停")
        else:
            self.worker.resume()
            self.btn_pause.setText("暂停")
            self.status_label.setText("处理中")

    def stop_job(self) -> None:
        if not allow_run("stop_job"):
            return
        if self.worker:
            self.worker.cancel()
            self.status_label.setText("正在停止…")

    def _on_file_started(self, row: int, path: str) -> None:
        self.last_job_dir = ""
        self.lbl_seg_pct.setText("0%")

    def _on_seg_progress(self, row: int, done: int, total: int) -> None:
        """当前文件的段进度：只往日志区那个数字上写，不碰右下角总体进度。"""
        total = max(1, total)
        pct = min(100, int(done / total * 100))
        self.lbl_seg_pct.setText(f"{pct}%")
        self.lbl_seg_pct.setToolTip(f"当前文件已完成 {done}/{total} 段（{pct}%）")

    def _on_plan_ready(self, row: int, segments: list, stats: dict) -> None:
        job_dir = stats.get("job_dir", "")
        if job_dir:
            self.last_job_dir = job_dir
        if self.cur_path and row < len(self.files) and self.files[row] == self.cur_path:
            self.cur_segments = segments
            self.timeline.set_segments(segments)

    def _on_file_done(self, row: int, ok: bool, message: str) -> None:
        if row >= len(self.files):
            return
        path = self.files[row]
        self.lbl_seg_pct.setText("100%" if ok else self.lbl_seg_pct.text())
        if ok:
            self.last_job_dir = message
            self._collect_summary(os.path.basename(path), message)
        else:
            why = str(message or "原因未记录").strip().splitlines()[0]
            self._problems.append(("失败", f"{os.path.basename(path)} · 整文件 · {why[:160]}"))

    def _collect_summary(self, name: str, job_dir: str) -> None:
        """从任务目录读出各镜头每段的画面时间/帧数/抽帧张数，留给跑完做跨镜头对照。

        新结构清单在「清单\\<镜头>\\」下，一个任务目录一次读全四路；旧结构
        清单就在目录根上，manifest_dirs() 两种都认。
        这里只登记数据、不再把每段的明细挤成一行刷屏——结束时统一出对照结论。
        """
        task = os.path.basename(os.path.normpath(os.path.abspath(job_dir)))
        for meta_dir in manifest_dirs(job_dir):
            payload = load_payload(meta_dir)
            if not payload:
                continue
            # 多任务时同名文件会重复，按「任务目录/镜头/文件名」分开记
            cam = (os.path.basename(os.path.normpath(meta_dir))
                   if os.path.normpath(meta_dir) != os.path.normpath(job_dir) else "")
            tag = camera_short(name)
            key = f"{task}/{cam or tag}/{name}"
            items = []
            for r in rows_from_payload(payload):
                items.append({
                    "idx": r.seg_index,
                    "clock": (r.clock_start, r.clock_end),
                    "frames": r.frames,
                    "extracted": r.frames_extracted,
                    "file": os.path.basename(r.rel_path),
                })
            if items:
                self._summary[key] = items

    def _report_consistency(self) -> None:
        """所有文件跑完后，按任务分组、按段号横向比：画面时间、帧数、抽帧张数都要一样。"""
        groups: dict[str, dict[str, list]] = {}
        for key, items in self._summary.items():
            task, _sep, fname = key.partition("/")
            groups.setdefault(task or "本次任务", {})[fname] = items
        pairs = [(t, f) for t, f in groups.items() if len(f) >= 2]
        if not pairs:
            return
        self._log_blank()
        self._log_rule(f"跨镜头对照 · {len(pairs)} 个任务")
        for task, files in pairs:
            self._report_task(task, files)

    def _report_task(self, task: str, files: dict[str, list]) -> None:
        """一个任务内的对照：一致就一行结论；不一致按段展开，一个镜头一行。"""
        names = list(files)
        count = min(len(files[n]) for n in names)
        bad: list[int] = []
        for i in range(count):
            if (len({files[n][i]["clock"] for n in names}) > 1
                    or len({files[n][i]["frames"] for n in names}) > 1
                    or len({files[n][i]["extracted"] for n in names}) > 1):
                bad.append(i)
        lens = {n: len(v) for n, v in files.items()}
        same_len = len(set(lens.values())) == 1
        head_line = f"[{task}] {len(names)} 路 × {count} 段"
        if not bad and same_len:
            self.log("ok", f"{head_line} · 画面时间、帧数、抽帧张数完全一致")
            return
        if bad:
            idx_text = "、".join(f"{files[names[0]][i]['idx']:02d}" for i in bad)
            self.log("warn", f"{head_line} · {len(bad)} 段不一致")
            self._problems.append(("不一致", f"{task} · 段 {idx_text}"))
            for i in bad:
                head = files[names[0]][i]
                self.log("warn", f"段 {head['idx']:02d} · "
                                  f"{head['clock'][0]} → {head['clock'][1]}", indent=1)
                for n in names:
                    d = files[n][i]
                    # 时间一致就不再重复报一遍，只在确实不同的时候补在行尾
                    tail = ("" if d["clock"] == head["clock"]
                            else f" · 时间 {d['clock'][0]} → {d['clock'][1]}")
                    self.log("warn", f"{n} · {d['frames']} 帧 · "
                                      f"{d['extracted']} 张{tail}", indent=2)
        if not same_len:
            detail = "、".join(f"{n} {c} 段" for n, c in lens.items())
            self.log("warn", f"{head_line} · 段数不一致（{detail}）")
            self._problems.append(("不一致", f"{task} · 段数（{detail}）"))

    def _on_seg_done(self, row: int, idx: int, payload: dict) -> None:
        """只记账不刷屏：失败段留到结束汇总里一条一行地列出来。"""
        if not payload or payload.get("status") != "failed":
            return
        name = os.path.basename(self.files[row]) if 0 <= row < len(self.files) else "?"
        err = str(payload.get("error") or "原因未记录").strip().replace("\n", " ")
        self._problems.append(("失败", f"{name} · 段 {idx:04d} · {err[:160]}"))

    def _report_problems(self) -> None:
        """结束汇总：不合格条目编号逐条列出，条目形态统一，扫一眼就能数清。"""
        self._log_blank()
        if not self._problems:
            self._log_rule("结果汇总")
            self.log("ok", "全部合格 · 没有失败的文件或段，跨镜头数据一致")
            self._log_rule()
            return
        self._log_rule(f"结果汇总 · {len(self._problems)} 处不合格", "warn")
        for i, (kind, text) in enumerate(self._problems, 1):
            self.log("warn", f"{i:02d}. [{kind}] {text}")
        self._log_rule()

    def _on_overall(self, done: int, total: int, frac: float) -> None:
        if total <= 0:
            return
        self.progress.setValue(min(100, int((done + frac) / total * 100)))

    def _on_finished(self, ok: bool, message: str) -> None:
        self.btn_start.setEnabled(True)
        self.btn_pause.setEnabled(False)
        for b in (self.btn_del_job, self.btn_clear_jobs,
                  self.btn_mark_reset, self.btn_mark_undo):
            b.setEnabled(True)
        self.btn_pause.setText("暂停")
        self.status_label.setText("完成" if ok else "结束（有错误）")
        self.progress.setValue(100 if ok else self.progress.value())
        self.lbl_seg_pct.setText("100%" if ok else self.lbl_seg_pct.text())
        self._log_blank()
        self._log_rule("运行结束")
        self.log("ok" if ok else "warn", message)
        self._report_consistency()
        self._report_problems()
        self.worker = None

    # ------------------------------------------------------------ 输出/校验
    def choose_output(self) -> None:
        if not allow_run("choose_output"):
            return
        folder = QFileDialog.getExistingDirectory(self, "选择输出根目录",
                                                  self.ed_out.text() or output_root())
        if folder:
            self.ed_out.setText(folder)

    def open_output_dir(self) -> None:
        if not allow_run("open_output_dir"):
            return
        target = (self._last_batch or self.last_job_dir
                  or self.ed_out.text().strip() or output_root())
        os.makedirs(target, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _mode_label(self, s: Settings) -> str:
        return "时间段列表（画面内置时间）/ 精确重编码"

    def export_table(self) -> None:
        """把当前视频的切分时间区间导出成 Excel / CSV。"""
        if not allow_run("export_table"):
            return
        if self.cur_info is None or not self.cur_segments:
            QMessageBox.information(
                self, "提示",
                "当前没有可导出的切分区间。\n先添加视频、填好时间段，"
                "右侧时间轴出现段块后再导出。")
            return
        s = self.collect_settings()
        stem = os.path.splitext(os.path.basename(self.cur_path))[0]
        folder = (self.settings.last_input_dir or os.path.dirname(self.cur_path)
                  or os.path.expanduser("~"))
        path, _ = QFileDialog.getSaveFileName(
            self, "导出时间区间表格", os.path.join(folder, f"{stem}_时间区间.xlsx"),
            "Excel 表格 (*.xlsx);;CSV 表格 (*.csv)")
        if not path:
            return
        rows = from_segments(self.cur_segments)
        meta = [
            ("源文件", os.path.basename(self.cur_path)),
            ("源时长", format_tc(self.cur_info.duration)),
            ("输出段数", f"{len(rows)} 段"),
            ("区间合计", format_tc(sum(r.dur for r in rows))),
            ("切分方式", self._mode_label(s)),
            ("切点精度", "精确重编码"),
            ("生成时间", time.strftime("%Y-%m-%d %H:%M:%S")),
        ]
        try:
            files = write_report(path, os.path.basename(self.cur_path), rows, meta,
                                 also_csv=False)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        self.log("ok", f"时间区间表格已导出：{files[0]}")
        QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(files[0])))

    def verify_result(self) -> None:
        if not allow_run("verify_segments"):
            return
        target = self.last_job_dir
        if not target or not manifest_dirs(target):
            target = QFileDialog.getExistingDirectory(
                self, "选择任务目录或输出根目录（清单在 清单\\<镜头>\\ 里）")
        if not target:
            return
        self.log("info", f"开始校验：{target}")
        task = _VerifyTask(target)
        task.signals.done.connect(self._on_verify_done)
        task.signals.error.connect(lambda _p, e: self.log("error", f"校验失败：{e}"))
        QThreadPool.globalInstance().start(task)

    def _on_verify_done(self, job_dir: str, result: object) -> None:
        data = result or {}
        issues = data.get("issues", [])
        if data.get("ok"):
            self.log("ok", f"校验通过：{data.get('segments')} 段，报告 {data.get('report')}")
        else:
            self._log_blank()
            self._log_rule(f"校验结果 · {len(issues)} 处不合格", "warn")
            for i, issue in enumerate(issues[:20], 1):
                self.log("warn", f"{i:02d}. {issue}")
            if len(issues) > 20:
                self.log("warn", f"另有 {len(issues) - 20} 条未显示（详见报告文件）", indent=1)
            self._log_rule()
        if data.get("report"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(data["report"])))

    # ------------------------------------------------------------ 日志
    def _log_blank(self) -> None:
        """分组之间的空档：一堆提示连成一片时，靠留白才分得清段落。"""
        self.log_view.append('<div style="height:8px"></div>')

    def _log_rule(self, title: str = "", level: str = "info", width: int = 46) -> None:
        """分组横线：标题按显示宽度居中，每条都一样宽，堆在一起才齐整。

        中文算 2 个半角宽，所以不能直接按字符数算破折号个数。
        """
        def dw(text: str) -> int:
            return sum(2 if ord(ch) > 127 else 1 for ch in text)

        title = str(title or "").strip()
        if not title:
            body = "─" * width
        else:
            pad = max(0, width - dw(title) - 2)   # 标题两侧各留 1 个半角空格
            left = pad // 2
            body = f"{'─' * left} {title} {'─' * (pad - left)}"
        color = LEVEL_COLOR.get(level, "#b8bec5")
        bar = self.log_view.verticalScrollBar()
        stick = bar.value() >= bar.maximum() - 4
        self.log_view.append(
            f'<span style="color:{color}; font-weight:600">'
            f'{html.escape(body)}</span>')
        if stick:
            bar.setValue(bar.maximum())

    def log(self, level: str, message: str, indent: int = 0) -> None:
        color = LEVEL_COLOR.get(level, "#b8bec5")
        stamp = time.strftime("%H:%M:%S")
        bar = self.log_view.verticalScrollBar()
        # 只有停在底部才自动跟到底：用户在翻旧日志时别把视图拽走，也省一次滚动重排
        stick = bar.value() >= bar.maximum() - 4
        # 缩进用 &nbsp;：富文本会把行首的普通空格和全角空格吃掉，缩进就白写了
        pad = "&nbsp;" * (2 * indent)
        self.log_view.append(
            f'<span style="color:#6b737b">[{stamp}]</span> {pad}'
            f'<span style="color:{color}">{html.escape(str(message))}</span>')
        if stick:
            bar.setValue(bar.maximum())

    # ------------------------------------------------------------ 关闭
    def closeEvent(self, event) -> None:  # noqa: N802
        if self.worker is not None:
            self.worker.cancel()
            self.worker.wait(4000)
        try:
            self.vplayer.stop()
        except Exception:
            pass
        save_settings(self.collect_settings())
        self._save_session(clean=True)   # 正常退出：标记干净关闭，下次启动不恢复任务
        super().closeEvent(event)
