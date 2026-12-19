"""主窗口：队列、参数、预览、时间轴、日志与任务调度。"""
from __future__ import annotations

from copy import deepcopy
import datetime as _dt
import hashlib
import html
import json
import math
import os
import re
import sys
import threading
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass, field, fields, replace

from PyQt6.QtCore import (QEvent, QEventLoop, QFile, QObject, QRunnable, Qt,
                          QThreadPool, QTimer, pyqtSignal)
from PyQt6.QtGui import (QAction, QBrush, QColor, QCursor, QDesktopServices,
                         QIcon, QKeySequence, QPainter, QPixmap, QShortcut)
from PyQt6.QtCore import QUrl
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox,
                             QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog,
                             QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView,
                             QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
                             QMainWindow, QMenu, QMessageBox, QProgressDialog,
                             QPushButton, QScrollArea, QScrollBar, QSpinBox, QSplitter,
                             QStyle, QStyledItemDelegate, QTabWidget, QTableWidget,
                             QTableWidgetItem, QTextEdit, QToolTip, QTreeWidget, QTreeWidgetItem,
                             QVBoxLayout, QWidget, QSystemTrayIcon)

from .. import sampling
from ..adaptive_load import AdaptiveConcurrency, SystemCpuSampler
from ..config import (ENCODER_CHOICES, Settings, action_base, clean_action_history, encoder_profile, load_settings,
                      sampling_arg, save_settings, set_sampling_arg)
from ..clock import (ClockAnchor, _SCAN_VERSION, _Ocr, _frame_probe, clock_ranges_to_pts,
                     clear_cache as clear_clock_cache,
                     find_pts_for_epoch, load_cached_clock,
                     read_clock)
from ..integrity import describe_defect, scan_integrity
from .. import visual_scan as visual
from .scan_review import ScanReview
from ..joblist import read_task_names
from ..joiner import _private_join_report, join_report_path, join_set_root, read_join_gaps, run_join
from ..landing_cache import LandingCache
from ..manifest import (camera_short, camera_tag, clean_component, frame_index_names, load_payload,
                        numbered_task_names, rows_from_payload, split_camera, task_storage_name)
from ..pending import archive_pending, pending_counts, pending_output_dir, read_descriptor, repair_pending
from ..paths import APP_NAME, TOOL_VERSION, allow_run, logs_dir, output_root, source_set_dir
from ..phase_policy import detect_phase_profile
from ..set_queue import load_queue as load_set_queue
from ..set_queue import save_queue as save_set_queue, load_merge_session, save_merge_session
from ..set_relink import apply_file_map, match_missing, missing_files
from ..planner import parse_ranges, plan, plan_ranges, resolve_targets
from ..probe import MediaInfo, keyframe_stats, list_keyframes, probe_media
from ..preview_proxy import build as build_proxy, ready as proxy_ready
from ..preview_proxy import clear_cache as clear_proxy_cache
from ..ffmpeg_bin import preview_media_commands, volume_cap_override
from ..holiday import christmas_egg_active, milliseconds_until_next_day
from ..proc_guard import (GATE, available_memory_gb, compute_slots, disk_kind, encode_threads,
                          clear_volume_throughput_cache, kill_all, resolve_low_spec,
                          resume_all, resume_pid, set_resource_policy, suspend_all,
                          suspend_pid, total_memory_gb)
from ..quality import pct_to_qv
from ..report import from_segments, write_report
from ..segmenter import (benchmark_auto_encoder, encoder_available, selected_encoder,
                         tuned_phase, measured)
from ..session_backup import (TIMELINE_AXIS, delete_session_snapshot,
                              forget_session_copies, has_batch_snapshot, load_session_snapshot,
                              save_scan_records, with_scan_records,
                              marks_are_compatible, save_session_snapshot)
from ..task_outputs import collect_task_outputs, output_refs, read_task_output_status, task_output_ref
from ..timecode import (format_clock, format_tc, format_tc_short, job_clock_ranges, marked_master_range, parse_clock_ranges,
                        parse_clock_value, parse_mmss)
from ..verify import (audit_batch_output, audit_report_markdown,
                      manifest_dirs, verify_task)
from ..worker import EncodeAhead, JobWorker
from .resource_policy import configure_thread_pools, release_idle_resources
from .holiday_overlay import SnowOverlay
from .styles import dark_qss
from .task_geometry import TaskGeometryCache
from .update_controls import UpdateControls
from .widgets import DropTable, SmoothProgressBar, TimelineTrack, TimelineWidget, VideoPlayer

LEVEL_COLOR = {"info": "#b8bec5", "ok": "#7bdc8a", "warn": "#ffb020", "error": "#ff8a80"}

# 镜头标识与显示顺序（四路并排时按 前/左/右/后 排，切来切去不会跳位）
_CAM_ORDER = {"前": 0, "F": 0, "左": 1, "L": 1, "右": 2, "R": 2, "后": 3, "B": 3}
_BATCH_ACTIONS = ("靠近", "徘徊", "拉车门", "人员破坏", "拍照", "贴条或插卡片",
                  "踹车", "人员拍打车身", "倚靠", "扎轮胎放气", "窥视", "拔电枪")
_BATCH_SITES = ("室外停车场", "地上停车场", "地下停车场")
_BATCH_WEATHER = ("晴天", "雨天", "阴天", "白天", "夜晚")

# 任务名上限：与 worker 里 clean_component(name, 40) 的口径一致，超了会被截断
JOB_NAME_LIMIT = 40
# 同时跑的扫描任务上限：一组四路正好铺满，四条能一起扫完；
# 扫描走独立线程池，不跟预读/探针抢线程，切视频、播放都不受影响
RESCAN_LIMIT = 4


class QueueTableWidget(QTableWidget):
    """任务中心表格：拖动整行时只发出排序请求，由底层队列负责重排。"""

    rowDropped = pyqtSignal(int, int)

    def dropEvent(self, event) -> None:  # noqa: N802
        source = self.currentRow()
        target = self.rowAt(event.position().toPoint().y())
        if source >= 0 and target >= 0 and source != target:
            self.rowDropped.emit(source, target)
        event.acceptProposedAction()


_ENCODER_UI = {
    "cpu": {
        "quality_label": "CRF", "quality_min": 16, "quality_max": 32,
        "presets": ("veryfast", "fast", "medium", "slow"),
        "hint": "CRF 越小画质越高；medium 为标准交付基准",
        "gpu": False,
    },
    "h264_nvenc": {
        "quality_label": "CQ", "quality_min": 1, "quality_max": 51,
        "presets": ("p1", "p2", "p3", "p4", "p5", "p6", "p7"),
        "hint": "CQ 越小画质越高；P6 + HQ 对标 CPU medium 起点",
        "gpu": True,
    },
    "h264_qsv": {
        "quality_label": "全局质量", "quality_min": 1, "quality_max": 51,
        "presets": ("veryfast", "fast", "medium", "slow"),
        "hint": "全局质量越小画质越高；medium 为对标起点",
        "gpu": True,
    },
    "h264_amf": {
        "quality_label": "QVBR 质量", "quality_min": 1, "quality_max": 51,
        "presets": ("quality", "high_quality"),
        "hint": "QVBR 质量越小画质越高；high_quality 为对标起点",
        "gpu": True,
    },
    "h264_mf": {
        "quality_label": "驱动质量", "quality_min": 1, "quality_max": 100,
        "presets": (),
        "hint": "驱动质量越高画质越高；78 仅为起始值，需按显卡实测",
        "gpu": True,
    },
}


def _elapsed_text(seconds: float) -> str:
    """耗时显示：不到 1 秒用毫秒，免得界面上全是 0.00s。"""
    return f"{seconds * 1000:.0f}ms" if seconds < 1.0 else f"{seconds:.1f}s"


_EDIT_ERROR_ROLE = Qt.ItemDataRole.UserRole + 1


@dataclass(frozen=True)
class _TaskIssue:
    source: str
    segment: int
    reason: str
    folder: str = ""
    pending: bool = False
    local_start: float = -1.0


@dataclass
class _TaskState:
    progress: dict[int, int] = field(default_factory=dict)
    results: dict[int, str] = field(default_factory=dict)
    locations: dict[int, list[tuple[str, str]]] = field(default_factory=dict)
    issues: dict[int, dict[tuple[str, int], _TaskIssue]] = field(default_factory=dict)
    roots: dict[int, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _TaskRunBinding:
    folder: str
    files: tuple[str, ...]
    jobs: tuple[dict, ...]
    keys: tuple[str, ...]


@dataclass(frozen=True)
class _TaskResultDetail:
    source: str
    segment: int
    expected: int | None
    actual: int | None
    indexed: bool
    reason: str
    folder: str
    position: float


@dataclass
class _SetScan:
    files: tuple[str, ...]
    folder: str
    media: dict
    force: bool = False
    scan_workers: int = 0
    fine_path: str = ""
    remaining: tuple = ()
    output_prerequisite: bool = False


@dataclass
class _SetOutput:
    files: tuple[str, ...]
    folder: str
    jobs: list[dict]
    requested: list[tuple[dict, bool]]
    settings: Settings
    batch: bool = False
    fine_path: str = ""


@dataclass
class _SetMerge:
    files: tuple[str, ...]
    folder: str
    tasks: list[dict]
    results: list[dict]
    settings: Settings
    merge_root: str
    merge_mode: str
    merge_encoder: str


@dataclass
class SourceSetSession:
    """一个素材套的完整会话状态；后台运行时不再散落成多个字段。"""
    files: list[str] = field(default_factory=list)
    folder: str = ""
    jobs: list[dict] = field(default_factory=list)
    settings: Settings | None = None
    marks: dict = field(default_factory=dict)
    context: dict = field(default_factory=dict)
    state_loaded: bool = False


class _TaskCellDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        rect = option.rect
        if index.data(_EDIT_ERROR_ROLE):
            painter.fillRect(rect.x(), rect.bottom() - 1, rect.width(), 2, QColor("#ff8a80"))
        elif index.column() == 0 and option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(rect.x(), rect.y() + 1, 3, rect.height() - 2, QColor("#5b9bff"))
        elif index.column() in (1, 2) and option.state & QStyle.StateFlag.State_MouseOver:
            painter.fillRect(rect.x(), rect.bottom(), rect.width(), 1, QColor("#5b9bff"))


class _NamePickDialog(QDialog):
    """从拍摄表里给每条任务单独选名称；允许不同任务共用同一个名称。"""

    def __init__(self, parent, names: list[str], targets: list[tuple[int, str]],
                 sheet: str, scope: str,
                 initial_names: list[str] | None = None):
        super().__init__(parent)
        self.setWindowTitle("从拍摄表取名")
        self._names = list(names)
        self._targets = list(targets)            # [(任务序列号, 时间段文本)]
        initials = list(initial_names or [])
        self.resize(1120, 720)

        v = QVBoxLayout(self)
        tip = QLabel(
            f"表格：{sheet}　｜　目标：{scope}\n"
            "每条任务单独选择名称；任务 1 和任务 2 可以选同一个名称。"
            "未选名称的任务保留原名。")
        tip.setWordWrap(True)
        v.addWidget(tip)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("筛选"))
        self.ed_filter = QLineEdit()
        self.ed_filter.setPlaceholderText("输入编号、时间段或当前名称")
        self.ed_filter.setClearButtonEnabled(True)
        self.ed_filter.textChanged.connect(self._apply_filter)
        filter_row.addWidget(self.ed_filter, 1)
        v.addLayout(filter_row)

        self.tbl = QTableWidget(len(self._targets), 4)
        self.tbl.setHorizontalHeaderLabels(["编号", "时间段", "名称", "状态"])
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.verticalHeader().setDefaultSectionSize(30)
        self.tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.tbl.setAlternatingRowColors(True)
        hh = self.tbl.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.tbl.setColumnWidth(0, 64)
        self.tbl.setColumnWidth(1, 236)
        self.tbl.setColumnWidth(3, 76)
        self._combos: list[QComboBox] = []
        for row, (no, label) in enumerate(self._targets):
            self.tbl.setItem(row, 0, QTableWidgetItem(f"{no:02d}"))
            self.tbl.setItem(row, 1, QTableWidgetItem(label))
            status = QTableWidgetItem("待选")
            status.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.tbl.setItem(row, 3, status)
            combo = QComboBox()
            combo.addItem("（请选择）", "")
            for name in self._names:
                combo.addItem(name, name)
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(40)
            combo.view().setMinimumWidth(560)
            current = initials[row] if row < len(initials) else ""
            idx = combo.findData(current)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            combo.currentIndexChanged.connect(self._render)
            self.tbl.setCellWidget(row, 2, combo)
            self._combos.append(combo)
        v.addWidget(self.tbl, 1)

        self.lbl_map = QLabel()
        self.lbl_map.setObjectName("hint")
        self.lbl_map.setWordWrap(True)
        self.lbl_map.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v.addWidget(self.lbl_map)

        self.btn = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                    | QDialogButtonBox.StandardButton.Cancel)
        self.btn.button(QDialogButtonBox.StandardButton.Ok).setText("确定命名")
        self.btn.accepted.connect(self.accept)
        self.btn.rejected.connect(self.reject)
        v.addWidget(self.btn)
        self._render()

    def _render(self) -> None:
        picked = self.picked_names()
        used = Counter(picked)
        for row, combo in enumerate(self._combos):
            combo.blockSignals(True)
            current = str(combo.currentData() or "")
            for idx in range(1, combo.count()):
                name = str(combo.itemData(idx) or "")
                used_elsewhere = used.get(name, 0) - (1 if current == name else 0)
                if used_elsewhere > 0:
                    combo.setItemText(idx, f"{name}  · 已选")
                    combo.setItemData(
                        idx, QBrush(QColor("#7d858e")),
                        Qt.ItemDataRole.ForegroundRole)
                    combo.setItemData(
                        idx, "该名称已被其他任务选择；仍可继续选择同名",
                        Qt.ItemDataRole.ToolTipRole)
                else:
                    combo.setItemText(idx, name)
                    combo.setItemData(
                        idx, None, Qt.ItemDataRole.ForegroundRole)
                    combo.setItemData(
                        idx, None, Qt.ItemDataRole.ToolTipRole)
            combo.blockSignals(False)
            combo.setToolTip(combo.currentText())
            status = self.tbl.item(row, 3)
            if status is not None:
                status.setText("已选" if current else "待选")
                status.setForeground(
                    QBrush(QColor("#7bdc8a") if current
                           else QColor("#7d858e")))
        got = sum(1 for name in picked if name)
        need = len(self._targets)
        head = f"已选择 {got} / {need} 条任务"
        if got < need:
            head += f" · {need - got} 条未选择，保留原名"
        self.lbl_map.setText(head)
        self.btn.button(QDialogButtonBox.StandardButton.Ok).setEnabled(got > 0)

    def _apply_filter(self, text: str) -> None:
        needle = (text or "").strip().casefold()
        for row, (no, label) in enumerate(self._targets):
            current = str(self._combos[row].currentData() or "")
            hay = f"{no:02d} {label} {current}".casefold()
            self.tbl.setRowHidden(row, bool(needle and needle not in hay))

    def picked_names(self) -> list[str]:
        """按任务行返回名称；允许同一名称重复出现。"""
        return [str(combo.currentData() or "") for combo in self._combos]


class _TaskSheetPickDialog(QDialog):
    """选择拍摄表；勾选固定后不能再取消。"""

    def __init__(self, parent, initial: str = "", pinned: bool = False):
        super().__init__(parent)
        self.setWindowTitle("选择拍摄表")
        self.resize(720, 180)
        v = QVBoxLayout(self)
        v.addWidget(QLabel("点击“浏览”选择 Excel/CSV 拍摄表。"))
        row = QHBoxLayout()
        self.ed_path = QLineEdit(initial)
        self.ed_path.setPlaceholderText("拍摄表文件路径")
        row.addWidget(self.ed_path, 1)
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse)
        row.addWidget(browse)
        v.addLayout(row)
        self.ck_remember = QCheckBox("固定此拍摄表，之后不能取消")
        self.ck_remember.setChecked(
            bool(pinned or (initial and os.path.isfile(initial))))
        self.ck_remember.toggled.connect(self._lock_remember)
        self._lock_remember(self.ck_remember.isChecked())
        v.addWidget(self.ck_remember)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        v.addWidget(self.buttons)
        self.ed_path.textChanged.connect(self._validate)
        self._validate()

    def _lock_remember(self, checked: bool) -> None:
        if checked:
            self.ck_remember.setEnabled(False)
            self.ck_remember.setToolTip(
                "已固定，之后不会再次询问；文件失效时可重新选择")

    def _browse(self) -> None:
        folder = (os.path.dirname(self.ed_path.text().strip())
                  if self.ed_path.text().strip() else "")
        path, _ = QFileDialog.getOpenFileName(
            self, "选择拍摄表格", folder,
            "表格 (*.xlsx *.xlsm *.csv)")
        if path:
            self.ed_path.setText(path)

    def _validate(self) -> None:
        path = self.ed_path.text().strip()
        self.buttons.button(
            QDialogButtonBox.StandardButton.Ok).setEnabled(
                bool(path and os.path.isfile(path)))

    def selected_path(self) -> str:
        return os.path.abspath(self.ed_path.text().strip())

    def remember(self) -> bool:
        return self.ck_remember.isChecked()


class _TaskSignals(QObject):
    done = pyqtSignal(str, object)
    error = pyqtSignal(str, str)
    progress = pyqtSignal(str, str)      # (路径, 进度文字)：长任务要能看到还在动


class _ProbeTask(QRunnable):
    """后台探测媒体信息与关键帧表。"""

    def __init__(self, path: str, want_keys: bool, *, for_preview: bool = False):
        super().__init__()
        self.path = path
        self.want_keys = want_keys
        self.for_preview = for_preview
        self.signals = _TaskSignals()

    def run(self) -> None:
        try:
            with preview_media_commands() if self.for_preview else nullcontext():
                info = probe_media(self.path)
                # 序列扫描仍按后台预算执行，当前预览的短媒体探测先完成。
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


class _AuditTask(QRunnable):
    """后台审计整批输出，并生成 Markdown/JSON 报告。"""

    def __init__(self, root: str, snapshot: dict, max_workers: int = 4):
        super().__init__()
        self.root = root
        self.snapshot = snapshot
        self.max_workers = max(1, int(max_workers))
        self.signals = _TaskSignals()

    def run(self) -> None:
        try:
            result = audit_batch_output(
                self.root, self.snapshot, verify_osd=True,
                max_workers=self.max_workers)
            report_dir = os.path.join(self.root, "_记录")
            os.makedirs(report_dir, exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            md_path = os.path.join(report_dir, f"验收报告_{stamp}.md")
            json_path = os.path.join(report_dir, f"验收报告_{stamp}.json")
            with open(md_path + ".tmp", "w", encoding="utf-8") as f:
                f.write(audit_report_markdown(result))
            os.replace(md_path + ".tmp", md_path)
            with open(json_path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
            os.replace(json_path + ".tmp", json_path)
            self.signals.done.emit(md_path, {
                "result": result, "markdown": md_path, "json": json_path})
        except Exception as exc:  # noqa: BLE001
            self.signals.error.emit(self.root, str(exc))


class _JoinTask(QRunnable):
    """后台按选择的方式拼接多段视频。"""

    def __init__(self, paths: list[str], output: str, *, preset: str = "medium",
                 crf: int = 20, threads: int = 0,
                 settings: Settings | None = None, direct: bool = False,
                 encoder: str | None = None, file_order: bool = False,
                 project_fps: float | None = None,
                 probe_cache: dict[str, MediaInfo] | None = None,
                 volume_cap: int | None = None):
        super().__init__()
        self.paths = list(paths)
        self.output = output
        self.preset = preset
        self.crf = int(crf)
        self.threads = int(threads)
        self.settings = settings
        self.direct = direct
        self.file_order = file_order
        self.project_fps = project_fps
        self.probe_cache = dict(probe_cache or {})
        self.volume_cap = volume_cap
        self.encoder = encoder
        self.cancel_event = threading.Event()
        self.signals = _TaskSignals()
        self._process_lock = threading.Lock()
        self._process_pid = 0
        self._paused = False

    def cancel(self) -> None:
        self.resume()
        self.cancel_event.set()

    @property
    def paused(self) -> bool:
        with self._process_lock:
            return self._paused

    def pause(self) -> None:
        """挂起本路当前 FFmpeg；尚未启动时等进程登记后立即挂起。"""
        with self._process_lock:
            self._paused = True
            pid = self._process_pid
        if pid:
            suspend_pid(pid)

    def resume(self) -> None:
        """恢复本路已挂起的 FFmpeg，不重跑也不丢当前进度。"""
        with self._process_lock:
            self._paused = False
            pid = self._process_pid
        if pid:
            resume_pid(pid)

    def _on_process(self, pid: int) -> None:
        with self._process_lock:
            self._process_pid = int(pid)
            paused = self._paused
        if paused:
            suspend_pid(pid)

    def run(self) -> None:
        try:
            with volume_cap_override(self.volume_cap, owner=self):
                self._run()
        finally:
            with self._process_lock:
                self._process_pid = 0

    def _run(self) -> None:
        try:
            total = [0.0]

            def _phase(text: str) -> None:
                if self.cancel_event.is_set():
                    raise InterruptedError("已取消合并")
                m = re.search(r"预计\s*([\d.]+)s", text or "")
                if m:
                    total[0] = max(0.1, float(m.group(1)))
                self.signals.progress.emit(self.output, text)

            def _ffmpeg(seconds: float) -> None:
                if total[0] > 0:
                    pct = max(0, min(99, int(seconds / total[0] * 100)))
                    self.signals.progress.emit(self.output, f"拼接 {pct}%")

            result = run_join(
                self.paths, self.output,
                on_progress=_phase,
                on_ffmpeg_progress=_ffmpeg,
                on_process=self._on_process,
                preset=self.preset, crf=self.crf, threads=self.threads,
                settings=self.settings, cancel=self.cancel_event,
                direct=self.direct, file_order=self.file_order,
                auto_fill_gaps=not (self.direct or self.file_order), encoder=self.encoder,
                private_report=True, project_fps=self.project_fps,
                probe=lambda path: self.probe_cache.get(path) or probe_media(path),
            )
            self.signals.done.emit(self.output, result)
        except Exception as exc:  # noqa: BLE001
            self.signals.error.emit(self.output, str(exc))


class _PendingRepairTask(QRunnable):
    """后台复验待调整视频，通过后回迁正式目录。"""

    def __init__(self, target: str):
        super().__init__()
        self.target = target
        self.signals = _TaskSignals()

    def run(self) -> None:
        try:
            self.signals.done.emit(self.target, repair_pending(self.target))
        except Exception as exc:  # noqa: BLE001
            self.signals.error.emit(self.target, str(exc))


class _ProxyTask(QRunnable):
    """后台把源视频转一份预览代理（低分辨率），供播放器预览用。

    转码只在用户选了非原画画质时发生，产物按「源路径+修改时间+大小+档位」缓存，
    失败就静默退回原画——预览卡一点总比打不开强。
    """

    def __init__(self, path: str, height: int, *, low_spec: bool = False,
                 cancel: threading.Event | None = None):
        super().__init__()
        self.path = path
        self.height = int(height)
        self.low_spec = low_spec
        self.cancel = cancel
        self.signals = _TaskSignals()

    def run(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            return
        try:
            out = build_proxy(self.path, self.height, cancel=self.cancel,
                              low_spec=self.low_spec)
            if self.cancel is not None and self.cancel.is_set():
                return
            if not out:
                raise RuntimeError("ffmpeg 未能生成预览代理（源文件可能正被占用）")
            self.signals.done.emit(self.path, {"height": self.height, "proxy": out})
        except Exception as exc:  # noqa: BLE001
            if self.cancel is not None and self.cancel.is_set():
                return
            self.signals.error.emit(self.path, str(exc))


class _ClockTask(QRunnable):
    """后台读画面内置时间（OCR 首次约数秒，不能卡界面）。

    force=True 时忽略缓存重读 + 重扫全片（界面上「重扫时钟」用）。
    """

    def __init__(self, path: str, duration: float, force: bool = False, *,
                 scan: bool = True, volume_cap: int | None = None, fine: bool = False):
        super().__init__()
        self.path = path
        self.duration = duration
        self.force = force
        self.scan = scan
        self.fine = fine
        self.volume_cap = volume_cap
        self.signals = _TaskSignals()

    def run(self) -> None:
        with volume_cap_override(self.volume_cap, owner=self):
            try:
                duration = self.duration
                if not duration:
                    duration = probe_media(self.path).duration
                self.signals.done.emit(
                    self.path,
                    read_clock(self.path, duration, force=self.force, scan=self.scan, fine=self.fine,
                               persist=self.scan, peers=getattr(self, "peers", ()),
                               on_progress=self._progress))
            except Exception as exc:  # noqa: BLE001
                self.signals.error.emit(self.path, str(exc))


    def _progress(self, text):
        cancel = getattr(self, "cancel_event", None)
        if cancel and cancel.is_set():
            raise InterruptedError("已停止扫描")
        pause = getattr(self, "pause_event", None)
        while pause and pause.is_set():
            if self.cancel_event.wait(.15):
                raise InterruptedError("扫描结束")
        self.signals.progress.emit(self.path, text)


class _DefectTask(QRunnable):
    """后台做素材完整性检测：MP4 读索引毫秒级，其他封装要通读码流。

    时长/帧率未知时（批量重扫里还没 probe 过的视频）先探一下再用。
    """

    def __init__(self, path: str, duration: float, fps: float, *,
                 deep: bool = False, freeze_min: float = 0.5,
                 cancel: threading.Event | None = None,
                 volume_cap: int | None = None):
        super().__init__()
        self.path = path
        self.duration = duration
        self.fps = fps
        self.deep = deep
        self.freeze_min = freeze_min
        self.cancel = cancel
        self.volume_cap = volume_cap
        self.signals = _TaskSignals()

    def run(self) -> None:
        with volume_cap_override(self.volume_cap, owner=self):
            duration, fps = self.duration, self.fps
            if not duration:
                try:
                    info = probe_media(self.path)
                    if info is not None:
                        duration, fps = info.duration, info.fps_float
                except Exception:  # noqa: BLE001
                    pass
            try:
                label = "深度扫描" if self.deep else "码流"
                options = getattr(self, "options", None)
                scale = .08 if options and options().enabled else 1.
                report = scan_integrity(
                    self.path, duration, fps,
                    on_progress=lambda ratio: self.signals.progress.emit(
                        self.path, f"{label} {int(max(0., min(.99, ratio*scale))*100)}%"),
                    deep=self.deep, freeze_min_duration=self.freeze_min,
                    cancel=self.cancel)
                if options:
                    report.visual_error = False
                    report.signature = visual.fingerprint(self.path)
                    while True:
                        opts = options()
                        try:
                            report.visual, report.engine = visual.scan_video(
                                self.path, duration or report.duration, fps or report.fps, opts,
                                lambda ratio, engine: self.signals.progress.emit(
                                    self.path, f"画面 {int(8+ratio*91)}% · {engine}"),
                                self.cancel, self.pause_event, self.force_visual, current=options)
                            if opts == options():
                                break
                        except InterruptedError:
                            if self.cancel.is_set() or opts == options():
                                raise
                        except Exception as exc:
                            report.visual, report.engine = [], f"画面扫描失败：{exc}"
                            report.visual_error = True
                            break
                    if "drop" not in opts.checks:
                        report.defects = []
                self.signals.done.emit(self.path, report)
            except Exception as exc:  # noqa: BLE001
                self.signals.error.emit(self.path, str(exc))


class _EndpointWarmTask(QRunnable):
    """用户在打点时，低优先级预热四轨起止端点并写入持久化缓存。"""

    def __init__(self, paths: list[str], targets: list[float],
                 cancel: threading.Event):
        super().__init__()
        self.paths = list(dict.fromkeys(paths))
        self.targets = list(dict.fromkeys(round(float(x), 6) for x in targets))
        self.cancel = cancel
        self.signals = _TaskSignals()

    def run(self) -> None:
        started = time.monotonic()
        found = 0
        requested = 0
        results: dict[str, dict] = {}
        cache = LandingCache()
        try:
            reader = _Ocr()
            for path in self.paths:
                if self.cancel.is_set():
                    break
                item = {"targets": {}, "ok": False, "duration": 0.0,
                        "reason": ""}
                results[path] = item
                try:
                    info = probe_media(path)
                    item["duration"] = info.duration
                    anchor = read_clock(path, info.duration, scan=False)
                    if not anchor.ok:
                        item["reason"] = anchor.message
                        continue
                    item["ok"] = True
                    fps = info.fps_float or 25.0
                    probe = _frame_probe(path, reader, 1.0 / fps, info.duration)
                    for target in self.targets:
                        if self.cancel.is_set():
                            break
                        requested += 1
                        landed = cache.get(path, target)
                        if landed is None:
                            guess = anchor.pts_of_epoch(target)
                            landed = find_pts_for_epoch(
                                path, target, guess, info.duration, fps,
                                probe=probe)
                            cache.put(path, target, landed)
                        item["targets"][f"{target:.6f}"] = landed
                        if landed is not None:
                            found += 1
                except Exception as exc:  # noqa: BLE001
                    item["reason"] = str(exc)
            cache.flush()
            cache.close()
            self.signals.done.emit("__endpoint_warm__", {
                "found": found,
                "requested": requested,
                "results": results,
                "elapsed": time.monotonic() - started,
                "cancelled": self.cancel.is_set(),
            })
        except Exception as exc:  # noqa: BLE001
            self.signals.error.emit("__endpoint_warm__", str(exc))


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
                payload["anchor"] = anchor
                payload["jumps"] = anchor.missing_time_events()
                payload["sub"] = anchor.osd_text_at(0.0, with_date=False)
        except Exception as exc:  # noqa: BLE001
            payload["clock_error"] = str(exc)
        if payload["defects"]:
            payload["state"] = "bad"
        elif payload["jumps"]:
            payload["state"] = "warn"
        payload["stage"] = "full"
        self.signals.done.emit(self.path, payload)


class MainWindow(ScanReview, QMainWindow):
    def __init__(self):
        super().__init__()
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            app = QApplication.instance()
            if app is not None:
                app.setQuitOnLastWindowClosed(False)
        self.settings: Settings = load_settings()
        self._scan_pause = threading.Event()
        self._visual_cancel = threading.Event()
        self._scan_stopping = False
        self._merge_stopping_keys: set[str] = set()
        self._visual_options = visual.Options()
        self._active_phase = "idle"
        self._phase_progress_at = {"segment": 0.0, "scan": 0.0, "merge": 0.0}
        self._phase_profile = detect_phase_profile(
            encoder=self.settings.hardware_encoder or "cpu",
            gpu_sessions=self.settings.gpu_sessions or 0,
            io_bound=self.settings.precision_mode == "copy",
            output_paths=[self.settings.output_root,
                          self.settings.frames_output_root])
        self._system_cpu_sampler = SystemCpuSampler()
        self._adaptive_limits = AdaptiveConcurrency(
            self._phase_profile.segment_workers,
            max(1, min(RESCAN_LIMIT, self._phase_profile.scan_workers)))
        self._low_spec = resolve_low_spec(
            self.settings.performance_mode,
            disk_paths=[self.settings.output_root,
                        self.settings.frames_output_root])
        self._custom_snapshot = dict(self.settings.custom_performance_profile or {})
        self._custom_snapshot.pop("preview_quality", None)
        self._performance_cancel = threading.Event()
        self._performance_detecting = False
        self.files: list[str] = []
        self.rows: dict[str, int] = {}
        self.cache: dict[str, dict] = {}
        self.cur_path = ""
        self.cur_info = None
        self.cur_keys: list[float] = []
        self.cur_segments: list = []
        self.cur_clock = None
        self._open_start = 0.0        # 切轨道时要落到的位置（探完再打开文件时用）
        self._pending_set_view: tuple[str, float, float, float] | None = None
        self._open_display = 0.0
        self._keep_position = False   # 换镜头保持进度；换另一组素材才从片头
        self._timeline_base_epoch: float | None = None
        self._timeline_span = 0.0
        self._timeline_clock = None
        self._clock_switch_target: float | None = None
        self._cur_clock_pairs: list = []
        self.mark_in: float | None = None
        self.mark_out: float | None = None
        self._summary: dict[str, list] = {}
        self._run_meta_by_path: dict[str, str] = {}
        self._problems: list[tuple[str, str]] = []   # (类型, 说明) 本次运行的不合格条目
        self._jobs: list[dict] = []
        self._history: list[dict] = []          # 撤销栈：每步前的首尾标记与任务快照          # 本次要跑的任务：{ranges, master, label}
        self._job_geometry = TaskGeometryCache()
        self._logged_jumps: set[tuple[str, float]] = set()   # 跳变日志去重（换镜头再切回来不重复刷）
        self._seg_owner: list[int] = []                      # 每个段块来自第几条任务（-1=查不到）
        self._defect_cache: dict[str, object] = {}           # 素材检测结果（内存，重测才刷新）
        self._logged_defects: set[tuple[str, float, int]] = set()
        # 四路轨道：每路的跳变 / 丢帧 / 画面时间起点，作为时间轴四条轨道的唯一数据源
        self._track_data: dict[str, dict] = {}
        self._forced_scans: set[tuple[str, str]] = set()
        self._track_pending: set[str] = set()
        self._clock_single_inflight: set[str] = set()
        self._full_clock_inflight: set[str] = set()
        # 批量重扫：待扫队列 + 正在跑的任务（path → "clock"/"defects"），并发受 RESCAN_LIMIT 限制
        self._rescan_queue: list[tuple[str, str]] = []   # (路径, "clock"/"defects")
        self._rescan_inflight: dict[str, str] = {}       # 正在扫的路径 → 类型（同一文件不重复起任务）
        self._batch_running: set[str] = set()            # 批量扫描自己起的任务，只它们占并发额度
        self._rescan_limit = 1                            # 当前扫描批次的准入额度
        self._rescan_total = 0
        self._rescan_done = 0
        self._rescan_kind_total = {"clock": 0, "defects": 0}
        self._rescan_kind_done = {"clock": 0, "defects": 0}
        self._scan_file_progress: dict[tuple[str, str], float] = {}
        self._rescan_stats = [0, 0]                      # [跳变处数合计, 丢帧处数合计]
        self._rescan_failures: set[str] = set()
        self._rescan_at: dict[str, float] = {}           # 路径 → 本次会话上次强制重扫时刻
        self._rescan_mtime: dict[str, float] = {}        # 路径 → 重扫时的文件 mtime
        self._rescan_size: dict[str, int] = {}            # 路径 → 重扫时的文件大小
        self._rescan_hash: dict[str, str] = {}            # 路径 → 首尾指纹
        self._rescan_started_at = 0.0
        self._clock_progress_text = "时钟 0%"
        # 后台池按 CPU 留出界面余量：低配机不做四路扫描，避免鼠标和播放卡顿。
        cpu = os.cpu_count() or 4
        background = max(1, min(2, cpu // 2 or 1))
        scan_workers = max(1, min(RESCAN_LIMIT, self._phase_profile.scan_workers))
        self._scan_pool = QThreadPool(self)
        self._scan_pool.setMaxThreadCount(scan_workers)
        self._clock_pool = QThreadPool(self)
        self._clock_pool.setMaxThreadCount(scan_workers)
        self._track_pool = QThreadPool(self)                 # 预读最多两路并行，免把 CPU 吃满
        self._track_pool.setMaxThreadCount(background)
        self._probe_pool = QThreadPool(self)
        self._probe_pool.setMaxThreadCount(background)
        self._endpoint_warm_pool = QThreadPool(self)
        self._endpoint_warm_pool.setMaxThreadCount(1)
        self._proxy_pool = QThreadPool(self)
        self._proxy_pool.setMaxThreadCount(1)
        self._maintenance_pool = QThreadPool(self)
        self._maintenance_pool.setMaxThreadCount(max(1, self._phase_profile.merge_workers))
        configure_thread_pools(
            (self._scan_pool, self._clock_pool, self._track_pool, self._probe_pool,
             self._endpoint_warm_pool, self._proxy_pool, self._maintenance_pool))
        self._endpoint_warm_enabled = (
            os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen")
        self._endpoint_warm_cancel = threading.Event()
        self._endpoint_warm_task: _EndpointWarmTask | None = None
        self._proxy_building: set[tuple[str, int]] = set()    # 正在转的预览代理，防重复排队
        self._proxy_cancel: threading.Event | None = None
        self._quality_hinted: set[str] = set()                # 高分辨率素材的画质提示只提一次
        self._hint_shown: set[str] = set()                   # 同目录还有几路没加入，只提示一次
        self._last_batch: str = ""
        self._background_session: SourceSetSession | None = None
        self._processing_files: list[str] = []
        self._last_run_id: str = ""
        self._task_progress_active = False
        self._status_before_preplan: str | None = None
        self._background_state = _TaskState()
        self._bind_visible_state(_TaskState())
        self._set_drafts: dict[str, dict] = {}
        self._draft_paths: dict[str, str] = {}
        self._track_running_queue = False
        self._unavailable_queue: list[dict] = []
        self._set_task_views: dict[str, tuple[tuple[str, ...], _TaskState]] = {}
        self._task_run_binding: _TaskRunBinding | None = None
        self._run_folder_by_path: dict[str, str] = {}
        self._status_dots: dict[str, QIcon] = {}
        self._overall_progress_pct = 0
        self._current_segment_done = 0
        self._current_segment_total = 0
        self._current_segment_pct = 0
        self._current_file_row = -1
        self._current_file_label = ""
        self._task_total = 0
        self._current_task_index = -1
        self._task_run_rows: list[int] = []
        self._job_buttons: list[QPushButton] = []
        self._starting_job_row = -1
        self._pending_job_rows: deque[int] = deque()
        self._pending_retry_jobs: dict[int, dict] = {}
        self._retry_approvals: set[tuple[str, str]] = set()
        self._batch_run_active = False
        self._batch_run_paused = False
        self._batch_queue_paused = False
        self._set_work: deque[_SetScan | _SetOutput | _SetMerge] = deque()
        self._set_queue_warned = False
        self._switching = False
        self._active_set_scan: _SetScan | None = None
        self._set_scan_updates: dict[str, dict] = {}
        self._scan_waiting = False
        self._task_files_done = 0
        self._task_files_total = 1
        self._task_done_rows: set[int] = set()
        self._camera_fractions: dict[int, float] = {}
        self._camera_stages: dict[int, str] = {}
        self._stage_weights = (0.05, 0.75, 0.15)
        self._queue_active = False
        self._queue_rows: list[int] = []
        self._queue_file_done: set[tuple[int, int]] = set()
        self._queue_started_at = 0.0
        self._queue_pause_started_at: float | None = None
        self._queue_paused_seconds = 0.0
        self._queue_eta_seconds: float | None = None
        self._task_profiles: dict[int, dict] = {}
        self._clock_errors_by_path: dict[str, list[dict]] = {}
        self._frames_only_root = ""
        self._frames_only_names: dict[int, str] = {}
        self._join_task: _JoinTask | None = None
        self._merge_active: dict[str, _JoinTask] = {}
        self._merge_task_by_output: dict[str, dict] = {}
        self._repair_task: _PendingRepairTask | None = None
        self._audit_task: _AuditTask | None = None
        self._merge_tasks: list[dict] = []
        self._merge_view_set = ""
        self._armed_merge_sets: set[str] = set()
        self._merge_dispatch_cap = 0
        self._merge_ramp_generation = 0
        self._syncing_runtime_controls = False
        self._merge_overall_pct = 0
        self._frame_task_manifests: list[str] = []
        self._merge_queue: list[str] = []
        self._merge_current_folder = ""
        self._merge_run_root = ""
        self._merge_run_mode = ""
        self._merge_run_encoder = ""
        self._merge_run_settings: Settings | None = None
        self._merge_results: list[dict] = []
        self._merge_auto_scanned: set[str] = set()
        self._visible_set_folder = ""
        self._merge_probe_pool = None
        self._merge_probe_progress = {}
        self._merge_preflight_cache: dict[
            str, tuple[tuple, float, dict[str, MediaInfo]]] = {}
        self._auto_detect_done = False
        self._merge_paused = False
        self._merge_queue_paused = False
        self._merge_started_at = 0.0
        self._merge_stopped = False
        self._tray_icon: QSystemTrayIcon | None = None
        self.worker: JobWorker | None = None
        self._ahead: EncodeAhead | None = None
        self.last_job_dir = ""
        self._replan_timer = QTimer(self)
        self._replan_timer.setSingleShot(True)
        self._replan_timer.setInterval(280)
        self._replan_timer.timeout.connect(self.replan)
        self._endpoint_warm_timer = QTimer(self)
        self._endpoint_warm_timer.setSingleShot(True)
        self._endpoint_warm_timer.setInterval(450)
        self._endpoint_warm_timer.timeout.connect(self._start_endpoint_warm)
        self._queue_eta_timer = QTimer(self)
        self._queue_eta_timer.setInterval(1000)
        self._queue_eta_timer.timeout.connect(self._refresh_queue_progress)
        self._merge_refresh_timer = QTimer(self)
        self._merge_refresh_timer.setSingleShot(True)
        self._merge_refresh_timer.setInterval(350)
        self._merge_refresh_timer.timeout.connect(self._refresh_merge_views)
        self._idle_release_timer = QTimer(self)
        self._idle_release_timer.setSingleShot(True)
        self._idle_release_timer.setInterval(180_000)
        self._idle_release_timer.timeout.connect(self._release_idle_resources)
        self._idle_release_timer.start()
        self._frame_hold_key: int | None = None
        self._frame_hold_path = ""
        self._frame_hold_timer = QTimer(self)
        self._frame_hold_timer.setSingleShot(True)
        self._frame_hold_timer.timeout.connect(self._repeat_frame_key)

        self.setWindowTitle(f"{APP_NAME} {TOOL_VERSION}")
        self.setMinimumSize(1120, 700)
        avail = QApplication.primaryScreen().availableGeometry()
        self.resize(min(max(self.settings.window_w, 1660), max(1120, avail.width() - 40)),
                    min(max(self.settings.window_h, 980), max(700, avail.height() - 60)))
        self.setStyleSheet(dark_qss())
        # 恢复会话时会选中队列行并触发 on_select -> _reserve_preview；
        # 这个字段必须在 _build_ui/_apply_settings 之前就存在。
        self._preview_priority_until = 0.0
        self._build_ui()
        self._install_christmas_egg()
        self._apply_settings()
        self._restore_merge_session()
        for signal in (
                self.cmb_encoder.currentIndexChanged, self.cmb_preset.currentIndexChanged,
                self.sp_crf.valueChanged, self.sp_gpu.valueChanged,
                self.sp_conc.valueChanged, self.sp_scan_conc.valueChanged,
                self.ed_wallclock.textEdited, self.ck_verify.toggled,
                self.ck_strict_end_osd.toggled, self.ck_keep_pts.toggled,
                self.ck_land.toggled, self.ck_scan.toggled,
                self.ck_extract.toggled,
                self.ck_combined_frames_segment.toggled):
            signal.connect(self._reload_detail_settings)
        self._activate_phase("idle", log=False)
        self._visual_settings_changed()
        self._resource_timer = QTimer(self)
        self._resource_timer.setInterval(750)
        self._resource_timer.timeout.connect(self._sync_resource_budget)
        self._resource_timer.timeout.connect(self._service_priority_scan)
        self._resource_timer.timeout.connect(self._sync_performance_button)
        self._resource_timer.start()
        self._adaptive_timer = QTimer(self)
        self._adaptive_timer.setInterval(5_000)
        self._adaptive_timer.timeout.connect(self._refresh_adaptive_limits)
        self._adaptive_timer.start()
        self._phase_watchdog_empty_since = 0.0
        self._phase_watchdog_warn_at = {}
        self._phase_watchdog_timer = QTimer(self)
        self._phase_watchdog_timer.setInterval(15_000)
        self._phase_watchdog_timer.timeout.connect(self._phase_watchdog)
        self._phase_watchdog_timer.start()
        self._sync_resource_budget()
        self._install_shortcuts()
        QTimer.singleShot(0, self._apply_default_right_ratio)
        QTimer.singleShot(0, self._restore_set_queue)
        self.log("info", "就绪。添加视频后可预览切点；扫描状态显示在输入队列，选好任务后点该行「开始」。")
        self.log("info", "键盘：I/O 标起止（排完自动接下一段）｜空格播放｜←→ 短按逐帧、长按快览、Shift 1 秒、"
                         "Ctrl 5 秒｜1-4 切轨道｜Tab 跳段｜点右下「键位」看全部。",
                 detail=True)
        self.log("info", "轨道：Ctrl+滚轮以光标处缩放；放大后滚轮前后平移，"
                         "下方出现滚动条可拖动；双击段块放大到该段、双击空白复原。",
                 detail=True)

    def _install_shortcuts(self) -> None:
        """撤销 / 删除的键盘入口：标错一段不用再拿鼠标去点按钮。"""
        QShortcut(QKeySequence("Ctrl+Z"), self, self.undo_job)
        # 只绑在任务列表上：绑成窗口级会把时间轴的 Delete 抢走，轨道上就删不了段了
        for key in ("Delete", "Backspace"):
            sc = QShortcut(QKeySequence(key), self.tbl_jobs, self.del_job)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.tbl_jobs.itemSelectionChanged.connect(self._on_job_selected)
        self.tbl_jobs.cellClicked.connect(self._preview_job_row)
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
        kind = event.type()
        if ((kind == QEvent.Type.WindowDeactivate and obj is self)
                or kind == QEvent.Type.MouseButtonPress):
            self._stop_frame_hold()
        if kind == QEvent.Type.KeyRelease:
            if event.key() == self._frame_hold_key:
                if not event.isAutoRepeat():
                    self._stop_frame_hold()
                return True
        if kind != QEvent.Type.KeyPress:
            return super().eventFilter(obj, event)
        if (event.key() not in (Qt.Key.Key_Left, Qt.Key.Key_Right)
                or event.modifiers() != Qt.KeyboardModifier.NoModifier):
            self._stop_frame_hold()
        if QApplication.activeModalWidget() is not None:
            return super().eventFilter(obj, event)
        if (event.modifiers() & Qt.KeyboardModifier.ControlModifier
                and event.key() == Qt.Key.Key_S):
            self.save_current_tasks()
            return True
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
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down) and mod == Qt.KeyboardModifier.NoModifier:
            if self._item_focus() or self.cur_info is None:
                return False
            if not event.isAutoRepeat():
                self.set_mark("in" if key == Qt.Key.Key_Up else "out")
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
            direction = -1 if key == Qt.Key.Key_Left else 1
            if shift:
                self._nudge(float(direction))
                return True
            if mod != Qt.KeyboardModifier.NoModifier:
                return False
            if not event.isAutoRepeat() and allow_run("seek_preview"):
                self._stop_frame_hold()
                self._frame_hold_key = key
                self._frame_hold_path = self.cur_path
                self.vplayer.step_frame(direction)
                self._frame_hold_timer.start(300)
            return True
        if key in (Qt.Key.Key_Home, Qt.Key.Key_End):
            if self._item_focus() or self.cur_info is None:
                return False
            self.seek_preview(0.0 if key == Qt.Key.Key_Home
                              else (self.timeline.duration
                                    or self.cur_info.duration))
            return True
        digit = {Qt.Key.Key_1: 0, Qt.Key.Key_2: 1, Qt.Key.Key_3: 2, Qt.Key.Key_4: 3}
        if key in digit:
            if self._editing_focus():
                return False
            return self._switch_track(digit[key], set_master=True)
        if key == Qt.Key.Key_Tab:
            # 只在预览区/时间轴上抢 Tab（那里本来也没有需要 Tab 切换的控件）
            fw = QApplication.focusWidget()
            if fw is not None and fw in (self.timeline, self.vplayer):
                return self._jump_segment(not shift)
        return False

    def _repeat_frame_key(self) -> None:
        if (self._frame_hold_key is None or self._frame_hold_path != self.cur_path
                or self.cur_info is None or QApplication.activeModalWidget() is not None
                or self._text_focus() or self._item_focus()):
            self._stop_frame_hold()
            return
        direction = -1 if self._frame_hold_key == Qt.Key.Key_Left else 1
        fps = self.cur_info.fps_float or 25.0
        interval = 100 if self._low_spec else 75
        self.vplayer.step_frame(direction * max(2, round(fps * interval / 500)), repeat=True)
        self._frame_hold_timer.start(interval)

    def _stop_frame_hold(self) -> None:
        if self._frame_hold_key is None:
            return
        self._frame_hold_key = None
        self._frame_hold_timer.stop()
        self.vplayer.stop_frame_repeat()

    def _nudge(self, delta: float) -> None:
        """按秒前后定位，用于 Shift 和 Ctrl 方向键。"""
        if self.cur_info is None:
            return
        target = max(0.0, min(
            float(self.timeline.playhead) + float(delta),
            float(self.timeline.duration or self.cur_info.duration)))
        self.seek_preview(target, immediate=True)

    def _switch_track(self, index: int, *, set_master: bool = False) -> bool:
        """切换预览。数字键同时更新主镜头。"""
        tracks = self.timeline.tracks
        if len(tracks) < 2:
            return False
        index %= len(tracks)
        key = tracks[index].key
        if not key:
            return False
        if index != self.timeline.active:
            previous = getattr(self, "_suppress_master_sync", False)
            self._suppress_master_sync = not set_master
            try:
                self._on_track_clicked(key)
            finally:
                self._suppress_master_sync = previous
        if set_master and key in self.rows:
            self._set_master_path(key)
        return True

    def _set_master_path(self, path: str) -> bool:
        """切轨/点输入栏时，把主镜头下拉同步到同一路。"""
        if not path or path not in self.rows:
            return False
        index = self.cmb_master.findData(path)
        if index < 0:
            return False
        if self.cmb_master.currentIndex() != index:
            self.cmb_master.setCurrentIndex(index)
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
            "I / ↑       设为起点\n"
            "O / ↓       设为终点（成功加入任务后清除起止标记）\n"
            "回车        把当前起止排进任务\n"
            "Esc         清掉起止标记（任务不动）\n"
            "← →         短按逐帧，长按快速浏览（Shift 1 秒，Ctrl 5 秒）\n"
            "Home / End  跳到片头 / 片尾\n"
            "1 2 3 4     切换预览和主镜头\n"
            "Ctrl+Tab    切到下一路轨道\n"
            "Tab         跳到下一个段块开头（Shift+Tab 跳上一个）\n"
            "Ctrl+Z      撤销一步（标记与任务列表一起回退）\n"
            "Ctrl+S      全局保存合成、分段抽帧和扫描任务\n"
            "Ctrl+滚轮   缩放时间轴；放大后滚轮前后平移\n"
            "Delete      删掉轨道上选中的段（也在任务表里删选中行）")

    def _on_job_selected(self) -> None:
        """任务列表选中某条时，点亮它的第一段。"""
        self._resync_selection()
        self._sync_tracks()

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

    def _preview_job_row(self, row: int, col: int) -> None:
        """用户点任务表定位预览，程序恢复或重选列表时不移动播放头。"""
        if (col == 6 or QApplication.keyboardModifiers() &
                (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)):
            return
        if col == 5 and (row in self._task_results or self._task_issues.get(row)):
            self._show_job_result(row)
            return
        parts = self._job_segment_indices(row)
        if not parts:
            return
        self._reset_preview_quality(reopen=True)
        if col == 4 and len(parts) > 1:
            menu = QMenu(self)
            self._add_job_segment_actions(menu, row, parts)
            item = self.tbl_jobs.item(row, col)
            pos = self.tbl_jobs.visualItemRect(item).bottomLeft()
            menu.exec(self.tbl_jobs.viewport().mapToGlobal(pos))
            return
        self._seek_job_segment(parts[0])

    def _job_segment_indices(self, row: int) -> list[int]:
        if not self.cur_path or not self.cur_info:
            return []
        return [i for i, owner in enumerate(self._seg_owner)
                if owner == row and i < len(self.cur_segments)]

    def _add_job_segment_actions(self, menu: QMenu, row: int, parts: list[int]) -> None:
        statuses: dict[int, list[str]] = {}
        locations = self._task_output_locations.get(row, []) if self._jobs_running_in_other_set is None else []
        for _, meta in locations:
            for entry in rows_from_payload(load_payload(meta) or {}):
                statuses.setdefault(entry.seg_index, []).append(entry.status)
        for number, index in enumerate(parts, 1):
            results = statuses.get(number, [])
            done = sum(status in ("done", "skipped") for status in results)
            status = f"已输出 {done}/{len(results)} 路" if results else "未核对"
            _, _, label = self._segment_text(index).partition(" 段 ")
            action = menu.addAction(f"第 {number} 段 · {label} · {status}")
            action.triggered.connect(lambda _checked=False, i=index: self._on_segment_clicked(i))

    def _seek_job_segment(self, index: int) -> None:
        if self.cur_path and self.cur_info and 0 <= index < len(self.cur_segments):
            self.timeline.set_selected_segment(index)
            start = self._display_from_local(self.cur_path, self.cur_segments[index].start)
            self.seek_preview(start, immediate=True)

    def _select_job(self, row: int | None) -> None:
        """选中任务列表第 row 条（顺带点亮它对应的段块）；None / 越界 = 全清。"""
        if row is None or not (0 <= row < len(self._jobs)):
            self.tbl_jobs.clearSelection()
            self.timeline.set_selected_segment(None)
            return
        self.tbl_jobs.selectRow(row)

    def _sync_jobs(self, *, preserve_progress: bool = False,
                   reconcile: bool = False, reload_results: bool = True,
                   reuse_set_state: bool = False) -> None:
        """任务列表改动后只走这一个口：表格、轨道段块、选中态一次对齐。"""
        self._number_duplicate_jobs()
        if reload_results:
            self._reload_job_results(
                preserve_progress=preserve_progress, reconcile=reconcile,
                reuse_set_state=reuse_set_state)
        self._refresh_jobs()
        self.replan()

    def _job_output_refs(self, row: int, root: str) -> list[list[str]]:
        job = self._jobs[row]
        refs = list(reversed(output_refs(job.get("output_refs"))))
        if self.files:
            current = task_output_ref(root, self.files, job, self._job_no(job, row + 1))
            refs = [current, *[r for r in refs if r != current]]
        return refs

    def _remember_job_output(self, row: int) -> None:
        """改设置前保留旧身份，重试仍使用任务表上的新设置。"""
        if not self.files:
            return
        refs = self._job_output_refs(row, self._current_segment_output())
        self._jobs[row]["output_refs"] = list(reversed(refs))

    def _reload_job_results(self, *, preserve_progress: bool = False,
                            reconcile: bool = False, reuse_set_state: bool = False) -> None:
        background_running = self._jobs_running_in_other_set is not None
        viewing_background_set = self._viewing_background_set()
        current_keys = {
            os.path.normcase(os.path.abspath(path)) for path in self.files}
        active_keys = {
            os.path.normcase(os.path.abspath(path)) for path in self._active_paths}
        worker_view = bool(
            self.worker is not None and current_keys and current_keys == active_keys)
        # 普通任务表整理保留当前内存里的失败/待调整；只有切套或显式核对时，
        # 才丢掉缓存并完全以目标套磁盘产物为准。
        if (self._task_progress_active and not background_running
                and not worker_view and not reconcile):
            return
        if not self.files or not self._jobs:
            self._task_progress_values.clear()
            self._task_results.clear()
            self._task_output_locations.clear()
            self._task_issues.clear()
            self._task_result_roots.clear()
            return
        root = self._output_root_for_current_set()
        current_result_root = os.path.normcase(os.path.abspath(root))
        stale_results = bool(self._task_result_roots) and any(
            os.path.normcase(os.path.abspath(result_root)) != current_result_root
            for result_root in self._task_result_roots.values())
        live_row = -1
        if worker_view or viewing_background_set:
            live_row = self._task_ui_row(self._current_task_index)
            if not (0 <= live_row < len(self._jobs)):
                live_row = -1
        live_issues = self._task_issues.get(live_row)
        live_locations = self._task_output_locations.get(live_row)
        live_progress = self._task_progress_values.get(live_row) if live_row >= 0 else None
        # 界面与后台执行共用同一份状态时，清空会抹掉正在跑的实时进度。
        shared_background = (self._background_session is not None
                             and self._task_progress_values is self._background_state.progress)
        if not reuse_set_state and (reconcile or not preserve_progress
                                    or (viewing_background_set and not shared_background)
                                    or stale_results):
            self._task_progress_values.clear()
            self._task_results.clear()
            self._task_output_locations.clear()
            self._task_issues.clear()
            self._task_result_roots.clear()
        if isinstance(live_progress, int) and live_row not in self._task_progress_values:
            self._task_progress_values[live_row] = live_progress
        if live_issues:
            self._task_issues[live_row] = live_issues
        if live_locations:
            self._task_output_locations[live_row] = live_locations
        saved_states = self._saved_task_states(root)
        for row in range(len(self._jobs)):
            # 正在写的活动行由 worker 信号实时维护，不拿尚未完成的文件判失败。
            if row == live_row:
                continue
            if (reuse_set_state or (not reconcile and preserve_progress)) and row in self._task_results:
                continue
            saved = self._read_saved_job_result(row, root)
            if saved is None:
                job = self._jobs[row]
                entry = saved_states.get(self._set_job_key(job, self.files))
                result = entry.get("result") if isinstance(entry, dict) else ""
                if result == "completed":
                    # 有完成记录但本次核对找不到实际产物，不能继续显示完成。
                    self._task_results[row] = "failed"
                    self._task_result_roots[row] = root
                    self._task_progress_values[row] = 100
                elif result in ("pending", "failed", "stopped", "held"):
                    self._task_results[row] = result
                    self._task_result_roots[row] = root
                    self._task_progress_values[row] = 100
                continue
            status, ref = saved
            normalized = (
                "pending"
                if status.result == "failed" and status.issues
                and all(issue[4] for issue in status.issues)
                else status.result)
            self._task_results[row] = normalized
            self._task_output_locations[row] = status.locations
            self._task_result_roots[row] = ref[0]
            if status.issues:
                self._task_issues[row] = {
                    (data[0], data[1]): _TaskIssue(*data) for data in status.issues}
            if normalized in ("completed", "pending", "failed", "stopped", "held"):
                self._task_progress_values[row] = 100

    def _output_root_for_current_set(self, root: str = "") -> str:
        """优先使用已确认的当前套目录，避免素材时间戳变化后状态读错目录。"""
        current_keys = {
            os.path.normcase(os.path.abspath(path)) for path in self.files}
        for candidate in (self._visible_set_folder, self._last_batch):
            candidate = os.path.abspath(candidate) if candidate else ""
            if not candidate or not current_keys:
                continue
            snapshot = self._read_set(batch_dir=candidate)
            saved_files = (snapshot or {}).get("files")
            if not isinstance(saved_files, list):
                continue
            saved_keys = {
                os.path.normcase(os.path.abspath(path)) for path in saved_files
                if isinstance(path, str)}
            if current_keys == saved_keys:
                return candidate
        return self._current_segment_output(root)

    def _read_saved_job_result(self, row: int, root: str):
        job = self._jobs[row]
        count = int(job.get("count") or 1)
        refs = self._job_output_refs(row, root)
        # 旧快照可能没记录切换前的主镜头，按已有成品身份核对。
        alternatives = (task_output_ref(root, self.files, {**job, "master": master},
                                        self._job_no(job, row + 1))
                        for master in ("", *self.files) if master != job.get("master"))
        for ref in [*refs, *(candidate for candidate in alternatives if candidate not in refs)]:
            try:
                status = read_task_output_status(ref, self.files, count)
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                self.log("warn", f"读取任务输出状态失败：{ref[0]}，{exc}")
                continue
            if status is not None:
                if ref not in refs:
                    job["output_refs"] = [*output_refs(job.get("output_refs")), ref]
                return status, ref
        return None

    def _saved_task_states(self, root: str) -> dict:
        """读取每套持久化的任务终态，作为无成品任务的失败/待调整兜底。"""
        data = self._read_set(batch_dir=root) if root else None
        states = (data or {}).get("task_states")
        return states if isinstance(states, dict) else {}

    def _update_saved_task_states(self, root: str, files,
                                  jobs: list[dict], result: str | None, *,
                                  task_keys: tuple[str, ...] = ()) -> bool:
        """按稳定任务身份写入或清除终态，不依赖当前页面正在显示哪一套。"""
        if not root or not os.path.isdir(root):
            return False
        keys = set(task_keys) or {self._set_job_key(job, files) for job in jobs}
        if not keys:
            return True
        for _attempt in range(2):
            data = self._read_set(batch_dir=root)
            if data is None:
                return False
            states = data.get("task_states")
            states = dict(states) if isinstance(states, dict) else {}
            if result is None:
                for key in keys:
                    states.pop(key, None)
            else:
                now = time.strftime("%Y-%m-%d %H:%M:%S")
                for key in keys:
                    states[key] = {"result": result, "updated_at": now}
            context = {
                key: value for key, value in data.items()
                if key not in ("version", "rev", "saved_at", "clean", "manual",
                               "timeline_axis", "jobs", "marks", "files")}
            context["task_states"] = states
            marks = data.get("marks") if marks_are_compatible(data) else {}
            ok, _message = self._stage_set(
                data.get("jobs") or [], marks or {}, data.get("files") or [],
                batch_dir=root, context=context,
                expected_rev=int(data.get("rev") or 0))
            if ok:
                return True
        return False

    def _read_set(self, *, batch_dir: str) -> dict | None:
        draft = self._set_drafts.get(self._merge_set_key(batch_dir))
        data = deepcopy(draft) if draft is not None else with_scan_records(
            batch_dir, load_session_snapshot(batch_dir=batch_dir))
        if data:
            self._fill_cached_clocks(data.get("scan_records"))
        return data

    @staticmethod
    def _fill_cached_clocks(records) -> None:
        # 旧版后台只扫码流时，完整时钟可能只存在按素材路径、大小和时间匹配的缓存中。
        if not isinstance(records, dict):
            return
        for path, record in records.items():
            if (not isinstance(record, dict) or not record.get("defect_done")
                    or record.get("anchor") or record.get("clock_failed") or "clock_done" in record):
                continue
            anchor = load_cached_clock(path)
            if anchor and anchor.ok and anchor.scanned:
                record.update(clock_done=True, clock_failed=False, anchor=anchor.to_dict())
                record.setdefault("jumps", anchor.missing_time_events())

    def _stage_set(self, jobs, marks, files, *, batch_dir: str, context=None,
                   expected_rev=None) -> tuple[bool, str]:
        """切套、扫描和执行只更新窗口内的副本，不改手动保存的文件。"""
        key = self._merge_set_key(batch_dir)
        if not key:
            return False, "未选择素材套"
        previous = self._set_drafts.get(key)
        if previous is not None and expected_rev is not None and previous["rev"] != expected_rev:
            return False, "任务已更新"
        self._draft_paths[key] = batch_dir
        self._set_drafts[key] = deepcopy({
            **(context or {}), "jobs": jobs, "marks": marks, "files": list(files),
            "timeline_axis": TIMELINE_AXIS, "rev": (previous or {}).get("rev", 0) + 1})
        return True, ""

    def save_current_tasks(self) -> bool:
        """手动保存所有已编辑套、合成页和未完成队列。"""
        if getattr(self, "_switching", False):
            return False
        errors = []
        folder = ""
        if self.files:
            output = self.ed_out.text().strip() or output_root()
            try:
                folder = self._output_root_for_current_set(output)
                if self._merge_set_key(folder) == self._merge_set_key(output):
                    folder = source_set_dir(output, self.files, create=True)
                if not self._save_set_tasks(folder, self._jobs):
                    errors.append(f"{folder} 素材套不一致")
            except OSError as exc:
                errors.append(f"{output} {exc}")
        folder_failed = bool(errors)
        scan = self._active_set_scan
        if scan and not self._scan_visible() and self._set_scan_updates:
            if not self._stage_completed_scan(scan):
                errors.append(f"{scan.folder} 扫描结果合并失败")
        drafts = {self._draft_paths[key]: data for key, data in self._set_drafts.items()}
        if folder_failed:
            drafts.pop(folder, None)
        if not self.files and self._jobs:
            drafts[""] = dict(self._session_context(), jobs=self._jobs, files=[],
                              marks={"in": self.mark_in, "out": self.mark_out})
        # 恢复的排队任务可能没有打开过对应的界面。
        work = self._unfinished_work()
        known = {self._merge_set_key(path) for path in drafts}
        if folder_failed and folder:
            known.add(self._merge_set_key(folder))
        for item in sorted(work, key=lambda w: not isinstance(w, _SetOutput)):
            if isinstance(item, _SetMerge) or not item.folder:
                continue
            key = self._merge_set_key(item.folder)
            if key not in known:
                data = self._read_set(batch_dir=item.folder) or {}
                if data and set(data.get("files", [])) != set(item.files):
                    errors.append(f"{item.folder} 素材套不一致")
                    continue
                data.update(files=list(item.files))
                if isinstance(item, _SetOutput):
                    data["jobs"] = item.jobs
                drafts[item.folder] = data
                known.add(key)
        total = 0
        for path, data in drafts.items():
            jobs = data.get("jobs") or []
            context = {k: v for k, v in data.items() if k not in (
                "jobs", "files", "marks", "version", "rev", "saved_at", "manual", "clean", "timeline_axis")}
            try:
                ok, msg = save_session_snapshot(
                    jobs, data.get("marks") or {}, data["files"], manual=True,
                    batch_dir=path, context=context)
            except (OSError, ValueError, TypeError) as exc:
                ok, msg = False, str(exc)
            if ok:
                total += len(jobs)
                self.log("ok", f"已保存「{os.path.basename(path) or '当前会话'}」"
                               f"任务 {len(jobs)} 条，扫描记录 {len(data.get('scan_records') or {})} 路")
                if path:
                    self._remember_source_set(path)
            else:
                errors.append(f"{path} {msg}")
        merge = self._merge_session_data()
        ok, msg = save_merge_session(merge)
        if not ok:
            errors.append(f"合成 {msg}")
        self._track_running_queue = True
        ok, msg = self._save_set_queue()
        if not ok:
            errors.append(f"排队 {msg}")
        if errors:
            self.status_label.setText("任务保存失败：" + "；".join(errors))
            self.log("warn", self.status_label.text())
            return False
        if folder or self._jobs:
            self.settings.last_manual_set = folder
        if save_settings(self.collect_settings()) is False:
            self.status_label.setText("任务已写入，但恢复设置保存失败，请检查配置目录")
            self.log("warn", self.status_label.text())
            return False
        scans = sum(isinstance(item, _SetScan) for item in work)
        merge_counts = Counter(self._merge_task_root(t) for t in self._merge_tasks)
        self.status_label.setText(
            f"已保存 {total} 条任务 · 分段 {len(drafts)} 套 · 合成记录 {len(self._merge_tasks)} 路"
            f"（运行 {len(self._merge_active)} 路） · 扫描排队及运行 {scans} 套")
        for root, count in merge_counts.items():
            self.log("info", f"合成记录 {count} 路 · {root}")
        self.log("ok", self.status_label.text())
        return True

    def _merge_session_data(self) -> dict:
        return {"tasks": self._merge_tasks, "view": self._merge_view_set,
                "root": self.ed_merge_root.text(), "mode": self.cmb_merge_mode.currentData(),
                "encoder": self.cmb_merge_encoder.currentData()}

    def _restore_merge_session(self) -> None:
        data = load_merge_session()
        if not data:
            return
        tasks = [task for task in data["tasks"] if isinstance(task, dict) and task.get("folder")]
        for task in tasks:
            if task.get("status") in ("处理中", "已排队", "已暂停"):
                task.update(status="待处理", progress="0%")
            if "input_signature" in task:
                task["input_signature"] = [tuple(sig) for sig in task["input_signature"]]
            if task.get("status") == "完成" and not os.path.isfile(task.get("output") or ""):
                task.update(status="待处理", progress="0%")
        self._upsert_merge_tasks(tasks, "")
        if data.get("root"):
            self.ed_merge_root.setText(data["root"])
        for name, combo in (("mode", self.cmb_merge_mode), ("encoder", self.cmb_merge_encoder)):
            index = combo.findData(data.get(name))
            if index >= 0:
                combo.setCurrentIndex(index)
        self._show_merge_set(data.get("view") or "")

    @staticmethod
    def _serialize_scan_record(data: dict) -> dict:
        record = {
            key: data.get(key)
            for key in ("jumps", "defects", "freezes", "sub", "integrity",
                        "duration", "fps", "done", "clock_done",
                        "clock_failed", "defect_done", "defect_failed", "selection_map",
                        "visual", "timing", "visual_engine", "scan_signature", "scan_ignored", "scan_profile")
            if key in data
        }
        anchor = data.get("anchor")
        if isinstance(anchor, ClockAnchor):
            record["anchor"] = anchor.to_dict()
        elif isinstance(anchor, dict):
            record["anchor"] = anchor
        return record

    def _session_context(self) -> dict:
        selected_rows = sorted({i.row() for i in self.tbl_jobs.selectedIndexes()})
        selected_job_no = None
        if selected_rows and 0 <= selected_rows[0] < len(self._jobs):
            selected_job_no = self._job_no(
                self._jobs[selected_rows[0]], selected_rows[0] + 1)
        scan_records = {}
        for path, data in self._track_data.items():
            if path not in self.files or not isinstance(data, dict):
                continue
            scan_records[path] = self._serialize_scan_record(data)
        self._fill_cached_clocks(scan_records)
        view = (self.timeline.playhead, self.timeline.view_start, self.timeline.view_span)
        if self._pending_set_view and self._pending_set_view[0] == self.cur_path:
            view = self._pending_set_view[1:]
        return {
            "active_file": self.cur_path or "",
            "master_file": self.cmb_master.currentData() or "",
            "active_tab": int(self.tabs.currentIndex()),
            "selected_job_no": selected_job_no,
            "selected_segment": self.timeline.sel_segment,
            "timeline_view": {
                "playhead": view[0],
                "start": view[1],
                "span": view[2],
            },
            "scan_records": scan_records,
            "clock_errors": {path: events for path, events in self._clock_errors_by_path.items()
                             if path in self.files},
            "settings": {
                **{field.name: getattr(self.settings, field.name) for field in fields(Settings)},
                "combined_frames_from_segment": self.ck_combined_frames_segment.isChecked(),
            },
            "output_root": self.ed_out.text().strip() or output_root(),
        }

    def _save_set_tasks(self, root: str, jobs: list[dict],
                        files: list[str] | tuple[str, ...] | None = None) -> bool:
        source_files = list(files) if files is not None else list(self.files)
        coherent = self._coherent_source_files(root, jobs, source_files)
        if coherent is None:
            self.log(
                "error",
                f"拒绝保存串套快照：{os.path.basename(root)} 的任务主镜头"
                "与输入素材不属于同一套")
            self._refresh_source_set_header()
            return False
        if {os.path.normcase(os.path.abspath(p)) for p in coherent} != {
                os.path.normcase(os.path.abspath(p)) for p in source_files}:
            self.log(
                "warn",
                f"快照素材已按任务主镜头纠正：{os.path.basename(root)}")
            source_files = coherent
        context = self._session_context()
        existing = self._read_set(batch_dir=root)
        states = (existing or {}).get("task_states")
        if isinstance(states, dict):
            context["task_states"] = states
        ok, msg = self._stage_set(
            jobs, {"in": self.mark_in, "out": self.mark_out}, source_files,
            batch_dir=root, context=context)
        if not ok:
            self.log("warn", f"本套任务快照保存失败：{msg}")
        else:
            self._remember_source_set(root)
        self._refresh_source_set_header()
        return ok

    def _coherent_source_files(self, root: str, jobs: list[dict],
                               files: list[str] | tuple[str, ...]):
        """返回能与任务主镜头对应的素材列表；无法安全判断时返回 None。"""
        current = [os.path.abspath(str(path)) for path in files if path]
        if not current or not jobs:
            return current
        current_keys = {os.path.normcase(path) for path in current}
        masters = []
        for job in jobs:
            raw = str(job.get("master") or "").strip()
            if not raw:
                continue
            path = os.path.abspath(
                raw if os.path.isabs(raw)
                else os.path.normpath(os.path.join(root, raw)))
            masters.append(path)
        if not masters or all(os.path.normcase(path) in current_keys for path in masters):
            return current
        parents = Counter(os.path.dirname(path) for path in masters)
        parent, count = parents.most_common(1)[0]
        if count < max(1, len(masters) // 2 + len(masters) % 2):
            return None
        root_tag = os.path.basename(os.path.normpath(root))
        source_tag = os.path.basename(os.path.normpath(parent))
        if root_tag.isdigit() and source_tag.isdigit() and root_tag != source_tag:
            return None
        wanted_names = {os.path.basename(path) for path in masters}
        candidates = []
        try:
            for name in os.listdir(parent):
                path = os.path.join(parent, name)
                if not os.path.isfile(path):
                    continue
                if name in wanted_names or camera_tag(name):
                    candidates.append(path)
        except OSError:
            return None
        if not wanted_names.issubset({os.path.basename(path) for path in candidates}):
            return None
        candidates.sort(key=lambda path: (_CAM_ORDER.get(camera_tag(path), 9),
                                          os.path.basename(path).lower()))
        return candidates

    def restore_set_tasks(self) -> None:
        if not allow_run("restore_set_tasks"):
            return
        if self._task_is_running():
            self.log("warn", "请在处理结束后恢复任务。")
            return
        if not self.files:
            QMessageBox.information(self, "恢复本套任务", "请先拖入这套素材。")
            return
        output = self.ed_out.text().strip() or output_root()
        root = self._output_root_for_current_set(output)
        data = load_session_snapshot(batch_dir=root)
        self._restore_set_task_list(root, data)

    def _restore_set_task_list(self, root: str, data: dict | None, *,
                               confirm: bool = True) -> None:
        jobs = (data or {}).get("jobs")
        if not isinstance(jobs, list) or not jobs:
            QMessageBox.information(self, "恢复本套任务", "没有找到这套素材的任务快照。")
            return
        restored = []
        files = {os.path.normcase(os.path.realpath(p)): p for p in self.files}
        for job in jobs:
            if not isinstance(job, dict):
                continue
            text = str(job.get("ranges") or "")
            try:
                pairs = job_clock_ranges(job)
            except ValueError:
                continue
            if not pairs:
                continue
            master = str(job.get("master") or "")
            master_key = os.path.normcase(os.path.realpath(master)) if master else ""
            no = str(job.get("no") or "")
            restored.append({
                "no": int(no) if no.isdecimal() else len(restored) + 1,
                "name": str(job.get("name") or ""), "ranges": text,
                "master": files.get(master_key, ""),
                "label": str(job.get("label") or self._range_label(text, True)), "count": len(pairs),
                "master_selection": job.get("master_selection"),
                "output_refs": output_refs(job.get("output_refs")),
            })
        if not restored:
            QMessageBox.warning(self, "恢复本套任务", "快照里没有有效的分段任务。")
            return
        if confirm and (self._jobs or self.mark_in is not None or self.mark_out is not None):
            answer = QMessageBox.question(
                self, "恢复本套任务",
                f"从「{os.path.basename(root)}」恢复 {len(restored)} 条任务？"
                "这会替换当前任务列表和临时标记，可用 Ctrl+Z 撤销。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._snapshot()
        self._jobs = restored
        self.clear_marks()
        self._clear_track_selection()
        if confirm:
            self._sync_jobs()
        self.log("ok", f"已从「{os.path.basename(root)}」恢复 {len(restored)} 条任务")
        self.status_label.setText(f"已恢复 {len(restored)} 条任务")

    def _refresh_source_set_header(self) -> None:
        if not hasattr(self, "lbl_source_set") or not hasattr(self, "ed_out"):
            return
        output = self.ed_out.text().strip() or output_root()
        batch = self._current_segment_output(output)
        name = (os.path.basename(batch) if batch != output else
                os.path.basename(os.path.dirname(self.files[0])) if self.files else "未分配")
        count = len(self.files)
        label = f"当前套：{name}" + (f" · {count} 路" if count else "")
        if self._jobs_running_in_other_set is not None:
            label += f" · 后台处理中：{os.path.basename(self._last_batch)}"
        scan = self._active_set_scan
        if scan and not self._viewing_set(scan):
            label += f" · 后台扫描：{os.path.basename(scan.folder)}"
        if self._current_set_work(_SetScan):
            label += " · 扫描已排队"
        if self._waiting_set_output():
            label += " · 任务已排队"
        if self._current_set_work(_SetMerge):
            label += " · 合并已排队"
        self.lbl_source_set.setText(label)
        self.lbl_source_set.setToolTip(batch)
        self.btn_open_source_set.setEnabled(batch != output)
        active, pending = self._task_center_counts()
        if hasattr(self, "btn_set_queue"):
            self.btn_set_queue.setText(f"任务 {active + pending}")
            self.btn_set_queue.setEnabled(bool(active or pending))
        self._refresh_task_center_button(active, pending)

    def _task_center_counts(self) -> tuple[int, int]:
        active = int(self.worker is not None)
        active += int(self._active_set_scan is not None)
        active += len(self._merge_active)
        active += int(self._repair_task is not None)
        active += int(self._audit_task is not None)
        pending = len(self._set_work) + len(self._merge_queue)
        if self._pending_job_rows and not self._waiting_set_output():
            pending += len(self._pending_job_rows)
        return active, pending

    def _refresh_task_center_button(self, active: int, pending: int) -> None:
        if not hasattr(self, "btn_task_center"):
            return
        self.btn_task_center.setText(f"运行 {active} · 排队 {pending}")
        self.btn_task_center.setEnabled(bool(active or pending))
        self.btn_task_center.setToolTip(
            f"正在运行 {active} 项，等待 {pending} 项\n点击查看任务中心和预计等待")

    def _notify_completion(self, title: str, message: str) -> None:
        """窗口不在前台时给出系统通知，前台只保留状态栏反馈。"""
        foreground = self.isVisible() and self.isActiveWindow() and not self.isMinimized()
        if foreground:
            return
        QApplication.alert(self)
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        if self._tray_icon is None:
            self._tray_icon = QSystemTrayIcon(self.windowIcon(), self)
        self._tray_icon.show()
        self._tray_icon.showMessage(
            title, message, QSystemTrayIcon.MessageIcon.Information, 6000)

    @staticmethod
    def _work_title(work) -> str:
        folder = str(getattr(work, "folder", "") or "")
        if not folder:
            files = tuple(getattr(work, "files", ()) or ())
            folder = os.path.dirname(files[0]) if files else ""
        return os.path.basename(os.path.normpath(folder)) if folder else "未命名"

    @staticmethod
    def _work_source_tag(work) -> str:
        if isinstance(work, _SetMerge):
            return (os.path.basename(os.path.normpath(work.folder))
                    if work.folder else "-")
        files = tuple(getattr(work, "files", ()) or ())
        if not files:
            return "-"
        folder = os.path.dirname(str(files[0]))
        return os.path.basename(os.path.normpath(folder)) or "-"

    def _scan_remaining_eta(self) -> float | None:
        done = int(self._rescan_done or 0)
        total = int(self._rescan_total or 0)
        if done <= 0 or total <= done or not self._rescan_started_at:
            return None
        elapsed = max(0.0, time.monotonic() - self._rescan_started_at)
        return elapsed / done * (total - done)

    def _merge_remaining_eta(self) -> float | None:
        pcts = []
        for task in self._merge_task_by_output.values():
            pcts.append(self._merge_progress_pct(task))
        if not pcts or not self._merge_started_at:
            return None
        progress = sum(pcts) / len(pcts)
        if progress <= 0:
            return None
        elapsed = max(0.0, time.monotonic() - self._merge_started_at)
        return elapsed * (100.0 - progress) / progress

    def _active_eta_seconds(self) -> float | None:
        values = []
        if self.worker is not None or self._pending_job_rows:
            if self._queue_pause_started_at is not None or self._batch_queue_paused:
                return None
            values.append(self._queue_eta_seconds)
        if self._active_set_scan is not None:
            values.append(self._scan_remaining_eta())
        if self._merge_active or self._merge_queue:
            values.append(self._merge_remaining_eta() if not self._merge_queue
                          and not (self._merge_paused or self._merge_queue_paused) else None)
        if self._audit_task is not None or self._repair_task is not None or None in values:
            return None
        return max(values, default=0.0)

    def _queued_work_seconds(self, work) -> float | None:
        if not isinstance(work, _SetOutput):
            return None
        rate = self._task_eta_rate()
        if (not rate or rate <= 0 or selected_encoder(work.settings) != selected_encoder(self.settings)
                or work.settings.extract_frames != self.settings.extract_frames):
            return None
        span = 0.0
        for job, _retry in work.requested:
            selection = marked_master_range(job)
            try:
                ranges = [selection[1]] if selection else job_clock_ranges(job)
            except (TypeError, ValueError):
                return None
            span += sum(max(0.0, end - start) for start, end in ranges)
        return span * rate if span > 0 else None

    def _queue_wait_text(self, position: int, seconds: float | None) -> str:
        if seconds is None:
            return f"排第 {position + 1} 位 · 待估"
        if seconds < 30:
            return "即将开始"
        return self._remaining_text(seconds).replace("剩余 ", "约 ") + "后"

    def _task_center_rows(self) -> list[dict]:
        rows: list[dict] = []
        if self.worker is not None:
            batch = os.path.basename(os.path.normpath(
                self._last_batch or (os.path.dirname(self._active_paths[0])
                                     if self._active_paths else "")))
            rows.append({
                "status": "运行中", "kind": "分段/抽帧", "set": batch or "-",
                "detail": f"{len(self._active_paths or self.files)} 路",
                "eta": self._remaining_text(self._queue_eta_seconds),
                "work": None,
                "folder": self._last_batch,
            })
        if self._active_set_scan is not None:
            scan = self._active_set_scan
            running = len(self._rescan_inflight)
            queued = len({path for path, _kind in self._rescan_queue})
            rows.append({
                "status": "运行中", "kind": "分段前精扫" if scan.output_prerequisite else "扫描",
                "set": self._work_source_tag(scan),
                "detail": (f"跑 {running} 路 · 等 {queued} 路 · "
                           f"额度 {self._rescan_limit} 路 · "
                           + self._priority_label()),
                "eta": self._remaining_text(self._scan_remaining_eta()),
                "work": None,
                "folder": scan.folder,
            })
        for key, task in self._merge_task_by_output.items():
            rows.append({
                "status": task.get("status") or "处理中", "kind": "合并",
                "set": os.path.basename(os.path.dirname(key)),
                "detail": os.path.basename(key),
                "eta": self._remaining_text(self._merge_remaining_eta()),
                "work": None,
                "folder": os.path.dirname(key),
            })
        if self._repair_task is not None:
            rows.append({"status": "运行中", "kind": "待调整复验", "set": "-",
                         "detail": "检查并回迁", "eta": "剩余 --",
                         "work": None, "folder": ""})
        if self._audit_task is not None:
            rows.append({"status": "运行中", "kind": "输出验收", "set": "-",
                         "detail": "生成验收报告", "eta": "剩余 --",
                         "work": None, "folder": ""})
        for position, folder in enumerate(self._merge_queue):
            rows.append({
                "status": "已排队", "kind": "合并",
                "set": os.path.basename(os.path.dirname(os.path.normpath(folder))),
                "detail": os.path.basename(os.path.normpath(folder)),
                "eta": self._queue_wait_text(position, None), "work": None,
                "folder": "",
            })
        wait_seconds = self._active_eta_seconds()
        work_order = list(self._set_work)
        work_order.sort(key=lambda work: not isinstance(work, self._priority_kind()))
        for position, work in enumerate(work_order, start=len(self._merge_queue)):
            if isinstance(work, _SetScan):
                kind = "扫描"
                detail = "精扫选中镜头" if work.fine_path else f"{len(work.files)} 路"
            elif isinstance(work, _SetMerge):
                kind = "合并"
                detail = f"{len(work.tasks)} 个镜头"
            else:
                kind = "分段输出"
                detail = f"{len(work.requested)} 条任务" + (" · 先精扫当前镜头" if work.fine_path else "")
            rows.append({
                "status": "已排队", "kind": kind, "set": self._work_source_tag(work),
                "detail": detail, "eta": self._queue_wait_text(position, wait_seconds),
                "work": work, "folder": work.folder,
            })
            duration = self._queued_work_seconds(work)
            wait_seconds = (wait_seconds + duration
                            if wait_seconds is not None and duration is not None else None)
        return rows

    def _clean_safe_merge_tasks(self) -> int:
        safe = {"完成", "重复", "已停止"}
        before = len(self._merge_tasks)
        self._merge_tasks = [
            task for task in self._merge_tasks
            if task.get("status") not in safe
        ]
        removed = before - len(self._merge_tasks)
        if removed:
            self.refresh_merge_tasks()
            self._refresh_source_set_header()
            self.log("info", f"已清理 {removed} 条完成/重复/停止记录（输出文件未删除）")
        return removed

    def _move_set_work(self, index: int, delta: int) -> bool:
        return self._reorder_set_work(index, index + delta)

    def _reorder_set_work(self, source: int, target: int) -> bool:
        items = list(self._set_work)
        if not (0 <= source < len(items) and 0 <= target < len(items)):
            return False
        item = items.pop(source)
        items.insert(target, item)
        self._set_work = deque(items)
        self._scan_waiting = any(isinstance(work, _SetScan) for work in items)
        self._save_set_queue()
        self._refresh_source_set_header()
        return True

    def _remove_set_work(self, indexes: list[int]) -> int:
        items = list(self._set_work)
        valid = sorted({index for index in indexes if 0 <= index < len(items)},
                       reverse=True)
        if not valid:
            return 0
        removed = [items[index] for index in valid]
        for index in valid:
            items.pop(index)
        self._set_work = deque(items)
        for work in removed:
            if isinstance(work, _SetMerge):
                wanted = {os.path.normcase(os.path.abspath(task["folder"]))
                          for task in work.tasks}
                for task in self._merge_tasks:
                    if (os.path.normcase(os.path.abspath(task["folder"])) in wanted
                            and task.get("status") == "已排队"):
                        task["status"] = "待处理"
                        task["progress"] = "0%"
        self._save_set_queue()
        self._refresh_merge_start_button()
        self._refresh_source_set_header()
        self._refresh_jobs()
        QTimer.singleShot(0, self._service_priority_scan)
        return len(removed)

    def show_task_center(self) -> None:
        """统一任务中心：运行、排队、排序、取消与安全清理。"""
        rows = self._task_center_rows()
        if not rows and not any(task.get("status") in {"完成", "重复", "已停止"}
                                for task in self._merge_tasks):
            QMessageBox.information(self, "任务中心", "当前没有运行或排队任务。")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("任务中心")
        dlg.resize(820, 430)
        layout = QVBoxLayout(dlg)
        summary = QLabel()
        summary.setObjectName("hint")
        layout.addWidget(summary)
        table = QueueTableWidget(0, 5)
        table.setDragEnabled(True)
        table.setAcceptDrops(True)
        table.setDropIndicatorShown(True)
        table.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        table.setHorizontalHeaderLabels(["状态", "类型", "素材套", "任务", "时间估计"])
        table.verticalHeader().setVisible(False)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        header = table.horizontalHeader()
        for col, width in ((0, 88), (1, 105), (2, 120), (4, 130)):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
            table.setColumnWidth(col, width)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(table, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        up = buttons.addButton("上移", QDialogButtonBox.ButtonRole.ActionRole)
        down = buttons.addButton("下移", QDialogButtonBox.ButtonRole.ActionRole)
        locate = buttons.addButton("定位", QDialogButtonBox.ButtonRole.ActionRole)
        remove = buttons.addButton("取消所选", QDialogButtonBox.ButtonRole.DestructiveRole)
        clean = buttons.addButton("清理安全项", QDialogButtonBox.ButtonRole.ActionRole)
        clean.setToolTip("从界面移除已完成、重复和已停止的合并记录；不删除视频或图片")
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        row_data: list[dict] = []

        def populate() -> None:
            nonlocal row_data
            row_data = self._task_center_rows()
            active, pending = self._task_center_counts()
            summary.setText(f"正在运行 {active} 项，等待 {pending} 项。队列只调整尚未开始的任务。")
            table.setRowCount(len(row_data))
            for row, data in enumerate(row_data):
                for col, text in enumerate((data["status"], data["kind"], data["set"],
                                            data["detail"], data["eta"])):
                    item = QTableWidgetItem(str(text))
                    if col == 0:
                        item.setIcon(self._status_dot(str(text)))
                    if col in (0, 4):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    table.setItem(row, col, item)
            self._refresh_task_center_button(active, pending)

        def selected_pending() -> list[int]:
            indexes = []
            for row in sorted({index.row() for index in table.selectedIndexes()}):
                if 0 <= row < len(row_data) and row_data[row].get("work") is not None:
                    work = row_data[row]["work"]
                    index = next((i for i, item in enumerate(self._set_work)
                                  if item is work), None)
                    if index is not None:
                        indexes.append(index)
            return sorted(set(indexes))

        def move(delta: int) -> None:
            indexes = selected_pending()
            if len(indexes) != 1:
                return
            if self._move_set_work(indexes[0], delta):
                populate()
                table.selectRow(table.currentRow() + delta)

        def drop_row(source: int, target: int) -> None:
            pending_rows = [row for row, data in enumerate(row_data)
                            if data.get("work") is not None]
            if source not in pending_rows or target not in pending_rows:
                return
            source_index = pending_rows.index(source)
            target_index = pending_rows.index(target)
            if self._reorder_set_work(source_index, target_index):
                populate()

        def cancel_selected() -> None:
            indexes = selected_pending()
            if not indexes:
                return
            removed = self._remove_set_work(indexes)
            if removed:
                self.log("info", f"已取消 {removed} 项排队任务")
                populate()

        def locate_selected() -> None:
            rows_selected = {index.row() for index in table.selectedIndexes()}
            if not rows_selected:
                return
            kinds = [row_data[row]["kind"] for row in rows_selected if 0 <= row < len(row_data)]
            first_row = min(row for row in rows_selected if 0 <= row < len(row_data))
            data = row_data[first_row]
            folder = str(data.get("folder") or "")
            if (folder and os.path.isdir(folder) and self._read_set(batch_dir=folder)
                    and data["kind"] in ("扫描", "分段输出")
                    and self._can_switch_source_set()):
                root = os.path.abspath(self.ed_out.text().strip() or output_root())
                self._switch_source_set(folder, root)
            self.tabs.setCurrentIndex(0 if any(kind == "合并" for kind in kinds) else 1)
            dlg.accept()

        def clean_safe() -> None:
            removed = self._clean_safe_merge_tasks()
            populate()
            if not removed:
                QMessageBox.information(dlg, "清理安全项", "没有可安全清理的完成、重复或停止记录。")

        up.clicked.connect(lambda: move(-1))
        down.clicked.connect(lambda: move(1))
        table.rowDropped.connect(drop_row)
        remove.clicked.connect(cancel_selected)
        locate.clicked.connect(locate_selected)
        clean.clicked.connect(clean_safe)
        table.cellDoubleClicked.connect(lambda _row, _col: locate_selected())
        populate()
        dlg.exec()

    def show_set_queue(self) -> None:
        self.show_task_center()

    def _remember_source_set(self, folder: str) -> None:
        history = self.settings.source_set_history
        history = history if isinstance(history, list) else []
        folder = os.path.abspath(folder)
        others = [entry for entry in history if isinstance(entry, str)
                  and os.path.normcase(entry) != os.path.normcase(folder)]
        updated = [folder, *others][:30]
        if self.settings.source_set_history != updated:
            self.settings.source_set_history = updated
            save_settings(self.settings)

    def _forget_set_record(self, folder: str, *, merge: bool) -> str:
        """只清选中路径及对应页面的记录；返回空串表示成功。"""
        key = self._merge_set_key(folder)
        if not key:
            return "未选择素材套。"
        if merge:
            queued = {self._merge_set_key(p) for p in self._merge_queue}
            if (any(self._merge_set_key(self._merge_task_root(t)) == key for t in self._merge_task_by_output.values())
                    or any(self._merge_set_key(self._merge_task_root(t)) == key and self._merge_set_key(t["folder"]) in queued
                           for t in self._merge_tasks)):
                return "该套正在合并，请先停止或等待完成。"
        unavailable = [item for item in self._unavailable_queue
                       if not ((item.get("type") == "merge") == merge
                               and self._merge_set_key(item.get("folder", "")) == key)]
        if len(unavailable) != len(self._unavailable_queue):
            previous = self._unavailable_queue
            self._unavailable_queue = unavailable
            ok, message = self._save_set_queue()
            if not ok:
                self._unavailable_queue = previous
                return message
        if merge:
            def matches(task):
                return self._merge_set_key(self._merge_task_root(task)) == key

            # 合并让位时一条排队记录可能含多套镜头，逐镜头核对归属。
            remaining = deque()
            for work in self._set_work:
                if not isinstance(work, _SetMerge):
                    remaining.append(work)
                    continue
                tasks = [t for t in work.tasks
                         if self._merge_set_key(t.get("source_root") or work.folder) != key]
                if len(tasks) == len(work.tasks):
                    remaining.append(work)
                elif tasks:
                    remaining.append(replace(work, tasks=tasks,
                                             folder=tasks[0].get("source_root") or work.folder))
            if remaining != self._set_work:
                ok, message = self._save_set_queue(remaining)
                if not ok:
                    return f"无法保存排队记录：{message}"
                self._set_work = remaining
            saved = load_merge_session()
            if saved and any(matches(t) for t in saved["tasks"]):
                saved["tasks"] = [t for t in saved["tasks"] if not matches(t)]
                if self._merge_set_key(saved.get("view", "")) == key:
                    saved["view"] = ""
                ok, message = save_merge_session(saved)
                if not ok:
                    return message
            self._merge_tasks[:] = [t for t in self._merge_tasks if not matches(t)]
            self._armed_merge_sets.discard(key)
            self._merge_auto_scanned.discard(key)
            self._merge_preflight_cache.pop(key, None)
            self._show_merge_set(self._merge_view_set)
            return ""

        visible = self._visible_set_folder or (self._output_root_for_current_set() if self.files else "")
        current = self._merge_set_key(visible) == key
        running = self._last_batch if self._jobs_running_in_other_set is not None else visible
        if ((self._active_set_scan and self._merge_set_key(self._active_set_scan.folder) == key)
                or (self._merge_set_key(running) == key and
                    (self._task_progress_active or self._pending_job_rows or self._starting_job_row >= 0))
                or (current and not self._can_switch_source_set())):
            return "该套正在处理，请先停止或等待完成。"
        remaining = deque(work for work in self._set_work
                          if not (isinstance(work, (_SetScan, _SetOutput))
                                  and self._merge_set_key(work.folder) == key))
        if len(remaining) != len(self._set_work):
            ok, message = self._save_set_queue(remaining)
            if not ok:
                return f"无法保存排队记录：{message}"
            self._set_work = remaining
            self._scan_waiting = any(isinstance(w, _SetScan) for w in remaining)
            self._refresh_source_set_header()
            self._refresh_scan_buttons()
            QTimer.singleShot(0, self._service_priority_scan)
        snapshot = self._read_set(batch_dir=folder) or {}
        ok, message = delete_session_snapshot(batch_dir=folder)
        if not ok and message:
            return message
        self._draft_paths.pop(key, None)
        self._set_drafts.pop(key, None)
        self._set_task_views.pop(key, None)
        self.settings.source_set_history = [
            p for p in (self.settings.source_set_history or [])
            if isinstance(p, str) and self._merge_set_key(p) != key]
        if current:
            self._reserve_preview()
            self._visible_set_folder = ""
            if self._jobs_running_in_other_set is None:
                self._last_batch = ""
                self._processing_files = []
                self._active_paths = []
            self._jobs = []
            self._history.clear()
            self.clear_queue()
            self._bind_visible_state(_TaskState())
            self._clear_track_selection()
            self._refresh_jobs()
            self._update_scan_labels()
        if self._merge_set_key(self.settings.last_manual_set) == key:
            self.settings.last_manual_set = ""
        save_settings(self.settings)
        return forget_session_copies(folder, snapshot.get("files") or [])

    def _source_set_choices(self, root: str):
        history = self.settings.source_set_history
        folders = [folder for folder in history if isinstance(folder, str)] if isinstance(history, list) else []
        try:
            folders += [entry.path for entry in os.scandir(root)
                        if entry.is_dir() and (has_batch_snapshot(entry.path)
                                               or self._merge_set_key(entry.path) in self._set_drafts)]
        except OSError:
            pass
        seen = set()
        folders.extend(self._draft_paths.values())
        if self._visible_set_folder and self.files:
            folders.insert(0, self._visible_set_folder)
        for folder in folders:
            key = self._merge_set_key(folder)
            if key in seen or not os.path.isdir(folder):
                continue
            seen.add(key)
            data = self._read_set(batch_dir=folder)
            if not data and self.files and key == self._merge_set_key(self._visible_set_folder):
                data = {"files": list(self.files), "jobs": self._jobs}
            files = (data or {}).get("files")
            if not isinstance(files, list) or not files or not all(isinstance(p, str) and p for p in files):
                continue
            # 旧版把公共目录也写进了历史。只有子套确实存在才隐藏旧入口。
            if (key == self._merge_set_key(root) and self._find_set_snapshot(folder, files)):
                continue
            yield folder, data

    @staticmethod
    def _set_table(merge=False):
        table = QTreeWidget()
        table.setRootIsDecorated(False)
        table.setUniformRowHeights(True)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setHeaderLabels(["素材套", "镜头数" if merge else "总任务", "完成",
                               "异常" if merge else "待调整", "未开始", "排队",
                               "输出" if merge else "时钟扫描", "状态"])
        table.header().setStretchLastSection(False)
        for col, width in enumerate((192, 78, 68, 80, 80, 68, 98, 180)):
            table.setColumnWidth(col, width)
        table.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.setStyleSheet("QTreeWidget::item {height: 36px; border-bottom: 1px solid #303742;}"
                            "QTreeWidget::item:selected {background:#263e5c; color:#ffffff;}")
        return table

    @staticmethod
    def _set_stats_row(item, folder, values, tip):
        item.setData(0, Qt.ItemDataRole.UserRole, folder)
        for col, value in enumerate([os.path.basename(folder), *values]):
            item.setText(col, str(value))
            item.setToolTip(col, tip)
            if col:
                item.setTextAlignment(col, Qt.AlignmentFlag.AlignCenter)
        state = values[-1]
        color = ("#ffbc72" if values[2] or "缺" in state or "失败" in state else
                 "#61cfaa" if "已完成" in state else
                 "#81baff" if "处理中" in state or "扫描中" in state else
                 "#eac46c" if "排队" in state else "#b8c4d4")
        item.setForeground(7, QColor(color))
        if values[1]:
            item.setForeground(2, QColor("#61cfaa"))
        if values[2]:
            item.setForeground(3, QColor("#ffbc72"))

    def _source_stats(self, folder, data):
        key = self._merge_set_key(folder)
        files = data["files"]
        visible = (set(files) == set(self.files) and
                   (not self._visible_set_folder or key == self._merge_set_key(self._visible_set_folder)))
        executing = (key == self._merge_set_key(self._last_batch)
                     and bool(self._task_progress_active or self._pending_job_rows))
        jobs = self._processing_jobs() if executing else self._jobs if visible else data.get("jobs") or []
        records = dict(data.get("scan_records") or {})
        if visible:
            records.update(self._track_data)
        scanning = self._active_set_scan and self._merge_set_key(self._active_set_scan.folder) == key
        if scanning:
            records.update(self._set_scan_updates)
        scanned = sum(bool((records.get(p) or {}).get("clock_done")) for p in files)
        saved = data.get("task_states") or {}
        results = self._execution_state.results if executing else self._task_results if visible else {}
        queued = {self._set_job_key(job, files) for w in self._set_work
                  if isinstance(w, _SetOutput) and self._merge_set_key(w.folder) == key
                  for job, _ in w.requested}
        counts = Counter()
        running = self._running_job_row() if executing else -1
        for row, job in enumerate(jobs):
            identity = self._set_job_key(job, files)
            result = results.get(row) or (saved.get(identity) or {}).get("result")
            if row == running:
                result = "running"
            elif identity in queued or (executing and row in self._pending_job_rows):
                result = "queued"
            counts[result or "new"] += 1
        total = len(jobs)
        flags = []
        if executing and (self._queue_pause_started_at is not None or self._batch_run_paused
                          or self._batch_queue_paused):
            flags.append("已暂停")
        elif executing and self._task_progress_active:
            flags.append("处理中")
        if scanning:
            flags.append("扫描中")
        elif any(isinstance(w, _SetScan) and self._merge_set_key(w.folder) == key for w in self._set_work):
            flags.append("扫描排队")
        if counts["queued"] and not executing:
            flags.append("排队中")
        for result, label in (("failed", "失败"), ("held", "暂缓"), ("stopped", "已停止")):
            if counts[result]:
                flags.append(f"{label} {counts[result]}")
        if not flags:
            flags.append("已完成" if total and counts["completed"] == total else
                         "待调整" if counts["pending"] else "排队中" if counts["queued"] else "未开始")
        missing = sum(not os.path.isfile(p) for p in files)
        if missing:
            flags.append(f"缺 {missing} 路")
        disk = with_scan_records(folder, load_session_snapshot(batch_dir=folder))
        if disk:
            self._fill_cached_clocks(disk.get("scan_records"))
        if not disk or (disk.get("jobs") or []) != jobs or (disk.get("marks") or {}) != (
                {"in": self.mark_in, "out": self.mark_out} if visible else data.get("marks") or {}):
            flags.append("未保存")
        elif (disk.get("scan_records") or {}) != {
                path: self._serialize_scan_record(record) for path, record in records.items()
                if path in files and isinstance(record, dict)}:
            flags.append("未保存")
        return [total, counts["completed"], counts["pending"], counts["new"], counts["queued"],
                f"{scanned}/{len(files)}", " · ".join(flags)]

    def _merge_stats(self, folder, count, state):
        key = self._merge_set_key(folder)
        tasks = [t for t in self._merge_tasks if self._merge_set_key(self._merge_task_root(t)) == key]
        waiting = {self._merge_set_key(f) for f in self._merge_queue}
        waiting.update(self._merge_set_key(t["folder"]) for w in self._set_work
                       if isinstance(w, _SetMerge) for t in w.tasks)
        active = {self._merge_set_key(t["folder"]) for t in self._merge_task_by_output.values()}
        counts = Counter()
        for task in tasks:
            path = self._merge_set_key(task["folder"])
            counts["运行" if path in active else "排队" if path in waiting else task.get("status")] += 1
        output = os.path.join(self._selected_merge_root(), os.path.basename(folder))
        products = sum(any(os.path.isfile(os.path.join(output, f"{cam}_{suffix}.mp4"))
                           for suffix in ("merged", "合并")) for cam in "前后左右")
        total = max(count, len(tasks), products)
        queued, running = counts["排队"], counts["运行"]
        failed = counts["失败"] + counts["已停止"] + counts["重复"]
        done = min(max(counts["完成"], products), total - running - queued - failed)
        label = ("已暂停" if (running or queued) and (self._merge_paused or self._merge_queue_paused)
                 else "处理中" if running else "排队中" if queued else "有异常" if failed
                 else "已完成" if total and done == total else "待处理" if tasks else state)
        return [total, done, failed, total - done - failed - queued - running, queued,
                f"{products}/{total}", label]

    def _pick_source_set_folder(self, root: str) -> str:
        dlg = QDialog(self)
        dlg.setWindowTitle("切换套")
        dlg.resize(968, 470)
        layout = QVBoxLayout(dlg)
        query = QLineEdit()
        query.setPlaceholderText("搜索套名或素材路径")
        layout.addWidget(query)
        choices = self._set_table()
        layout.addWidget(choices, 1)
        for folder, data in self._source_set_choices(root):
            item = QTreeWidgetItem(choices)
            tip = folder + "\n" + os.path.dirname(data["files"][0])
            self._set_stats_row(item, folder, self._source_stats(folder, data), tip)
        if not choices.topLevelItemCount():
            return QFileDialog.getExistingDirectory(self, "选择素材文件夹或已保存的输出套目录", root)
        clear_box = QCheckBox("切换后清空该套任务和缓存（不恢复已保存的任务与扫描结果）")
        clear_box.setChecked(bool(self.settings.switch_clear_tasks))
        clear_box.setToolTip(
            "勾选后，切到的套从空白任务开始：该套已保存的任务快照会被清空，"
            "同时清理媒体/时钟/落点缓存和预览代理。\n素材和输出文件不会被删除。")
        layout.addWidget(clear_box)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Open | QDialogButtonBox.StandardButton.Cancel)
        browse = buttons.addButton("选择素材文件夹…", QDialogButtonBox.ButtonRole.ActionRole)
        browse.clicked.connect(lambda: dlg.done(2))
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        choices.itemDoubleClicked.connect(lambda _item, _column: dlg.accept())

        def _forget_set(item: QTreeWidgetItem) -> None:
            folder = item.data(0, Qt.ItemDataRole.UserRole)
            if not isinstance(folder, str) or not folder:
                return
            answer = QMessageBox.question(
                dlg, "删除套记录",
                f"删除「{os.path.basename(folder)}」的任务快照和扫描记录？\n\n"
                f"{folder}\n该套未开始的扫描和输出将取消，素材、视频和图片都保留。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
            message = self._forget_set_record(folder, merge=False)
            if message:
                QMessageBox.warning(dlg, "删除套记录", f"删除失败：{message}")
                return
            choices.takeTopLevelItem(choices.indexOfTopLevelItem(item))
            filter_sets(query.text())
            self.log("info",
                     f"已删除套记录：{os.path.basename(folder)}（输出保留）")

        def _set_menu(pos) -> None:
            item = choices.itemAt(pos)
            if item is None:
                return
            choices.setCurrentItem(item)
            menu = QMenu(dlg)
            action = menu.addAction("删除此套记录（保留输出）…")
            action.triggered.connect(lambda: _forget_set(item))
            menu.exec(choices.viewport().mapToGlobal(pos))

        choices.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        choices.customContextMenuRequested.connect(_set_menu)

        def filter_sets(value: str) -> None:
            words = value.casefold().split()
            visible = []
            for index in range(choices.topLevelItemCount()):
                item = choices.topLevelItem(index)
                haystack = f"{item.text(0)} {item.toolTip(0)}".casefold()
                item.setHidden(not all(word in haystack for word in words))
                if not item.isHidden():
                    visible.append(item)
            current = choices.currentItem()
            if current not in visible:
                choices.setCurrentItem(visible[0] if visible else None)
            buttons.button(QDialogButtonBox.StandardButton.Open).setEnabled(bool(visible))

        query.textChanged.connect(filter_sets)
        choices.setCurrentItem(choices.topLevelItem(0))
        query.setFocus()
        layout.addWidget(buttons)
        answer = dlg.exec()
        self.settings.switch_clear_tasks = clear_box.isChecked()
        save_settings(self.settings)
        if answer == 2:
            return QFileDialog.getExistingDirectory(self, "选择素材文件夹或已保存的输出套目录", root)
        chosen = choices.currentItem()
        return (chosen.data(0, Qt.ItemDataRole.UserRole)
                if answer == QDialog.DialogCode.Accepted and chosen and not chosen.isHidden() else "")

    def _can_switch_source_set(self) -> bool:
        if self._starting_job_row >= 0:
            return False
        if not self._background_job_running() or self._task_progress_active:
            return True
        # 后台扫描有自己的套上下文和进度来源，切套只换当前浏览内容。
        if self._active_set_scan is not None:
            return True
        # 合并与分段任务表相互独立；合并运行时仍可浏览和切换其他素材套。
        merge_running = bool(self._merge_active) or self._join_task is not None
        return (merge_running
                and not self._segmentation_output_busy()
                and not self._scan_busy())

    def choose_source_set(self) -> None:
        if not allow_run("choose_source_set"):
            return
        if not self._can_switch_source_set():
            QMessageBox.information(self, "切换套", "请等当前后台操作结束后再切换。")
            return
        root = os.path.abspath(self.ed_out.text().strip() or output_root())
        folder = self._pick_source_set_folder(root)
        if not folder:
            return
        clear = bool(self.settings.switch_clear_tasks)
        if clear:
            answer = QMessageBox.question(
                self, "切换套",
                f"将清空「{os.path.basename(folder)}」已保存的任务和缓存。\n\n"
                "该套的任务快照会被覆盖，之后无法恢复；素材和输出文件不受影响。\n"
                "是否继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                clear = False
        self._switch_source_set(folder, root, clear=clear)

    def _find_set_snapshot(self, parent: str, files: list[str]) -> tuple[str, dict] | None:
        """按素材路径集合找已保存的套，不依赖 size/mtime 标记。"""
        wanted = {os.path.normcase(os.path.realpath(p)) for p in files if p}
        if not wanted:
            return None
        try:
            entries = list(os.scandir(parent))
        except OSError:
            return None
        for entry in entries:
            if not entry.is_dir():
                continue
            data = self._read_set(batch_dir=entry.path)
            if not data:
                continue
            actual = {os.path.normcase(os.path.realpath(p))
                      for p in (data.get("files") or []) if isinstance(p, str) and p}
            if actual == wanted:
                return entry.path, data
        return None

    @staticmethod
    def _set_job_key(job: dict, files) -> str:
        """排队恢复用的任务身份，不含文件大小/mtime，素材改名也不失效。"""
        sources = sorted(os.path.normcase(os.path.realpath(p))
                         for p in (files or []) if isinstance(p, str) and p)
        ranges = " ".join(str(job.get("ranges") or "").replace("→", "-").split())
        master = (os.path.normcase(os.path.realpath(str(job.get("master") or "")))
                  if job.get("master") else "")
        try:
            no = int(job.get("no") or 0)
        except (TypeError, ValueError):
            no = 0
        return json.dumps([sources, no, str(job.get("name") or ""), ranges, master],
                          ensure_ascii=False)

    @staticmethod
    def _settings_from_queue(data: dict) -> Settings:
        known = {field.name for field in fields(Settings)} - {"preview_quality"}
        try:
            return Settings(**{key: value for key, value in (data or {}).items()
                               if key in known})
        except (TypeError, ValueError):
            return Settings()

    def _serialize_set_work(self, work) -> dict:
        if isinstance(work, _SetScan):
            return {"type": "scan", "files": list(work.files), "folder": work.folder,
                    "force": bool(work.force), "scan_workers": int(work.scan_workers),
                    "fine_path": work.fine_path, "remaining": list(work.remaining),
                    "output_prerequisite": work.output_prerequisite}
        settings = {field.name: getattr(work.settings, field.name)
                    for field in fields(Settings)}
        if isinstance(work, _SetMerge):
            return {"type": "merge", "files": list(work.files), "folder": work.folder,
                    "tasks": work.tasks, "results": work.results,
                    "merge_root": work.merge_root, "merge_mode": work.merge_mode,
                    "merge_encoder": work.merge_encoder, "settings": settings}
        requested = [{"key": self._set_job_key(job, work.files), "retry": bool(retry)}
                     for job, retry in work.requested]
        return {"type": "output", "files": list(work.files), "folder": work.folder,
                "jobs": work.jobs, "requested": requested, "settings": settings,
                "batch": bool(work.batch), "fine_path": work.fine_path}

    def _unfinished_work(self, waiting=None) -> list:
        """将执行中的任务和仍在等待的任务合成可恢复队列。"""
        work = []
        if self._active_set_scan and not self._scan_stopping:
            remaining = tuple(dict.fromkeys([*self._rescan_inflight.items(), *self._rescan_queue]))
            work.append(replace(self._active_set_scan, remaining=remaining or self._active_set_scan.remaining))
        jobs = self._processing_jobs()
        rows = []
        if self._task_progress_active and getattr(self.worker, "cancelled", False) is not True:
            rows.extend(row for row in self._task_run_rows
                        if self._execution_state.results.get(row) not in
                        ("completed", "pending", "failed", "stopped", "held"))
        rows.extend(self._pending_job_rows)
        files = tuple(self._active_paths if self._background_session else self.files)
        requested = [(jobs[row], row in self._pending_retry_jobs)
                     for row in dict.fromkeys(rows) if 0 <= row < len(jobs)]
        if requested and files:
            folder = self._last_batch if self._background_session else self._output_root_for_current_set()
            work.append(_SetOutput(files, folder, jobs, requested,
                                   self._background_set_settings or self.settings, self._batch_run_active))
        active = [task for key, task in self._merge_task_by_output.items()
                  if key not in self._merge_stopping_keys]
        by_path = {self._merge_set_key(t["folder"]): t for t in self._merge_tasks}
        active.extend(by_path[self._merge_set_key(f)] for f in self._merge_queue
                      if self._merge_set_key(f) in by_path)
        if active:
            work.append(_SetMerge((), self._merge_task_root(active[0]), active, self._merge_results,
                                  self._merge_run_settings or self.settings, self._merge_run_root,
                                  self._merge_run_mode, self._merge_run_encoder))
        return work + list(self._set_work if waiting is None else waiting)

    def _save_set_queue(self, waiting=None) -> tuple[bool, str]:
        waiting = self._set_work if waiting is None else waiting
        work = self._unfinished_work(waiting) if self._track_running_queue else waiting
        items = [self._serialize_set_work(item) for item in work]
        ok, message = save_set_queue(items + self._unavailable_queue)
        if not ok and not self._set_queue_warned:
            self._set_queue_warned = True
            self.log("warn", f"跨套排队保存失败：{message}")
        return ok, message

    def _checkpoint_running(self) -> None:
        if self._track_running_queue and not getattr(self, "_closing", False):
            self._save_set_queue()

    def _restore_set_queue(self) -> None:
        """启动时恢复上次未跑完的跨套扫描/输出，由用户确认是否继续。"""
        if getattr(self, "_closing", False):
            return
        items = load_set_queue()
        if not items:
            return
        self._unavailable_queue = []
        restored: list[_SetScan | _SetOutput | _SetMerge] = []
        for item in items:
            files = [path for path in (item.get("files") or [])
                     if isinstance(path, str) and os.path.isfile(path)]
            if item.get("type") != "merge" and (not files or len(files) != len(item.get("files") or [])):
                self._unavailable_queue.append(item)
                self.log("warn", f"素材不完整，保留到下次恢复：{item.get('folder', '')}")
                continue
            folder = str(item.get("folder") or "")
            if item.get("type") == "scan":
                fine_path = item.get("fine_path") or ""
                if fine_path and fine_path not in files:
                    continue
                restored.append(_SetScan(tuple(files), folder, {},
                                         bool(item.get("force")),
                                         int(item.get("scan_workers") or 0), fine_path,
                                         tuple((p, k) for p, k in item.get("remaining", [])
                                               if p in files and k in ("clock", "defects")),
                                         bool(item.get("output_prerequisite"))))
                continue
            if item.get("type") == "merge":
                tasks = [task for task in (item.get("tasks") or [])
                         if isinstance(task, dict) and task.get("folder")]
                if not tasks:
                    continue
                if any(not os.path.isdir(t["folder"]) or
                       any(not os.path.isfile(p) for p in t.get("files", [])) for t in tasks):
                    self._unavailable_queue.append(item)
                    self.log("warn", f"合成素材不完整，保留到下次恢复：{folder}")
                    continue
                restored.append(_SetMerge(
                    tuple(files), folder, tasks,
                    [result for result in (item.get("results") or [])
                     if isinstance(result, dict)],
                    self._settings_from_queue(item.get("settings")),
                    str(item.get("merge_root") or ""),
                    str(item.get("merge_mode") or ""),
                    str(item.get("merge_encoder") or "")))
                continue
            # 队列保存的是实际点开始时的任务，旧快照只兼容缺少任务列表的旧队列。
            jobs = item.get("jobs")
            if not isinstance(jobs, list) or not jobs:
                snapshot = self._read_set(batch_dir=folder) if folder else None
                if not snapshot or set(snapshot.get("files") or []) != set(files):
                    continue
                jobs = snapshot.get("jobs")
            if not isinstance(jobs, list) or not jobs:
                continue
            by_key = {self._set_job_key(job, files): job for job in jobs
                      if isinstance(job, dict)}
            requested = []
            for entry in item.get("requested") or []:
                if not isinstance(entry, dict):
                    continue
                job = by_key.get(str(entry.get("key") or ""))
                if job is not None:
                    requested.append((job, bool(entry.get("retry"))))
            if not requested:
                continue
            restored.append(_SetOutput(tuple(files), folder, jobs, requested,
                                       self._settings_from_queue(item.get("settings")),
                                       bool(item.get("batch")),
                                       item.get("fine_path") if item.get("fine_path") in files else ""))
        if not restored:
            save_set_queue(self._unavailable_queue)
            return
        answer = QMessageBox.question(
            self, "恢复排队任务",
            f"上次退出时有 {len(restored)} 个跨套扫描/输出/合并没跑完，现在继续排队？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes)
        if answer != QMessageBox.StandardButton.Yes:
            save_set_queue(self._unavailable_queue)
            return
        for work in restored:
            if isinstance(work, _SetOutput):
                work.requested = [(j, retry) for j, retry in work.requested
                                  if not retry or self._confirm_retry(j, work.files, work.folder)]
        restored = [w for w in restored if not isinstance(w, _SetOutput) or w.requested]
        self._track_running_queue = True
        self._set_work.extend(restored)
        removed = self._normalize_set_work_queue()
        for work in self._set_work:
            if isinstance(work, _SetMerge):
                self._upsert_merge_tasks([dict(t, status="已排队", progress="等待")
                                          for t in work.tasks], work.folder)
            elif isinstance(work, _SetOutput):
                data = self._read_set(batch_dir=work.folder) or {}
                if set(data.get("files") or []) != set(work.files):
                    data = {}
                self._stage_set(work.jobs, data.get("marks") or {}, work.files,
                                batch_dir=work.folder, context=data)
                if self._viewing_set(work):
                    self._jobs = work.jobs
                    self._sync_jobs(reconcile=True)
        self._scan_waiting = any(isinstance(w, _SetScan) for w in self._set_work)
        self.refresh_merge_tasks()
        self._save_set_queue()
        suffix = f"，已合并/清理 {removed} 条重复项" if removed else ""
        self.log("ok", f"已恢复 {len(self._set_work)} 个跨套排队任务{suffix}")
        self._refresh_source_set_header()
        self._continue_work_queue()

    def _relink_set_data(self, folder: str, data: dict,
                         missing: list[str]) -> dict | None:
        """素材缺失时按文件名在新文件夹里找，改写快照后返回；取消返回 None。"""
        preview = "、".join(os.path.basename(p) for p in missing[:4])
        if len(missing) > 4:
            preview += "…"
        answer = QMessageBox.question(
            self, "重新定位素材",
            f"「{os.path.basename(folder)}」有 {len(missing)} 路素材不存在：\n{preview}\n\n"
            "是否选择新的素材文件夹，按文件名重新匹配？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes)
        if answer != QMessageBox.StandardButton.Yes:
            return None
        start = os.path.dirname(missing[0]) if missing else folder
        chosen = QFileDialog.getExistingDirectory(self, "选择新的素材文件夹", start)
        if not chosen:
            return None
        mapping, unmatched = match_missing(missing, chosen)
        if not mapping:
            QMessageBox.warning(
                self, "重新定位素材",
                "选择的文件夹里没有找到同名视频。请确认文件名，或直接重新拖入素材。")
            return None
        if unmatched:
            names = "、".join(os.path.basename(p) for p in unmatched[:4])
            if len(unmatched) > 4:
                names += "…"
            answer = QMessageBox.question(
                self, "重新定位素材",
                f"匹配到 {len(mapping)} 路，仍有 {len(unmatched)} 路没找到：\n{names}\n\n"
                "只恢复匹配到的镜头，其余从本套移除？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return None
        updated = apply_file_map(data, mapping)
        files = [p for p in (updated.get("files") or [])
                 if isinstance(p, str) and os.path.isfile(p)]
        if not files:
            QMessageBox.warning(self, "重新定位素材", "没有可用的素材。")
            return None
        updated["files"] = files
        if updated.get("active_file") not in files:
            updated["active_file"] = ""
        if updated.get("master_file") not in files:
            updated["master_file"] = ""
        context = {key: value for key, value in updated.items()
                   if key not in ("version", "saved_at", "clean", "manual",
                                  "timeline_axis", "jobs", "marks", "files")}
        ok, message = self._stage_set(
            updated.get("jobs") or [], updated.get("marks") or {}, files,
            batch_dir=folder, context=context)
        if not ok:
            QMessageBox.warning(self, "重新定位素材", f"快照保存失败：{message}")
            return None
        self.log("ok", f"已重新定位 {len(mapping)} 路素材：{os.path.basename(folder)}")
        return self._read_set(batch_dir=folder) or updated

    def _switch_source_set(self, folder: str, root: str, clear: bool = False) -> None:
        """切换入口：防重入，异常只报错不把界面卡死。"""
        if getattr(self, "_switching", False):
            return
        self._switching = True
        try:
            self._switch_source_set_impl(folder, root, clear=clear)
        except Exception as exc:  # noqa: BLE001
            self.log("error", f"切换套失败：{exc}")
            QMessageBox.critical(self, "切换套", f"切换失败，当前套可能未完整恢复：\n{exc}")
        finally:
            self._switching = False

    def _switch_source_set_impl(self, folder: str, root: str, clear: bool = False) -> None:
        folder = os.path.abspath(folder)
        data = self._read_set(batch_dir=folder)
        parent = os.path.dirname(folder)
        if data is None:
            try:
                files = self._input_videos(folder)
                parent = os.path.abspath(root)
                found = self._find_set_snapshot(parent, files)
                if found is not None:
                    folder, data = found
                else:
                    # 删除快照后重选素材，未建套时只读查询会返回公共输出目录。
                    batch = source_set_dir(parent, files, create=True)
                    saved = self._read_set(batch_dir=batch) if batch != parent else None
                    data = saved or {"files": files, "jobs": []}
                    folder = batch
            except OSError as exc:
                QMessageBox.warning(self, "切换套", str(exc))
                return
        files = data.get("files")
        if not isinstance(files, list) or not files or not all(
                isinstance(p, str) and p for p in files):
            QMessageBox.warning(self, "切换套", "没有可用的任务快照，或快照中的素材路径已失效。")
            return
        # 旧根目录和子套可能只差一条重选任务，不能把旧行号状态套给新任务。
        if self._merge_set_key(folder) == self._merge_set_key(root):
            found = self._find_set_snapshot(folder, files)
            if found is not None:
                parent, (folder, data) = folder, found
                files = data["files"]
        missing = missing_files(files)
        if missing:
            data = self._relink_set_data(folder, data, missing)
            if data is None:
                return
            files = data.get("files")
            if not isinstance(files, list) or not files:
                QMessageBox.warning(self, "切换套", "重新定位后没有可用的素材。")
                return
        coherent = self._coherent_source_files(
            folder, list(data.get("jobs") or []), list(files))
        if coherent is None:
            QMessageBox.warning(
                self, "切换套",
                f"「{os.path.basename(folder)}」的任务主镜头与输入素材不属于同一套，"
                "已拒绝启动以避免串套。请先检查该套任务和素材。")
            return
        if {os.path.normcase(os.path.abspath(p)) for p in coherent} != {
                os.path.normcase(os.path.abspath(p)) for p in files}:
            self.log(
                "warn",
                f"「{os.path.basename(folder)}」快照素材与任务主镜头不一致，"
                "已按任务主镜头恢复对应四路素材")
            data = dict(data)
            data["files"] = coherent
            files = coherent
            context = {key: value for key, value in data.items()
                       if key not in ("version", "saved_at", "clean", "manual",
                                      "timeline_axis", "jobs", "marks", "files")}
            self._stage_set(
                data.get("jobs") or [], data.get("marks") or {}, files,
                batch_dir=folder, context=context)
        if (os.path.normcase(self._current_segment_output(root)) == os.path.normcase(folder)
                and set(self.files) == set(files)):
            return
        try:
            expected = source_set_dir(parent, files)
        except OSError as exc:
            expected = ""
            self.log("warn", f"检查套目录标记失败：{exc}")
        if expected and os.path.normcase(expected) != os.path.normcase(folder):
            # 素材被转码、复制或 touch 过时，size/mtime 标记会和快照目录对不上。
            # 快照本身已经记录了 files，按快照目录继续切换，不再直接拒绝。
            self.log("info", "套目录标记与素材时间戳不一致，已按快照目录继续切换")
        if not self._can_switch_source_set():
            QMessageBox.information(self, "切换套", "后台状态已变化，请在当前操作结束后重试。")
            return
        if not self.files and (self._jobs or self.mark_in is not None):
            QMessageBox.warning(self, "切换套", "当前套还有任务或标记，请先补回素材再切换。")
            return
        if clear:
            # 目标套按空白任务处理：快照里的任务、标记和扫描结果都不恢复。
            data = dict(data)
            data["jobs"] = []
            data["marks"] = {}
            data["scan_records"] = {}
        if self.files:
            missing_current = missing_files(self.files)
            if missing_current:
                preview = "、".join(os.path.basename(path) for path in missing_current[:3])
                if len(missing_current) > 3:
                    preview += "…"
                self.log(
                    "warn",
                    f"当前套有 {len(missing_current)} 个素材已不存在，跳过失效套保存后继续切换："
                    f"{preview}")
            else:
                try:
                    current = self._output_root_for_current_set(root)
                    if not current or not os.path.isdir(current) or self._merge_set_key(current) == self._merge_set_key(root):
                        current = source_set_dir(root, self.files, create=True)
                except OSError as exc:
                    QMessageBox.warning(self, "切换套", f"当前素材套未能保存：{exc}")
                    return
                waiting = self._waiting_set_output()
                if waiting is not None:
                    waiting.jobs = self._jobs
                if not self._save_set_tasks(current, self._jobs):
                    QMessageBox.warning(self, "切换套", "当前素材套未能保存，请检查输出目录。")
                    return
                if self._jobs_running_in_other_set is not None or not self._task_progress_active:
                    self._remember_set_task_view(current, self.files, self._jobs, self._visible_task_state())
        if (self.files and (self._task_progress_active or self._pending_job_rows)
                and self._jobs_running_in_other_set is None):
            if not self._task_progress_active:
                self._last_batch = current
                self._active_paths = list(self.files)
            self._jobs_running_in_other_set = self._jobs
            self._background_set_settings = replace(self._low_spec_run_settings(self.collect_settings()))
            self._background_set_marks = {"in": self.mark_in, "out": self.mark_out}
            self._background_set_context = self._session_context()
        self._visible_set_folder = folder
        # 同素材的旧根目录和子套可能任务不同，接回进度时必须同时核对目录。
        returning = (self._jobs_running_in_other_set is not None
                     and set(files) == set(self._active_paths)
                     and (not self._last_batch
                          or os.path.normcase(folder) == os.path.normcase(self._last_batch)))
        self._reserve_preview()
        self.clear_queue()
        self._jobs = []
        self._history.clear()
        if self._jobs_running_in_other_set is None:
            self._processing_files = []
        if self._jobs_running_in_other_set is None:
            self._last_batch = folder if folder != parent else ""
        target_output = str(data.get("output_root") or parent)
        if not os.path.isdir(target_output):
            target_output = parent
        self.settings.output_root = target_output
        self.ed_out.setText(target_output)
        self.add_paths(files)
        self._apply_set_settings(data.get("settings"))
        self._restore_scan_records(data, files)
        if clear:
            self._set_task_views.pop(self._merge_set_key(folder), None)
            self._clear_switch_caches()
            ok, message = delete_session_snapshot(batch_dir=folder)
            if message:
                self.log("warn", f"清空快照失败：{message}")
            self._set_drafts.pop(self._merge_set_key(folder), None)
            self._save_set_tasks(folder, [])
            self.log("info", "已清空该套的任务和缓存")
        if self._viewing_set(self._active_set_scan):
            for path, record in self._set_scan_updates.items():
                restored = self._track_data.get(path, {})
                if record.get("clock_failed") and "anchor" not in record:
                    restored.pop("anchor", None)
                    restored.pop("sub", None)
                self._track_data[path] = {**restored, **record}
                self._set_scan_updates[path] = self._track_data[path]
        waiting = self._waiting_set_output()
        if returning:
            self._jobs = self._processing_jobs()
            self._bind_visible_state(self._execution_state)
            self._jobs_running_in_other_set = None
            self._background_set_settings = None
            self._background_set_marks = {}
            self._background_set_context = {}
        elif waiting is not None:
            self._jobs = waiting.jobs
        elif data.get("jobs"):
            self._restore_set_task_list(folder, data, confirm=False)
        reused = not clear and not returning and self._restore_set_task_view(folder)
        self._history.clear()
        self._restore_set_focus(data)
        if folder != parent:
            self._remember_source_set(folder)
        save_settings(self.settings)
        self._sync_jobs(preserve_progress=returning, reconcile=not returning,
                        reuse_set_state=returning or reused)
        self._select_saved_job(data)
        self._restore_saved_set_view(data)
        self._refresh_scan_buttons()
        self._refresh_review_count()
        self._update_scan_labels()
        for button in (self.btn_mark_reset, self.btn_mark_undo):
            button.setEnabled(self._jobs_running_in_other_set is not None or not self._task_progress_active)
        self.log("ok", f"已切换素材套：{os.path.basename(folder) if folder != parent else os.path.basename(os.path.dirname(files[0]))}")
        if self._jobs_running_in_other_set is not None and self._pending_job_rows:
            # 只有待启动行、没有 worker 时切走：让原套排队的任务继续跑。
            QTimer.singleShot(40, self._continue_work_queue)

    def open_source_set(self) -> None:
        if not allow_run("open_source_set"):
            return
        root = self.ed_out.text().strip() or output_root()
        batch = self._current_segment_output(root)
        if batch != root:
            QDesktopServices.openUrl(QUrl.fromLocalFile(batch))

    def _restore_set_focus(self, data: dict) -> None:
        active = data.get("active_file")
        if isinstance(active, str) and active in self.rows:
            self.table.selectRow(self.rows[active])
        master = data.get("master_file")
        self.cmb_master.setCurrentIndex(max(0, self.cmb_master.findData(master or "")))
        marks = data.get("marks")
        if marks_are_compatible(data) and isinstance(marks, dict):
            start, end = marks.get("in"), marks.get("out")
            if isinstance(start, (int, float)) and start >= 0:
                self.mark_in = float(start)
                self.ed_mark_in.setText(self._mark_text(self.mark_in))
                if isinstance(end, (int, float)) and end > start:
                    self.mark_out = float(end)
                    self.ed_mark_out.setText(self._mark_text(self.mark_out))
                self._sync_marks()

    def _restore_saved_set_view(self, data: dict) -> None:
        view = data.get("timeline_view")
        if not isinstance(view, dict) or self.cur_path != data.get("active_file"):
            return
        values = tuple(view.get(key) for key in ("playhead", "start", "span"))
        if all(isinstance(value, (int, float)) and math.isfinite(value) and value >= 0
               for value in values):
            self._pending_set_view = (self.cur_path, *values)
            self._apply_saved_set_view()

    def _apply_saved_set_view(self) -> None:
        state = self._pending_set_view
        if not state or state[0] != self.cur_path or not self.cur_info or self.timeline.duration <= 0:
            return
        self._pending_set_view = None
        _, position, start, span = state
        self.seek_preview(position, immediate=True)
        if span > 0:
            end = min(self.timeline.duration, start + span)
            if start < end:
                self.timeline.zoom_to(start, end, pad_ratio=0)

    def _restore_session(self) -> None:
        """仅恢复最后一次手动保存的任务。"""
        folder = self.settings.last_manual_set
        data = with_scan_records(folder, load_session_snapshot(batch_dir=folder)) if folder else load_session_snapshot()
        if not data or not data.get("manual"):
            return
        self._visible_set_folder = folder
        restored, dropped, missing_master = [], 0, 0
        for j in data.get("jobs") or []:
            if not isinstance(j, dict):
                dropped += 1
                continue
            text = str(j.get("ranges") or "").strip()
            try:
                pairs = job_clock_ranges(j)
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
                             "count": len(pairs),
                             "master_selection": j.get("master_selection"),
                             "output_refs": output_refs(j.get("output_refs"))})
        files = [p for p in (data.get("files") or [])
                 if isinstance(p, str) and os.path.exists(p)]
        dropped_files = len(data.get("files") or []) - len(files)
        marks = data.get("marks") or {}
        marks_compatible = marks_are_compatible(data)
        mi = marks.get("in") if marks_compatible else None
        mo = marks.get("out") if marks_compatible else None
        restored_in = float(mi) if isinstance(mi, (int, float)) and mi >= 0 else None
        restored_out = float(mo) if isinstance(mo, (int, float)) and mo >= 0 else None
        legacy_marks_dropped = bool(
            not marks_compatible
            and isinstance(marks, dict)
            and (marks.get("in") is not None or marks.get("out") is not None))
        if restored_in is None or (restored_out is not None
                                   and restored_out <= restored_in):
            restored_out = None
            if restored_in is None:
                restored_in = None
        self._jobs = restored
        if files:
            self.add_paths(files)

        restored_scans = self._restore_scan_records(data, files)
        by_key = {os.path.normcase(os.path.abspath(p)): p for p in files}
        active_file = str(data.get("active_file") or "")
        active_path = by_key.get(
            os.path.normcase(os.path.abspath(active_file))) if active_file else ""
        if active_path and active_path in self.rows:
            self.table.selectRow(self.rows[active_path])
        self.cmb_master.setCurrentIndex(max(0, self.cmb_master.findData(data.get("master_file") or "")))

        # 选片会清掉临时标记，所以标记必须在原视频导入并选中之后恢复。
        self.mark_in = restored_in
        self.mark_out = restored_out
        if self.mark_in is not None or self.mark_out is not None:
            self.ed_mark_in.setText(
                self._mark_text(self.mark_in) if self.mark_in is not None else "")
            self.ed_mark_out.setText(
                self._mark_text(self.mark_out) if self.mark_out is not None else "")
        self._sync_jobs()
        self._sync_marks()
        if legacy_marks_dropped:
            self.log(
                "info",
                "已恢复旧任务和输入队列；旧版首尾标记使用 OSD 横轴坐标，"
                "与新的主镜头 PTS 轴不兼容，已丢弃，任务时间段不受影响")

        self._restore_session_selection(data, restored_scans, dropped, missing_master, dropped_files)

    def _restore_scan_records(self, data: dict, files: list[str]) -> int:
        by_key = {os.path.normcase(os.path.abspath(p)): p for p in files}
        scan_records = data.get("scan_records") or {}
        restored_scans = 0
        if isinstance(scan_records, dict):
            for path, record in scan_records.items():
                target = by_key.get(os.path.normcase(os.path.abspath(str(path))))
                if not target or not isinstance(record, dict):
                    continue
                clean = {
                    key: record.get(key)
                    for key in ("jumps", "defects", "freezes", "sub", "integrity",
                                "duration", "fps", "done", "clock_done",
                                "clock_failed", "defect_done", "defect_failed", "selection_map",
                        "visual", "timing", "visual_engine", "scan_signature", "scan_ignored", "scan_profile")
                    if key in record
                }
                signature = clean.get("scan_signature")
                if signature:
                    try:
                        if list(signature)[1:] != visual.fingerprint(target)[1:]:
                            continue
                        clean["scan_signature"] = [self._merge_set_key(target), *signature[1:]]
                    except (OSError, TypeError):
                        continue
                anchor_data = record.get("anchor")
                anchor = None
                if isinstance(anchor_data, dict):
                    anchor = ClockAnchor.from_dict(anchor_data)
                elif not clean.get("clock_failed"):
                    # 旧快照只存了 jumps/integrity；缓存仍在时直接补回时钟锚点，
                    # 不触发 OCR，也不会让重启后的四轨重新扫描。
                    anchor = load_cached_clock(target)
                if anchor is not None and anchor.ok:
                    clean["anchor"] = anchor
                    events = anchor.missing_time_events()
                    if events:
                        clean["jumps"] = events
                    else:
                        # 快照里已有 jumps、锚点却算不出跳变时保留快照值，
                        # 不能用空列表把旧记录覆盖掉。
                        clean["jumps"] = clean.get("jumps") or []
                    clean.setdefault("clock_done", True)
                self._track_data[target] = clean
                restored_scans += 1
        clock_errors = data.get("clock_errors") or {}
        if isinstance(clock_errors, dict):
            for path, events in clock_errors.items():
                target = by_key.get(os.path.normcase(os.path.abspath(str(path))))
                if target and isinstance(events, list):
                    self._clock_errors_by_path[target] = events

        return restored_scans

    def _select_saved_job(self, data: dict) -> None:
        selected_job_no = data.get("selected_job_no")
        if str(selected_job_no).isdigit():
            wanted = int(selected_job_no)
            idx = next((i for i, job in enumerate(self._jobs)
                        if self._job_no(job, i + 1) == wanted), None)
            if idx is not None:
                self.tbl_jobs.selectRow(idx)

    def _restore_session_selection(self, data: dict, restored_scans: int, dropped: int,
                                   missing_master: int, dropped_files: int) -> None:
        self._select_saved_job(data)
        self._restore_saved_set_view(data)
        selected_segment = data.get("selected_segment")
        if isinstance(selected_segment, int) and 0 <= selected_segment < len(
                self.cur_segments):
            self.timeline.set_selected_segment(selected_segment)
        active_tab = data.get("active_tab")
        if isinstance(active_tab, int) and 0 <= active_tab < self.tabs.count():
            self.tabs.setCurrentIndex(active_tab)

        bits = [f"恢复了 {len(self._jobs)} 条任务"]
        if dropped:
            bits.append(f"{dropped} 条时间段无效已跳过")
        if missing_master:
            bits.append(f"{missing_master} 条的主镜头文件不在了（已改为自动）")
        if dropped_files:
            bits.append(f"{dropped_files} 个队列文件不在了")
        if restored_scans:
            bits.append(f"读取 {restored_scans} 路扫描记录")
        self.log("info", "上次会话：" + "｜".join(bits))


    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(5)

        # 顶部工具栏
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.btn_add = QPushButton("添加文件")
        self.btn_add_dir = QPushButton("添加文件夹")
        self.btn_add.setToolTip("向分段页输入队列添加视频，添加后自动切到分段页")
        self.btn_add_dir.setToolTip("向分段页输入队列添加文件夹，添加后自动切到分段页")
        self.btn_remove = QPushButton("移除素材")
        self.btn_clear = QPushButton("清空素材")
        self.btn_start = QPushButton("开始处理")
        self.btn_start.setObjectName("primary")
        self.btn_start.setToolTip("一次跑完：按时间段切分 + 按段抽帧（抽帧页可关掉抽帧）")
        self.btn_scan = QPushButton("扫描全队列")
        self.btn_scan.setToolTip(
            "扫描输入队列中的原视频：默认跳过已扫且文件未变化的视频；\n"
            "按住 Shift 点击可强制全部重扫。\n"
            "先检查码流完整性，再检查画面时钟跳变。")
        self.btn_open = QPushButton("打开输出")
        self.btn_join = QPushButton("开始处理")
        self.btn_join.setObjectName("primary")
        self.btn_perf = QPushButton("性能：自动")
        self.btn_perf.setToolTip(
            "原视频扫描、合并、分段抽帧按优先级轮流使用后台资源。\n"
            "自动：可选编码器、画质和预设，按参数测速并自动分配并发。"
            "可手动重新检测。切换立即调整并发，编码参数从下一条任务生效。\n"
            "自定义：手动设置编码器、预设、CRF 和并发。\n"
            "预览代理默认原画（不转代理）；需要低画质预览时可手动选择 540p/720p/1080p。")
        self.perf_menu = QMenu(self)
        for mode, title, tip in (
                ("auto", "自动", "检测机器配置并应用自动方案，可复用已有测速结果"),
                ("custom", "自定义", "手动设置编码器、预设、CRF 和并发")):
            action = QAction(title, self)
            action.setCheckable(True)
            action.setData(mode)
            action.setToolTip(tip)
            action.triggered.connect(
                lambda _checked=False, value=mode: self._set_performance_mode(value))
            self.perf_menu.addAction(action)
        self.perf_menu.addAction("重新检测", lambda: self._set_performance_mode("redetect"))
        self.btn_perf.setMenu(self.perf_menu)
        for b in (self.btn_add, self.btn_add_dir, self.btn_remove, self.btn_clear,
                  self.btn_scan,
                  self.btn_open, self.btn_join, self.btn_perf):
            b.setFixedHeight(30)

        def vline() -> QFrame:
            f = QFrame()
            f.setFrameShape(QFrame.Shape.VLine)
            f.setFixedSize(1, 20)
            f.setStyleSheet("background:#3d434c; border:none;")
            return f

        bar.addWidget(QLabel("队列优先级"))
        bar.addSpacing(8)
        from PyQt6.QtWidgets import QRadioButton, QButtonGroup
        self.priority_group = QButtonGroup(self)
        self.ck_output_priority = QRadioButton("分段抽帧优先")
        self.ck_parallel_scan = QRadioButton("扫描优先")
        self.ck_merge_priority = QRadioButton("合并优先")
        for button in (self.ck_output_priority, self.ck_parallel_scan, self.ck_merge_priority):
            self.priority_group.addButton(button)
            button.setToolTip("优先类别清空后继续其他任务。切换时不再补新路，已开的分段、抽帧、合并镜头或扫描步骤完成后交接。")
            bar.addWidget(button)
            bar.addSpacing(10)
        bar.addStretch(1)
        self.priority_group.buttonToggled.connect(self._priority_changed)
        bar.addWidget(vline())
        bar.addSpacing(4)
        for b in (self.btn_perf, self.btn_open):
            bar.addWidget(b)
        self._updates = UpdateControls(self, bar)
        root.addLayout(bar)

        self.btn_add.clicked.connect(self.add_files)
        self.btn_add_dir.clicked.connect(self.add_folder)
        self.btn_remove.clicked.connect(self.remove_selected)
        self.btn_clear.clicked.connect(self.clear_queue)
        self.btn_scan.clicked.connect(self.scan_all_queue)
        self.btn_open.clicked.connect(self.open_output_dir)
        self.btn_join.clicked.connect(self.start_merge_all)

        body = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(body, 1)
        self.split_body = body

        # -------------------------------------------------- 左栏：队列 + 参数
        left = QSplitter(Qt.Orientation.Vertical)
        left.setChildrenCollapsible(False)
        left.setMinimumWidth(540)
        left.setMaximumWidth(820)
        self.split_left = left

        box_queue = QGroupBox()
        box_queue.setProperty("workPanel", True)
        self.box_queue = box_queue
        box_queue.setToolTip("可把视频或文件夹直接拖进来；只读文件名与秒数，不改源文件")
        queue_body = QWidget()
        input_row_height = 26
        input_rows_visible = 4
        lq = QVBoxLayout(queue_body)
        lq.setContentsMargins(2, 2, 2, 2)
        lq.setSpacing(4)
        queue_actions = QHBoxLayout()
        queue_actions.setSpacing(4)
        for button in (self.btn_add, self.btn_add_dir,
                       self.btn_remove, self.btn_clear):
            button.setProperty("compactAction", True)
            queue_actions.addWidget(button)
        queue_actions.addStretch(1)
        lq.addLayout(queue_actions)
        self.table = DropTable(0, 4)
        self.table.setHorizontalHeaderLabels(["文件", "时长", "分辨率", "扫描"])
        self.table.setSelectionBehavior(DropTable.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(DropTable.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(input_row_height)
        self.table.setAlternatingRowColors(True)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i, w in ((1, 86), (2, 102), (3, 146)):
            hh.setSectionResizeMode(i, QHeaderView.ResizeMode.Fixed)
            self.table.setColumnWidth(i, w)
        # 输入栏固定显示完整四路素材：表头 + 4 行，不靠滚动条猜是否还有一路。
        input_table_height = (
            input_row_height * input_rows_visible
            + max(26, hh.sizeHint().height()) + 16)
        self.table.setMinimumHeight(input_table_height)
        self.table.setMaximumHeight(input_table_height)
        queue_body.setMinimumHeight(input_table_height + 44)
        self.table.itemSelectionChanged.connect(self.on_select)
        self.table.itemClicked.connect(self._on_input_item_clicked)
        self.table.filesDropped.connect(self.add_paths)
        lq.addWidget(self.table)
        self._queue_fold = self._fold_panel(
            box_queue, queue_body, "输入队列", input_table_height + 84)

        # 左栏下部：参数
        self.tabs = QTabWidget()
        for page, title in ((self._tab_merge(), "合并"), (self._tab_segment(), "分段"),
                            (self._tab_frames(), "抽帧")):
            scroll = QScrollArea()
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setWidgetResizable(True)
            scroll.setWidget(page)
            self.tabs.addTab(scroll, title)
        for table in (self.table, self.tbl_jobs, self.tbl_merge_tasks,
                      self.tbl_merge_results, self.tbl_frame_jobs, self.tbl_frame_results):
            table.setProperty("queueTable", True)
            table.setShowGrid(False)
            table.setAlternatingRowColors(True)
            table.setMouseTracking(True)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        left.addWidget(self.tabs)
        left.setSizes([700])
        left.setStretchFactor(0, 1)
        left.setStretchFactor(1, 2)
        body.addWidget(left)

        # -------------------------------------------- 右栏：播放器 + 时间轴
        right = QSplitter(Qt.Orientation.Vertical)
        self.split_right = right

        box_play = QGroupBox("预览与时间轴")
        box_play.setProperty("workPanel", True)
        box_play.setObjectName("previewWorkspace")
        # 视频 | 轨道 上下用可拖动分隔条分开：各自高度随意调，状态持久化
        inner = QSplitter(Qt.Orientation.Vertical)
        inner.setObjectName("previewSplitter")
        inner.setChildrenCollapsible(False)
        inner.setHandleWidth(6)
        self.split_right_inner = inner

        w_video = QWidget()
        w_video.setObjectName("previewVideoPane")
        lv = QVBoxLayout(w_video)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(6)
        self.vplayer = VideoPlayer()
        self.vplayer.positionChanged.connect(self.timeline_follow)
        self.vplayer.backendFailed.connect(self._on_backend_failed)
        self.vplayer.proxyRequested.connect(self._build_preview_proxy)
        self.vplayer.qualityChanged.connect(self._on_preview_quality)
        self.vplayer.slider.sliderPressed.connect(self._reserve_preview)
        lv.addWidget(self.vplayer, 1)
        inner.addWidget(w_video)

        w_track = QWidget()
        w_track.setObjectName("previewTrackPane")
        lp = QVBoxLayout(w_track)
        lp.setContentsMargins(0, 0, 0, 0)
        lp.setSpacing(2)

        # 标记首尾：播放到位置直接点按钮，起止同时标在进度条与时间轴上
        mark_strip = QWidget()
        mark_strip.setObjectName("previewMarkStrip")
        mark = QHBoxLayout(mark_strip)
        mark.setContentsMargins(5, 2, 5, 2)
        mark.setSpacing(4)

        self.ed_mark_in = QLineEdit()
        self.ed_mark_in.setPlaceholderText("起点")
        self.ed_mark_in.setFixedWidth(88)
        self.ed_mark_in.setToolTip(
            "当前起点。可直接输入后回车，写法都认：\n"
            "18:03:30 / 18：03：30 / 18.03.30 / 18-03-30 / 18 03 30\n"
            "180330（时分秒连写）/ 18时03分30秒 / 18点03分 / 18:03（按时:分）\n"
            "2026-11-08 18:03:30 / 20261108180330（带日期也认）")
        self.btn_set_in = QPushButton("设为起点")
        self.btn_set_in.setFixedSize(70, 28)
        self.btn_set_in.setToolTip("把播放器当前画面设为这一段起点（I 或 ↑），也可拖动时间轴上的「起」")
        mark.addWidget(self.ed_mark_in)
        mark.addWidget(self.btn_set_in)

        arrow = QLabel("→")
        arrow.setObjectName("hint")
        mark.addWidget(arrow)

        self.ed_mark_out = QLineEdit()
        self.ed_mark_out.setPlaceholderText("终点")
        self.ed_mark_out.setFixedWidth(88)
        self.ed_mark_out.setToolTip(
            "当前终点。可直接输入后回车，写法都认：\n"
            "18:04:00 / 18：04：00 / 18.04.00 / 18-04-00 / 18 04 00\n"
            "180400（时分秒连写）/ 18时04分 / 18点04分 / 18:04（按时:分）\n"
            "2026-11-08 18:04:00 / 20261108180400（带日期也认）")
        self.btn_set_out = QPushButton("设为终点")
        self.btn_set_out.setFixedSize(70, 28)
        self.btn_set_out.setToolTip("设为终点（O 或 ↓），这一段直接排进任务列表")
        mark.addWidget(self.ed_mark_out)
        mark.addWidget(self.btn_set_out)

        self.btn_add_typed_range = QPushButton("添加")
        self.btn_add_typed_range.setFixedSize(50, 28)
        self.btn_add_typed_range.setToolTip("将输入框里的起点和终点添加到任务列表")
        self.btn_add_typed_range.clicked.connect(self.add_typed_range)
        mark.addWidget(self.btn_add_typed_range)

        self.btn_mark_undo = QPushButton("撤销")
        self.btn_mark_undo.setFixedSize(50, 28)
        self.btn_mark_undo.setToolTip(
            "撤销上一步：首尾标记与任务列表一起回退（快捷键 Ctrl+Z）。\n"
            "在轨道上点错段块按 Delete 撤掉的那一条，也走这里回退。")
        self.btn_mark_undo.clicked.connect(self.undo_job)
        mark.addWidget(self.btn_mark_undo)

        self.btn_mark_reset = QPushButton("重置")
        self.btn_mark_reset.setFixedSize(50, 28)
        self.btn_mark_reset.setToolTip(
            "一键清空：轨道上的段块、任务列表、首尾标记和选中态全部清掉（可 Ctrl+Z 撤销）")
        self.btn_mark_reset.clicked.connect(self.reset_jobs)
        mark.addWidget(self.btn_mark_reset)

        self.lbl_mark = QLabel("")
        self.lbl_mark.setObjectName("hint")
        mark.addStretch(1)
        self.btn_keys = QPushButton("键位")
        self.btn_keys.setMinimumWidth(54)
        self.btn_keys.setToolTip(
            "快捷键：空格播放 · I/O 或 ↑↓ 标起止 · ←→ 短按逐帧、长按快览 · 1~4 切轨道 · Tab 跳段")
        self.btn_keys.clicked.connect(self.show_shortcuts)
        mark.addWidget(self.btn_keys)
        lp.addWidget(mark_strip)
        self.lbl_mark.setWordWrap(True)
        lp.addWidget(self.lbl_mark)

        self.timeline = TimelineWidget()
        self.timeline.seekRequested.connect(
            lambda seconds: self.seek_preview(seconds, immediate=True))
        self.timeline.markMoved.connect(self.on_mark_moved)
        self.timeline.markReleased.connect(self.on_mark_released)
        self.timeline.trackActivated.connect(self._on_track_clicked)
        self.timeline.anomalyRequested.connect(self._preview_anomaly)
        self.timeline.trackHintRequested.connect(self.log_info_hint)
        self.timeline.segmentClicked.connect(self._on_segment_clicked)
        self.timeline.segmentDeleteRequested.connect(self._on_segment_delete)
        self.timeline.segmentMenuRequested.connect(self._on_segment_menu)
        self.timeline.setMinimumHeight(96)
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
        inner.setSizes([600, 200])
        inner.setStretchFactor(0, 3)
        inner.setStretchFactor(1, 1)
        lpw = QVBoxLayout(box_play)
        lpw.setContentsMargins(8, 6, 8, 8)
        lpw.addWidget(inner)
        right.addWidget(box_play)

        # -------------------------------------------- 右栏下部：运行日志
        # 抽出的图片直接在输出文件夹里看（原图、可归档），缩略图网格冗余已移除；
        # 释放的整行空间给视频/轨道与日志
        box_log = QGroupBox()
        box_log.setProperty("workPanel", True)
        box_log.setObjectName("workspaceLog")
        log_body = QWidget()
        ll = QVBoxLayout(log_body)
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
        self.chk_log_details = QCheckBox("显示细节")
        self.chk_log_details.setToolTip("显示预检、耗时和处理细节")
        self.chk_log_details.toggled.connect(self._refresh_log_view)
        lhead.addWidget(self.chk_log_details)
        copy_details = QPushButton("复制日志")
        copy_details.clicked.connect(self._copy_log)
        lhead.addWidget(copy_details)
        ll.addLayout(lhead)
        self._log_entries = deque(maxlen=5000)
        self.log_view = QTextEdit()
        self.log_view.setObjectName("workspaceLogText")
        self.log_view.setReadOnly(True)
        self.log_view.document().setMaximumBlockCount(5000)
        self.log_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.log_view.customContextMenuRequested.connect(self._log_menu)
        ll.addWidget(self.log_view)
        self._log_fold = self._fold_panel(box_log, log_body, "运行日志")
        right.addWidget(box_log)

        right.setChildrenCollapsible(False)
        right.setHandleWidth(6)
        right.setSizes([640, 160])
        right.setStretchFactor(0, 4)
        right.setStretchFactor(1, 1)
        body.addWidget(right)
        body.setSizes([620, 1040])
        body.setStretchFactor(0, 0)
        body.setStretchFactor(1, 1)

        self.setCentralWidget(central)

        self.progress = SmoothProgressBar()
        self.progress.setFixedWidth(590)
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(True)
        self.lbl_now = QLabel("")
        self.lbl_now.setObjectName("hint")
        self.lbl_now.setToolTip("当前播放位置：视频内时间 + 画面上烧录的内置时间")
        self._now_ms = 0.0
        self.status_label = QLabel("空闲")
        self.btn_task_center = QPushButton("运行 0 · 排队 0")
        self.btn_task_center.setProperty("compactAction", True)
        self.btn_task_center.setEnabled(False)
        self.btn_task_center.setToolTip("查看正在运行和等待中的扫描、分段、合并任务")
        self.btn_task_center.clicked.connect(self.show_task_center)
        self.lbl_budget = QLabel("并发 空闲")
        self.lbl_budget.setObjectName("hint")
        self.lbl_budget.setToolTip("后台媒体额度、排队和前台预留")
        self.statusBar().addPermanentWidget(self.lbl_now)
        self.statusBar().addPermanentWidget(self.btn_task_center)
        self.statusBar().addPermanentWidget(self.lbl_budget)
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
        g.setContentsMargins(6, 6, 6, 6)
        g.setSpacing(5)

        suite_header = QFrame()
        suite_header.setObjectName("suiteHeader")
        suite = QHBoxLayout(suite_header)
        suite.setContentsMargins(8, 5, 5, 5)
        suite.setSpacing(6)
        self.lbl_source_set = QLabel("当前套：未分配")
        self.lbl_source_set.setObjectName("suiteName")
        self.lbl_source_set.setWordWrap(True)
        suite.addWidget(self.lbl_source_set, 1)
        btn_choose_set = QPushButton("切换套")
        btn_choose_set.clicked.connect(self.choose_source_set)
        suite.addWidget(btn_choose_set)
        self.btn_set_queue = QPushButton("排队 0")
        self.btn_set_queue.setEnabled(False)
        self.btn_set_queue.setToolTip("查看或取消跨套排队的扫描/输出/合并")
        self.btn_set_queue.clicked.connect(self.show_set_queue)
        suite.addWidget(self.btn_set_queue)
        self.btn_open_source_set = QPushButton("打开本套输出")
        self.btn_open_source_set.setEnabled(False)
        self.btn_open_source_set.clicked.connect(self.open_source_set)
        suite.addWidget(self.btn_open_source_set)
        g.addWidget(suite_header)
        g.addWidget(self.box_queue)

        self.ck_extract = QCheckBox("同时抽帧")
        self.ck_extract.setChecked(True)
        self.ck_extract.setToolTip(
            "勾选后按抽帧页的采样和图片设置取帧，来源和输出目录使用本页设置。\n"
            "取消勾选时只切段。")
        self.ck_combined_frames_segment = QCheckBox("分段视频优先")
        self.ck_combined_frames_segment.setChecked(True)
        self.ck_combined_frames_segment.setToolTip(
            "本页分段并抽帧时生效。勾选后优先读分段视频，取帧失败时回读原视频。\n"
            "取消勾选时直接从原视频取帧。")
        self.ck_extract.toggled.connect(self.ck_combined_frames_segment.setEnabled)

        box = QGroupBox("本次任务")
        box.setProperty("workPanel", True)
        box.setToolTip(
            "每条任务 = 一个时间段 + 一个主镜头；点任务行右侧「开始」处理该条。\n"
            "在预览区标好起点和终点，点「设为终点」即排进这里；换主镜头再标一段就多一条。")
        bv = QVBoxLayout(box)
        bv.setContentsMargins(8, 6, 8, 6)
        bv.setSpacing(6)

        # 轨道显示「主」，保留原选择模型供快捷键、右键及快照共用。
        self.cmb_master = QComboBox(box)
        self.cmb_master.hide()
        self.cmb_master.setToolTip(
            "选择时间轴和新建任务使用的主镜头。「自动」以当前预览为标段基准。\n"
            "按 1~4 同时切换预览和主镜头。双击轨道或按 Ctrl+Tab 只切换预览。\n"
            "要修改已建任务的主镜头，请使用任务表右键菜单。")
        self._refresh_master_combo()
        # 主镜头下拉变化时立即刷新时间轴和「主」标记。
        self.cmb_master.currentIndexChanged.connect(self._on_master_changed)

        self.lbl_clock = QLabel("选择视频后自动读取画面上的时间")
        self.lbl_clock.setObjectName("hint")
        self.lbl_clock.setWordWrap(True)
        self.lbl_clock.hide()

        # 扫描状态直接写进输入队列表格；保留隐藏标签兼容内部状态更新。
        self.lbl_jumps = QLabel("时钟 --", box)
        self.lbl_jumps.hide()
        self.lbl_defects = QLabel("码流 --", box)
        self.lbl_defects.hide()

        self.btn_start_unstarted = QPushButton("开始处理")
        self.btn_start_unstarted.setObjectName("primary")
        self.btn_start_unstarted.setProperty("compactAction", True)
        self.btn_start_unstarted.setToolTip("按列表顺序处理当前套所有未开始的任务。")
        self.btn_start_unstarted.clicked.connect(self._on_task_run_control)
        self.btn_output_stop = QPushButton("停止本套")
        self.btn_output_stop.setEnabled(False)
        self.btn_output_stop.setToolTip("停止正在输出的一套，保留其他套的队列")
        self.btn_output_stop.clicked.connect(self.stop_output_set)
        self.btn_queue_pause = QPushButton("暂停队列")
        self.btn_queue_pause.setEnabled(False)
        self.btn_queue_pause.setToolTip("只暂停后续任务；当前任务继续完成")
        self.btn_queue_pause.clicked.connect(self.toggle_batch_queue_pause)
        bar = QHBoxLayout()
        bar.setSpacing(4)
        controls = QGridLayout()
        controls.setHorizontalSpacing(16)
        controls.setVerticalSpacing(8)
        for button in (self.btn_scan, self.btn_start_unstarted):
            button.setFixedSize(110, 32)
        controls.addWidget(self.btn_scan, 0, 0)
        controls.addWidget(self.btn_start_unstarted, 1, 0)
        controls.addWidget(self.ck_extract, 1, 1)
        controls.addWidget(self.ck_combined_frames_segment, 1, 2, 1, 2)
        self._add_scan_controls(controls)
        bv.addLayout(controls)
        self.btn_del_job = QPushButton("删除所选")
        self.btn_del_job.setToolTip("删掉选中的任务行（可按住 Ctrl 多选）")
        self.btn_del_job.clicked.connect(self.del_job)
        self.btn_clear_jobs = QPushButton("清空列表")
        self.btn_clear_jobs.setToolTip("清空任务列表，保留已交给后台处理的任务")
        self.btn_clear_jobs.clicked.connect(self.clear_jobs)
        self.btn_pick_names = QPushButton("批量取名")
        self.btn_pick_names.setToolTip(
            "从拍摄表格批量取任务名（表头「任务名称」那一列，\n"
            "或重命名表 C 列的新文件名），弹窗里为每条任务单独选择名称。\n"
            "允许任务 1 和任务 2 选用同一个名称；确定后一次性写回。\n"
            "名称就是输出文件夹名：输出根\\<名称>\\视频|图片|清单\\<镜头>")
        self.btn_pick_names.setToolTip("统一选择场地和天气，再逐条选择或输入动作。")
        self.btn_pick_names.clicked.connect(self.pick_structured_task_names)
        self.btn_restore_set_tasks = QPushButton("恢复任务")
        self.btn_restore_set_tasks.setToolTip("从当前素材套的快照恢复任务，不会开始导出。")
        self.btn_restore_set_tasks.clicked.connect(self.restore_set_tasks)
        for button in (self.btn_del_job, self.btn_clear_jobs,
                       self.btn_pick_names, self.btn_restore_set_tasks,
                       self.btn_queue_pause, self.btn_output_stop):
            button.setProperty("compactAction", True)
            bar.addWidget(button)
        bar.addStretch(1)
        bv.addLayout(bar)

        self.tbl_jobs = QTableWidget(0, 7)
        self.tbl_jobs.setProperty("queueTable", True)
        self.tbl_jobs.setObjectName("workspaceTasks")
        self.tbl_jobs.verticalHeader().setDefaultSectionSize(30)
        self.tbl_jobs.setShowGrid(False)
        self.tbl_jobs.setAlternatingRowColors(True)
        self.tbl_jobs.setMouseTracking(True)
        self.tbl_jobs.setItemDelegate(_TaskCellDelegate(self.tbl_jobs))
        self.tbl_jobs.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.tbl_jobs.setHorizontalHeaderLabels(
            ["编号", "名称", "时间段", "主镜头", "段数", "总进度", "操作"])
        self.tbl_jobs.verticalHeader().setVisible(False)
        self.tbl_jobs.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_jobs.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        # 名称和时间段就地编辑；提交时统一校验并回退非法值。
        self.tbl_jobs.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed)
        self.tbl_jobs.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_jobs.itemChanged.connect(self._on_job_item_changed)
        self.tbl_jobs.setMinimumHeight(72)
        jh = self.tbl_jobs.horizontalHeader()
        jh.setMinimumSectionSize(32)
        jh.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.tbl_jobs.setColumnWidth(0, 36)
        jh.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.tbl_jobs.setColumnWidth(1, 106)
        jh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        jh.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.tbl_jobs.setColumnWidth(3, 50)
        jh.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.tbl_jobs.setColumnWidth(4, 40)
        jh.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.tbl_jobs.setColumnWidth(5, 84)
        jh.setSectionResizeMode(6, QHeaderView.ResizeMode.Fixed)
        self.tbl_jobs.setColumnWidth(6, 64)
        bv.addWidget(self.tbl_jobs, 1)

        self.task_summary = QFrame()
        self.task_summary.setObjectName("taskSummary")
        summary = QHBoxLayout(self.task_summary)
        summary.setContentsMargins(8, 5, 6, 5)
        summary.setSpacing(6)
        self.lbl_task_summary = QLabel()
        self.lbl_task_summary.setWordWrap(True)
        self.lbl_task_summary.setObjectName("taskSummaryText")
        summary.addWidget(self.lbl_task_summary, 1)
        self.btn_summary_output = QPushButton("打开本套输出")
        self.btn_summary_output.setProperty("compactAction", True)
        self.btn_summary_output.clicked.connect(self._open_task_summary_output)
        summary.addWidget(self.btn_summary_output)
        self.btn_summary_issues = QPushButton("查看异常")
        self.btn_summary_issues.setProperty("compactAction", True)
        self.btn_summary_issues.setProperty("resultAction", True)
        self.btn_summary_issues.clicked.connect(lambda: self._show_task_issues())
        summary.addWidget(self.btn_summary_issues)
        self.task_summary.hide()
        bv.addWidget(self.task_summary)

        outbox = QGroupBox()
        outbox.setProperty("workPanel", True)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(self._tab_output())
        scroll.setMinimumHeight(120)
        self._output_fold = self._fold_panel(outbox, scroll, "切段输出", 330)

        section = QSplitter(Qt.Orientation.Vertical)
        section.setChildrenCollapsible(False)
        section.addWidget(box)
        section.addWidget(outbox)
        def reveal_output(opened):
            if opened and getattr(self, "_compact_folds", False):
                self._queue_fold.setChecked(False)
                QTimer.singleShot(0, lambda: section.setSizes([260, 285]))
        self._output_fold.toggled.connect(reveal_output)
        section.setSizes([460, 220])
        section.setStretchFactor(0, 3)
        section.setStretchFactor(1, 2)
        g.addWidget(section, 1)

        return w

    @staticmethod
    def _fold_panel(box, body, title, expanded_height=16777215):
        box.setProperty("foldPanel", True)
        layout = QVBoxLayout(box)
        layout.setContentsMargins(6, 4, 6, 6)
        layout.setSpacing(3)
        toggle = QPushButton(title)
        toggle.setCheckable(True)
        layout.addWidget(toggle)
        layout.addWidget(body, 1)

        def show_content(expanded):
            body.setVisible(expanded)
            toggle.setText(title + (" ▾" if expanded else " ▸"))
            box.setMaximumHeight(expanded_height if expanded else toggle.sizeHint().height() + 12)

        toggle.toggled.connect(show_content)
        toggle.setChecked(True)
        return toggle

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._place_christmas_egg()
        compact = event.size().height() < 820 or event.size().width() < 1250
        if hasattr(self, "_log_fold") and compact != getattr(self, "_compact_folds", None):
            self._compact_folds = compact
            self._output_fold.setChecked(not compact)
            self._log_fold.setChecked(not compact)

    def _tab_frames(self) -> QWidget:
        w = QWidget()
        outer = QVBoxLayout(w)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(6)
        params = QGroupBox("抽帧参数")
        g = QGridLayout(params)
        g.setContentsMargins(10, 8, 10, 10)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)

        row0 = QHBoxLayout()
        row0.setSpacing(10)
        row0.addStretch(1)
        self.btn_frames_all = QPushButton("开始处理")
        self.btn_frames_all.setObjectName("primary")
        self.btn_frames_all.clicked.connect(self.start_frames_all)
        row0.addWidget(self.btn_frames_all)

        g.addWidget(self._field("抽帧方式"), 1, 0)
        row_m = QHBoxLayout()
        row_m.setSpacing(10)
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
        self.sp_sampling.setValue(1.0)
        self.sp_sampling.setDecimals(1)
        self.sp_sampling.setSuffix(" 秒/张")
        row_v.addWidget(self.sp_sampling)
        row_v.addStretch(1)
        g.addLayout(row_v, 2, 1)

        g.addWidget(self._field("图片质量"), 3, 0)
        row2 = QHBoxLayout()
        row2.setSpacing(10)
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
                                   "必要时回读原视频或尝试邻近帧（备注写进 _index.csv）")
        row_r.addWidget(self.sp_retries)
        row_r.addStretch(1)
        g.addLayout(row_r, 7, 1)

        self.ck_skip_first = QCheckBox("跳过每段首帧（相邻段首尾重复时使用）")
        g.addWidget(self.ck_skip_first, 8, 0, 1, 2)
        g.setRowStretch(9, 1)

        existing = QGroupBox("输入队列")
        ev = QVBoxLayout(existing)
        ev.setContentsMargins(6, 4, 6, 6)
        head = QHBoxLayout()
        self.lbl_existing = QLabel("从分段输出根读取 manifest.json")
        self.lbl_existing.setObjectName("hint")
        head.addStretch(1)
        for text, handler in (
                ("添加文件", self.add_frame_task_files),
                ("添加文件夹", self.add_frame_task_folder),
                ("移除素材", self.remove_frame_tasks),
                ("清空素材", self.clear_frame_tasks)):
            btn = QPushButton(text)
            btn.setProperty("compactAction", True)
            btn.clicked.connect(handler)
            head.addWidget(btn)
        ev.addLayout(head)
        self.tbl_frame_jobs = QTableWidget(0, 4)
        self.tbl_frame_jobs.setHorizontalHeaderLabels(
            ["任务", "镜头", "段数", "处理"])
        self.tbl_frame_jobs.verticalHeader().setVisible(False)
        self.tbl_frame_jobs.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        fh = self.tbl_frame_jobs.horizontalHeader()
        fh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i, width in ((1, 76), (2, 48), (3, 88)):
            fh.setSectionResizeMode(i, QHeaderView.ResizeMode.Fixed)
            self.tbl_frame_jobs.setColumnWidth(i, width)
        ev.addWidget(self.tbl_frame_jobs, 1)

        result_box = QGroupBox("已有抽帧结果")
        rv = QVBoxLayout(result_box)
        rv.setContentsMargins(6, 4, 6, 6)
        self.lbl_frame_results = QLabel("已生成图片的任务")
        self.lbl_frame_results.setObjectName("hint")
        self.tbl_frame_results = QTableWidget(0, 4)
        self.tbl_frame_results.setHorizontalHeaderLabels(
            ["任务", "镜头", "图片数", "状态"])
        self.tbl_frame_results.verticalHeader().setVisible(False)
        self.tbl_frame_results.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        rh = self.tbl_frame_results.horizontalHeader()
        rh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i, width in ((1, 76), (2, 72), (3, 72)):
            rh.setSectionResizeMode(i, QHeaderView.ResizeMode.Fixed)
            self.tbl_frame_results.setColumnWidth(i, width)
        rv.addWidget(self.tbl_frame_results, 1)

        existing.setMinimumHeight(140)
        existing.setMaximumHeight(250)
        outer.addWidget(existing)
        outrow = QHBoxLayout()
        outrow.setSpacing(8)
        outrow.addWidget(self._field("抽帧输出根"))
        self.ed_frames_out = QLineEdit()
        self.ed_frames_out.setPlaceholderText(
            "留空：写回各任务原目录；自定义：生成最老版 任务名/任务名_镜头 结构")
        outrow.addWidget(self.ed_frames_out, 1)
        btn_frames_out = QPushButton("浏览…")
        btn_frames_out.clicked.connect(self.pick_frames_output)
        outrow.addWidget(btn_frames_out)
        g.addLayout(outrow, 0, 0, 1, 2)
        outer.addLayout(row0)
        params.setMinimumHeight(params.minimumSizeHint().height())
        body_split = QSplitter(Qt.Orientation.Vertical)
        body_split.setChildrenCollapsible(False)
        body_split.addWidget(params)
        body_split.addWidget(result_box)
        body_split.setSizes([340, 320])
        outer.addWidget(body_split, 1)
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
        self.sp_sampling.setValue(prev.get(mode, {"time": 1.0, "fps": 1.0,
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

    def _tab_merge(self) -> QWidget:
        """合并页：文件夹任务队列与已完成结果分开显示。"""
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(8, 8, 8, 8)
        v.setSpacing(6)
        outrow = QHBoxLayout()
        outrow.setSpacing(10)
        outrow.addWidget(self._field("合并输出根"))
        self.ed_merge_root = QLineEdit()
        self.ed_merge_root.setPlaceholderText("选择输出根目录，成品放入与原素材同名的文件夹")
        outrow.addWidget(self.ed_merge_root, 1)
        btn_out = QPushButton("浏览…")
        btn_out.clicked.connect(self.pick_merge_root)
        outrow.addWidget(btn_out)
        v.addLayout(outrow)
        merge_perf = QHBoxLayout()
        merge_perf.setSpacing(10)
        merge_perf.addWidget(QLabel("帧率扫描路数"))
        self.sp_merge_scan = QSpinBox()
        self.sp_merge_scan.setRange(1, 4)
        self.sp_merge_scan.setToolTip("合并前读取视频帧率的并发路数")
        self.sp_merge_scan.valueChanged.connect(
            self._on_runtime_concurrency_changed)
        merge_perf.addWidget(self.sp_merge_scan)
        merge_perf.addSpacing(12)
        merge_perf.addWidget(QLabel("实际合成路数"))
        self.sp_merge_conc = QSpinBox()
        self.sp_merge_conc.setRange(1, 4)
        self.sp_merge_conc.setToolTip("真正执行 FFmpeg 合并的并行方向数")
        self.sp_merge_conc.valueChanged.connect(
            self._on_runtime_concurrency_changed)
        merge_perf.addWidget(self.sp_merge_conc)
        merge_perf.addStretch(1)
        v.addLayout(merge_perf)

        # 合并固定为「按文件名编号排序 + 统一项目帧率」：不补黑、不读内置时间。
        # 方式和编码器控件保留给设置同步用，但不再显示，也不给用户改动。
        self.cmb_merge_mode = QComboBox(w)
        self.cmb_merge_mode.addItem("按文件名编号排序并统一项目帧率", "file")
        self.cmb_merge_mode.setCurrentIndex(0)
        self.cmb_merge_mode.setVisible(False)
        self.cmb_merge_encoder = QComboBox(w)
        for text, value in ENCODER_CHOICES:
            self.cmb_merge_encoder.addItem(text, value)
        self.cmb_merge_encoder.setVisible(False)
        self.btn_merge_set_stop = QPushButton("停止本套")
        self.btn_merge_set_stop.setEnabled(False)
        self.btn_merge_set_stop.setToolTip("停止当前合并套的所有镜头，其他套继续")
        self.btn_merge_set_stop.clicked.connect(self.stop_merge_set)
        self._refresh_merge_start_button()

        actions = QHBoxLayout()
        for text, handler in (
                ("添加文件", self.add_merge_files),
                ("添加文件夹", self.add_merge_folder),
                ("切换套", self.switch_merge_set),
                ("删除所选", self.remove_merge_tasks),
                ("清空任务", self.clear_merge_tasks)):
            btn = QPushButton(text)
            btn.clicked.connect(handler)
            actions.addWidget(btn)
        actions.addStretch(1)
        self.ck_merge_auto_scan = QCheckBox(
            "合并完成后自动加入分段并扫描（按套分开）")
        self.ck_merge_auto_scan.setToolTip(
            "同一套所有镜头方向都合并成功后，才创建独立素材套并排入扫描队列；\n"
            "有失败或仍在合并的方向时不会自动扫描。")
        self.btn_merge_pause = QPushButton("暂停")
        self.btn_merge_pause.setEnabled(False)
        self.btn_merge_pause.setToolTip("立即挂起当前合并进程；继续时从原位置接着合并")
        self.btn_merge_pause.clicked.connect(self.toggle_merge_pause)
        self.btn_merge_queue_pause = QPushButton("暂停队列")
        self.btn_merge_queue_pause.setEnabled(False)
        self.btn_merge_queue_pause.setToolTip("只暂停后续合并；当前进程继续完成")
        self.btn_merge_queue_pause.clicked.connect(self.toggle_merge_queue_pause)

        task_box = QGroupBox("输入队列")
        task_box.setMinimumHeight(140)
        task_box.setMaximumHeight(250)
        tv = QVBoxLayout(task_box)
        tv.setContentsMargins(6, 4, 6, 6)
        tv.addLayout(actions)
        tv.addWidget(self.ck_merge_auto_scan)
        self.lbl_merge_tasks = QLabel("尚未添加镜头文件夹")
        self.lbl_merge_tasks.setObjectName("hint")
        self.tbl_merge_tasks = QTableWidget(0, 5)
        self.tbl_merge_tasks.setHorizontalHeaderLabels(
            ["素材套 / 任务文件夹", "视频数", "状态", "进度", "总进度"])
        self.tbl_merge_tasks.verticalHeader().setVisible(False)
        self.tbl_merge_tasks.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_merge_tasks.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tbl_merge_tasks.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_merge_tasks.cellClicked.connect(self._show_merge_task_details)
        th = self.tbl_merge_tasks.horizontalHeader()
        th.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i, width in ((1, 76), (2, 88), (3, 72), (4, 78)):
            th.setSectionResizeMode(i, QHeaderView.ResizeMode.Fixed)
            self.tbl_merge_tasks.setColumnWidth(i, width)
        tv.addWidget(self.tbl_merge_tasks, 1)

        existing = QGroupBox("已有合并结果")
        ev = QVBoxLayout(existing)
        ev.setContentsMargins(6, 4, 6, 6)
        head = QHBoxLayout()
        self.lbl_merge_existing = QLabel("已完成任务")
        self.lbl_merge_existing.setObjectName("hint")
        head.addStretch(1)
        self.btn_refresh_merge = QPushButton("刷新")
        self.btn_refresh_merge.clicked.connect(self.refresh_merge_results)
        head.addWidget(self.btn_refresh_merge)
        btn_load_segments = QPushButton("载入分段队列")
        btn_load_segments.clicked.connect(self.load_merge_set_for_segmentation)
        head.addWidget(btn_load_segments)
        ev.addLayout(head)
        self.tbl_merge_results = QTableWidget(0, 4)
        self.tbl_merge_results.setHorizontalHeaderLabels(
            ["任务", "输出文件", "状态", "完成时间"])
        self.tbl_merge_results.verticalHeader().setVisible(False)
        self.tbl_merge_results.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        rh = self.tbl_merge_results.horizontalHeader()
        for i, width in ((0, 110), (2, 72), (3, 130)):
            rh.setSectionResizeMode(i, QHeaderView.ResizeMode.Fixed)
            self.tbl_merge_results.setColumnWidth(i, width)
        rh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        ev.addWidget(self.tbl_merge_results, 1)

        v.insertWidget(0, task_box, 3)
        merge_actions = QHBoxLayout()
        merge_actions.addStretch(1)
        merge_actions.addWidget(self.btn_join)
        btn_retry_merge = QPushButton("重试本路")
        btn_retry_merge.clicked.connect(self.retry_selected_merge)
        merge_actions.addWidget(btn_retry_merge)
        btn_clean_merge = QPushButton("清理安全项")
        btn_clean_merge.setToolTip("移除完成、重复和已停止的界面记录，不删除输出文件")
        btn_clean_merge.clicked.connect(self.clean_merge_safe_records)
        merge_actions.addWidget(btn_clean_merge)
        merge_actions.addWidget(self.btn_merge_pause)
        merge_actions.addWidget(self.btn_merge_queue_pause)
        merge_actions.addWidget(self.btn_merge_set_stop)
        v.insertLayout(1, merge_actions)
        v.addWidget(existing, 2)
        return w

    def pick_merge_root(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "选择合并输出根目录",
            self.ed_merge_root.text().strip() or output_root())
        if folder:
            self.ed_merge_root.setText(folder)
            self.settings.last_output_dir = folder
            save_settings(self.settings)

    def pick_frames_output(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "选择抽帧输出根",
            self.ed_frames_out.text().strip() or self.ed_out.text().strip()
            or output_root())
        if folder:
            self.ed_frames_out.setText(folder)

    def _existing_manifests(self) -> list[tuple[str, dict]]:
        out = []
        for meta in self._frame_task_manifests:
            payload = load_payload(meta)
            if payload and payload.get("segments"):
                out.append((meta, payload))
        return out

    def add_frame_task_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "添加任务清单", self.settings.last_input_dir or "",
            "任务清单 (manifest.json *.json);;所有文件 (*.*)")
        if not paths:
            return
        for path in paths:
            meta = os.path.dirname(path) if os.path.isfile(path) else path
            if load_payload(meta) and meta not in self._frame_task_manifests:
                self._frame_task_manifests.append(meta)
        self.refresh_frame_jobs()

    def add_frame_task_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "添加任务文件夹", self._current_segment_output())
        if not folder:
            return
        self.settings.last_input_dir = folder
        for meta in manifest_dirs(folder):
            if meta not in self._frame_task_manifests:
                self._frame_task_manifests.append(meta)
        self.refresh_frame_jobs()

    def remove_frame_tasks(self) -> None:
        rows = sorted({i.row() for i in self.tbl_frame_jobs.selectedIndexes()},
                      reverse=True)
        for row in rows:
            if 0 <= row < len(self._frame_task_manifests):
                self._frame_task_manifests.pop(row)
        self.refresh_frame_jobs()

    def clear_frame_tasks(self) -> None:
        self._frame_task_manifests.clear()
        self.refresh_frame_jobs()

    def refresh_frame_jobs(self) -> None:
        """刷新抽帧页的已有结果列表。"""
        if not hasattr(self, "tbl_frame_jobs"):
            return
        try:
            jobs = self._existing_manifests()
        except Exception as exc:  # noqa: BLE001
            self.log("warn", f"读取已有结果失败：{exc}")
            return
        self.lbl_existing.setText(f"输入队列：{len(jobs)} 个任务/镜头")
        table = self.tbl_frame_jobs
        table.setRowCount(len(jobs))
        results = []
        for row, (meta, payload) in enumerate(jobs):
            task = os.path.basename(os.path.normpath(meta))
            camera = os.path.basename(os.path.dirname(os.path.normpath(meta)))
            rows = rows_from_payload(payload)
            count = len(rows)
            for col, text in enumerate((task, camera, str(count))):
                cell = QTableWidgetItem(text)
                if col == 2:
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                else:
                    cell.setToolTip(text)
                table.setItem(row, col, cell)
            button = QPushButton("开始处理")
            button.setFixedHeight(24)
            button.clicked.connect(
                lambda _checked=False, m=meta: self._start_frames_only(m))
            table.setCellWidget(row, 3, button)
            pics = sum(max(0, int(r.frames_extracted or 0)) for r in rows)
            with_pics = sum(1 for r in rows if int(r.frames_extracted or 0) > 0)
            root = str(payload.get("root") or "")
            if not root:
                parts = os.path.normpath(meta).split(os.sep)
                if "_记录" in parts:
                    root = os.sep.join(parts[:parts.index("_记录")])
                else:
                    root = os.path.dirname(os.path.dirname(meta))
            pending = pending_counts(root, meta)
            if pending["active"]:
                status = "待调整"
            elif pics <= 0:
                continue
            elif with_pics < count:
                status = "部分失败"
            elif pending["resolved"]:
                status = "已解决"
            else:
                status = "完成"
            results.append((task, camera, pics, status))

        self.lbl_frame_results.setText(f"已有抽帧结果：{len(results)} 个任务/镜头")
        self.tbl_frame_results.setRowCount(len(results))
        for row, values in enumerate(results):
            for col, value in enumerate(values):
                cell = QTableWidgetItem(str(value))
                if col == 2:
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                elif col == 3:
                    cell.setIcon(self._status_dot(str(value)))
                else:
                    cell.setToolTip(str(value))
                self.tbl_frame_results.setItem(row, col, cell)

    @staticmethod
    def _merge_direction(folder: str, videos: list[str]) -> str:
        name = os.path.basename(os.path.normpath(folder)).casefold()
        names = {"左": "左", "右": "右", "前": "前", "后": "后",
                 "left": "左", "right": "右", "front": "前", "rear": "后", "back": "后",
                 "l": "左", "r": "右", "f": "前", "b": "后"}
        direction = names.get(name)
        if direction:
            return direction
        if re.fullmatch(r"[左右前后](?:侧|置|镜头|侧镜头|置镜头)", name):
            return name[0]
        cameras = {names.get(split_camera(path)[1].casefold(), "") for path in videos}
        return next(iter(cameras)) if len(cameras) == 1 else ""

    @staticmethod
    def _videos_in_folder(folder: str) -> list[str]:
        exts = {".mp4", ".mov", ".mkv", ".avi", ".ts", ".m2ts",
                ".mts", ".dav", ".flv", ".wmv"}
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return []
        return [os.path.join(folder, n) for n in names
                if os.path.isfile(os.path.join(folder, n))
                and not n.startswith(".")
                and not n.lower().endswith(("_合并.mp4", "_merged.mp4"))
                and os.path.splitext(n)[1].lower() in exts]

    def _merge_sources(self, task: dict) -> list[str]:
        if "files" in task:
            return sorted(task["files"])
        return self._videos_in_folder(task["folder"])

    @staticmethod
    def _merge_task_root(task: dict) -> str:
        root = task.get("source_root") or os.path.dirname(
            os.path.normpath(str(task.get("folder") or "")))
        return os.path.abspath(str(root)) if root else ""

    @staticmethod
    def _paths_overlap(first: str, second: str) -> bool:
        try:
            a = os.path.normcase(os.path.realpath(first))
            b = os.path.normcase(os.path.realpath(second))
            common = os.path.normcase(os.path.commonpath([a, b]))
        except (OSError, ValueError):
            return False
        return common in (a, b)

    @staticmethod
    def _merge_set_key(folder: str) -> str:
        return (os.path.normcase(os.path.abspath(folder))
                if folder else "")

    def _merge_set_is_armed(self, folder: str = "") -> bool:
        key = self._merge_set_key(folder or self._merge_view_set)
        return bool(key and key in self._armed_merge_sets)

    def _current_merge_set_work(self) -> _SetMerge | None:
        """返回当前正在显示的合套已排队任务；其他套不干扰按钮状态。"""
        works = [work for work in self._set_work
                 if isinstance(work, _SetMerge)]
        if not self._merge_view_set:
            return works[0] if works else None
        key = self._merge_set_key(self._merge_view_set)
        return next(
            (work for work in works
             if self._merge_set_key(work.folder) == key),
            None)

    def _merge_set_running(self) -> bool:
        """当前显示套是否正在合并；其他套在后台运行不应锁住本套按钮。"""
        if not self._merge_view_set:
            return bool(self._merge_queue or self._merge_active)
        key = self._merge_set_key(self._merge_view_set)
        for task in self._merge_task_by_output.values():
            if self._merge_set_key(self._merge_task_root(task)) == key:
                return True
        by_folder = {
            os.path.normcase(os.path.abspath(task["folder"])): task
            for task in self._merge_tasks if task.get("folder")
        }
        for folder in self._merge_queue:
            task = by_folder.get(os.path.normcase(os.path.abspath(folder)))
            if (task is not None
                    and self._merge_set_key(self._merge_task_root(task)) == key):
                return True
        return False

    def _show_merge_set(self, folder: str) -> None:
        """只切换合并页当前显示的套，并同步输入队列与已有成品。"""
        self._merge_view_set = os.path.abspath(folder) if folder else ""
        self.refresh_merge_tasks()
        self.refresh_merge_results()
        self._refresh_merge_start_button()
        self._refresh_source_set_header()

    def _upsert_merge_tasks(self, tasks: list[dict], fallback_root: str) -> None:
        """用后台任务快照更新对应套，保留其他套的输入记录。"""
        existing = {
            os.path.normcase(os.path.abspath(task["folder"])): task
            for task in self._merge_tasks if task.get("folder")
        }
        for incoming in tasks:
            if not incoming.get("folder"):
                continue
            task = dict(incoming)
            if not task.get("source_root"):
                task["source_root"] = fallback_root
            key = os.path.normcase(os.path.abspath(task["folder"]))
            current = existing.get(key)
            if current is None:
                self._merge_tasks.append(task)
                existing[key] = task
            else:
                current.update(task)

    def _visible_merge_tasks(self) -> list[tuple[int, dict]]:
        if not self._merge_view_set:
            return list(enumerate(self._merge_tasks))
        key = os.path.normcase(os.path.abspath(self._merge_view_set))
        return [
            (index, task) for index, task in enumerate(self._merge_tasks)
            if os.path.normcase(self._merge_task_root(task)) == key
        ]

    @staticmethod
    def _canonical_merge_fps(fps: float) -> float:
        """把接近整数的实际检测值归一；29.97 与 30 保持为两个项目档。"""
        value = float(fps or 0.0)
        if value <= 0:
            return 0.0
        ntsc = 30000.0 / 1001.0
        if abs(value - ntsc) <= 0.015:
            return round(ntsc, 3)
        near = round(value)
        if 1 <= near <= 240 and abs(value - near) <= 0.10:
            return float(near)
        return round(value, 3)

    def _merge_set_project_fps(self, source_root: str,
                               on_progress=None, *, background=False) -> float | None:
        """四路并行探测全部片段，先求每路主帧率，再按四路多数票决定项目帧率。"""
        manual = float((self._merge_run_settings or self.settings).merge_project_fps or 0.0)
        if manual > 0:
            return manual
        key = os.path.normcase(os.path.abspath(source_root))
        tasks = [
            task for task in self._merge_tasks
            if os.path.normcase(os.path.abspath(
                task.get("source_root") or task["folder"])) == key
        ]
        task_videos: list[tuple[dict, list[str]]] = []
        all_paths: list[str] = []
        for task in tasks:
            videos = self._merge_sources(task)
            if not videos:
                continue
            task_videos.append((task, videos))
            all_paths.extend(videos)
        signature = []
        for path in all_paths:
            try:
                st = os.stat(path)
                signature.append((os.path.normcase(path), st.st_size, st.st_mtime_ns))
            except OSError:
                continue
        cached = self._merge_preflight_cache.get(key)
        if cached and cached[0] == tuple(signature):
            fps, infos = cached[1], cached[2]
            for task in tasks:
                task["project_fps"] = fps
            if on_progress is not None:
                total = len(dict.fromkeys(all_paths))
                if total:
                    on_progress(total, total)
            return fps

        infos: dict[str, MediaInfo] = {}

        unique_paths = list(dict.fromkeys(all_paths))
        workers = self._merge_preflight_workers(len(task_videos))
        pending = []
        for path in unique_paths:
            info = (self.cache.get(path) or {}).get("info")
            if info:
                infos[path] = info
            else:
                pending.append(path)

        def finish():
            return self._finish_merge_fps(key, signature, tasks, task_videos, infos)

        if background and pending:
            # 工作线程只读媒体，主线程负责更新对应套的缓存和调度。
            pool = ThreadPoolExecutor(max_workers=workers)
            self._merge_probe_pool = pool
            self._merge_probe_progress = {t["folder"]: 0 for t in tasks}
            GATE.set_probe_cap(workers)
            futures = {pool.submit(probe_media, path): path for path in pending}
            self._refresh_merge_start_button()
            self.log("info", f"合并帧率扫描：{os.path.basename(source_root)} 使用 {workers} 路并发")

            def poll():
                if self._merge_probe_pool is not pool:
                    return
                for future in list(futures):
                    if future.done():
                        path = futures.pop(future)
                        if not future.cancelled() and future.exception() is None and future.result():
                            infos[path] = future.result()
                if futures:
                    done = len(unique_paths) - len(futures)
                    percent = int(100 * done / len(unique_paths))
                    if percent not in self._merge_probe_progress.values():
                        self._merge_probe_progress = dict.fromkeys(self._merge_probe_progress, percent)
                        if self._merge_set_key(self._merge_view_set) == key:
                            self.refresh_merge_tasks()
                    self.status_label.setText(
                        f"预检测帧率：{os.path.basename(source_root)}｜{done}/{len(unique_paths)} 个片段")
                    QTimer.singleShot(100, poll)
                    return
                self._cancel_merge_probe()
                for path, info in infos.items():
                    self.cache.setdefault(path, {})["info"] = info
                finish()
                self._run_next_merge()

            QTimer.singleShot(0, poll)
            return None

        if unique_paths and on_progress:
            on_progress(0, len(unique_paths))
        if pending:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(probe_media, path): path for path in pending}
                for done, future in enumerate(as_completed(futures), len(infos) + 1):
                    path = futures[future]
                    if future.exception() is None and future.result():
                        infos[path] = future.result()
                        self.cache.setdefault(path, {})["info"] = future.result()
                    if on_progress:
                        on_progress(done, len(unique_paths))
        elif unique_paths and on_progress:
            on_progress(len(unique_paths), len(unique_paths))
        return finish()

    def _cancel_merge_probe(self):
        pool = self._merge_probe_pool
        if pool is not None:
            self._merge_probe_pool = None
            self._merge_probe_progress.clear()
            pool.shutdown(wait=False, cancel_futures=True)
            GATE.set_probe_cap(max(1, int(
                self._merge_run_settings.merge_scan_concurrency if self._merge_run_settings
                else getattr(self._phase_profile, "merge_probe_workers", 2))))

    def _finish_merge_fps(self, key, signature, tasks, task_videos, infos):
        direction_rates: list[float] = []
        for _task, videos in task_videos:
            rates = [self._canonical_merge_fps(infos[path].fps_float)
                     for path in videos if path in infos]
            rates = [rate for rate in rates if rate > 0]
            if not rates:
                continue
            counts = Counter(rates)
            direction_rates.append(
                max(counts, key=lambda rate: (counts[rate], rate)))
        if not direction_rates:
            fps = 30.0
        else:
            counts = Counter(direction_rates)
            fps = max(counts, key=lambda rate: (counts[rate], rate))
        for task in tasks:
            task["project_fps"] = fps
        self._merge_preflight_cache[key] = (tuple(signature), fps, infos)
        return fps

    def _merge_probe_cache(self, source_root: str) -> dict[str, MediaInfo]:
        key = os.path.normcase(os.path.abspath(source_root))
        cached = self._merge_preflight_cache.get(key)
        return dict(cached[2]) if cached else {}

    def _merge_targets(self, folder: str) -> list[str]:
        """返回一个素材套下可合并的镜头文件夹。"""
        children = []
        try:
            for name in sorted(os.listdir(folder)):
                path = os.path.join(folder, name)
                if os.path.isdir(path) and self._videos_in_folder(path):
                    children.append(path)
        except OSError:
            return []
        return children or ([folder] if self._videos_in_folder(folder) else [])

    def _merge_set_candidates(self, root: str) -> list[tuple[str, int]]:
        """列出根目录下已有视频的素材套，按编号从新到旧排列。"""
        try:
            entries = list(os.scandir(root))
        except OSError:
            return []
        found = []
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            targets = self._merge_targets(entry.path)
            if targets:
                found.append((os.path.abspath(entry.path), len(targets)))

        def order(item: tuple[str, int]):
            name = os.path.basename(item[0])
            match = re.search(r"(\d+)", name)
            return (-int(match.group(1)) if match else float("inf"),
                    name.casefold())

        return sorted(found, key=order)

    def _merge_set_root(self) -> str:
        """推断保存各编号素材套的根目录。"""
        queued = self._merge_queued_set_roots()
        starts = [self._merge_view_set, self.settings.last_input_dir]
        starts += [str(task.get("source_root") or "") for task in reversed(self._merge_tasks)]
        checked = set()
        for start in starts:
            if not isinstance(start, str) or not start:
                continue
            path = os.path.abspath(start)
            # 最近一次添加可能停在镜头目录，先还原素材套，再找同级套。
            directions = ("前", "后", "左", "右")
            if (self._merge_set_key(path) not in queued
                    and os.path.basename(path) in directions
                    and self._videos_in_folder(path)):
                path = os.path.dirname(path)
            parent = os.path.dirname(path)
            if self._merge_set_key(path) in queued or any(
                    self._videos_in_folder(os.path.join(path, d)) for d in directions):
                if os.path.isdir(parent) and self._merge_targets(path):
                    return parent
                continue
            order = ((parent, path) if re.match(r"^\d+", os.path.basename(path))
                     else (path, parent))
            for candidate in order:
                key = os.path.normcase(candidate)
                if key in checked or not os.path.isdir(candidate):
                    continue
                checked.add(key)
                if self._merge_set_candidates(candidate):
                    return candidate
        return os.path.abspath(self.settings.last_input_dir or "")

    def _merge_queued_set_roots(self) -> set[str]:
        """收集所有已经加入合并列表、当前运行或跨套待处理的素材套根目录。"""
        roots: set[str] = set()

        def add_root(path: str) -> None:
            if path:
                roots.add(os.path.normcase(os.path.abspath(path)))

        for task in self._merge_tasks:
            add_root(self._merge_task_root(task))
        for task in self._merge_task_by_output.values():
            add_root(self._merge_task_root(task))
        for direction_folder in self._merge_queue:
            add_root(os.path.dirname(os.path.abspath(direction_folder)))
        for work in self._set_work:
            if not isinstance(work, _SetMerge):
                continue
            add_root(work.folder)
            for task in work.tasks:
                add_root(self._merge_task_root(task))
        return roots

    def _merge_set_queue_state(self, folder: str) -> tuple[str, bool]:
        """返回（状态文字, 是否可直接作为新队列加入）。"""
        key = os.path.normcase(os.path.abspath(folder))
        tasks = [task for task in self._merge_tasks
                 if os.path.normcase(os.path.abspath(
                     task.get("source_root") or task.get("folder") or "")) == key]
        if key in self._merge_queued_set_roots():
            return "已加入队列", False

        merge_root = self._selected_merge_root()
        output_dir = os.path.join(merge_root, os.path.basename(os.path.normpath(folder)))
        outputs = 0
        for direction in ("前", "右", "后", "左"):
            if (os.path.isfile(os.path.join(output_dir, f"{direction}_merged.mp4"))
                    or os.path.isfile(os.path.join(output_dir, f"{direction}_合并.mp4"))):
                outputs += 1
        if outputs >= 4:
            return "已有四路成品", False
        if outputs:
            return f"已有 {outputs}/4 成品", False
        if tasks and all(task.get("status") == "完成" for task in tasks):
            return "已完成", False
        return "未加入", True

    def _pick_merge_set_folder(self, root: str) -> str:
        """合并页切换套弹窗：从根目录下的编号素材套中选择。"""
        hidden = set(self.settings.hidden_merge_sets or [])
        candidates = [(path, count) for path, count in self._merge_set_candidates(root)
                      if self._merge_set_key(path) not in hidden]
        available = {self._merge_set_key(folder) for folder, _ in candidates}
        for folder, count in Counter(self._merge_task_root(t) for t in self._merge_tasks).items():
            if folder and self._merge_set_key(folder) not in available:
                candidates.append((folder, count))
        if not candidates:
            return QFileDialog.getExistingDirectory(
                self, "选择素材套（含各镜头子文件夹）",
                self.settings.last_input_dir or root)

        dlg = QDialog(self)
        dlg.setWindowTitle("切换合并套")
        dlg.resize(968, 470)
        layout = QVBoxLayout(dlg)
        hint = QLabel("选择要加入合并队列的素材套")
        hint.setObjectName("hint")
        layout.addWidget(hint)
        query = QLineEdit()
        query.setPlaceholderText("搜索套名或路径")
        layout.addWidget(query)
        only_addable = QCheckBox("只看未加入且没有成品的素材套")
        layout.addWidget(only_addable)
        choices = self._set_table(merge=True)
        layout.addWidget(choices, 1)
        selected = None
        last_input = self._merge_set_key(self._merge_view_set or self.settings.last_input_dir)
        candidate_rows = []
        for folder, count in candidates:
            state, addable = self._merge_set_queue_state(folder)
            state_order = 0 if state == "已加入队列" else 1 if addable else 2
            candidate_rows.append((state_order, folder, count, state, addable))
        candidate_rows.sort(key=lambda row: (
            row[0], -int((re.search(r"(\d+)", os.path.basename(row[1])) or
                          re.match(r"(\d+)", "0")).group(1)),
            os.path.basename(row[1]).casefold()))
        saved_tasks = load_merge_session().get("tasks", [])
        for _state_order, folder, count, state, addable in candidate_rows:
            item = QTreeWidgetItem(choices)
            stats = self._merge_stats(folder, count, state)
            if not os.path.isdir(folder):
                stats[-1] += " · 目录不可用"
                addable = False
            def inputs(tasks):
                return [(t.get("folder"), t.get("files")) for t in tasks
                        if self._merge_set_key(self._merge_task_root(t)) == self._merge_set_key(folder)]
            if inputs(self._merge_tasks) != inputs(saved_tasks):
                stats[-1] += " · 未保存"
            self._set_stats_row(item, folder, stats, folder)
            item.setData(0, Qt.ItemDataRole.UserRole + 1, addable)
            if os.path.normcase(folder) == last_input:
                selected = item
        if selected is not None:
            choices.setCurrentItem(selected)
        else:
            choices.setCurrentItem(choices.topLevelItem(0))

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Open
            | QDialogButtonBox.StandardButton.Cancel)
        browse = buttons.addButton(
            "选择其他素材文件夹…", QDialogButtonBox.ButtonRole.ActionRole)
        browse.clicked.connect(lambda: dlg.done(2))
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        choices.itemDoubleClicked.connect(lambda _item, _column: dlg.accept())

        def filter_sets(value: str) -> None:
            words = value.casefold().split()
            addable_only = only_addable.isChecked()
            visible = []
            for index in range(choices.topLevelItemCount()):
                item = choices.topLevelItem(index)
                haystack = f"{item.text(0)} {item.toolTip(0)}".casefold()
                matches = all(word in haystack for word in words)
                if addable_only and not bool(item.data(0, Qt.ItemDataRole.UserRole + 1)):
                    matches = False
                item.setHidden(not matches)
                if not item.isHidden():
                    visible.append(item)
            current = choices.currentItem()
            if current not in visible:
                choices.setCurrentItem(visible[0] if visible else None)
            buttons.button(QDialogButtonBox.StandardButton.Open).setEnabled(bool(visible))

        def forget_merge(pos) -> None:
            item = choices.itemAt(pos)
            if item is None:
                return
            choices.setCurrentItem(item)
            folder = item.data(0, Qt.ItemDataRole.UserRole)
            menu = QMenu(dlg)
            action = menu.addAction("删除此套记录（保留输出）…")
            if menu.exec(choices.viewport().mapToGlobal(pos)) != action:
                return
            if QMessageBox.question(
                    dlg, "删除合并套记录",
                    f"删除「{os.path.basename(folder)}」的合并记录并从列表移除？可通过选择其他素材文件夹重新加入。\n"
                    f"{folder}\n素材和合并成品都保留。",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            message = self._forget_set_record(folder, merge=True)
            if message:
                QMessageBox.warning(dlg, "删除合并套记录", message)
                return
            key = self._merge_set_key(folder)
            if key not in self.settings.hidden_merge_sets:
                self.settings.hidden_merge_sets.append(key)
            if save_settings(self.settings) is False:
                QMessageBox.warning(dlg, "删除合并套记录", "设置保存失败，重启后该素材目录可能重新显示。")
            choices.takeTopLevelItem(choices.indexOfTopLevelItem(item))
            filter_sets(query.text())
            self.log("info", f"已清除合并套记录：{folder}（输出保留）")

        choices.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        choices.customContextMenuRequested.connect(forget_merge)
        query.textChanged.connect(filter_sets)
        only_addable.toggled.connect(lambda _checked: filter_sets(query.text()))
        query.setFocus()
        layout.addWidget(buttons)
        answer = dlg.exec()
        if answer == 2:
            return QFileDialog.getExistingDirectory(
                self, "选择素材套（含各镜头子文件夹）",
                self.settings.last_input_dir or root)
        chosen = choices.currentItem()
        return (chosen.data(0, Qt.ItemDataRole.UserRole)
                if answer == QDialog.DialogCode.Accepted and chosen
                and not chosen.isHidden() else "")

    def _unhide_merge_set(self, folder: str) -> None:
        key = self._merge_set_key(folder)
        if key in self.settings.hidden_merge_sets:
            self.settings.hidden_merge_sets.remove(key)
            if save_settings(self.settings) is False:
                self.log("warn", "重新加入合并套后未能保存列表设置")

    def add_merge_folder(self) -> None:
        """选一个父目录，把所有含视频的直接子目录作为独立任务。"""
        folder = QFileDialog.getExistingDirectory(
            self, "选择父目录或单个镜头文件夹",
            self.settings.last_input_dir or "")
        if not folder:
            return
        self.settings.last_input_dir = folder
        direct_videos = self._videos_in_folder(folder)
        direction = self._merge_direction(folder, direct_videos)
        source_root = (os.path.dirname(folder)
                       if direction and direct_videos else folder)
        targets = ([folder] if direction and direct_videos
                   else self._merge_targets(folder))
        if not targets:
            QMessageBox.information(
                self, "合并", "所选目录及直接子目录中没有视频文件。")
            return
        known = {os.path.normcase(os.path.abspath(t["folder"]))
                 for t in self._merge_tasks}
        added = []
        for path in targets:
            key = os.path.normcase(os.path.abspath(path))
            if key in known:
                continue
            known.add(key)
            self._merge_tasks.append({
                "folder": path, "status": "待处理", "progress": "0%",
                "output": "", "source_root": source_root,
            })
            added.append(path)
        self._unhide_merge_set(source_root)
        self._show_merge_set(source_root)
        self._follow_merge_set_after_add(added, source_root)

    def switch_merge_set(self) -> None:
        """合并页切换素材套：只显示并载入；每套首次开始后才自动续队。"""
        if not self._ensure_merge_root():
            return
        folder = self._pick_merge_set_folder(self._merge_set_root())
        if not folder:
            return
        self.settings.last_input_dir = folder
        direct_videos = self._videos_in_folder(folder)
        direction = self._merge_direction(folder, direct_videos)
        source_root = (os.path.dirname(folder)
                       if direction and direct_videos else folder)
        targets = ([folder] if direction and direct_videos
                   else self._merge_targets(folder))
        if not targets:
            self._show_merge_set(source_root)
            QMessageBox.information(
                self, "合并", "该套目录中没有可合并的镜头文件夹。")
            return
        known = {os.path.normcase(os.path.abspath(t["folder"]))
                 for t in self._merge_tasks}
        added: list[str] = []
        for path in targets:
            key = os.path.normcase(os.path.abspath(path))
            if key in known:
                continue
            known.add(key)
            self._merge_tasks.append({
                "folder": path, "status": "待处理", "progress": "0%",
                "output": "", "source_root": source_root,
            })
            added.append(path)
        self._unhide_merge_set(source_root)
        self._show_merge_set(source_root)
        if not added:
            self.log("info", f"已显示合并套「{os.path.basename(source_root)}」")
            return
        self._follow_merge_set_after_add(added, source_root)

    def add_merge_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "添加合并视频", self.settings.last_input_dir or "",
            "视频 (*.mp4 *.mov *.mkv *.avi *.ts *.m2ts *.mts *.dav *.flv *.wmv)")
        if not paths:
            return
        self.settings.last_input_dir = os.path.dirname(paths[0])
        known = {os.path.normcase(os.path.abspath(t["folder"])): t
                 for t in self._merge_tasks}
        selected_roots: list[str] = []
        added: list[str] = []
        for path in paths:
            if os.path.basename(path).lower().endswith(("_合并.mp4", "_merged.mp4")):
                continue
            folder = os.path.dirname(os.path.abspath(path))
            key = os.path.normcase(folder)
            direction = self._merge_direction(folder, [path])
            source_root = os.path.dirname(folder) if direction else folder
            selected_roots.append(source_root)
            if key in known:
                task = known[key]
                if "files" in task and path not in task["files"]:
                    task["files"].append(path)
                    task.update(status="待处理", progress="0%")
                    added.append(folder)
                continue
            task = {
                "folder": folder, "status": "待处理",
                "progress": "0%", "output": "", "files": [path],
                "source_root": source_root,
            }
            known[key] = task
            self._merge_tasks.append(task)
            added.append(folder)
        if selected_roots:
            current_root = selected_roots[-1]
            self._show_merge_set(current_root)
            current_key = self._merge_set_key(current_root)
            current_added = [
                folder for folder in added
                if self._merge_set_key(
                    self._merge_task_root(known[os.path.normcase(folder)]))
                == current_key
            ]
            self._follow_merge_set_after_add(current_added, current_root)
        else:
            self.refresh_merge_tasks()
            self.refresh_merge_results()

    def _follow_merge_set_after_add(self, added: list[str],
                                    source_root: str) -> None:
        """新增或切换套只更新输入列表，必须等用户点“开始处理”。"""
        if not added:
            return
        name = os.path.basename(os.path.normpath(source_root))
        if not self._merge_set_is_armed(source_root):
            self.log(
                "info",
                f"已切换合并套「{name}」：{len(added)} 个镜头已加入输入队列，"
                "点“开始处理”后执行")
            self.status_label.setText(
                f"当前显示「{name}」：{len(added)} 个镜头待开始")
            return
        if self._merge_set_running():
            queued = {
                os.path.normcase(os.path.abspath(path))
                for path in self._merge_queue
            }
            for path in added:
                key = os.path.normcase(os.path.abspath(path))
                if key not in queued:
                    self._merge_queue.append(path)
                    queued.add(key)
            self.log(
                "info",
                f"当前套正在合并，{len(added)} 个后续镜头已加入本套队列")
            return
        if self._merge_work_busy():
            self._enqueue_merge_work(added)
        else:
            self.start_merge_all()
        self.log(
            "info",
            f"已切换合并套「{name}」：{len(added)} 个镜头已进入本套队列")

    def remove_merge_tasks(self) -> None:
        indexes = []
        for selection in self.tbl_merge_tasks.selectionModel().selectedRows():
            item = self.tbl_merge_tasks.item(selection.row(), 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) is not None:
                indexes.append(int(item.data(Qt.ItemDataRole.UserRole)))
        if not indexes:
            QMessageBox.information(self, "删除所选任务", "先在合并任务列表里选一行（可按住 Ctrl 多选）。")
            return
        self._confirm_delete_merge_tasks(indexes, "删除所选任务")

    def clear_merge_tasks(self) -> None:
        indexes = [index for index, _task in self._visible_merge_tasks()]
        if indexes:
            self._confirm_delete_merge_tasks(indexes, "清空合并任务")

    def _protected_merge_folders(self) -> set[str]:
        folders = {self._merge_set_key(folder) for folder in self._merge_queue}
        folders.update(self._merge_set_key(task["folder"])
                       for task in self._merge_task_by_output.values())
        folders.update(self._merge_set_key(task["folder"])
                       for work in self._set_work if isinstance(work, _SetMerge)
                       for task in work.tasks)
        return folders

    def _confirm_delete_merge_tasks(self, indexes: list[int], title: str) -> None:
        candidates = [self._merge_tasks[i] for i in indexes if 0 <= i < len(self._merge_tasks)]
        protected = self._protected_merge_folders()
        tasks = [task for task in candidates if self._merge_set_key(task["folder"]) not in protected]
        if not tasks:
            QMessageBox.information(self, title, "所选任务已交给后台处理，请等处理结束。")
            return
        if len(tasks) != len(candidates):
            title += "（保留后台任务）"
        buttons = QMessageBox.StandardButton
        answer = self._ask_delete_job_outputs(len(tasks), title, keep_outputs_on_no=True)
        if answer not in (buttons.Yes, buttons.No):
            return
        identities = {id(task) for task in tasks}
        protected = self._protected_merge_folders()
        if (not identities.issubset(id(task) for task in self._merge_tasks)
                or any(self._merge_set_key(task["folder"]) in protected for task in tasks)):
            QMessageBox.information(self, title, "任务状态已变化，请重新选择后再删除。")
            return
        if answer == buttons.Yes and not self._trash_merge_outputs(tasks, title):
            return
        self._merge_tasks[:] = [task for task in self._merge_tasks if id(task) not in identities]
        self.refresh_merge_tasks()
        self.refresh_merge_results()
        self._refresh_merge_start_button()
        self._refresh_source_set_header()
        self.log("info", f"已删除 {len(tasks)} 条合并任务")

    def _trash_merge_outputs(self, tasks: list[dict], title: str) -> bool:
        media, records = set(), set()
        selected = {id(task) for task in tasks}
        used = [*self.files, *self._active_paths, *self._merge_task_by_output]
        if self._active_set_scan is not None:
            used.extend(self._active_set_scan.files)
        for work in self._set_work:
            used.extend(work.files)
        used.extend(task["output"] for task in self._merge_tasks
                    if id(task) not in selected and task.get("output"))
        try:
            for task in tasks:
                output = task.get("output")
                if not output:
                    continue
                root = task.get("merge_root") or ""
                source = task.get("source_root") or task["folder"]
                direction = self._merge_direction(task["folder"], self._merge_sources(task))
                set_name = os.path.basename(os.path.normpath(source))
                folder = os.path.join(root, set_name)
                expected = os.path.join(folder, f"{direction}_merged.mp4")
                if (not root or not direction or self._merge_set_key(output) != self._merge_set_key(expected)
                        or self._merge_set_key(os.path.realpath(folder))
                        != self._merge_set_key(os.path.join(os.path.realpath(root), set_name))
                        or self._paths_overlap(folder, source)
                        or any(self._paths_overlap(output, path) for path in used)):
                    raise ValueError(output)
                report = join_report_path(output)
                log = os.path.splitext(output)[0] + "_拼接_ffmpeg.log"
                paths = [output, report, log]
                if os.path.isfile(output):
                    paths.append(_private_join_report(output, output))
                if any(os.path.lexists(path) and (os.path.islink(path) or not os.path.isfile(path))
                       for path in paths):
                    raise ValueError(output)
                media.add(output)
                records.update(paths[1:])
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, title, f"输出正在使用或无法确认归属，已保留任务。可选择只删除任务。\n{exc}")
            return False
        return self._move_job_outputs_to_trash((sorted(media), sorted(records)), title)

    @staticmethod
    def _merge_progress_pct(task: dict) -> int:
        status = str(task.get("status") or "")
        if status in ("完成", "失败", "重复", "已停止"):
            return 100
        m = re.search(r"(\d+)%", str(task.get("progress") or ""))
        return max(0, min(100, int(m.group(1)))) if m else 0

    def refresh_merge_tasks(self) -> None:
        if not hasattr(self, "tbl_merge_tasks"):
            return
        visible_tasks = self._visible_merge_tasks()
        view_name = (os.path.basename(os.path.normpath(self._merge_view_set))
                     if self._merge_view_set else "全部")
        self.lbl_merge_tasks.setText(
            f"当前套：{view_name}｜{len(visible_tasks)} 个镜头文件夹")
        rows = []
        total_weight = 0.0
        done_weight = 0.0
        merge_root = self._selected_merge_root()
        merge_mode = self.cmb_merge_mode.currentData()
        for task_index, task in visible_tasks:
            videos = self._merge_sources(task)
            weight = max(1, len(videos))
            if task.get("merge_root") and (task["merge_root"] != merge_root
                                           or task.get("merge_mode") != merge_mode):
                task = {"folder": task["folder"]}
            if task["folder"] in self._merge_probe_progress:
                task = dict(task, status="处理中",
                            progress=f"检测帧率 {self._merge_probe_progress[task['folder']]}%")
            pct = self._merge_progress_pct(task)
            total_weight += weight
            done_weight += weight * pct / 100.0
            rows.append((task_index, task, videos, weight, pct))
        self._merge_overall_pct = (
            max(0, min(100, int(round(done_weight / total_weight * 100))))
            if total_weight else 0)
        self.tbl_merge_tasks.setRowCount(len(rows))
        for row, (task_index, task, videos, _weight, _pct) in enumerate(rows):
            folder = task["folder"]
            status = task.get("status", "待处理")
            total_text = ("100%" if status in ("完成", "失败", "重复", "已停止")
                          else f"{self._merge_overall_pct}%")
            source_root = str(task.get("source_root") or "")
            set_name = (os.path.basename(os.path.normpath(source_root))
                        if source_root else
                        os.path.basename(os.path.dirname(os.path.normpath(folder))))
            task_name = os.path.basename(os.path.normpath(folder))
            values = (f"{set_name}｜{task_name}" if set_name else task_name,
                      str(len(videos)), status, task.get("progress", "0%"),
                      total_text)
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                if col in (1, 3, 4):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if col == 0:
                    item.setToolTip(f"{set_name}\n{folder}")
                elif col == 3 and task.get("progress_detail"):
                    item.setToolTip(str(task["progress_detail"]))
                item.setData(Qt.ItemDataRole.UserRole, task_index)
                if col == 2:
                    item.setIcon(self._status_dot(status))
                if task.get("error"):
                    item.setToolTip(task["error"])
                    if col == 2:
                        item.setForeground(QColor("#ef5961"))
                self.tbl_merge_tasks.setItem(row, col, item)

    def clean_merge_safe_records(self) -> None:
        removed = self._clean_safe_merge_tasks()
        if not removed:
            QMessageBox.information(
                self, "清理安全项",
                "没有可清理的完成、重复或已停止记录。")
        else:
            self.status_label.setText(f"已清理 {removed} 条安全记录，输出文件保留")

    def _show_merge_task_details(self, row: int, _column: int = 0) -> None:
        item = self.tbl_merge_tasks.item(row, 0)
        if item is None or item.data(Qt.ItemDataRole.UserRole) is None:
            return
        index = int(item.data(Qt.ItemDataRole.UserRole))
        if not 0 <= index < len(self._merge_tasks):
            return
        task = self._merge_tasks[index]
        status = str(task.get("status") or "待处理")
        if status not in ("失败", "重复"):
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("合并任务详情")
        dlg.resize(620, 300)
        layout = QVBoxLayout(dlg)
        text = QTextEdit()
        text.setReadOnly(True)
        log_path = (os.path.splitext(str(task.get("output") or ""))[0]
                    + "_拼接_ffmpeg.log")
        text.setPlainText(
            f"状态：{status}\n"
            f"素材：{task.get('folder', '')}\n"
            f"输出：{task.get('output', '') or '未生成'}\n"
            f"FFmpeg 日志：{log_path if os.path.isfile(log_path) else '无'}\n\n"
            f"原因：\n{task.get('error') or '未记录'}")
        layout.addWidget(text, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        copy = buttons.addButton("复制原因", QDialogButtonBox.ButtonRole.ActionRole)
        open_dir = buttons.addButton("打开任务目录", QDialogButtonBox.ButtonRole.ActionRole)
        copy.clicked.connect(lambda: QApplication.clipboard().setText(
            str(task.get("error") or "")))
        open_dir.clicked.connect(lambda: QDesktopServices.openUrl(
            QUrl.fromLocalFile(os.path.dirname(str(task.get("output") or task["folder"])))))
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        dlg.exec()

    def refresh_merge_results(self) -> None:
        """只显示合并输出，不读取分段 manifest。"""
        if not hasattr(self, "tbl_merge_results"):
            return
        root = self.ed_merge_root.text().strip()
        found: dict[str, dict] = {}
        if root and os.path.isdir(root):
            for base, _dirs, names in os.walk(root):
                for name in names:
                    low = name.lower()
                    if not (low.endswith("_合并.mp4")
                            or re.fullmatch(r"[左右前后]_merged\.mp4", low)
                            or re.search(r"_合并\.part\.[^.]+$", low)):
                        continue
                    path = os.path.join(base, name)
                    key = os.path.normcase(os.path.abspath(
                        path.replace(".part.", ".", 1)))
                    try:
                        mtime = os.path.getmtime(path)
                    except OSError:
                        mtime = 0.0
                    item = {
                        "task": re.split(r"_合并|_merged", name, maxsplit=1, flags=re.IGNORECASE)[0],
                        "path": path,
                        "mtime": mtime,
                        "status": "失败" if ".part." in low else "完成",
                    }
                    old = found.get(key)
                    if old is None or item["status"] == "失败":
                        found[key] = item

        for task in self._merge_tasks:
            output = str(task.get("output") or "")
            if not output:
                continue
            key = os.path.normcase(os.path.abspath(output))
            item = found.get(key)
            status = str(task.get("status") or "")
            if item is None and (status == "处理中" or not os.path.isfile(output)):
                found[key] = {
                    "task": os.path.basename(os.path.normpath(task["folder"])),
                    "path": output,
                    "mtime": 0.0,
                    "status": "处理中" if status == "处理中" else "失败",
                }
            elif item is not None and status == "处理中":
                item["status"] = "处理中"

        rows = sorted(found.values(), key=lambda x: x["mtime"], reverse=True)
        view_name = ""
        if self._merge_view_set:
            set_name = os.path.basename(os.path.normpath(self._merge_view_set))
            if root:
                prefix = os.path.normcase(os.path.abspath(
                    os.path.join(root, set_name))) + os.sep
                rows = [
                    item for item in rows
                    if os.path.normcase(os.path.abspath(
                        item["path"])).startswith(prefix)
                ]
            view_name = f"｜{set_name}"
        self.lbl_merge_existing.setText(
            f"已有合并结果：{len(rows)} 个{view_name}")
        self.tbl_merge_results.setRowCount(len(rows))
        for row, item in enumerate(rows):
            when = time.strftime("%Y-%m-%d %H:%M:%S",
                                  time.localtime(item["mtime"])) if item["mtime"] else ""
            values = (item["task"], item["path"], item["status"], when)
            for col, text in enumerate(values):
                cell = QTableWidgetItem(text)
                if col in (0, 1):
                    cell.setToolTip(item["path"])
                if col == 2:
                    cell.setIcon(self._status_dot(item["status"]))
                self.tbl_merge_results.setItem(row, col, cell)

    def load_merge_set_for_segmentation(self) -> None:
        if not allow_run("load_merge_set_for_segmentation"):
            return
        if self._task_is_running():
            return
        row = self.tbl_merge_results.currentRow()
        item = self.tbl_merge_results.item(row, 1) if row >= 0 else None
        if item is None:
            QMessageBox.information(self, "载入分段队列", "请先选中一条合并结果。")
            return
        selected = item.text()
        group = self._merge_result_group(selected)
        paths = []
        for index in range(self.tbl_merge_results.rowCount()):
            path = self.tbl_merge_results.item(index, 1).text()
            if (self.tbl_merge_results.item(index, 2).text() == "完成"
                    and self._merge_result_group(path) == group
                    and os.path.isfile(path)):
                paths.append(path)
        if not paths:
            QMessageBox.information(self, "载入分段队列", "本套没有可载入的成品。")
            return
        if self.files and {os.path.normcase(p) for p in self.files} != {
                os.path.normcase(p) for p in paths}:
            QMessageBox.information(self, "载入分段队列",
                                    "请先保存任务并清空分段页的原素材队列。")
            return
        if len(paths) < 4:
            answer = QMessageBox.question(
                self, "载入分段队列", f"本套只有 {len(paths)} 路合并结果，继续载入？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.add_paths(paths)
        self.tabs.setCurrentIndex(1)

    @staticmethod
    def _merge_result_group(path: str) -> str:
        return join_set_root(path) or os.path.normcase(os.path.dirname(os.path.abspath(path)))

    def _selected_merge_root(self) -> str:
        root = self.ed_merge_root.text().strip()
        return os.path.abspath(root) if root else ""

    def _ensure_merge_root(self) -> str:
        """返回可用输出根；为空时直接采用保存目录或输出根，不弹选择窗口。"""
        root = (self.ed_merge_root.text().strip()
                or self.settings.last_output_dir
                or self.ed_out.text().strip()
                or self.settings.output_root
                or output_root())
        root = os.path.abspath(root)
        try:
            os.makedirs(root, exist_ok=True)
        except OSError as exc:
            self.log("error", f"合并输出根不可用：{root}（{exc}）")
            self.status_label.setText("合并输出根不可用，请用“浏览…”重新选择")
            return ""
        self.ed_merge_root.setText(root)
        self.settings.last_output_dir = root
        return root

    def _on_merge_mode_changed(self) -> None:
        self._refresh_merge_start_button()
        self.refresh_merge_tasks()

    def _refresh_merge_start_button(self) -> None:
        """合并可运行或可排队时始终点亮；已排队后按钮自身显示状态。"""
        stop_root = self._merge_stop_root()
        self.btn_merge_set_stop.setEnabled(bool(stop_root) and not self._merge_stopping_keys)
        self.btn_merge_set_stop.setToolTip(f"停止「{os.path.basename(stop_root)}」全部合并镜头，其他套继续" if stop_root else "没有正在合并的套")
        queued = self._current_merge_set_work() is not None
        running = self._merge_set_running()
        other_running = not running and bool(
            self._merge_queue or self._merge_active
            or any(isinstance(work, _SetMerge) for work in self._set_work))
        selected = self.cmb_merge_mode.currentData() is not None
        self.btn_join.setText(
            "合并已排队" if queued else "合并中" if running else "开始处理")
        self.btn_join.setEnabled(selected and not queued and not running)
        if queued:
            tip = "已加入跨套队列，前面的分段/扫描任务完成后自动开始"
        elif running:
            tip = "当前合并正在处理，完成前不能重复加入队列"
        elif other_running:
            tip = "当前显示套可加入跨套队列；前面的任务完成后自动开始"
        else:
            tip = "加入合并队列；分段运行中也可提前排队"
        manual_fps = float(self.settings.merge_project_fps or 0.0)
        fps_text = (f"手动 {manual_fps:g} fps"
                    if manual_fps > 0 else "自动选择四路多数帧率（平票取较高）")
        self.btn_join.setToolTip(
            tip + "\n按文件名中的编号自然排序；项目帧率：" + fps_text)

    def start_merge_all(self) -> None:
        if self.cmb_merge_mode.currentData() is None:
            return
        self._refresh_performance_mode()
        folders = [t["folder"] for _index, t in self._visible_merge_tasks()]
        if not folders:
            QMessageBox.information(self, "合并", "先添加镜头文件夹任务。")
            return
        if not self._ensure_merge_root():
            return
        self._armed_merge_sets.add(
            self._merge_set_key(self._merge_view_set))
        if self._merge_work_busy():
            self._enqueue_merge_work(folders)
            return
        self._merge_paused = False
        self._merge_stopped = False
        self._merge_run_root = self._selected_merge_root()
        self._merge_run_mode = self.cmb_merge_mode.currentData() or ""
        self._merge_run_encoder = self.cmb_merge_encoder.currentData() or ""
        self._merge_run_settings = replace(self.collect_settings())
        self._merge_dispatch_cap = self._merge_worker_target()
        self._merge_started_at = time.monotonic()
        self._merge_queue_paused = False
        self.btn_merge_queue_pause.setText("暂停队列")
        self._merge_queue = folders
        self._checkpoint_running()
        self.log(
            "info",
            f"本次合并并发：帧率扫描 {self._merge_preflight_workers(4)} 路，"
            f"实际合成 {self._merge_worker_target()} 路")
        self._run_next_merge()

    def start_merge_one(self, folder: str) -> None:
        if self.cmb_merge_mode.currentData() is None:
            return
        self._refresh_performance_mode()
        if not self._ensure_merge_root():
            return
        task = next((item for item in self._merge_tasks
                     if os.path.normcase(os.path.abspath(item["folder"]))
                     == os.path.normcase(os.path.abspath(folder))), None)
        if task is not None:
            self._armed_merge_sets.add(
                self._merge_set_key(self._merge_task_root(task)))
        if self._merge_work_busy():
            self._enqueue_merge_work([folder])
            return
        self._merge_paused = False
        self._merge_stopped = False
        self._merge_run_root = self._selected_merge_root()
        self._merge_run_mode = self.cmb_merge_mode.currentData() or ""
        self._merge_run_encoder = self.cmb_merge_encoder.currentData() or ""
        self._merge_run_settings = replace(self.collect_settings())
        self._merge_dispatch_cap = self._merge_worker_target()
        self._merge_started_at = time.monotonic()
        self._merge_queue_paused = False
        self.btn_merge_queue_pause.setText("暂停队列")
        self._merge_queue = [folder]
        self._checkpoint_running()
        self.log(
            "info",
            f"本次合并并发：帧率扫描 {self._merge_preflight_workers(1)} 路，"
            f"实际合成 {self._merge_worker_target()} 路")
        self._run_next_merge()

    def _merge_work_busy(self) -> bool:
        return bool(self._join_task is not None or self._merge_active
                    or self._merge_queue
                    or self._task_is_running() or self._set_work)

    def _merge_preflight_workers(self, direction_count: int) -> int:
        """帧率预检测并发跟随右上角性能检测，最多铺满四路。"""
        snapshot = self._merge_run_settings
        if snapshot is not None:
            detected = int(snapshot.merge_scan_concurrency or 2)
        elif self.settings.performance_mode == "custom":
            detected = int(
                getattr(self, "sp_merge_scan", None).value()
                if hasattr(self, "sp_merge_scan")
                else self.settings.merge_scan_concurrency or 2)
        else:
            detected = max(
                1, int(getattr(self._phase_profile, "merge_probe_workers", 1) or 1))
        return self._memory_limited_workers(
            max(1, min(4, int(direction_count), detected)))

    def _merge_worker_target(self, profile=None) -> int:
        """实际合并并发跟随右上角性能检测的当前档位。"""
        snapshot = self._merge_run_settings
        if snapshot is not None:
            return self._memory_limited_workers(
                max(1, min(4, int(snapshot.merge_concurrency or 2))))
        if self.settings.performance_mode == "custom":
            return self._memory_limited_workers(max(1, min(4, int(
                getattr(self, "sp_merge_conc", None).value()
                if hasattr(self, "sp_merge_conc")
                else self.settings.merge_concurrency or 2))))
        p = profile or self._phase_profile
        return self._memory_limited_workers(
            max(1, min(4, int(getattr(p, "merge_workers", 2) or 2))))

    @staticmethod
    def _memory_limited_workers(requested: int) -> int:
        """自定义也不能绕过内存安全线；内存充足时保持用户设置。"""
        value = max(1, min(4, int(requested)))
        available = available_memory_gb()
        if available > 0 and available < 2.0:
            return 1
        if available > 0 and available < 4.0:
            return min(2, value)
        return value

    def _merge_running_count(self) -> int:
        return sum(1 for runner in self._merge_active.values()
                   if not getattr(runner, "paused", False))

    def _balance_merge_runtime(self, target: int) -> None:
        """立即把活动合并收敛到目标：先恢复缺口，再从最后启动的路挂起。"""
        target = max(1, min(4, int(target)))
        items = list(self._merge_active.items())
        running = [(key, runner) for key, runner in items
                   if not getattr(runner, "paused", False)]
        if len(running) > target:
            for _key, runner in reversed(running[target:]):
                pause = getattr(runner, "pause", None)
                if callable(pause):
                    pause()
            return
        need = target - len(running)
        if need <= 0:
            return
        for _key, runner in items:
            if need <= 0:
                break
            if getattr(runner, "paused", False):
                resume = getattr(runner, "resume", None)
                if callable(resume):
                    resume()
                    need -= 1

    def _merge_threads_per_task(self, workers: int, profile=None) -> int:
        """CPU 重编码时把逻辑线程均分给并发方向，避免多个 x264 互相超订。"""
        encoder = self._resolved_encoder_key() if hasattr(self, "cmb_encoder") else "cpu"
        if encoder not in ("", "cpu", "auto"):
            return 0
        p = profile or self._phase_profile
        logical = max(1, int(getattr(p, "logical_cores", os.cpu_count() or 1) or 1))
        main_threads = max(2, int(getattr(p, "main_encoder_threads", logical) or logical))
        return max(2, min(12, main_threads, logical // max(1, workers)))

    def _enqueue_merge_work(self, folders: list[str]) -> None:
        queued_work = self._current_merge_set_work()
        if queued_work is not None:
            wanted = {os.path.normcase(os.path.abspath(path))
                      for path in folders}
            existing = {
                os.path.normcase(os.path.abspath(str(task.get("folder") or "")))
                for task in queued_work.tasks
            }
            added = [
                dict(task) for task in self._merge_tasks
                if os.path.normcase(os.path.abspath(task["folder"])) in wanted
                and os.path.normcase(os.path.abspath(task["folder"])) not in existing
            ]
            if added:
                for task in added:
                    task["status"] = "已排队"
                    task["progress"] = "等待"
                queued_work.tasks.extend(added)
                for task in self._merge_tasks:
                    if os.path.normcase(os.path.abspath(task["folder"])) in wanted:
                        task["status"] = "已排队"
                        task["progress"] = "等待"
                self._save_set_queue()
                self.refresh_merge_tasks()
                self.log("info", f"当前套合并队列追加 {len(added)} 个镜头")
                return
            self.status_label.setText("当前套合并已排队，请等待前面任务完成")
            self._refresh_merge_start_button()
            return
        if self._merge_set_running():
            self.status_label.setText("当前套正在合并；新增镜头将在本轮结束后再排")
            self._refresh_merge_start_button()
            return
        wanted = {os.path.normcase(os.path.abspath(path)) for path in folders}
        tasks = [dict(task) for task in self._merge_tasks
                 if os.path.normcase(os.path.abspath(task["folder"])) in wanted]
        if not tasks:
            return
        for task in tasks:
            task["status"] = "已排队"
            task["progress"] = "等待"
        for task in self._merge_tasks:
            if os.path.normcase(os.path.abspath(task["folder"])) in wanted:
                task["status"] = "已排队"
                task["progress"] = "等待"
        self.refresh_merge_tasks()
        root = self._selected_merge_root() or self.ed_merge_root.text().strip()
        if not root:
            return
        mode = self.cmb_merge_mode.currentData() or ""
        encoder = self.cmb_merge_encoder.currentData() or ""
        folder = os.path.abspath(
            tasks[0].get("source_root") or os.path.dirname(tasks[0]["folder"]))
        work = _SetMerge(tuple(self.files), folder, tasks, list(self._merge_results),
                         replace(self.collect_settings()), root, mode, encoder)
        self._set_work.append(work)
        self._save_set_queue()
        self._refresh_source_set_header()
        self._refresh_merge_start_button()
        self.log("info", f"「{os.path.basename(folder)}」合并已加入队列")
        QTimer.singleShot(0, self._continue_work_queue)
        self.log(
            "info",
            f"队列快照并发：帧率扫描 {work.settings.merge_scan_concurrency} 路，"
            f"实际合成 {work.settings.merge_concurrency} 路")
        self.status_label.setText(
            f"合并已排队「{os.path.basename(folder)}」：等待当前任务完成")

    def retry_selected_merge(self) -> None:
        if not allow_run("retry_selected_merge"):
            return
        row = self.tbl_merge_tasks.currentRow()
        item = self.tbl_merge_tasks.item(row, 0) if row >= 0 else None
        if item is None or item.data(Qt.ItemDataRole.UserRole) is None:
            QMessageBox.information(self, "重试本路", "请选中失败或已停止的镜头。")
            return
        index = int(item.data(Qt.ItemDataRole.UserRole))
        if not 0 <= index < len(self._merge_tasks):
            return
        task = self._merge_tasks[index]
        if (task.get("status") not in ("失败", "已停止")
                or (task.get("merge_root") and (
                    task["merge_root"] != self._selected_merge_root()
                    or task.get("merge_mode") != self.cmb_merge_mode.currentData()))):
            QMessageBox.information(self, "重试本路", "这一路没有失败或停止。")
            return
        self.start_merge_one(task["folder"])

    def _run_next_merge(self) -> None:
        if getattr(self, "_closing", False) or self._merge_probe_pool is not None or self._scan_busy():
            return
        if (self.worker is not None and not self.worker.scan_priority_waiting.is_set()
                or self._repair_task is not None
                or self._audit_task is not None):
            return
        if (self._merge_queue and self._prefer_other(_SetMerge)
                and not self._merge_queue_paused and not self._merge_paused):
            if self._merge_active:
                # 交接时保留已开的镜头，先结束的路不再补位。
                self._balance_merge_runtime(len(self._merge_active))
                self.status_label.setText(f"合并收尾 {len(self._merge_active)} 路 · 暂不补位")
                return
            by_path = {t["folder"]: t for t in self._merge_tasks}
            tasks = [by_path[p] for p in self._merge_queue if p in by_path]
            if tasks:
                root = tasks[0].get("source_root") or os.path.dirname(tasks[0]["folder"])
                self._set_work.appendleft(_SetMerge(
                    tuple(self.files), root, tasks, list(self._merge_results),
                    self._merge_run_settings or replace(self.settings), self._merge_run_root,
                    self._merge_run_mode, self._merge_run_encoder))
                self._merge_queue.clear()
                self._save_set_queue()
                self.log("info", f"合并让位，剩余 {len(tasks)} 路已排队")
        if self._merge_queue and self._active_phase != "merge":
            self._activate_phase("merge")
        if not self._merge_started_at and (self._merge_queue or self._merge_active):
            self._merge_started_at = time.monotonic()
        if self._merge_paused:
            self._refresh_merge_start_button()
            self.btn_merge_pause.setEnabled(True)
            self.btn_merge_pause.setText("继续")
            self.btn_merge_queue_pause.setEnabled(bool(self._merge_queue))
            self.status_label.setText("合并已暂停：当前进程已挂起，继续时从原位置接着合并")
            return
        if self._merge_queue_paused:
            self._refresh_merge_start_button()
            self.btn_merge_queue_pause.setEnabled(bool(self._merge_queue))
            self.btn_merge_queue_pause.setText("继续队列")
            if self._merge_active:
                self.status_label.setText(
                    f"当前 {len(self._merge_active)} 路合并继续，后续队列已暂停")
            else:
                self.status_label.setText(
                    f"合并队列已暂停：{len(self._merge_queue)} 路等待继续")
            return
        target_limit = self._merge_worker_target()
        self._balance_merge_runtime(target_limit)
        worker_limit = min(target_limit, self._merge_dispatch_cap or target_limit)
        self._maintenance_pool.setMaxThreadCount(worker_limit)
        running = self._merge_running_count()
        while (self._merge_queue and not self._merge_stopped
               and running < worker_limit):
            folder = self._merge_queue.pop(0)
            started = self._start_merge_folder(folder)
            if self._merge_probe_pool is not None:
                self._merge_queue.insert(0, folder)
                self.refresh_merge_tasks()
                self._refresh_merge_start_button()
                return
            if started:
                running += 1
        if self._merge_queue or self._merge_active:
            active = self._merge_running_count()
            paused = len(self._merge_active) - active
            queued = len(self._merge_queue)
            self._refresh_merge_start_button()
            self.btn_merge_pause.setEnabled(True)
            self.btn_merge_pause.setText("暂停")
            self.btn_merge_queue_pause.setEnabled(bool(self._merge_queue))
            self.status_label.setText(
                f"合并中：运行 {active} 路"
                + (f"｜挂起 {paused} 路" if paused else "")
                + f"｜排队 {queued} 路｜目标 {target_limit} 路")
            return
        if self._merge_queue:
            return
        # 队列和活动任务都为空，统一恢复界面。
        self._merge_run_root = ""
        self._merge_run_mode = ""
        self._merge_run_encoder = ""
        self._merge_run_settings = None
        self._merge_started_at = 0.0
        self._merge_dispatch_cap = 0
        self._join_task = None
        self._merge_active.clear()
        self._merge_task_by_output.clear()
        self._checkpoint_running()
        self.cmb_merge_mode.setEnabled(True)
        self.cmb_merge_encoder.setEnabled(True)
        self._refresh_merge_start_button()
        self.btn_merge_pause.setEnabled(False)
        self.btn_merge_pause.setText("暂停")
        self.btn_merge_queue_pause.setEnabled(False)
        self.btn_merge_queue_pause.setText("暂停队列")
        self.btn_start.setEnabled(True)
        self.btn_frames_all.setEnabled(True)
        self.status_label.setText(
            "合并任务已停止" if self._merge_stopped else "合并任务完成")
        self.refresh_merge_results()
        self._activate_phase("idle", log=False)
        QTimer.singleShot(40, self._continue_work_queue)

    def _start_merge_folder(self, folder: str) -> bool:
        """启动一个镜头方向的无损合并；返回是否真正进入运行状态。"""
        task = next((t for t in self._merge_tasks
                     if os.path.normcase(os.path.abspath(t["folder"]))
                     == os.path.normcase(os.path.abspath(folder))), None)
        if task is None:
            return False
        videos = self._merge_sources(task)
        if not videos:
            task["status"] = "失败"
            task["progress"] = "0%"
            task["error"] = "没有可合并的视频"
            self.refresh_merge_tasks()
            return False
        name = clean_component(os.path.basename(os.path.normpath(folder)), 80)
        merge_mode = self._merge_run_mode or self.cmb_merge_mode.currentData()
        encoder = self._merge_run_encoder or self.cmb_merge_encoder.currentData()
        merge_root = self._merge_run_root or self._selected_merge_root()
        if encoder not in ("", "auto", "cpu") and not encoder_available(encoder):
            self.log("warn", f"合并编码器 {encoder} 本机不可用，改用 CPU")
            encoder = "cpu"
        source_root = os.path.abspath(task.get("source_root") or folder)
        set_name = os.path.basename(os.path.normpath(source_root))
        project_fps = self._merge_set_project_fps(source_root, background=True)
        if project_fps is None:
            return False
        direction = self._merge_direction(folder, videos)
        output_dir = os.path.join(merge_root, set_name)
        output = os.path.join(output_dir, f"{direction}_merged.mp4")
        try:
            if not os.path.isdir(merge_root):
                raise OSError("请先创建并选择合并输出目录")
            if not set_name or not direction:
                raise OSError("无法识别镜头方向，请检查左、右、前、后方向文件夹的名称")
            if self._paths_overlap(output_dir, source_root):
                raise OSError(
                    "合并输出根不能位于原素材套内部或覆盖原素材套，"
                    "请用“浏览…”选择其他输出根目录")
            for other in self._merge_tasks:
                other_root = os.path.abspath(
                    other.get("source_root") or other["folder"])
                if (os.path.normcase(other_root) != os.path.normcase(source_root)
                        and os.path.normcase(os.path.basename(other_root))
                        == os.path.normcase(set_name)):
                    raise OSError(
                        f"有不同来源同名的素材套「{set_name}」，请分开选择输出根目录")
            def allowed_merge_entry(entry: str) -> bool:
                path = os.path.join(output_dir, entry)
                if not os.path.isfile(path):
                    return False
                return bool(
                    re.fullmatch(r"[左右前后]_merged\.mp4", entry, re.IGNORECASE)
                    or re.fullmatch(
                        r"\.(?:join_video_.*\.part\.mp4|join_.*\.ffconcat)",
                        entry, re.IGNORECASE))

            if os.path.isdir(output_dir) and any(
                    not allowed_merge_entry(entry)
                    for entry in os.listdir(output_dir)):
                raise OSError(f"同名输出目录已有其他内容，请选择空目录：{output_dir}")
            input_signature = []
            for path in videos:
                st = os.stat(path)
                input_signature.append(
                    (os.path.normcase(path), st.st_size, st.st_mtime_ns))
        except OSError as exc:
            task.update(status="失败", error=str(exc), merge_root=merge_root,
                        merge_mode=merge_mode)
            self.refresh_merge_tasks()
            self.log("error", f"合并输入或输出目录不可用：{exc}")
            return False
        if (task.get("status") == "完成"
                and task.get("merge_root") == merge_root
                and task.get("merge_mode") == merge_mode
                and task.get("merge_encoder") == encoder
                and task.get("input_signature") == input_signature
                and task.get("output") == output and os.path.isfile(output)):
            self.refresh_merge_tasks()
            self.log("info", f"保留已完成的合并结果：{output}")
            return False
        task.update(
            merge_root=merge_root, merge_mode=merge_mode,
            merge_encoder=encoder, input_signature=input_signature, output=output,
            project_fps=project_fps,
            auto_scan=bool(getattr(self, "ck_merge_auto_scan", None)
                           and self.ck_merge_auto_scan.isChecked()))
        task.pop("error", None)
        task["status"] = "处理中"
        task["progress"] = "0%"
        self.refresh_merge_tasks()
        self._merge_current_folder = folder
        self.cmb_merge_mode.setEnabled(False)
        self.cmb_merge_encoder.setEnabled(False)
        self.btn_merge_pause.setEnabled(True)
        self.btn_merge_pause.setText("暂停")
        self.btn_merge_queue_pause.setEnabled(bool(self._merge_queue))
        self.btn_start.setEnabled(False)
        self.btn_frames_all.setEnabled(False)
        run_settings = self._merge_run_settings or self.collect_settings()
        run_settings = self._low_spec_run_settings(run_settings)
        merge_workers = self._merge_worker_target()
        runner = _JoinTask(
            videos, output, preset=run_settings.preset, crf=20,
            threads=self._merge_threads_per_task(merge_workers),
            settings=run_settings, direct=False,
            file_order=True, project_fps=project_fps,
            probe_cache=self._merge_probe_cache(source_root),
            volume_cap=merge_workers if run_settings.performance_mode == "custom" else None)
        runner.signals.progress.connect(self._on_merge_progress)
        runner.signals.done.connect(self._on_merge_done)
        runner.signals.error.connect(self._on_merge_error)
        key = os.path.normcase(os.path.abspath(output))
        self._merge_active[key] = runner
        self._merge_task_by_output[key] = task
        self._join_task = next(iter(self._merge_active.values()), None)
        self._refresh_merge_start_button()
        self._refresh_source_set_header()
        self._maintenance_pool.start(runner)
        self.refresh_merge_results()
        return True

    def toggle_merge_pause(self) -> None:
        """立即挂起当前合并进程；再次点击恢复同一进程和后续队列。"""
        if (not self._merge_queue and self._join_task is None
                and not self._merge_active):
            return
        self._merge_paused = not self._merge_paused
        if self._merge_paused:
            count = suspend_all(output_only=True)
            self.btn_merge_pause.setText("继续")
            self.status_label.setText(
                f"合并已暂停：{count} 个当前进程已立即挂起")
        else:
            count = resume_all(output_only=True)
            # 全局暂停恢复后，重新执行当前的自定义路数限制。
            for runner in self._merge_active.values():
                if getattr(runner, "paused", False):
                    pause = getattr(runner, "pause", None)
                    if callable(pause):
                        pause()
            self.btn_merge_pause.setText("暂停")
            if self._join_task is not None:
                self.status_label.setText(
                    f"合并继续：已恢复 {count} 个进程")
            self._run_next_merge()

    def toggle_merge_queue_pause(self) -> None:
        """只暂停后续合并队列，当前正在写入的合并进程继续完成。"""
        if not self._merge_queue and not self._merge_active:
            return
        self._merge_queue_paused = not self._merge_queue_paused
        if self._merge_queue_paused:
            self.btn_merge_queue_pause.setText("继续队列")
            self.status_label.setText(
                f"后续合并已暂停：当前 {len(self._merge_active)} 路继续，"
                f"{len(self._merge_queue)} 路等待")
        else:
            self.btn_merge_queue_pause.setText("暂停队列")
            self.status_label.setText("后续合并队列已继续")
            self._run_next_merge()
        self._refresh_source_set_header()

    def _merge_stop_root(self) -> str:
        roots = [self._merge_task_root(t) for t in self._merge_task_by_output.values()]
        if not roots:
            by_folder = {self._merge_set_key(t["folder"]): self._merge_task_root(t)
                         for t in self._merge_tasks if t.get("folder")}
            roots = [by_folder.get(self._merge_set_key(path), "") for path in self._merge_queue]
        visible = self._merge_set_key(self._merge_view_set)
        return next((r for r in roots if self._merge_set_key(r) == visible), roots[0] if roots else "")

    def stop_merge_set(self) -> None:
        if not allow_run("stop_merge_set"):
            return
        folder = self._merge_stop_root()
        if not folder or self._merge_stopping_keys:
            return
        key = self._merge_set_key(folder)
        self._armed_merge_sets.discard(key)
        waiting = {self._merge_set_key(p) for p in self._merge_queue}
        removed = set()
        for task in self._merge_tasks:
            path = self._merge_set_key(task["folder"])
            if path in waiting and self._merge_set_key(self._merge_task_root(task)) == key:
                task.update(status="已停止", progress="等待")
                removed.add(path)
        if self._merge_queue and self._merge_set_key(self._merge_queue[0]) in removed:
            self._cancel_merge_probe()
        self._merge_queue = [p for p in self._merge_queue if self._merge_set_key(p) not in removed]
        remaining = deque()
        for work in self._set_work:
            if not isinstance(work, _SetMerge):
                remaining.append(work)
                continue
            tasks = [t for t in work.tasks if self._merge_set_key(t.get("source_root") or work.folder) != key]
            if tasks:
                remaining.append(replace(work, tasks=tasks, folder=tasks[0].get("source_root") or work.folder))
        self._set_work = remaining
        if self._merge_paused:
            resume_all(output_only=True)
        self._merge_paused = self._merge_queue_paused = False
        self.btn_merge_queue_pause.setText("暂停队列")
        for output, task in self._merge_task_by_output.items():
            if self._merge_set_key(self._merge_task_root(task)) == key:
                self._merge_stopping_keys.add(output)
                task.update(status="已停止", progress="停止中")
                self._merge_active[output].cancel()
        self._save_set_queue()
        self.refresh_merge_tasks()
        self._refresh_merge_start_button()
        self.log("info", f"停止本套合并：{folder}")
        if not self._merge_stopping_keys:
            if not self._merge_active and not self._merge_queue:
                self._merge_stopped = True
            self._schedule_next_merge()

    def _on_merge_progress(self, output: str, text: str) -> None:
        self._phase_progress_at["merge"] = time.monotonic()
        key = os.path.normcase(os.path.abspath(output))
        if key in self._merge_stopping_keys:
            return
        task = self._merge_task_by_output.get(key)
        if task is not None:
            detail = str(text or "")
            m = re.search(r"(\d+)%", detail)
            read = re.search(r"读取视频信息\s*(\d+)/(\d+)", detail)
            order = re.search(r"(?:排序读取)?首尾内置时间\s*(\d+)/(\d+)", detail)
            if m:
                short = f"{m.group(1)}%"
            elif read:
                short = f"读取 {read.group(1)}/{read.group(2)}"
            elif order:
                short = f"排序 {order.group(1)}/{order.group(2)}"
            elif "文件顺序" in detail or "排序" in detail:
                short = "排序"
            elif "预计" in detail or "开始" in detail:
                short = "准备"
            else:
                short = "检测中"
            task["progress"] = short
            task["progress_detail"] = detail
            task["status"] = "处理中"
            self._schedule_merge_refresh()
        running = self._merge_running_count()
        paused = len(self._merge_active) - running
        if running > 1 or paused:
            self.status_label.setText(
                f"{running} 路合并中"
                + (f"｜挂起 {paused} 路" if paused else "")
                + "｜"
                f"{os.path.basename(output)}：{text}")
        else:
            self.status_label.setText(text)
        self.log("info", text, detail=bool(re.fullmatch(r"拼接 \d+%", text)))

    def _schedule_merge_refresh(self) -> None:
        if not self._merge_refresh_timer.isActive():
            self._merge_refresh_timer.start()

    def _schedule_next_merge(self, delay_ms: int = 80) -> None:
        """等当前 QRunnable 从 QThreadPool 真正退出后再补位下一路。"""
        QTimer.singleShot(max(0, int(delay_ms)), self._run_next_merge)

    def _refresh_merge_views(self) -> None:
        self.refresh_merge_tasks()
        self.refresh_merge_results()
        self._refresh_source_set_header()

    def _on_merge_done(self, output: str, payload: object) -> None:
        key = os.path.normcase(os.path.abspath(output))
        task = self._merge_task_by_output.pop(key, None)
        self._merge_active.pop(key, None)
        stopped_set = key in self._merge_stopping_keys
        self._merge_stopping_keys.discard(key)
        self._checkpoint_running()
        if task is not None:
            task["status"] = "完成"
            task["progress"] = "100%"
            task["output"] = str((payload or {}).get("output") or task["output"])
        self._join_task = next(iter(self._merge_active.values()), None)
        self.btn_merge_pause.setEnabled(bool(self._merge_active or self._merge_queue))
        self.btn_merge_queue_pause.setEnabled(bool(self._merge_queue))
        self.refresh_merge_tasks()
        self.refresh_merge_results()
        self._refresh_source_set_header()
        mode = {"copy": "无损拼接", "encode": "重编码"}.get(
            str((payload or {}).get("mode") or ""), "无损拼接")
        encoder = str((payload or {}).get("encoder") or "")
        if mode == "重编码" and encoder:
            mode += f"/{encoder}"
        self.log("ok", f"合并完成（{mode}）：{(payload or {}).get('output', '')}")
        if not stopped_set:
            self._maybe_queue_auto_scan(task)
        merge_finished = not self._merge_active and not self._merge_queue
        self._schedule_next_merge()
        if merge_finished:
            name = os.path.basename(os.path.dirname(str(
                (task or {}).get("output") or output)))
            self._notify_completion("合并完成", f"「{name}」合并任务已完成")

    def _maybe_queue_auto_scan(self, completed: dict | None) -> None:
        """整组方向全部合并后，把该套独立加入扫描队列。"""
        if not completed or not completed.get("auto_scan"):
            return
        source_root = os.path.abspath(
            completed.get("source_root") or completed.get("folder") or "")
        source_key = os.path.normcase(source_root)
        group = [
            task for task in self._merge_tasks
            if os.path.normcase(os.path.abspath(
                task.get("source_root") or task.get("folder") or ""))
            == source_key
        ]
        if not group or any(task.get("status") != "完成" for task in group):
            return
        if any(os.path.normcase(os.path.abspath(folder)) == source_key
               for folder in self._merge_queue):
            return
        if source_key in self._merge_auto_scanned:
            return
        files = []
        for task in group:
            output = str(task.get("output") or "")
            if not output or not os.path.isfile(output):
                return
            files.append(os.path.abspath(output))
        files = sorted(dict.fromkeys(files), key=os.path.normcase)
        if not files:
            return
        segment_root = self.ed_out.text().strip() or output_root()
        try:
            folder = source_set_dir(segment_root, files, create=True)
        except OSError as exc:
            self.log("warn", f"自动扫描未能创建分段套：{exc}")
            return
        folder_key = os.path.normcase(os.path.abspath(folder))
        if any(isinstance(work, _SetScan)
               and os.path.normcase(os.path.abspath(work.folder)) == folder_key
               for work in self._set_work):
            self._merge_auto_scanned.add(source_key)
            return
        existing = self._read_set(batch_dir=folder)
        jobs = []
        marks = {}
        if existing and set(existing.get("files") or []) == set(files):
            jobs = existing.get("jobs") or []
            marks = existing.get("marks") or {}
        ok, message = self._stage_set(
            jobs, marks, files, batch_dir=folder,
            context={"output_root": segment_root,
                     "task_states": (existing or {}).get("task_states", {}) if jobs else {}})
        if not ok:
            self.log("warn", f"自动扫描未能保存分段套快照：{message}")
            return
        self._set_work.append(_SetScan(
            tuple(files), folder, {}, force=False,
            scan_workers=self._configured_scan_workers()))
        self._merge_auto_scanned.add(source_key)
        self._save_set_queue()
        self._refresh_source_set_header()
        self.log(
            "info",
            f"「{os.path.basename(source_root)}」合并完成，已按独立套"
            f"加入自动扫描队列：{folder}")

    def _on_merge_error(self, output: str, message: str) -> None:
        key = os.path.normcase(os.path.abspath(output))
        task = self._merge_task_by_output.pop(key, None)
        self._merge_active.pop(key, None)
        stopped_set = key in self._merge_stopping_keys
        self._merge_stopping_keys.discard(key)
        self._checkpoint_running()
        duplicate = "已有同名合并结果或记录" in str(message)
        if task is not None:
            task["status"] = (
                "已停止" if stopped_set or self._merge_stopped or "取消" in str(message)
                else "重复" if duplicate else "失败")
            if task["status"] in ("失败", "重复"):
                task["error"] = message
        self._join_task = next(iter(self._merge_active.values()), None)
        self.btn_merge_pause.setEnabled(bool(self._merge_active or self._merge_queue))
        self.btn_merge_queue_pause.setEnabled(bool(self._merge_queue))
        self.refresh_merge_tasks()
        self.refresh_merge_results()
        if stopped_set:
            if task is not None:
                task["progress"] = "已停止"
            if not self._merge_active and not self._merge_queue:
                self._merge_stopped = True
            self.log("info", f"已停止合并：{output}")
            self._refresh_merge_start_button()
            self._schedule_next_merge()
            return
        if duplicate:
            self.log("warn", f"已跳过重复合并：{message}")
        else:
            self.log("error", f"合并失败：{message}")
        if output:
            path = os.path.splitext(output)[0] + "_拼接_ffmpeg.log"
            if os.path.isfile(path):
                self.log("info", f"FFmpeg 日志：{path}", detail=True)
        merge_finished = not self._merge_active and not self._merge_queue
        self._schedule_next_merge()
        if merge_finished:
            title = "合并已跳过重复任务" if duplicate else "合并失败"
            self._notify_completion(title, os.path.basename(output) or "合并任务")

    def _on_tab_changed(self, index: int) -> None:
        if index == 0:
            self.refresh_merge_tasks()
            self.refresh_merge_results()
            self._refresh_merge_start_button()
        elif index == 2:
            self.refresh_frame_jobs()

    def _tab_output(self) -> QWidget:
        w = QWidget()
        g = QGridLayout(w)
        g.setContentsMargins(10, 10, 10, 10)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)

        g.addWidget(self._field("输出根目录"), 0, 0)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.ed_out = QLineEdit()
        self.ed_out.textChanged.connect(self._refresh_source_set_header)
        self.ed_out.setPlaceholderText(output_root())
        btn = QPushButton("浏览…")
        btn.clicked.connect(self.choose_output)
        row.addWidget(self.ed_out, 1)
        row.addWidget(btn)
        g.addLayout(row, 0, 1)

        self.cmb_container = QComboBox()
        self.cmb_container.addItem("MP4", "mp4")
        self.cmb_container.hide()

        tuning = QGridLayout()
        tuning.setHorizontalSpacing(10)
        tuning.setVerticalSpacing(6)
        tuning.addWidget(QLabel("分段路数"), 2, 0)
        self.sp_conc = QSpinBox()
        self.sp_conc.setRange(1, 4)
        self.sp_conc.setValue(2)
        self.sp_conc.valueChanged.connect(
            self._on_runtime_concurrency_changed)
        tuning.addWidget(self.sp_conc, 2, 1)
        tuning.addWidget(QLabel("扫描路数"), 2, 2)
        self.sp_scan_conc = QSpinBox()
        self.sp_scan_conc.setRange(1, 4)
        self.sp_scan_conc.setToolTip("分段页时钟/码流扫描的并发路数")
        self.sp_scan_conc.valueChanged.connect(
            self._on_runtime_concurrency_changed)
        tuning.addWidget(self.sp_scan_conc, 2, 3)
        self.lbl_gpu = QLabel("GPU 会话")
        tuning.addWidget(self.lbl_gpu, 1, 2)
        self.sp_gpu = QSpinBox()
        self.sp_gpu.setRange(0, 4)
        self.sp_gpu.setSpecialValueText("自动")
        self.sp_gpu.setToolTip("硬件编码并发：自动按核显 1 路、独显 2 路；也可手动指定")
        tuning.addWidget(self.sp_gpu, 1, 3)

        self.lbl_encode_quality = QLabel("重编码质量")
        tuning.addWidget(self.lbl_encode_quality, 0, 2)
        self.sp_crf = QSpinBox()
        self.sp_crf.setRange(16, 32)
        self.sp_crf.setValue(18)
        tuning.addWidget(self.sp_crf, 0, 3)
        self.lbl_preset = QLabel("预设")
        tuning.addWidget(self.lbl_preset, 1, 0)
        self.cmb_preset = QComboBox()
        for p in ("veryfast", "fast", "medium", "slow"):
            self.cmb_preset.addItem(p, p)
        self.cmb_preset.setCurrentText("medium")
        tuning.addWidget(self.cmb_preset, 1, 1)
        self.cmb_encoder = QComboBox()
        for text, value in ENCODER_CHOICES:
            self.cmb_encoder.addItem(text, value)
        self.cmb_encoder.setToolTip(
            "默认使用 CPU x264。硬件编码仅在所选编码器可用时生效，"
            "失败会自动回退 CPU；时间和帧数仍按原参数硬约束。")
        self.cmb_encoder.currentIndexChanged.connect(self._on_encoder_changed)
        tuning.addWidget(QLabel("编码器"), 0, 0)
        tuning.addWidget(self.cmb_encoder, 0, 1)
        for spin in (self.sp_crf, self.sp_conc, self.sp_scan_conc, self.sp_gpu):
            spin.setMinimumWidth(90)
        self.cmb_encoder.setMinimumWidth(126)
        self.cmb_encoder.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_preset.setMinimumWidth(150)
        tuning.setColumnStretch(1, 3)
        tuning.setColumnStretch(3, 2)
        g.addLayout(tuning, 1, 0, 1, 2)

        g.addWidget(self._field("基准墙钟"), 2, 0)
        self.ed_wallclock = QLineEdit()
        self.ed_wallclock.setPlaceholderText("可选，视频 0 点对应的真实时间，如 2026-11-09 08:00:00")
        g.addWidget(self.ed_wallclock, 2, 1)

        validation = QGridLayout()
        validation.setHorizontalSpacing(24)
        validation.setVerticalSpacing(10)
        validation.setContentsMargins(0, 6, 0, 4)
        validation.setColumnStretch(2, 1)
        g.addLayout(validation, 3, 0, 1, 2)

        self.ck_verify = QCheckBox("自动校验输出")
        self.ck_verify.setToolTip("每段落盘后校验时长、帧数与首帧时间戳。")
        self.ck_verify.setChecked(True)
        validation.addWidget(self.ck_verify, 0, 0)

        self.ck_strict_end_osd = QCheckBox("严格校验末帧 OSD")
        self.ck_strict_end_osd.setToolTip(
            "关闭：快速验收，只核对四路起始内置时间、帧数、包数、时长和抽帧数量。\n"
            "开启：额外读取末帧 OSD；每路相对主镜头允许 -1/0/+1 秒，\n"
            "并继续执行四路末帧偏移极差不超过 1 秒的规则。")
        validation.addWidget(self.ck_strict_end_osd, 0, 1)

        self.ck_keep_pts = QCheckBox("保留画面时间轴")
        self.ck_keep_pts.setToolTip(
            "打开后段文件时间戳从当天秒数开始（如 18:03:18），在本软件里播放时\n"
            "进度条直接对应画面时间；但「电影和电视」等播放器可能打不开。\n"
            "关闭（默认）时段文件从 00:00 开始，正常播放器都能播放；\n"
            "实际内置时间仍完整记录在清单和报表中。")
        validation.addWidget(self.ck_keep_pts, 1, 0)

        self.ck_land = QCheckBox("逐帧校正切点")
        self.ck_land.setChecked(True)
        self.ck_land.setToolTip(
            "监控录像的画面时钟中途被对时会瞬间跳几十秒到几分钟，码流丢帧也会让\n"
            "相邻两帧差出好几秒。打开后，每段切之前会在画面里二分查找「目标那一秒」\n"
            "的真实帧再切；主镜头起点和终点都落点，其余镜头复制主镜头总帧数。\n"
            "选中主镜头时此项强制生效，保证四路以主镜头内置时间为唯一基准。\n"
            "代价：每个镜头多花几秒 OCR 时间；自动模式关掉后按线性锚点估算，"
            "可能差 1~2 秒。")
        validation.addWidget(self.ck_land, 1, 1)

        self.ck_scan = QCheckBox("扫描全片时钟跳变")
        self.ck_scan.setChecked(True)
        self.ck_scan.setToolTip(
            "监控录像如果中途对时，画面上的时间会瞬间跳几十秒到几分钟，而视频本身\n"
            "是连续的。打开后，读时钟时会沿全片每约 90 秒采一点（5 秒以内的小对时也会\n"
            "定位出来），把所有跳变位置找出来，之后时间换算按跳变分段进行，跳几次都不会偏；\n"
            "跨跳变的段也会按真实内容收短。\n"
            "代价：每个镜头多花约 20~60 秒 OCR 时间；结果会缓存，同一文件不再重算。")
        validation.addWidget(self.ck_scan, 2, 0)
        validation.setColumnStretch(2, 1)
        g.setRowStretch(4, 1)
        return w

    # ------------------------------------------------------------ 设置同步
    def _apply_settings(self) -> None:
        s = self.settings
        # 任务列表不再从设置恢复（那是旧素材时代存下的遗留，会造成「默认三条任务」
        # 的假象）；启动仅恢复手动保存的快照。
        self._restore_session()
        self._apply_settings_controls()

    def _apply_settings_controls(self) -> None:
        self._applying_settings_controls = True
        try:
            self._populate_settings_controls()
        finally:
            self._applying_settings_controls = False

    def _reload_detail_settings(self, *_args) -> None:
        if (getattr(self, "_applying_settings_controls", False)
                or getattr(self, "_syncing_runtime_controls", False)
                or getattr(self, "_switching", False)):
            return
        s = self.collect_settings()
        changes = {name: getattr(s, name) for name in self._global_detail_fields()
                   if name not in ("parallel_scan", "merge_priority", "performance_mode")}
        changes["encoder_profiles"] = {key: dict(value)
                                       for key, value in s.encoder_profiles.items()}
        extraction = {
            "extract_frames": s.extract_frames,
            "combined_frames_from_segment": s.combined_frames_from_segment,
        }
        editing_background = self._viewing_background_set()
        if self._active_phase == "merge":
            if self._merge_run_settings is not None:
                self._merge_run_settings.gpu_sessions = s.gpu_sessions
            GATE.set_gpu_sessions(s.gpu_sessions or (
                1 if selected_encoder(s) in ("h264_qsv", "h264_mf") else 2))
        if self.worker is not None:
            if self._task_progress_active:
                if self._jobs_running_in_other_set is None or editing_background:
                    self.worker.queue_detail_settings({**changes, **extraction})
                else:
                    self.worker.queue_detail_settings(changes)
                encoder = selected_encoder(self.worker.settings)
                GATE.set_gpu_sessions(s.gpu_sessions or (
                    1 if encoder in ("h264_qsv", "h264_mf") else 2))
            else:
                self.worker.queue_detail_settings(changes)
        if self._background_set_settings is not None:
            updates = {**changes, **extraction} if editing_background else changes
            self._background_set_settings = replace(self._background_set_settings, **updates)
        for work in self._set_work:
            if isinstance(work, _SetOutput):
                updates = {**changes, **extraction} if self._viewing_set(work) else changes
                work.settings = replace(work.settings, **updates)
            elif isinstance(work, _SetScan):
                work.scan_workers = self._configured_scan_workers()
            elif isinstance(work, _SetMerge):
                work.settings.gpu_sessions = s.gpu_sessions
        if self._set_work:
            self._save_set_queue()
        save_settings(s)
        self._visual_settings_changed()

    def _populate_settings_controls(self) -> None:
        s = self.settings
        self.ed_mark_in.setPlaceholderText("起点")
        self.ed_mark_out.setPlaceholderText("终点")
        self.ck_extract.setChecked(s.extract_frames)
        self.ck_combined_frames_segment.setChecked(s.frames_from_segment(standalone=False))
        self.priority_group.blockSignals(True)
        (self.ck_parallel_scan if s.parallel_scan else self.ck_merge_priority
         if s.merge_priority else self.ck_output_priority).setChecked(True)
        self.priority_group.blockSignals(False)
        self.ck_skip_first.setChecked(s.skip_first_frame)
        self.sp_quality.setValue(max(1, min(100, s.quality_pct)))
        self.cmb_format.setCurrentIndex(max(0, self.cmb_format.findData(s.image_format)))
        self.sp_dense.setValue(max(20, min(20000, s.dense_threshold)))
        self.sp_retries.setValue(max(0, min(3, s.frame_retries)))
        self._sync_sampling_from_settings(s)
        self.cmb_scale.setCurrentIndex(max(0, self.cmb_scale.findData(s.scale_long)))
        self.ed_out.setText(s.output_root)
        self.ed_merge_root.setText(
            s.last_output_dir or s.output_root or output_root())
        if hasattr(self, "ed_frames_out"):
            self.ed_frames_out.setText(s.frames_output_root)
        self.cmb_container.setCurrentIndex(max(0, self.cmb_container.findData(s.container_mode)))
        self._syncing_runtime_controls = True
        try:
            self.sp_conc.setValue(s.concurrency)
            self.sp_scan_conc.setValue(
                max(1, min(4, int(s.scan_concurrency or self._phase_profile.scan_workers))))
            self.sp_merge_scan.setValue(
                max(1, min(4, int(s.merge_scan_concurrency
                                   or self._phase_profile.merge_probe_workers))))
            self.sp_merge_conc.setValue(
                max(1, min(4, int(s.merge_concurrency
                                   or self._phase_profile.merge_workers))))
        finally:
            self._syncing_runtime_controls = False
        self.sp_gpu.setValue(max(0, min(4, int(s.gpu_sessions or 0))))
        self.cmb_encoder.blockSignals(True)
        self.cmb_encoder.setCurrentIndex(
            max(0, self.cmb_encoder.findData(s.hardware_encoder)))
        self.cmb_encoder.blockSignals(False)
        self.cmb_merge_encoder.setCurrentIndex(
            max(0, self.cmb_merge_encoder.findData(s.merge_encoder or s.hardware_encoder)))
        self.ck_merge_auto_scan.setChecked(bool(s.auto_scan_after_merge))
        self._sync_encoder_combo_text()
        self._profile_encoder = self._resolved_encoder_key()
        self._load_encoder_profile(self._profile_encoder)
        self._sync_encoder_controls()
        self.ed_wallclock.setText(s.base_wallclock)
        self.ck_verify.setChecked(s.verify_after)
        self.ck_strict_end_osd.setChecked(bool(s.strict_end_osd))
        self.ck_keep_pts.setChecked(s.keep_pts)
        self.ck_land.setChecked(s.land_frames)
        self.ck_scan.setChecked(s.scan_jumps)
        self._low_spec = resolve_low_spec(
            s.performance_mode, disk_paths=self._performance_disk_paths())
        if s.performance_mode == "auto":
            self._apply_auto_profile(self._detect_profile(run_benchmark=False))
            if not self._auto_detect_done:
                QTimer.singleShot(700, self._startup_auto_detect)
        else:
            self._set_detail_readonly(False)
            self.vplayer.set_quality(s.preview_quality)
            self._sync_performance_button()
        self._restore_splitters(s.ui_split)
        self._schedule_replan()

    @staticmethod
    def _global_detail_fields() -> tuple[str, ...]:
        return (
            "hardware_encoder", "preset", "crf", "encoder_profiles", "gpu_sessions",
            "auto_encoder_choice", "auto_encoder_signature", "encoder_trials", "base_wallclock",
            "verify_after", "strict_end_osd", "keep_pts", "land_frames", "scan_jumps",
            "concurrency", "scan_concurrency", "container_mode",
            "parallel_scan", "merge_priority", "detect_freezes", "performance_mode",
            "visual_mode", "visual_sensitivity", "visual_checks", "visual_gpu",
            "visual_cache", "anomaly_policy", "fine_clock_before_start",
        )

    def _apply_set_settings(self, data: dict | None) -> None:
        """切套时恢复该套保存的参数；旧快照没有就保持当前设置。"""
        if not isinstance(data, dict):
            return
        if "dense_frames_from_segment" in data and "combined_frames_from_segment" not in data:
            self.settings.combined_frames_from_segment = None
        known = ({field.name for field in fields(Settings)} - set(self._global_detail_fields())
                 - {"custom_performance_profile", "preview_quality", "last_manual_set", "source_set_history"})
        for key, value in data.items():
            if key in known:
                setattr(self.settings, key, value)
        self._apply_settings_controls()

    def _priority_kind(self):
        return (_SetScan if self.settings.parallel_scan else
                _SetMerge if self.settings.merge_priority else _SetOutput)

    def _priority_label(self):
        return {_SetScan: "扫描优先", _SetMerge: "合并优先",
                _SetOutput: "分段抽帧优先"}[self._priority_kind()]

    def _priority_changed(self, button, checked):
        if not checked:
            return
        self.settings.parallel_scan = button is self.ck_parallel_scan
        self.settings.merge_priority = button is self.ck_merge_priority
        save_settings(self.settings)
        self.status_label.setText(f"全局队列 · {self._priority_label()}，清空后继续其他任务")
        self._continue_work_queue()
        self._refresh_source_set_header()

    def _sync_performance_button(self) -> None:
        mode = self.settings.performance_mode
        title = "自动" if mode == "auto" else "自定义"
        suffix = "（检测中）" if self._performance_detecting else ""
        pending = getattr(self.worker, "performance_pending", None)
        if not suffix and self._task_progress_active and pending and pending() is True:
            suffix = "（下条生效）"
        self.btn_perf.setText(f"性能：{title}{suffix}")
        for action in self.perf_menu.actions():
            action.setChecked(action.data() == mode)

    def _perf_detail_widgets(self) -> list:
        """批量更新时需要阻断信号的详情控件。"""
        names = ("cmb_encoder", "cmb_preset", "sp_crf", "sp_conc",
                 "sp_scan_conc", "sp_merge_scan", "sp_merge_conc", "sp_gpu",
                 "cmb_merge_encoder")
        return [getattr(self, name) for name in names if hasattr(self, name)]

    def _set_detail_readonly(self, readonly: bool) -> None:
        for widget in self._perf_detail_widgets():
            widget.setEnabled(not readonly or widget in (self.cmb_encoder, self.sp_crf, self.cmb_preset))
        if hasattr(self, "ck_verify"):
            self.ck_verify.setEnabled(not readonly)
        quality = getattr(self, "vplayer", None)
        quality = getattr(quality, "cmb_quality", None) if quality is not None else None
        if quality is not None:
            quality.setEnabled(not readonly)

    def _detect_profile(self, *, run_benchmark: bool = False, progress=None,
                        cancel: threading.Event | None = None, force_benchmark: bool = False,
                        settings: Settings | None = None) -> dict:
        """读取本机配置并给出建议：编码器、并发、GPU 会话、磁盘类型。"""
        cores = os.cpu_count() or 4
        memory = total_memory_gb()
        disks = sorted({disk_kind(path) for path in self._performance_disk_paths()})
        settings = settings or self.settings
        configured = settings.hardware_encoder or "cpu"
        choice = configured
        if run_benchmark:
            choice = benchmark_auto_encoder(
                settings, self.files[0] if self.files else "", force=force_benchmark,
                on_progress=progress, cancel=cancel, persist=False)
        if configured == "auto" and choice == "auto":
            choice = settings.auto_encoder_choice or "cpu"
        gpu_sessions = max(1, min(4, measured(settings, choice).get("workers") or int(settings.gpu_sessions or 0)
                                  or (1 if choice in ("h264_qsv", "h264_mf") else 2)))
        io_bound = settings.precision_mode == "copy"
        phase = detect_phase_profile(
            encoder="cpu" if choice in ("", "auto") else choice,
            gpu_sessions=gpu_sessions, io_bound=io_bound,
            source_paths=self.files,
            output_paths=[
                self.ed_out.text().strip() if hasattr(self, "ed_out") else "",
                self.ed_frames_out.text().strip()
                if hasattr(self, "ed_frames_out") else "",
                self.ed_merge_root.text().strip()
                if hasattr(self, "ed_merge_root") else "",
            ],
            logical_cores=cores, memory_gb=memory)
        return {"cores": cores, "memory": memory, "disks": disks,
                "encoder": choice, "slots": phase.segment_workers,
                "gpu": gpu_sessions, "io_bound": io_bound,
                "phase": phase}

    def _run_auto_detection(self, *, startup: bool = False, force: bool = False) -> None:
        """测速结果先写入副本，成功后再应用自动方案。"""
        if self._performance_detecting or (startup and self._task_is_running()):
            return
        if startup and self.settings.hardware_encoder != "auto":
            return
        self._save_encoder_profile(self._profile_encoder)
        if not force and (self._task_is_running() or self._batch_run_active
                          or (self.settings.auto_encoder_choice and self.settings.auto_encoder_signature)):
            self._apply_auto_profile(self._detect_profile())
            self.status_label.setText("已按机器配置应用方案，测速请选择「重新检测」")
            return
        from copy import deepcopy
        from queue import SimpleQueue
        staged = deepcopy(self.settings)
        staged.gpu_sessions = 0
        original = deepcopy(staged)
        if force:
            clear_volume_throughput_cache(self._performance_disk_paths())
        dialog = QProgressDialog("正在逐级测试编码并发…", "取消", 0, 5, self)
        dialog.setWindowTitle("性能检测")
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setWindowModality(Qt.WindowModality.NonModal)
        cancel = self._performance_cancel = threading.Event()
        dialog.canceled.connect(cancel.set)
        updates = SimpleQueue()
        source = self.files[0] if self.files else ""
        pool = ThreadPoolExecutor(1)
        future = pool.submit(benchmark_auto_encoder, staged, source, force=force,
                             on_progress=lambda *args: updates.put(args),
                             cancel=cancel, persist=False)
        pool.shutdown(wait=False)
        self._performance_detecting = True
        self._sync_performance_button()
        timer = QTimer(dialog)

        def poll():
            while not updates.empty() and not cancel.is_set():
                current, total, name, state, elapsed = updates.get()
                dialog.setMaximum(max(1, int(total)))
                dialog.setValue(max(0, int(current) - 1))
                dialog.setLabelText(f"检测 {current}/{total} · {name} · {int(elapsed)} 秒")
            if not future.done():
                return
            timer.stop()
            dialog.blockSignals(True)
            dialog.close()
            dialog.deleteLater()
            self._performance_detecting = False
            self._sync_performance_button()
            if cancel.is_set() or getattr(self, "_closing", False):
                return
            if any(getattr(original, key) != getattr(self.settings, key)
                   for key in ("hardware_encoder", "encoder_profiles", "preset", "crf")):
                self.status_label.setText("编码参数已修改，已忽略旧测速结果")
                return
            try:
                future.result()
                self._finish_performance_detection(staged)
            except Exception as exc:
                self.log("error", f"检测失败，保留原方案：{exc}")
                self.status_label.setText("检测失败，请查看日志")

        timer.timeout.connect(poll)
        timer.start(100)
        dialog.show()

    def _finish_performance_detection(self, staged):
        profile = self._detect_profile(settings=staged)
        requested = staged.hardware_encoder
        self.settings.hardware_encoder = requested
        self.settings.encoder_trials = staged.encoder_trials
        for codec, result in staged.encoder_trials.items():
            self.log("info", f"{codec} 推荐 {result['workers']} 路，总速度 {result['speed']:.2f} 倍")
        self.settings.auto_encoder_choice = staged.auto_encoder_choice
        self.settings.auto_encoder_signature = staged.auto_encoder_signature
        self._apply_auto_profile(profile)
        self._publish_performance()
        self.status_label.setText(
            f"自动方案｜{profile['encoder']}｜分段 {self.settings.concurrency} 路"
            f"｜扫描 {self.settings.scan_concurrency} 路｜GPU 会话 {self.settings.gpu_sessions}")

    def _accept_encoder_detection(self, staged):
        s = self.settings
        if (self.sender() is not self.worker or staged.hardware_encoder != s.hardware_encoder
                or staged.encoder_profiles != s.encoder_profiles):
            return
        s.encoder_trials = staged.encoder_trials
        s.auto_encoder_signature = staged.auto_encoder_signature
        s.auto_encoder_choice = staged.auto_encoder_choice
        if s.performance_mode == "auto":
            s.concurrency = staged.concurrency
            s.gpu_sessions = staged.gpu_sessions
            self._refresh_phase_profile()
            self._adaptive_limits = AdaptiveConcurrency(s.concurrency, self._configured_scan_workers())
            GATE.set_adaptive_limits(s.concurrency, self._configured_scan_workers())
            self._sync_detail_widgets()
            self._sync_resource_budget()
        save_settings(s)

    def _startup_auto_detect(self) -> None:
        if getattr(self, "_auto_detect_done", False):
            return
        self._auto_detect_done = True
        if self.settings.performance_mode != "auto":
            return
        if (self.settings.hardware_encoder or "cpu") != "auto":
            return
        if self.settings.auto_encoder_choice and self.settings.auto_encoder_signature:
            return
        self._run_auto_detection(startup=True)

    def _apply_auto_profile(self, profile: dict, *, log: bool = True) -> None:
        """应用资源预算；固定编码模板不被自动检测覆盖。"""
        s = self.settings
        s.performance_mode = "auto"
        s.concurrency = int(profile["slots"])
        phases = profile.get("phase")
        if phases is not None:
            phases = tuned_phase(phases, s)
            profile["phase"] = phases
            self._phase_profile = phases
            s.concurrency = max(1, min(4, int(phases.segment_workers)))
            profile["slots"] = s.concurrency
            s.scan_concurrency = max(2, min(4, int(phases.scan_workers)))
            s.merge_scan_concurrency = max(
                2, min(4, int(phases.merge_probe_workers)))
            s.merge_concurrency = max(
                1, min(4, int(phases.merge_workers)))
        if (s.hardware_encoder or "cpu") == "auto":
            s.merge_encoder = profile["encoder"]
        if profile["encoder"] != "cpu":
            s.gpu_sessions = int(profile["gpu"])
        widgets = self._perf_detail_widgets()
        for widget in widgets:
            widget.blockSignals(True)
        try:
            self.cmb_encoder.setCurrentIndex(
                max(0, self.cmb_encoder.findData(s.hardware_encoder)))
            self.sp_conc.setValue(max(1, min(self.sp_conc.maximum(), profile["slots"])))
            if phases is not None:
                self.sp_scan_conc.setValue(s.scan_concurrency)
                self.sp_merge_scan.setValue(s.merge_scan_concurrency)
                self.sp_merge_conc.setValue(s.merge_concurrency)
            self.sp_gpu.setValue(max(0, min(4, int(s.gpu_sessions or 0))))
            if hasattr(self, "cmb_merge_encoder"):
                self.cmb_merge_encoder.setCurrentIndex(max(0, self.cmb_merge_encoder.findData(
                    s.merge_encoder or s.hardware_encoder)))
            if hasattr(self, "ck_verify"):
                self.ck_verify.setChecked(bool(s.verify_after))
            if hasattr(self, "ck_strict_end_osd"):
                self.ck_strict_end_osd.setChecked(bool(s.strict_end_osd))
        finally:
            for widget in widgets:
                widget.blockSignals(False)
        self._profile_encoder = self._resolved_encoder_key()
        self._load_encoder_profile(self._profile_encoder)
        self._sync_encoder_controls()
        self._set_detail_readonly(True)
        self._low_spec = resolve_low_spec(
            "auto", disk_paths=self._performance_disk_paths())
        self.vplayer.set_quality(self.settings.preview_quality)
        self._sync_performance_button()
        if log:
            disks = "/".join(profile["disks"]) or "未知"
            memory = (f"{profile['memory']:.1f}GB"
                      if profile["memory"] > 0 else "未知")
            preview = (f"{self.settings.preview_quality}p"
                       if self.settings.preview_quality else "原画")
            self.log("info",
                     f"自动检测：{profile['cores']} 逻辑核 / {memory} / 盘 {disks} → "
                     f"编码器 {s.hardware_encoder} / "
                     f"{self._encoder_summary(self._resolved_encoder_key())}，"
                     f"{phases.summary() if phases is not None else '阶段策略未知'}，"
                     f"预览 {preview}")

    def _capture_custom_settings(self) -> None:
        """切到自动前记下手动参数，回到自定义时恢复。"""
        s = self.settings
        self._custom_snapshot = {
            "hardware_encoder": s.hardware_encoder,
            "merge_encoder": s.merge_encoder,
            "preset": s.preset,
            "crf": s.crf,
            "encoder_profiles": {key: dict(value)
                                 for key, value in s.encoder_profiles.items()},
            "concurrency": s.concurrency,
            "scan_concurrency": s.scan_concurrency,
            "merge_concurrency": s.merge_concurrency,
            "merge_scan_concurrency": s.merge_scan_concurrency,
            "gpu_sessions": s.gpu_sessions,
            "verify_after": s.verify_after,
        }
        s.custom_performance_profile = dict(self._custom_snapshot)

    def _sync_detail_widgets(self) -> None:
        s = self.settings
        self.cmb_encoder.blockSignals(True)
        self.cmb_encoder.setCurrentIndex(
            max(0, self.cmb_encoder.findData(s.hardware_encoder)))
        self.cmb_encoder.blockSignals(False)
        self.cmb_merge_encoder.setCurrentIndex(max(0, self.cmb_merge_encoder.findData(
            s.merge_encoder or s.hardware_encoder)))
        self._syncing_runtime_controls = True
        try:
            self.sp_conc.setValue(max(1, min(self.sp_conc.maximum(), s.concurrency)))
            self.sp_scan_conc.setValue(max(1, min(4, int(s.scan_concurrency or 2))))
            self.sp_merge_scan.setValue(
                max(1, min(4, int(s.merge_scan_concurrency or 2))))
            self.sp_merge_conc.setValue(
                max(1, min(4, int(s.merge_concurrency or 2))))
        finally:
            self._syncing_runtime_controls = False
        self.sp_gpu.setValue(max(0, min(4, int(s.gpu_sessions or 0))))
        if hasattr(self, "ck_verify"):
            self.ck_verify.setChecked(bool(s.verify_after))
        if hasattr(self, "ck_strict_end_osd"):
            self.ck_strict_end_osd.setChecked(bool(s.strict_end_osd))
        self._sync_encoder_combo_text()
        self._profile_encoder = self._resolved_encoder_key()
        self._load_encoder_profile(self._profile_encoder)
        self._sync_encoder_controls()

    def _on_runtime_concurrency_changed(self, _value: int = 0) -> None:
        """立即修改自定义准入路数，已运行的进程继续收尾。"""
        if (getattr(self, "_syncing_runtime_controls", False)
                or getattr(self, "_applying_settings_controls", False)
                or self.settings.performance_mode != "custom"):
            return
        old_seg = self.settings.concurrency
        old_scan = self.settings.scan_concurrency
        old_merge_scan = self.settings.merge_scan_concurrency
        old_merge = self.settings.merge_concurrency
        seg_target = self._memory_limited_workers(self.sp_conc.value())
        scan_target = self._memory_limited_workers(self.sp_scan_conc.value())
        merge_scan = self._memory_limited_workers(self.sp_merge_scan.value())
        merge_target = self._memory_limited_workers(self.sp_merge_conc.value())
        self.settings.concurrency = seg_target
        self.settings.scan_concurrency = scan_target
        self.settings.merge_scan_concurrency = merge_scan
        self.settings.merge_concurrency = merge_target

        if self.worker is not None and seg_target != old_seg:
            self.worker.set_runtime_concurrency(seg_target)

        GATE.set_adaptive_limits(None, scan_target)
        if seg_target != old_seg or scan_target != old_scan:
            self._sync_resource_budget()
        if scan_target != old_scan:
            self._rescan_limit = scan_target
            self._scan_pool.setMaxThreadCount(scan_target)
            self._clock_pool.setMaxThreadCount(scan_target)
            if self._rescan_queue:
                self._pump_rescan()
            elif self._rescan_inflight:
                self._refresh_scan_buttons()

        if (self._merge_active or self._merge_queue) and (
                merge_target != old_merge or merge_scan != old_merge_scan):
            if self._merge_run_settings is not None:
                self._merge_run_settings = replace(
                    self._merge_run_settings,
                    merge_concurrency=merge_target,
                    merge_scan_concurrency=merge_scan)
            for work in self._set_work:
                if isinstance(work, _SetMerge):
                    work.settings = replace(
                        work.settings,
                        merge_concurrency=merge_target,
                        merge_scan_concurrency=merge_scan)
            if merge_target != old_merge:
                self._merge_dispatch_cap = merge_target
                self._merge_ramp_generation += 1
                self._run_next_merge()

        self.log(
            "info",
            f"自定义并发更新：分段输出 {seg_target} 路，扫描 {scan_target} 路，"
            f"合并扫描 {merge_scan} 路，合并 {merge_target} 路")

    def _set_performance_mode(self, mode: str) -> None:
        if mode not in ("auto", "custom", "redetect"):
            return
        if self._performance_detecting:
            if mode == "redetect":
                self.status_label.setText("正在检测，请等待当前测速完成")
                return
            self._performance_cancel.set()
        if mode == "custom" and self.settings.performance_mode == "custom":
            self._sync_performance_button()
            return
        if mode in ("auto", "redetect"):
            if self.settings.performance_mode != "auto":
                self._capture_custom_settings()
            if mode == "redetect":
                self._run_auto_detection(force=True)
                return
            self._save_encoder_profile(self._profile_encoder)
            self._apply_auto_profile(self._detect_profile())
        else:
            self.settings.performance_mode = "custom"
            if self._custom_snapshot:
                for key, value in self._custom_snapshot.items():
                    setattr(self.settings, key, value)
            self._set_detail_readonly(False)
            self._sync_detail_widgets()
            self._sync_performance_button()
            self._low_spec = resolve_low_spec(
                "custom", disk_paths=self._performance_disk_paths())
            self.vplayer.set_quality(self.settings.preview_quality)
            self.log(
                "info",
                f"性能模式：自定义（分段输出 {self.sp_conc.value()} 路，"
                f"扫描 {self.sp_scan_conc.value()} 路，"
                f"合并扫描 {self.sp_merge_scan.value()} 路，"
                f"合并 {self.sp_merge_conc.value()} 路）")
        self._publish_performance()

    def _publish_performance(self):
        """只更新性能字段，保留各套独立的抽帧和输出设置。"""
        from copy import deepcopy
        s = self.settings
        changes = {key: deepcopy(getattr(s, key)) for key in (
            "performance_mode", "hardware_encoder", "preset", "crf", "encoder_profiles",
            "gpu_sessions", "concurrency", "scan_concurrency", "auto_encoder_choice",
            "auto_encoder_signature", "encoder_trials", "merge_encoder",
            "merge_concurrency", "merge_scan_concurrency", "verify_after")}
        if self._merge_run_settings is not None:
            self._merge_run_settings = replace(self._merge_run_settings, **changes)
            self._merge_run_encoder = s.merge_encoder
        self._activate_phase(self._active_phase, log=False)
        changes["concurrency"] = s.concurrency
        if self.worker is not None:
            self.worker.queue_detail_settings(changes)
            self.worker.set_runtime_concurrency(self._memory_limited_workers(s.concurrency))
        if self._background_set_settings is not None:
            self._background_set_settings = replace(self._background_set_settings, **changes)
        for work in self._set_work:
            if isinstance(work, (_SetOutput, _SetMerge)):
                work.settings = replace(work.settings, **changes)
                if isinstance(work, _SetMerge):
                    work.merge_encoder = s.merge_encoder
            elif isinstance(work, _SetScan):
                work.scan_workers = self._configured_scan_workers()
        if self._set_work:
            self._save_set_queue()
        if self._merge_active or self._merge_queue:
            self._merge_dispatch_cap = self._merge_worker_target()
            self._merge_ramp_generation += 1
            self._run_next_merge()
        self._rescan_limit = self._configured_scan_workers()
        self._visual_settings_changed()
        if self._rescan_queue:
            self._pump_rescan()
        save_settings(s)
        self._sync_resource_budget()
        self._sync_performance_button()
        if self._task_is_running() or self._batch_run_active:
            self.status_label.setText("并发已调整，编码参数从下一条任务生效")

    def _performance_disk_paths(self) -> list[str]:
        paths = list(self.files)
        for widget_name in ("ed_out", "ed_frames_out", "ed_merge_root"):
            widget = getattr(self, widget_name, None)
            if widget is not None:
                paths.append(widget.text().strip())
        return [path for path in paths if path]

    def _refresh_performance_mode(self) -> None:
        """开跑前按实际素材/输出盘刷新自动档；自定义不受影响。"""
        if self.settings.performance_mode != "auto":
            return
        self._apply_auto_profile(self._detect_profile(run_benchmark=False), log=False)
        self._sync_resource_budget()

    def _refresh_phase_profile(self):
        encoder = (self._resolved_encoder_key()
                   if hasattr(self, "cmb_encoder") else
                   (self.settings.hardware_encoder or "cpu"))
        source_paths = self._active_paths or self.files
        if self._active_phase == "scan" and self._active_set_scan is not None:
            source_paths = self._active_set_scan.files
        self._phase_profile = detect_phase_profile(
            encoder=encoder, gpu_sessions=self.settings.gpu_sessions or 0,
            io_bound=self.settings.precision_mode == "copy",
            source_paths=source_paths,
            output_paths=self._performance_disk_paths())
        if self.settings.performance_mode == "auto":
            self._phase_profile = tuned_phase(self._phase_profile, self.settings)
        return self._phase_profile

    def _configured_scan_workers(self) -> int:
        if self._active_phase == "scan" and self._active_set_scan and self._active_set_scan.fine_path:
            return 1
        if self.settings.performance_mode == "custom":
            value = (self.sp_scan_conc.value()
                     if hasattr(self, "sp_scan_conc")
                     else self.settings.scan_concurrency)
        else:
            value = (self._phase_profile.scan_workers if self._active_phase == "scan"
                     else self.settings.scan_concurrency or self._phase_profile.scan_workers)
        return self._memory_limited_workers(
            max(1, min(RESCAN_LIMIT, int(value or 1))))

    def _activate_phase(self, stage: str, *, log: bool = True) -> None:
        """切换扫描、合并、分段或空闲阶段的实际资源策略。"""
        self._active_phase = stage
        if stage in self._phase_progress_at:
            self._phase_progress_at[stage] = time.monotonic()
            self._phase_watchdog_warn_at.pop(stage, None)
        profile = self._refresh_phase_profile()
        scan_workers = self._configured_scan_workers()
        self._scan_pool.setMaxThreadCount(scan_workers)
        self._clock_pool.setMaxThreadCount(scan_workers)
        if stage == "merge":
            merge_limit = self._merge_worker_target(profile)
            profile = replace(profile, merge_workers=merge_limit)
            self._phase_profile = profile
            self._maintenance_pool.setMaxThreadCount(merge_limit)
            heavy = merge_limit
            # 合并也要应用本批次的硬件编码会话数，避免沿用启动默认值或上次扫描的额度。
            run_settings = self._merge_run_settings or self.settings
            GATE.set_gpu_sessions(run_settings.gpu_sessions or (
                1 if selected_encoder(run_settings) in ("h264_qsv", "h264_mf") else 2))
            GATE.set_probe_cap(profile.merge_probe_workers)
        elif stage == "segment":
            self._maintenance_pool.setMaxThreadCount(1)
            heavy = profile.segment_workers
            GATE.set_probe_cap(1)
        elif stage == "scan":
            self._maintenance_pool.setMaxThreadCount(1)
            heavy = scan_workers
            GATE.set_probe_cap(1)
        else:
            self._maintenance_pool.setMaxThreadCount(max(1, profile.merge_workers))
            heavy = max(profile.merge_workers, profile.segment_workers,
                        profile.scan_workers)
            GATE.set_probe_cap(min(2, profile.merge_probe_workers))
        GATE.set_job_limit(heavy)
        self._adaptive_limits = AdaptiveConcurrency(
            max(1, profile.segment_workers), scan_workers)
        output_active = stage == "segment"
        GATE.set_adaptive_limits(
            max(1, profile.segment_workers)
            if output_active and self.settings.performance_mode == "auto" else None,
            scan_workers if stage == "scan" else None)
        if self.settings.performance_mode == "auto" and stage == "segment":
            self.settings.concurrency = profile.segment_workers
            self.sp_conc.setValue(profile.segment_workers)
        if log and stage != "idle":
            names = {"scan": "扫描", "segment": "分段抽帧", "merge": "合并"}
            limit = scan_workers if stage == "scan" else heavy
            self.log("info", f"{names.get(stage, stage)}阶段 · 并发上限 {limit} 路")
        self._sync_resource_budget()
        QTimer.singleShot(0, self._refresh_adaptive_limits)

    def _refresh_adaptive_limits(self) -> None:
        """只调整正在执行的类别，空闲和合并时不统计扫描额度。"""
        if self.settings.performance_mode == "custom" or self._active_phase not in ("scan", "segment"):
            return
        output_active = self._active_phase == "segment"
        if (output_active and self.worker is None) or (not output_active and not self._scan_busy()):
            return
        previous = self._adaptive_limits.heavy if output_active else self._adaptive_limits.scan
        cpu = self._system_cpu_sampler.sample()
        available = available_memory_gb()
        base_heavy = max(1, int(self._phase_profile.segment_workers))
        base_scan = self._configured_scan_workers()
        sample = getattr(self.worker, "sample_throughput", None)
        rate = sample() if output_active and callable(sample) else None
        if not isinstance(rate, (float, int)):
            rate = None
        target = self._adaptive_limits.update(
            base_heavy=base_heavy, base_scan=base_scan,
            cpu_percent=cpu, available_gb=available,
            output_active=output_active,
            allow_scan_boost=(not output_active and self._phase_profile.io_cap >= 3
                              and not (self._active_set_scan and self._active_set_scan.fine_path)),
            throughput=rate)
        if output_active:
            GATE.set_adaptive_limits(target.heavy, None)
        else:
            scan_limit = max(1, min(RESCAN_LIMIT, target.scan))
            GATE.set_adaptive_limits(None, scan_limit)
            GATE.set_job_limit(scan_limit)
            self._scan_pool.setMaxThreadCount(scan_limit)
            self._clock_pool.setMaxThreadCount(scan_limit)
        if not output_active and (self._rescan_inflight or self._rescan_queue):
            self._rescan_limit = scan_limit
            self._pump_rescan()
            self._refresh_scan_cells()
            self._refresh_scan_buttons()
        current = target.heavy if output_active else target.scan
        if current != previous:
            reason = target.reason or "资源恢复"
            self.log(
                "info",
                f"浮动并发：{'分段/抽帧' if output_active else '原视频扫描'}上限 {current} 路"
                f"（CPU {target.cpu_percent:.0f}%，可用内存 {target.available_gb:.1f}GB，"
                f"{reason}）")
            self._sync_resource_budget()

    def _phase_watchdog(self) -> None:
        """阶段状态已空但队列泵未继续时，自动释放并启动下一项。"""
        phase = self._active_phase
        if phase == "scan" and self._scan_pause.is_set():
            return
        if phase == "segment":
            busy = (self.worker is not None or bool(self._pending_job_rows)
                    or self._batch_run_active)
        elif phase == "scan":
            busy = bool(self._active_set_scan or self._rescan_inflight
                        or self._rescan_queue)
        elif phase == "merge":
            busy = bool(self._merge_active or self._merge_queue
                        or self._current_merge_set_work())
        else:
            self._phase_watchdog_empty_since = 0.0
            return
        now = time.monotonic()
        if busy:
            self._phase_watchdog_empty_since = 0.0
            last = self._phase_progress_at.get(phase, 0.0)
            if not last:
                self._phase_progress_at[phase] = now
                return
            idle = now - last
            # 分段/合并里包含全片时钟扫描、端点预规划、OSD 验收等静默长阶段：
            # 这些阶段不产生 UI 进度信号，但 ffmpeg 仍在正常输出。单进程卡死由
            # ffmpeg_bin.supervise 按 -progress 心跳判定并自动重试，阶段看门狗
            # 只做兜底，不能用「30 秒没日志」就把正常任务整批取消。
            try:
                from ..proc_guard import live_pids
                ffmpeg_alive = bool(live_pids())
            except Exception:  # noqa: BLE001
                ffmpeg_alive = False
            if ffmpeg_alive:
                self._phase_progress_at[phase] = now
                return
            if idle > 180.0:
                self._phase_progress_at[phase] = now
                self.log(
                    "warn",
                    f"{phase} 阶段连续 {int(idle)} 秒无进度且无媒体进程，看门狗处理疑似卡死")
                if phase == "segment" and self.worker is not None:
                    self.worker.cancel()
                elif phase == "merge":
                    for runner in list(self._merge_active.values()):
                        runner.cancel()
                return
            if idle > 60.0 and now - self._phase_watchdog_warn_at.get(phase, 0.0) > 60.0:
                self._phase_watchdog_warn_at[phase] = now
                self.log(
                    "warn",
                    f"{phase} 阶段连续 {int(idle)} 秒无进度，继续等待媒体进程")
            return
        if not self._phase_watchdog_empty_since:
            self._phase_watchdog_empty_since = now
            return
        if now - self._phase_watchdog_empty_since < 2.0:
            return
        self._phase_watchdog_empty_since = 0.0
        self.log("warn", f"{phase} 阶段状态已结束但未释放，看门狗自动继续下一项")
        self._activate_phase("idle", log=False)
        self._refresh_scan_buttons()
        self._refresh_merge_start_button()
        self._sync_job_buttons()
        QTimer.singleShot(40, self._continue_work_queue)

    def collect_settings(self) -> Settings:
        s = self.settings
        self._save_encoder_profile(getattr(self, "_profile_encoder", "cpu"))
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
        s.combined_frames_from_segment = self.ck_combined_frames_segment.isChecked()
        s.quality_pct = self.sp_quality.value()
        s.image_format = self.cmb_format.currentData() or "jpg"
        s.dense_threshold = self.sp_dense.value()
        s.frame_retries = self.sp_retries.value()
        s.scale_long = self.cmb_scale.currentData()
        s.output_root = self.ed_out.text().strip()
        s.last_output_dir = self.ed_merge_root.text().strip()
        s.frames_output_root = self.ed_frames_out.text().strip()
        s.container_mode = self.cmb_container.currentData()
        s.concurrency = self._memory_limited_workers(self.sp_conc.value())
        s.scan_concurrency = self.sp_scan_conc.value()
        s.merge_scan_concurrency = self.sp_merge_scan.value()
        s.merge_concurrency = self.sp_merge_conc.value()
        s.gpu_sessions = self.sp_gpu.value()
        cpu_profile = encoder_profile(s, "cpu")
        s.crf = int(cpu_profile.get("quality", 18))
        s.preset = str(cpu_profile.get("preset") or "medium")
        s.hardware_encoder = self.cmb_encoder.currentData() or "cpu"
        s.merge_encoder = self.cmb_merge_encoder.currentData() or "cpu"
        s.auto_scan_after_merge = self.ck_merge_auto_scan.isChecked()
        s.base_wallclock = self.ed_wallclock.text().strip()
        s.verify_after = self.ck_verify.isChecked()
        s.strict_end_osd = self.ck_strict_end_osd.isChecked()
        s.keep_pts = self.ck_keep_pts.isChecked()
        s.land_frames = self.ck_land.isChecked()
        s.scan_jumps = self.ck_scan.isChecked()
        s.preview_quality = self.vplayer.quality_height()
        s.window_w, s.window_h = self.width(), self.height()
        s.ui_split = self._splitter_state()
        return s

    def _sync_encoder_combo_text(self) -> None:
        index = self.cmb_encoder.findData("auto")
        if index < 0:
            return
        selected = self.settings.auto_encoder_choice
        names = {
            "cpu": "CPU",
            "h264_nvenc": "NVENC",
            "h264_qsv": "QSV",
            "h264_amf": "AMF",
            "h264_mf": "Windows MFT",
        }
        text = "硬件自动"
        if selected:
            text += f"（本机：{names.get(selected, selected)}）"
        self.cmb_encoder.setItemText(index, text)

    def _resolved_encoder_key(self) -> str:
        selected = self.cmb_encoder.currentData() or "cpu"
        if selected == "auto":
            selected = self.settings.auto_encoder_choice or "cpu"
        return selected if selected in _ENCODER_UI else "cpu"

    def _save_encoder_profile(self, encoder: str) -> None:
        if not encoder or encoder not in _ENCODER_UI or not hasattr(self, "sp_crf"):
            return
        profile = encoder_profile(self.settings, encoder)
        profile["quality"] = int(self.sp_crf.value())
        if self.cmb_preset.isEnabled() and self.cmb_preset.count():
            profile["preset"] = self.cmb_preset.currentData() or self.cmb_preset.currentText()
        self.settings.encoder_profiles = {**self.settings.encoder_profiles, encoder: profile}
        if encoder == "cpu":
            self.settings.crf = int(profile["quality"])
            self.settings.preset = str(profile.get("preset") or "medium")

    def _load_encoder_profile(self, encoder: str) -> None:
        profile = encoder_profile(self.settings, encoder)
        spec = _ENCODER_UI.get(encoder, _ENCODER_UI["cpu"])
        self.sp_crf.blockSignals(True)
        self.sp_crf.setRange(int(spec["quality_min"]), int(spec["quality_max"]))
        self.sp_crf.setValue(max(int(spec["quality_min"]),
                                 min(int(spec["quality_max"]),
                                     int(profile.get("quality", 0)))))
        self.sp_crf.blockSignals(False)
        self.cmb_preset.blockSignals(True)
        self.cmb_preset.clear()
        for preset in spec["presets"]:
            self.cmb_preset.addItem(str(preset), str(preset))
        wanted = str(profile.get("preset") or "")
        index = self.cmb_preset.findData(wanted)
        if index < 0 and wanted:
            self.cmb_preset.addItem(wanted, wanted)
            index = self.cmb_preset.count() - 1
        if index >= 0:
            self.cmb_preset.setCurrentIndex(index)
        self.cmb_preset.setEnabled(bool(self.cmb_preset.count()))
        self.cmb_preset.blockSignals(False)

    def _sync_encoder_controls(self) -> None:
        encoder = self._resolved_encoder_key()
        spec = _ENCODER_UI.get(encoder, _ENCODER_UI["cpu"])
        self.lbl_encode_quality.setText(str(spec["quality_label"]))
        self.sp_crf.setToolTip(str(spec["hint"]))
        show_gpu = bool(spec["gpu"]) or (
            (self.cmb_encoder.currentData() or "cpu") == "auto"
            and not self.settings.auto_encoder_choice)
        self.lbl_gpu.setVisible(show_gpu)
        self.sp_gpu.setVisible(show_gpu)
        self.lbl_preset.setVisible(bool(spec["presets"]))
        self.cmb_preset.setVisible(bool(spec["presets"]))

    def _encoder_summary(self, encoder: str) -> str:
        key = encoder if encoder in _ENCODER_UI else "cpu"
        profile = encoder_profile(self.settings, key)
        spec = _ENCODER_UI[key]
        text = f"{spec['quality_label']} {profile.get('quality')}"
        preset = str(profile.get("preset") or "")
        return text + (f" / {preset}" if preset and spec["presets"] else "")

    def _on_encoder_changed(self, _index: int) -> None:
        previous = getattr(self, "_profile_encoder", "")
        if previous:
            self._save_encoder_profile(previous)
        encoder = self._resolved_encoder_key()
        self._profile_encoder = encoder
        self._load_encoder_profile(encoder)
        self._sync_encoder_controls()
        self.settings.hardware_encoder = self.cmb_encoder.currentData() or "cpu"
        self._sync_resource_budget()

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

    @staticmethod
    def _input_videos(folder: str) -> list[str]:
        extensions = {".mp4", ".mov", ".mkv", ".avi", ".ts", ".m2ts", ".mts", ".dav", ".flv", ".wmv"}
        with os.scandir(folder) as entries:
            return sorted(entry.path for entry in entries
                          if os.path.splitext(entry.name)[1].lower() in extensions and entry.is_file())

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
            for col in (1, 2, 3):
                cell = QTableWidgetItem("—")
                if col in (1, 2):
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(row, col, cell)
            self.table.item(row, 3).setText("时钟 --｜码流 --")
            self.files.append(p)
            self.rows[p] = row
            added += 1
            self._start_probe(p)
        if added:
            self._refresh_source_set_header()
            self._refresh_master_combo()
            self._refresh_scan_cells()
            self.log("info", f"已加入 {added} 个文件")
            if self.table.currentRow() < 0:
                self.table.selectRow(0)

    def _start_probe(self, path: str) -> None:
        visible = self.cur_path or (self.files[0] if self.files else "")
        task = _ProbeTask(path, want_keys=True, for_preview=path == visible)
        task.signals.done.connect(self._on_probe_done)
        task.signals.error.connect(self._on_probe_error)
        self._probe_pool.start(task)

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
            display = float(getattr(self, "_open_display", start))
            self.vplayer.open(path, info.fps_float, info.rotation, start=start,
                              src_height=info.height)
            self._hint_quality(path, info)
            self.timeline.set_media(info.duration, keys, keep_position=keep)
            self._sync_tracks()
            if keep:
                self.timeline.set_playhead(display, follow=False)
            self.replan()
            self._apply_saved_set_view()
            self._load_defects(path)
            if self.clock_mode() and self.cur_clock is None:
                self._load_clock(path)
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
        self._refresh_source_set_header()

    def clear_queue(self) -> None:
        if not allow_run("clear_queue"):
            return
        self.table.setRowCount(0)
        self.files.clear()
        self.rows.clear()
        self.cache.clear()
        self.cur_path = ""
        self._pending_set_view = None
        self.cur_info = None
        self.cur_keys = []
        self.cur_segments = []
        self._track_data.clear()
        self._forced_scans.clear()
        self._track_pending.clear()
        self._clock_single_inflight.clear()
        self._full_clock_inflight.clear()
        self._clock_errors_by_path.clear()
        self._job_geometry.clear()
        self.clear_marks()
        self.timeline.set_media(0, [])
        self.timeline.set_tracks([])
        self.timeline.set_segments([])
        self._seg_owner = []
        self.lbl_jumps.setText("时钟 --")
        self.lbl_defects.setText("码流 --")
        self._refresh_review_count()
        self._refresh_scan_buttons()
        self.vplayer.stop()
        self._refresh_master_combo()
        self._refresh_source_set_header()

    def _clear_switch_caches(self) -> None:
        """切换套时清空可再生成的缓存：内存表、时钟锚点、媒体探测和预览代理。"""
        self.cache.clear()
        self._track_data.clear()
        self._defect_cache.clear()
        self._logged_jumps.clear()
        self._logged_defects.clear()
        self._forced_scans.clear()
        self._job_geometry.clear()
        self._clock_errors_by_path.clear()
        try:
            clear_clock_cache()
        except Exception:  # noqa: BLE001
            pass
        try:
            clear_proxy_cache()
        except Exception:  # noqa: BLE001
            pass

    def _same_group(self, a: str, b: str) -> bool:
        """同目录同基底，或同一套合并成品中的镜头可一起切轨。"""
        if not a or not b:
            return False
        if os.path.dirname(os.path.abspath(a)) != os.path.dirname(os.path.abspath(b)):
            group = join_set_root(a)
            if not group or group != join_set_root(b):
                return False
        ba, ca = split_camera(a)
        bb, cb = split_camera(b)
        return bool(ca and cb and ba == bb)

    def _switch_start_for_path(self, path: str, keep: bool
                               ) -> tuple[float, float | None]:
        """同一组换轨时，把当前 OSD 时间映射成目标轨道的 PTS。"""
        display = self.timeline.playhead if keep else 0.0
        local_from_display = getattr(self, "_local_from_display", None)
        # 目标轨道还没切过去，换算必须按目标路径做，不能借用当前轨道的 PTS。
        start = (local_from_display(path, display)
                 if keep and local_from_display is not None else display)
        if not keep or self.cur_clock is None or not getattr(self.cur_clock, "ok", False):
            return start, None
        target_epoch = self.cur_clock.osd_epoch_at(start)
        base = getattr(self, "_timeline_base_epoch", None)
        target_data = self._track_data.get(path) or {}
        target_anchor = target_data.get("anchor")
        if target_anchor is None:
            target_anchor = load_cached_clock(path)
        if target_anchor is None or not getattr(target_anchor, "ok", False):
            return start, target_epoch
        start = (self._local_from_display(path, display) if base is not None
                 else target_anchor.pts_of_epoch(target_epoch))
        target_info = (self.cache.get(path) or {}).get("info")
        if target_info is not None:
            start = max(0.0, min(start, target_info.duration))
        return start, None

    def _anchor_for_path(self, path: str):
        if path == self.cur_path and self.cur_clock is not None:
            return self.cur_clock
        return (self._track_data.get(path) or {}).get("anchor")

    def _timeline_master_path(self, paths: list[str]) -> str:
        """主镜头 PTS 轴来源：显式主镜头优先，其次当前轨，最后自动主镜头。"""
        paths = list(paths or [])
        if not paths:
            return ""
        combo = getattr(self, "cmb_master", None)
        if combo is not None:
            master = str(combo.currentData() or "")
            if master in paths:
                return master
        if self.cur_path in paths:
            return self.cur_path
        return self._auto_master(paths)

    def _clock_standard_for(self, paths: list[str], master_path: str = ""):
        """返回主镜头时钟；横轴不跨轨回退，也不改用最慢轨。"""
        master_path = master_path or self._timeline_master_path(paths)
        master_anchor = self._anchor_for_path(master_path)
        if (master_anchor is not None and getattr(master_anchor, "ok", False)):
            return master_path, master_anchor
        return master_path, None

    def _timeline_metrics(self, paths: list[str] | None = None,
                          master_path: str = ""
                          ) -> tuple[float, float, str]:
        """主镜头物理轴：横坐标用主镜头真实 PTS，刻度显示主镜头内置时间。"""
        paths = list(paths or self._sibling_tracks(self.cur_path))
        standard_path, standard_anchor = self._clock_standard_for(
            paths, master_path)
        standard_info = (
            self.cur_info if standard_path == self.cur_path else
            (self.cache.get(standard_path) or {}).get("info"))
        standard_duration = (
            standard_info.duration if standard_info is not None else float(
                (self._track_data.get(standard_path) or {}).get("duration")
                or 0.0))
        if (standard_anchor is not None
                and getattr(standard_anchor, "ok", False)
                and standard_duration > 0):
            base = standard_anchor.osd_epoch_at(0.0)
            span = max(0.0, standard_duration)
        else:
            base = None
            span = max([(self.cache.get(p) or {}).get("info").duration
                        for p in paths
                        if (self.cache.get(p) or {}).get("info") is not None]
                       or [self.cur_info.duration if self.cur_info else 0.0])
        self._timeline_base_epoch = base
        self._timeline_clock = standard_anchor
        if span <= 1e-6 and self.cur_info is not None:
            span = float(self.cur_info.duration or 0.0)
        self._timeline_span = span
        return (base or 0.0), span, standard_path

    def _timeline_master(self, paths: list[str] | None = None
                         ) -> tuple[str, object | None, object | None]:
        """返回主镜头路径、锚点和媒体信息，供选区和三轨映射共用。"""
        paths = list(paths or self._sibling_tracks(self.cur_path))
        master_path, master_anchor = self._clock_standard_for(paths)
        master_info = (
            self.cur_info if master_path == self.cur_path else
            (self.cache.get(master_path) or {}).get("info"))
        return master_path, master_anchor, master_info

    def _display_from_local(self, path: str, seconds: float) -> float:
        """本轨 PTS → 主镜头 PTS 轴；主镜头自身不经过任何反向换算。

        结果带缓存：同一套素材下轨道会反复整理（点击轨道、重排任务），
        事件的换算点固定，缓存后重复整理不再逐条重算。
        """

        def signature(anchor) -> tuple:
            # jumps 只整体赋值，但对象字段可能被原地修改，所以身份和内容一起比对。
            if anchor is None:
                return None
            return (id(anchor), id(anchor.jumps), len(anchor.jumps),
                    anchor.offset, bool(anchor.ok))

        master_path, master_anchor, master_info = self._timeline_master()
        value = float(seconds)
        if (master_anchor is None or not getattr(master_anchor, "ok", False)
                or self._timeline_base_epoch is None):
            return max(0.0, value)
        is_master = (not master_path
                     or os.path.normcase(path) == os.path.normcase(master_path))
        anchor = None if is_master else self._anchor_for_path(path)
        local_sig = signature(anchor)
        duration = float(master_info.duration) if master_info is not None else None
        head = (signature(master_anchor), self._timeline_base_epoch,
                duration, self.cur_path)
        memo = self.__dict__.get("_display_memo")
        if memo is None or memo[0] != head:
            memo = (head, {})
            self.__dict__["_display_memo"] = memo
        key = (path, value)
        hit = memo[1].get(key)
        if hit is not None and hit[0] == local_sig:
            return hit[1]
        if not is_master:
            if anchor is None or not getattr(anchor, "ok", False):
                pass
            else:
                epoch = anchor.osd_epoch_at(value)
                near = getattr(master_anchor, "pts_near_epoch", None)
                value = float(near(epoch, value, master_info.duration)
                              if callable(near) and master_info is not None
                              else master_anchor.pts_of_epoch(epoch))
        if master_info is not None:
            value = min(max(0.0, value), float(master_info.duration or value))
        memo[1][key] = (local_sig, value)
        return value

    def _local_from_display(self, path: str, seconds: float) -> float:
        """主镜头 PTS 轴 → 本轨 PTS；主镜头停点直接使用轴位置。"""
        master_path, master_anchor, master_info = self._timeline_master()
        value = max(0.0, float(seconds))
        if master_info is not None:
            value = min(value, float(master_info.duration or value))
        info = (self.cur_info if path == self.cur_path else
                (self.cache.get(path) or {}).get("info"))
        if (master_anchor is not None and getattr(master_anchor, "ok", False)
                and self._timeline_base_epoch is not None
                and master_path
                and os.path.normcase(path) != os.path.normcase(master_path)):
            anchor = self._anchor_for_path(path)
            if anchor is not None and getattr(anchor, "ok", False):
                target_epoch = master_anchor.osd_epoch_at(value)
                near = getattr(anchor, "pts_near_epoch", None)
                value = float(near(target_epoch, value, info.duration)
                              if callable(near) and info is not None
                              else anchor.pts_of_epoch(target_epoch))
        if info is not None:
            value = min(max(0.0, value), info.duration)
        return max(0.0, float(value))

    def _display_event(self, path: str, event: dict,
                       span_key: str = "") -> dict:
        """复制事件并把本轨 PTS 换到主镜头 PTS 轴，原扫描缓存保持本轨口径。"""
        out = dict(event)
        try:
            pts = float(out.get("pts") or 0.0)
        except (TypeError, ValueError):
            return out
        display = self._display_from_local(path, pts)
        out["pts"] = display
        if span_key:
            try:
                amount = max(0.0, float(out.get(span_key) or 0.0))
            except (TypeError, ValueError):
                amount = 0.0
            if amount:
                out[span_key] = max(
                    0.0, self._display_from_local(path, pts + amount) - display)
        return out

    def _display_segments(self, segments: list) -> list:
        """规划段仍用本轨 PTS 给 worker；时间轴只拿主镜头 PTS 轴副本。"""
        out = []
        for seg in segments or []:
            start = self._display_from_local(self.cur_path, seg.start)
            end = self._display_from_local(self.cur_path, seg.end)
            out.append(replace(seg, start=start, end=end))
        return out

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
        self._reset_preview_quality()
        self._reserve_preview()
        self._pending_set_view = None
        # 同组换镜头（点轨道/点队列）：接着看当前这一刻，别退回片头；
        # 换到另一组素材才从片头开始。
        keep = self._same_group(self.cur_path, path)
        display = self.timeline.playhead if keep else 0.0
        start, pending_epoch = self._switch_start_for_path(path, keep)
        # 目标轨道扫描还没好：先按视频秒数打开，扫描完成后再校正到同一 OSD 时刻。
        self._clock_switch_target = pending_epoch
        self._open_start = start
        self._open_display = display
        self._keep_position = keep
        self.cur_path = path
        self.cur_clock = None
        self.timeline.set_clock(None)          # 换片子先把徽标里的内置时间撤掉
        self.vplayer.set_clock(None)
        self._refresh_scan_buttons()
        self.lbl_jumps.setText("时钟 0%")
        self.lbl_defects.setText("码流 0%")
        if not getattr(self, "_anomaly_preview_switch", False):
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
            self._sync_tracks()          # 先把四条轨道换到这一组，再补检测结果
            if keep:
                self.timeline.set_playhead(display, follow=False)
            self.replan()
            self._load_defects(path)
            if self.clock_mode():
                self._load_clock(path)
        else:
            self.cur_info = None
            self.cur_keys = []
            self.timeline.set_media(0, [], keep_position=keep)
            self._sync_tracks()
            self._sibling_hint(path)
            self.vplayer.fallback.image_label.setText("正在探测…")
            self.vplayer.show_probe_pending()
            self._start_probe(path)

    def _on_input_item_clicked(self, item) -> None:
        """鼠标点输入栏任一路时，预览与主镜头一起切换。"""
        if item is None:
            return
        first = self.table.item(item.row(), 0)
        if first is None:
            return
        path = first.data(Qt.ItemDataRole.UserRole)
        self._set_master_path(str(path or ""))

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
        masters = menu.addMenu("主镜头（新建任务）")
        for index in range(self.cmb_master.count()):
            label = self.cmb_master.itemText(index) if index else "自动（跟随预览）"
            action = masters.addAction(label)
            action.setCheckable(True)
            action.setChecked(index == self.cmb_master.currentIndex())
            action.triggered.connect(lambda _, i=index: self.cmb_master.setCurrentIndex(i))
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
        base, cam = split_camera(path)
        if not cam:
            return [path]
        found = []
        for p in self.files:
            if not self._same_group(path, p):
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
        mapping = data.get("selection_map")
        if mapping is not None and not mapping.get("ok"):
            sub = (sub + " · 选区映射待调整") if sub else "选区映射待调整"
            return sub, "warn"
        if path in self._track_pending:
            return sub, "loading"
        if data.get("done"):
            return sub, "ok"
        return sub, ""

    def _job_geometries_for(self, path: str, auto_master: str
                            ) -> list[tuple[str, int, tuple]]:
        """返回某轨道上由自己主镜头产生的任务段；预览切轨不参与计算。"""
        anchor = self._anchor_for_path(path)
        info = (self.cur_info if path == self.cur_path else
                (self.cache.get(path) or {}).get("info"))
        if anchor is None or info is None:
            return []
        out: list[tuple[str, int, tuple]] = []
        for owner, job in enumerate(self._jobs):
            job_master = job.get("master") or auto_master
            if not job_master or os.path.normcase(os.path.abspath(job_master)) != \
                    os.path.normcase(os.path.abspath(path)):
                continue
            segs = self._job_geometry.segments(
                path, anchor, info, job.get("ranges") or "", job)
            if segs:
                out.append((
                    f"{self._job_no(job, owner + 1):02d}", owner, segs))
        return out

    def _sync_tracks(self) -> None:
        """把当前镜头所在的一组镜头整理成轨道表，交给时间轴并排显示。"""
        if not self.cur_path:
            self.timeline.set_tracks([])
            return
        paths = self._sibling_tracks(self.cur_path)
        segs = list(self.cur_segments or [])
        # 横轴与「主」标记共用当前主镜头，已有任务段按各自保存的主镜头绘制。
        master = self._timeline_master_path(paths)
        auto_master = self._auto_master(paths)
        axis_epoch, axis_duration, _standard = self._timeline_metrics(
            paths, master_path=master)
        display_segs = self._display_segments(segs)
        tracks = []
        # 轨道只显示「异常扫描设置」里勾选的检测项；勾选即显示，不论记录是哪次扫描留下的。
        shown_checks = set(self._visual_options.checks)
        for p in paths:
            t = TimelineTrack(key=p, label=camera_tag(p), duration=axis_duration)
            data = self._track_data.setdefault(p, {})
            t.jumps = [] if "clock" not in shown_checks else [
                self._display_event(p, ev)
                for ev in (data.get("jumps") or [])
                if isinstance(ev, dict) and f"clock:{float(ev.get('pts', 0)):.4f}"
                not in data.get("scan_ignored", [])]
            t.defects = [self._display_event(p, ev, "span")
                         for ev in (data.get("defects") or [])
                         if isinstance(ev, dict) and visual.event_key(ev) not in data.get("scan_ignored", [])
                         and visual.check_of(ev.get("kind", "drop")) in shown_checks]
            forward = {round(float(ev.get("pts", 0)), 4) for ev in t.jumps}
            for ev in visual.findings(data):
                if (ev["kind"] in visual.COLORS
                        and visual.check_of(ev["kind"]) in shown_checks):
                    shown = self._display_event(p, ev, "span")
                    if ev["kind"] != "clock" or round(shown["pts"], 4) not in forward:
                        t.defects.append(shown)
            if "join_gaps" not in data:
                data["join_gaps"] = read_join_gaps(p)
            t.clock_errors = []
            for ev in (data.get("join_gaps") or []) if "join" in shown_checks else []:
                if not isinstance(ev, dict):
                    continue
                item = dict(ev)
                try:
                    start = float(item.get("start") or 0.0)
                    end = max(start, float(item.get("end") or start))
                except (TypeError, ValueError):
                    continue
                d0 = self._display_from_local(p, start)
                d1 = self._display_from_local(p, end)
                item["start"], item["end"] = d0, max(d0, d1)
                t.clock_errors.append(item)
            # 每条任务只落在自己的主镜头轨道，并使用该主镜头自己的几何缓存。
            t.master = p == master
            if self._jobs:
                owner_positions: dict[int, deque[int]] = {}
                for global_i, owner in enumerate(self._seg_owner):
                    owner_positions.setdefault(owner, deque()).append(global_i)
                drawn = []
                for badge, owner, local_segs in self._job_geometries_for(
                        p, auto_master):
                    for seg in local_segs:
                        start = self._display_from_local(p, seg.start)
                        end = self._display_from_local(p, seg.end)
                        drawn.append((replace(seg, start=start, end=end),
                                      badge, owner))
                drawn.sort(key=lambda item: item[0].start)
                t.segments = []
                t.badges = []
                t.segment_indices = []
                for seg, badge, owner in drawn:
                    candidates = owner_positions.get(owner)
                    global_i = candidates.popleft() if candidates else -1
                    t.segments.append(seg)
                    t.badges.append(badge)
                    t.segment_indices.append(global_i)
                if not drawn:
                    all_badges = self._task_badges_for(
                        p, len(segs), auto_master)
                    owned = [i for i, badge in enumerate(all_badges) if badge]
                    t.segment_indices = owned
                    t.segments = [display_segs[i] for i in owned]
                    t.badges = [all_badges[i] for i in owned]
            else:
                owned = (list(range(len(display_segs)))
                         if os.path.normcase(os.path.abspath(p))
                         == os.path.normcase(os.path.abspath(self.cur_path))
                         else [])
                t.segment_indices = owned
                t.segments = [display_segs[i] for i in owned]
                t.badges = [""] * len(owned)
            t.sub, t.state = self._track_state(p)
            tracks.append(t)
        if self._jobs and not any(t.segments for t in tracks):
            keys = [master, self.cur_path, paths[0] if paths else ""]
            fallback = next(
                (t for key in keys if key
                 for t in tracks
                 if os.path.normcase(os.path.abspath(t.key))
                 == os.path.normcase(os.path.abspath(key))),
                tracks[0] if tracks else None)
            if fallback is not None:
                fallback.segment_indices = list(range(len(display_segs)))
                fallback.segments = list(display_segs)
                fallback.badges = self._task_badges_for(
                    fallback.key, len(display_segs), auto_master)
        self.timeline.set_axis_duration(axis_duration)
        self.timeline.set_tracks(tracks)
        self.timeline.set_active_key(self.cur_path)
        master_clock = self._anchor_for_path(master)
        clock = (master_clock if (master_clock is not None
                                  and getattr(master_clock, "ok", False)) else None)
        self.timeline.set_clock(clock, axis_epoch=self._timeline_base_epoch)
        refresh_cells = getattr(self, "_refresh_scan_cells", None)
        if callable(refresh_cells):
            refresh_cells()

    def _on_master_changed(self, _index: int = -1) -> None:
        """主镜头下拉只更新当前时间轴，已有任务的设置由任务表管理。"""
        if self.cur_path:
            self.replan()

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

    def _task_badges_for(self, path: str, count: int,
                         auto_master: str = "") -> list[str]:
        """按每条任务自己的主镜头，把编号画到对应轨道。"""
        out: list[str] = []
        for i in range(count):
            owner = self._owner_of_segment(i)
            if 0 <= owner < len(self._jobs):
                job = self._jobs[owner]
                job_master = job.get("master") or auto_master
                if job_master and os.path.normcase(os.path.abspath(job_master)) == \
                        os.path.normcase(os.path.abspath(path)):
                    out.append(f"{self._job_no(job, owner + 1):02d}")
                else:
                    out.append("")
            else:
                out.append("")
        return out

    def _prefetch_siblings(self) -> None:
        """后台补读同组其他镜头（画面时间 + 跳变 + 丢帧），读完刷新轨道。"""
        if (self._active_set_scan is not None or self._current_set_work(_SetScan)
                or self._jobs_running_in_other_set is not None
                or (self._low_spec and self._background_job_running())):
            return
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
        if path not in self.rows:
            return
        data = dict(payload or {})
        stage = str(data.get("stage") or "full")
        if (path, "defects") in self._forced_scans:
            for key in ("defects", "integrity", "defect_error"):
                data.pop(key, None)
        if (path, "clock") in self._forced_scans:
            for key in ("anchor", "jumps", "sub", "clock_error"):
                data.pop(key, None)
        cur = self._track_data.setdefault(path, {})
        if stage == "fast":
            # 第一阶段只有丢帧结果：先让轨道亮出紫色，画面时间还在后台读
            for k in ("defects", "duration", "fps", "integrity"):
                if k in data:
                    cur[k] = data[k]
            self._sync_tracks()
            return
        if path not in self._rescan_inflight:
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
                pairs = job_clock_ranges(job)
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
        start = self._display_from_local(self.cur_path, seg.start)
        end = self._display_from_local(self.cur_path, seg.end)
        a = self._mark_text(start)
        b = self._mark_text(end)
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
        self._seek_job_segment(index)

    def _on_segment_delete(self, index: int) -> None:
        """Delete：把这一段所属的任务整条撤掉（带撤销，点「撤销」或 Ctrl+Z 回退）。"""
        owner = self._owner_of_segment(index)
        text = self._segment_text(index)
        if owner < 0 or owner >= len(self._jobs):
            self.lbl_mark.setText(f"{text} 找不到对应任务，未删除")
            return
        if not self._confirm_remove_jobs([owner], "删除轨道任务"):
            return
        job = self._jobs[owner]
        self._delete_job_rows([owner])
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
            self.seek_preview(self._display_from_local(self.cur_path, seg.start))
        elif chosen is act_zoom:
            seg = self.cur_segments[index]
            start = self._display_from_local(self.cur_path, seg.start)
            end = self._display_from_local(self.cur_path, seg.end)
            self.timeline.zoom_to(start, end)
            self.timeline.set_selected_segment(index)
            self.log("info", f"轨道放大到第 {index + 1} 段"
                             f"（{self._mark_text(start)} ~ {self._mark_text(end)}）；"
                             "双击时间轴空白处回到整片")
        elif chosen is act_marks:
            seg = self.cur_segments[index]
            self._snapshot()
            self.mark_in = self._display_from_local(self.cur_path, seg.start)
            self.mark_out = self._display_from_local(self.cur_path, seg.end)
            self.ed_mark_in.setText(self._mark_text(self.mark_in))
            self.ed_mark_out.setText(self._mark_text(self.mark_out))
            self._sync_marks()
            self.lbl_mark.setText(f"起止标记已改为{text}")
        elif act_job is not None and chosen is act_job:
            self._select_job(owner)

    def log_info_hint(self, text: str) -> None:
        """轨道给的轻提示：只写日志，不弹窗、不打断操作。"""
        self.log("info", text)

    def _on_track_clicked(self, path: str) -> None:
        """双击另一条轨道：切换预览，并像数字键一样联动主镜头。"""
        self._stop_frame_hold()
        row = self.rows.get(path)
        if row is None:
            return
        self.table.selectRow(row)
        changed = (
            not getattr(self, "_anomaly_preview_switch", False)
            and not getattr(self, "_suppress_master_sync", False)
            and self._set_master_path(path))
        self.log(
            "info",
            f"预览切到 {camera_tag(path)}"
            + ("；主镜头已同步" if changed
               else "；仅预览，主镜头保持不变"))

    def _preview_anomaly(self, path: str, start: float, *, lead: float = 0.25) -> None:
        target = max(0.0, start - lead)
        if path == self.cur_path:
            self.seek_preview(target, immediate=True)
            return
        if path not in self.rows or not self._same_group(self.cur_path, path):
            return
        self.timeline.set_playhead(target, follow=True)
        self._anomaly_preview_switch = True
        try:
            self._on_track_clicked(path)
        finally:
            self._anomaly_preview_switch = False
        self._sync_marks()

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
        if path in self._rescan_inflight or path in self._clock_single_inflight:
            # 这条正在后台扫（比如单扫后切走了）：别再起第二个任务，
            # 扫完会自己回填；切回来时先沿用现有结果
            self.lbl_jumps.setText(self._clock_progress_text)
            return
        if not force:
            self.cur_clock = None
        self._clock_progress_text = "时钟 0%"
        self.lbl_jumps.setText(self._clock_progress_text)
        # 切镜头只预读时间锚点。正式输出由工作线程校验扫描版本并按需重扫。
        full_scan = bool(force)
        task = _ClockTask(path, self.cur_info.duration if self.cur_info else 0.0,
                          force=force, scan=full_scan)
        task.signals.done.connect(self._on_clock_done)
        task.signals.error.connect(self._on_clock_error)
        task.signals.progress.connect(self._on_clock_progress)
        self._clock_single_inflight.add(path)
        if full_scan:
            self._full_clock_inflight.add(path)
        self._refresh_scan_buttons()
        self._scan_pool.start(task)

    # ------------------------------------------------------------ 批量重扫
    def _bind_visible_state(self, state: _TaskState) -> None:
        self._task_progress_values = state.progress
        self._task_results = state.results
        self._task_output_locations = state.locations
        self._task_issues = state.issues
        self._task_result_roots = state.roots

    def _visible_task_state(self) -> _TaskState:
        return _TaskState(self._task_progress_values, self._task_results,
                          self._task_output_locations, self._task_issues,
                          self._task_result_roots)

    def _remember_set_task_view(self, folder: str, files, jobs: list[dict],
                                state: _TaskState) -> None:
        keys = tuple(self._set_job_key(job, files) for job in jobs)
        folder_key = self._merge_set_key(folder)
        if not keys or len(set(keys)) != len(keys):
            self._set_task_views.pop(folder_key, None)
            return
        self._set_task_views[folder_key] = (
            keys, _TaskState(**{item.name: dict(getattr(state, item.name))
                                for item in fields(_TaskState)}))

    def _restore_set_task_view(self, folder: str) -> bool:
        cached = self._set_task_views.get(self._merge_set_key(folder))
        if cached is None:
            return False
        keys, state = cached
        rows = {self._set_job_key(job, self.files): row for row, job in enumerate(self._jobs)}
        if len(rows) != len(self._jobs) or rows.keys() != set(keys):
            return False
        shifted = {row: rows[key] for row, key in enumerate(keys)}
        self._bind_visible_state(_TaskState(**{
            item.name: {shifted[row]: value for row, value in getattr(state, item.name).items()
                        if row in shifted}
            for item in fields(_TaskState)
        }))
        return True

    @property
    def _execution_state(self) -> _TaskState:
        """后台信号只写执行套，界面核对只写可见套。"""
        if self._background_session is not None:
            self._sync_background_view_state()
            return self._background_state
        return self._visible_task_state()

    @property
    def _jobs_running_in_other_set(self) -> list[dict] | None:
        session = self._background_session
        return session.jobs if session is not None else None

    @_jobs_running_in_other_set.setter
    def _jobs_running_in_other_set(self, value: list[dict] | None) -> None:
        if value is None:
            self._background_session = None
            self._background_state = _TaskState()
            return
        if self._background_session is None:
            self._background_state = _TaskState()
            if value is self._jobs:
                # 切走时把正在执行的整组字典留给后台，避免界面刷新清空它们。
                self._background_state = self._execution_state
                self._bind_visible_state(_TaskState())
            self._background_session = SourceSetSession(
                files=list(self._processing_files), jobs=value,
                state_loaded=value is self._jobs)
        else:
            self._background_session.jobs = value

    @property
    def _active_paths(self) -> list[str]:
        session = self._background_session
        return list(session.files if session is not None else self._processing_files)

    @_active_paths.setter
    def _active_paths(self, value) -> None:
        files = list(value)
        if self._background_session is not None:
            self._background_session.files = files
        else:
            self._processing_files = files

    @property
    def _background_set_settings(self) -> Settings | None:
        session = self._background_session
        return session.settings if session is not None else None

    @_background_set_settings.setter
    def _background_set_settings(self, value: Settings | None) -> None:
        if self._background_session is not None:
            self._background_session.settings = value

    @property
    def _background_set_marks(self) -> dict:
        session = self._background_session
        return session.marks if session is not None else {}

    @_background_set_marks.setter
    def _background_set_marks(self, value: dict) -> None:
        if self._background_session is not None:
            self._background_session.marks = value

    @property
    def _background_set_context(self) -> dict:
        session = self._background_session
        return session.context if session is not None else {}

    @_background_set_context.setter
    def _background_set_context(self, value: dict) -> None:
        if self._background_session is not None:
            self._background_session.context = value

    def _viewing_set(self, work: _SetScan | _SetOutput | None) -> bool:
        return (work is not None and set(self.files) == set(work.files)
                and (not self._visible_set_folder or not work.folder
                     or self._merge_set_key(self._visible_set_folder) == self._merge_set_key(work.folder)))

    def _viewing_background_set(self) -> bool:
        return (self._jobs_running_in_other_set is not None
                and set(self.files) == set(self._active_paths)
                and (not self._visible_set_folder or not self._last_batch
                     or self._merge_set_key(self._visible_set_folder) == self._merge_set_key(self._last_batch)))

    def _sync_background_view_state(self) -> None:
        """正在看后台执行的那套时，让界面状态和执行状态共用同一份。

        后台执行期间信号只写后台状态；若界面仍持有另一份空状态，任务表会一直
        显示 0%，任务结束后又因读不到结果退化成「待核对」。
        """
        if (self._background_session is None
                or not self._viewing_background_set()
                or self._task_progress_values is self._background_state.progress):
            return
        self._bind_visible_state(self._background_state)

    def _current_set_work(self, kind):
        return next((work for work in self._set_work
                     if isinstance(work, kind) and self._viewing_set(work)), None)

    def _waiting_set_output(self) -> _SetOutput | None:
        return self._current_set_work(_SetOutput)

    def _scan_visible(self) -> bool:
        return self._active_set_scan is None or self._viewing_set(self._active_set_scan)

    def _prefer_other(self, current):
        kind = self._priority_kind()
        if kind is current:
            return False
        if kind is _SetOutput and (self._pending_job_rows or self.worker is not None
                                   or self._starting_job_row >= 0 or self._task_progress_active):
            return True
        return any(isinstance(work, kind) for work in self._set_work)

    def _service_priority_scan(self) -> bool:
        """所有在跑的分段小任务收尾后，再交接给优先扫描或合并。"""
        if getattr(self, "_closing", False):
            return False
        worker = self.worker
        hold = getattr(worker, "scan_priority_hold", None)
        busy = bool(self._scan_busy() or self._merge_active or self._merge_queue
                    or self._join_task is not None)
        priority = self._prefer_other(_SetOutput)
        if priority:
            self._discard_ahead()
        if hold is not None:
            if priority:
                if not hold.is_set():
                    self.log("info", f"{self._priority_label()} · 等待已开始的分段或抽帧收尾，暂停补位")
                hold.set()
            elif not busy:
                if hold.is_set():
                    self._activate_phase("segment", log=False)
                hold.clear()
        if (not priority or busy or self._repair_task is not None
                or self._audit_task is not None or self._starting_job_row >= 0):
            return False
        if worker is not None and (hold is None or not worker.scan_priority_waiting.is_set()):
            return False
        return self._start_next_set_work()

    def _begin_set_scan(self, work: _SetScan) -> None:
        self._scan_pause.clear()
        self._active_set_scan = work
        self._restart_scan_options = False
        self._activate_phase("scan")
        self._visual_settings_changed()
        scan_workers = self._configured_scan_workers()
        if self.settings.performance_mode == "custom" and work.scan_workers:
            scan_workers = self._memory_limited_workers(work.scan_workers)
        if work.fine_path:
            scan_workers = 1
        self._scan_pool.setMaxThreadCount(scan_workers)
        self._clock_pool.setMaxThreadCount(scan_workers)
        self._rescan_limit = scan_workers
        self.log(
            "info",
            f"原视频扫描：{os.path.basename(work.folder)} 并发上限 {scan_workers} 路")
        self._set_scan_updates.clear()
        title = "分段前精扫" if work.output_prerequisite else "开始扫描"
        self.log("info", f"{title}「{os.path.basename(work.folder)}」"
                         + ("（强制重扫）" if work.force else ""))
        if work.remaining:
            self._start_batch([], "both", limit=scan_workers, remaining=work.remaining)
        elif work.fine_path:
            self._start_batch([work.fine_path], "clock", force=True, limit=1)
        else:
            self._start_batch(list(work.files), "both", force=work.force, limit=scan_workers)
        self._refresh_scan_cells()
        self._refresh_source_set_header()
        self._checkpoint_running()

    def scan_selected_clock_fine(self) -> None:
        if not allow_run("scan_selected_clock_fine"):
            return
        if self.cur_path not in self.files:
            QMessageBox.information(self, "精扫跳时", "请先选中要精扫的镜头。")
            return
        self.scan_all_queue(fine_path=self.cur_path)

    def scan_all_queue(self, *, fine_path: str = "") -> None:
        """以点击时的素材套排队，切套后仍扫描原来的文件。"""
        if not allow_run("scan_all_queue"):
            return
        self._cancel_preview_proxy()
        if self._viewing_set(self._active_set_scan):
            return
        queued_scan = self._current_set_work(_SetScan)
        if queued_scan is not None:
            if fine_path:
                QMessageBox.information(self, "精扫跳时", "本套已有扫描排队，请等扫描完成。")
                return
            if not self._viewing_set(queued_scan):
                return
            # 已排队的扫描也由统一调度器选取，不因切回该套或重复点击插队。
            self._continue_work_queue()
            return
        if not self.files:
            QMessageBox.information(self, "提示", "队列里没有视频。")
            return
        self._refresh_performance_mode()
        self._sync_resource_budget()
        output = self.ed_out.text().strip() or output_root()
        try:
            folder = source_set_dir(output, self.files, create=True)
        except OSError as exc:
            self.log("warn", f"未能准备扫描快照目录：{exc}")
            folder = ""
        work = _SetScan(tuple(self.files), folder, dict(self.cache),
                        force=bool(QApplication.keyboardModifiers()
                                   & Qt.KeyboardModifier.ShiftModifier),
                        scan_workers=self._configured_scan_workers(), fine_path=fine_path)
        if (not self._task_is_running() and not self._pending_job_rows
                and self._starting_job_row < 0 and not self._task_progress_active
                and not self._set_work and not self._merge_queue):
            # 空闲时直接启动，先落盘再启动会让程序恰好退出时留下永久“排队 1”。
            self._scan_waiting = False
            self._begin_set_scan(work)
            return
        self._set_work.append(work)
        self._save_set_queue()
        self._refresh_source_set_header()
        self._scan_waiting = True
        if self._service_priority_scan():
            return
        self._refresh_scan_buttons()
        self._refresh_scan_cells()
        if (self._task_is_running() or self._pending_job_rows or self._starting_job_row >= 0
                or self._task_progress_active):
            self.log("info", f"「{os.path.basename(work.folder)}」扫描已排队 · {self._priority_label()}")
        else:
            self._continue_work_queue()

    def _scan_result_data(self, path: str) -> dict:
        if self._active_set_scan is not None:
            record = self._set_scan_updates.setdefault(
                path, dict(self._track_data.get(path, {})) if self._scan_visible() else {})
            if self._scan_visible():
                self._track_data[path] = record
            return record
        return self._track_data.setdefault(path, {})

    def _save_completed_scan(self, scan: _SetScan) -> None:
        if not self._stage_completed_scan(scan):
            return
        try:
            save_scan_records(scan.folder, self._set_drafts[self._merge_set_key(scan.folder)])
        except (OSError, ValueError, TypeError) as exc:
            self.log("warn", f"「{os.path.basename(scan.folder)}」扫描记录写入失败，请按 Ctrl+S 重试：{exc}")

    def _stage_completed_scan(self, scan: _SetScan) -> bool:
        if not scan.folder:
            return False
        if self._viewing_set(scan):
            return self._save_set_tasks(scan.folder, self._jobs, scan.files)
        for attempt in (1, 2):
            snapshot = self._read_set(batch_dir=scan.folder) or {
                "files": list(scan.files), "jobs": [], "marks": {"in": None, "out": None}}
            current_files = {p for p in (snapshot.get("files") or []) if isinstance(p, str)}
            if not current_files:
                self.log("warn", f"「{os.path.basename(scan.folder)}」快照里没有素材")
                return False
            if attempt == 1 and set(scan.files) != current_files:
                self.log("info", f"「{os.path.basename(scan.folder)}」素材已变化，"
                                 f"按路径合并扫描结果（扫描 {len(scan.files)} 路，"
                                 f"当前 {len(current_files)} 路）")
            records = snapshot.setdefault("scan_records", {})
            merged = 0
            for path, data in self._set_scan_updates.items():
                if path not in current_files:
                    continue
                record = records.setdefault(path, {})
                if data.get("clock_failed") and "anchor" not in data:
                    record.pop("anchor", None)
                    record.pop("sub", None)
                record.update(self._serialize_scan_record(data))
                merged += 1
            if not merged:
                self.log("warn", f"「{os.path.basename(scan.folder)}」没有可合并的扫描结果")
                return False
            self._fill_cached_clocks(records)
            expected = int(snapshot.get("rev") or 0)
            ok, message = self._stage_set(
                snapshot["jobs"], snapshot["marks"],
                list(snapshot.get("files") or []),
                batch_dir=scan.folder, context=snapshot, expected_rev=expected)
            if ok:
                return True
            if attempt == 1 and "更新" in message:
                self.log("info", "扫描快照刚被其他操作更新，重新读取后合并")
                continue
            self.log("warn", f"扫描快照保存失败：{message}")
            return False

    def _recently_rescanned(self, path: str) -> float | None:
        """会话内刚强制重扫过且文件未变化 → 返回距今秒数；否则 None。"""
        t = self._rescan_at.get(path)
        if t is None:
            return None
        if self._file_mtime(path) != self._rescan_mtime.get(path):
            return None
        if self._file_size(path) != self._rescan_size.get(path):
            return None
        known_hash = self._rescan_hash.get(path)
        if known_hash is not None and known_hash != self._file_hash(path):
            return None
        return max(0.0, time.monotonic() - t)

    @staticmethod
    def _file_size(path: str) -> int:
        try:
            return os.path.getsize(path)
        except OSError:
            return -1

    @staticmethod
    def _file_hash(path: str) -> str:
        """首尾各 64KB 的快速内容指纹；小文件整文件读。"""
        try:
            size = os.path.getsize(path)
            with open(path, "rb") as f:
                if size <= 131072:
                    data = f.read()
                else:
                    head = f.read(65536)
                    f.seek(max(0, size - 65536))
                    data = head + f.read(65536)
        except OSError:
            return ""
        return hashlib.blake2b(data, digest_size=16).hexdigest()

    @staticmethod
    def _file_mtime(path: str) -> float:
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0

    def _start_batch(self, paths: list[str], kind: str,
                     force: bool = False, limit: int = 0, remaining=()) -> None:
        """开一批扫描：最多 RESCAN_LIMIT 条同时跑（四路一组正好铺满）。

        刚扫过且文件未变的跳过；正在扫的文件不重复起任务。
        """
        if self._rescan_inflight or self._rescan_queue:
            return
        self._cancel_preview_proxy()
        # 码流索引通常几毫秒完成，先清空它，时钟长扫描随后执行。
        kinds = ("defects", "clock") if kind == "both" else (kind,)
        if kind == "both":
            opts = self._visual_options
            kinds = tuple(k for k in kinds if
                          (k == "clock" and ("clock" in opts.checks or "sync" in opts.checks))
                          or (k == "defects" and ("drop" in opts.checks or opts.enabled)))
        ordered = list(paths)
        if self.cur_path in ordered:
            ordered.remove(self.cur_path)
            ordered.insert(0, self.cur_path)
        tasks: list[tuple[str, str]] = list(remaining)
        for scan_kind in kinds:
            for path in ordered:
                if not force and (kind == "clock" or not self._visual_options.enabled and not self.settings.detect_freezes):
                    age = self._recently_rescanned(path)
                    if age is not None and (kind == "clock" or
                            self._track_data.get(path, {}).get("scan_profile") == repr(self._visual_options)):
                        self.log("info", f"跳过 {os.path.basename(path)}："
                                         f"{age:.0f} 秒前刚扫过，文件未变化")
                        continue
                tasks.append((path, scan_kind))
        if not tasks:
            self.log("info", "没有需要重扫的视频（都刚扫过或正在扫描）")
            self._active_set_scan = None
            self._checkpoint_running()
            self._refresh_scan_buttons()
            self._refresh_scan_cells()
            QTimer.singleShot(40, self._continue_work_queue)
            return
        self._rescan_queue = tasks
        self._rescan_limit = max(
            1, min(RESCAN_LIMIT,
                   int(limit or self._scan_pool.maxThreadCount())))
        self._rescan_started_at = time.monotonic()
        self._rescan_total = len(tasks)
        self._rescan_done = 0
        self._rescan_kind_total = {
            scan_kind: sum(1 for _path, value in tasks if value == scan_kind)
            for scan_kind in ("clock", "defects")
        }
        self._rescan_kind_done = {"clock": 0, "defects": 0}
        self._scan_file_progress.clear()
        self._rescan_stats = [0, 0]
        self._rescan_failures.clear()
        self._refresh_scan_buttons()
        self._pump_rescan()

    def _drop_set_work(self, kind, folder: str) -> None:
        key = self._merge_set_key(folder)
        if kind is _SetOutput:
            self._retry_approvals = {entry for entry in self._retry_approvals if entry[0] != key}
        self._set_work = deque(w for w in self._set_work
                               if not (isinstance(w, kind) and self._merge_set_key(w.folder) == key))
        self._scan_waiting = any(isinstance(w, _SetScan) for w in self._set_work)

    def stop_scan_set(self) -> None:
        if not allow_run("stop_scan_set"):
            return
        scan = self._active_set_scan
        if not scan or self._scan_stopping:
            return
        self._scan_stopping = True
        self._drop_set_work(_SetScan, scan.folder)
        if scan.output_prerequisite:
            # 取消前置精扫时不能让依赖它的输出跳过检查直接启动。
            self._drop_set_work(_SetOutput, scan.folder)
        self._rescan_queue.clear()
        self._restart_scan_options = False
        self._visual_cancel.set()
        self._scan_pause.clear()
        self._save_set_queue()
        self._refresh_scan_buttons()
        self.status_label.setText("正在停止本套扫描…")
        self._finish_scan_stop()

    def _finish_scan_stop(self, path: str = "") -> bool:
        if not self._scan_stopping:
            return False
        if path:
            kind = self._rescan_inflight.pop(path, "")
            self._scan_file_progress.pop((path, kind), None)
            self._batch_running.discard(path)
            self._track_pending.discard(path)
        if self._batch_running:
            return True
        scan = self._active_set_scan
        if self._set_scan_updates:
            self._save_completed_scan(scan)
        self._set_scan_updates.clear()
        self._active_set_scan = None
        self._visual_cancel = threading.Event()
        self._scan_stopping = False
        self._activate_phase("idle", log=False)
        self._refresh_scan_buttons()
        self._refresh_scan_cells()
        self.status_label.setText(f"已停止扫描：{os.path.basename(scan.folder)}")
        if self._merge_queue:
            self._run_next_merge()
        QTimer.singleShot(40, self._continue_work_queue)
        return True

    def _pump_rescan(self) -> None:
        """把待扫队列填进扫描池：在跑的不超过池大小，剩下的排队等位。"""
        if self._scan_pause.is_set() and self._rescan_queue:
            return
        scan = self._active_set_scan
        if (self._rescan_queue and scan and not scan.output_prerequisite
                and self._prefer_other(_SetScan)):
            if not self._rescan_inflight:
                self._save_completed_scan(scan)
                self._set_work.appendleft(replace(scan, remaining=tuple(self._rescan_queue)))
                self._rescan_queue.clear()
                self._active_set_scan = None
                self._set_scan_updates.clear()
                self._scan_waiting = True
                self._save_set_queue()
                self._activate_phase("idle", log=False)
                QTimer.singleShot(0, self._continue_work_queue)
            return
        limit = max(1, min(RESCAN_LIMIT, self._rescan_limit))
        while self._rescan_queue and len(self._batch_running) < limit:
            chosen = next(
                (i for i, (path, _kind) in enumerate(self._rescan_queue)
                 if path not in self._rescan_inflight
                 and not (_kind == "clock" and path in self._clock_single_inflight)),
                None)
            if chosen is None:
                break
            path, kind = self._rescan_queue.pop(chosen)
            self._launch_scan(path, kind)
        self._update_scan_labels()
        self._refresh_scan_buttons()

    def _launch_scan(self, path: str, kind: str) -> None:
        """起一条扫描任务（走专属线程池：切视频、播放都不等它）。"""
        self._rescan_inflight[path] = kind
        self._forced_scans.add((path, kind))
        self._batch_running.add(path)
        if self._scan_visible():
            self._track_pending.add(path)
            self._sync_tracks()
        cache = self._active_set_scan.media if self._active_set_scan else self.cache
        info = (cache.get(path) or {}).get("info")
        if kind == "clock":
            self._scan_file_progress[(path, kind)] = 0.0
            if path == self.cur_path:
                self._clock_progress_text = "时钟 0%"
                self.lbl_jumps.setText(self._clock_progress_text)
            task = _ClockTask(
                path, info.duration if info else 0.0, force=True,
                volume_cap=self._rescan_limit if self.settings.performance_mode == "custom" else None,
                fine=(self._visual_options.mode == "deep" or
                      self._active_set_scan is not None and path == self._active_set_scan.fine_path))
            task.peers = tuple(self._active_set_scan.files if self._active_set_scan else self.files)
            task.pause_event = self._scan_pause
            task.cancel_event = self._visual_cancel
            task.signals.done.connect(self._on_rescan_clock)
            task.signals.error.connect(self._on_rescan_error)
            task.signals.progress.connect(self._on_clock_progress)
        else:
            self._scan_file_progress[(path, kind)] = 0.0
            task = _DefectTask(
                path, info.duration if info else 0.0,
                info.fps_float if info else 0.0,
                deep=False, cancel=self._visual_cancel,
                freeze_min=float(self.settings.freeze_min_duration or 0.5),
                volume_cap=self._rescan_limit if self.settings.performance_mode == "custom" else None)
            task.options = lambda: self._visual_options
            task.pause_event = self._scan_pause
            task.force_visual = bool(self._active_set_scan and self._active_set_scan.force)
            task.signals.done.connect(self._on_rescan_defects)
            task.signals.error.connect(self._on_rescan_error)
            task.signals.progress.connect(self._on_defect_progress)
        (self._clock_pool if kind == "clock" else self._scan_pool).start(task)

    def _scan_text(self, verb: str, paths: list[str]) -> str:
        """进度标签：只显示总进度，不占一整行放文件名。"""
        kind = "clock" if verb == "重扫" else "defects"
        total = max(1, self._rescan_kind_total.get(kind, 0))
        done = self._rescan_kind_done.get(kind, 0)
        active = sum(
            max(0.0, min(1.0, self._scan_file_progress.get((path, kind), 0.0)))
            for path in paths)
        label = "时钟" if kind == "clock" else "码流"
        pct = min(100, int((done + active) / total * 100))
        head = f"{label} {pct}%"
        queued = sum(1 for _path, value in self._rescan_queue
                     if value == kind)
        if queued:
            head += f" · 排队 {queued}"
        if self._rescan_started_at and done >= 1 and total > done:
            elapsed = time.monotonic() - self._rescan_started_at
            if elapsed >= 2.0:
                eta = elapsed / done * (total - done)
                head += f" · 约剩 {int(max(1.0, eta))}s"
        return head

    def _update_scan_labels(self) -> None:
        """只刷新当前素材套的扫描进度。"""
        if not self._scan_visible():
            return
        clocks = [p for p, k in self._rescan_inflight.items() if k == "clock"]
        defects = [p for p, k in self._rescan_inflight.items() if k == "defects"]
        if clocks:
            self.lbl_jumps.setText(self._scan_text("重扫", clocks))
        if defects:
            self.lbl_defects.setText(self._scan_text("重查", defects))
        self._refresh_scan_cells()

    def _refresh_scan_cells(self) -> None:
        """把每路文件的时钟/码流状态写进输入队列“扫描”列。"""
        if not hasattr(self, "table"):
            return
        waiting = self._current_set_work(_SetScan) is not None
        scan_limit = max(1, min(RESCAN_LIMIT, self._rescan_limit))
        for path in self.files:
            row = self.rows.get(path)
            if row is None:
                continue
            item = self.table.item(row, 3)
            if item is None:
                item = QTableWidgetItem("—")
                self.table.setItem(row, 3, item)
            if waiting:
                item.setText("时钟 排队｜码流 排队")
                item.setToolTip(f"{path}\n等待前一套完成")
                continue
            data = self._track_data.get(path) or {}
            progress = self._scan_file_progress.get((path, "clock"))
            queued_clock = any(p == path and k == "clock"
                               for p, k in self._rescan_queue)
            queued_defect = any(p == path and k == "defects"
                                for p, k in self._rescan_queue)
            active = self._rescan_inflight.get(path)
            if progress is not None:
                clock = f"时钟 {int(max(0.0, min(1.0, progress)) * 100)}%"
            elif queued_clock:
                clock = "时钟 排队"
            elif active == "clock" or path in self._track_pending:
                clock = "时钟 扫描"
            elif data.get("clock_failed"):
                clock = "时钟 部分无法确认" if data.get("anchor") else "时钟 无法确认"
            elif getattr(data.get("anchor"), "assisted", False):
                clock = "时钟 辅助校准"
            elif isinstance(data.get("anchor"), ClockAnchor) and (
                    not data["anchor"].scanned or data["anchor"].scan_version != _SCAN_VERSION):
                clock = "时钟 待扫描"
            elif data.get("anchor") is not None or data.get("clock_done"):
                clock = "时钟 ✓"
            else:
                clock = "时钟 --"
            defect_prog = self._scan_file_progress.get((path, "defects"))
            if defect_prog is not None and active == "defects":
                codec = f"码流 {int(max(0.0, min(1.0, defect_prog)) * 100)}%"
            elif queued_defect:
                codec = "码流 排队"
            elif active == "defects":
                codec = "码流 扫描"
            elif data.get("defect_failed"):
                codec = "码流 失败"
            elif data.get("integrity") or data.get("defect_done"):
                freezes = len(data.get("freezes") or [])
                codec = "码流 ✓" + (f"｜卡顿 {freezes}" if freezes else "")
            else:
                codec = "码流 --"
            item.setText(f"{clock}｜{codec}")
            queue_note = (f"\n等待空闲扫描位（当前最多并发 {scan_limit} 路）"
                          if queued_clock or queued_defect else "")
            engine = data.get("visual_engine") or ""
            if engine:
                count = len(data.get("visual") or [])
                if count:
                    item.setText(f"{clock}｜{codec} · 画面 {count}")
            detail = getattr(data.get("anchor"), "message", "")
            item.setToolTip(f"{path}\n{clock}｜{codec}{queue_note}\n{engine}\n{detail}".rstrip())

    def _refresh_scan_buttons(self) -> None:
        waiting = self._current_set_work(_SetScan) is not None
        scanning = (self._scan_visible()
                    and any(path in self.files for path in
                            (*self._rescan_inflight, *(p for p, _ in self._rescan_queue))))
        active_count = len(self._rescan_inflight)
        self.btn_scan.setText(
            "扫描已排队" if waiting
            else f"扫描中 {active_count} 路" if scanning
            else "扫描全队列")
        self.btn_scan.setEnabled(not waiting and not scanning)
        self.btn_scan_stop.setEnabled(bool(self._active_set_scan) and not self._scan_stopping)
        if self._active_set_scan:
            name = os.path.basename(getattr(self._active_set_scan, "folder", ""))
            self.btn_scan_stop.setToolTip(f"停止「{name}」分段前精扫及对应输出排队"
                                          if getattr(self._active_set_scan, "output_prerequisite", False)
                                          else f"停止「{name}」扫描，其他套继续")
        self.btn_scan_pause.setEnabled(not self._scan_stopping and bool(self._rescan_queue or self._rescan_inflight))
        self.btn_scan_pause.setText("继续扫描" if self._scan_pause.is_set() else "暂停扫描")
        self._update_scan_queue_status()
        self._refresh_source_set_header()

    def _update_scan_queue_status(self) -> None:
        """扫描运行中明确显示并发额度和等待数量。"""
        if not self._scan_visible():
            return
        if self._scan_pause.is_set():
            self.status_label.setText("扫描已暂停")
            return
        active = len(self._rescan_inflight)
        queued = len({path for path, _kind in self._rescan_queue})
        if not active and not queued:
            return
        limit = max(1, min(RESCAN_LIMIT, self._rescan_limit))
        if active and self._active_set_scan and self._active_set_scan.output_prerequisite:
            self.status_label.setText(f"分段前精扫 · {os.path.basename(self._active_set_scan.fine_path)}")
        elif active:
            self.status_label.setText(
                f"原视频扫描：运行 {active} 路，排队 {queued} 路，最多 {limit} 路并发")

    def _rescan_step_done(self, path: str, kind: str = "") -> None:
        """一条扫完：腾出位置补下一条；全空了就收尾汇总。"""
        actual_kind = kind or self._rescan_inflight.get(path, "")
        self._rescan_inflight.pop(path, None)
        self._batch_running.discard(path)
        self._scan_file_progress.pop((path, actual_kind), None)
        if actual_kind in self._rescan_kind_done:
            self._rescan_kind_done[actual_kind] += 1
        self._rescan_done += 1
        previous_scan = self._active_set_scan
        self._pump_rescan()
        if previous_scan and self._active_set_scan is None:
            return
        if self._rescan_queue or self._rescan_inflight:
            return
        scan = self._active_set_scan
        visible = self._scan_visible()
        self._scan_pause.clear()
        if scan and not scan.fine_path and getattr(self, "_restart_scan_options", False):
            self._restart_scan_options = False
            self._start_batch(list(scan.files), "both", force=False, limit=self._rescan_limit)
            return
        visual_total = 0
        if scan:
            self._finish_visual_scan(scan, visible)
            visual_total = sum(len(r.get("visual", [])) for r in self._set_scan_updates.values())
            self._save_completed_scan(scan)
            self._active_set_scan = None
            self._checkpoint_running()
            self._set_scan_updates.clear()
        self._refresh_scan_buttons()
        n_jump, n_def = self._rescan_stats
        file_total = max(self._rescan_kind_total.values(), default=0)
        if visible and self._rescan_kind_total.get("clock", 0):
            self.lbl_jumps.setText(
                "时钟 部分失败" if "clock" in self._rescan_failures
                else "时钟 100%" + (f" · {n_jump} 处" if n_jump else ""))
        if visible and self._rescan_kind_total.get("defects", 0):
            self.lbl_defects.setText(
                "码流 部分失败" if "defects" in self._rescan_failures
                else "码流 100%" + (f" · {n_def} 处" if n_def else ""))
        summary = "重扫结束，部分检查失败" if self._rescan_failures else "重扫完成"
        self.log("info", f"{summary}：{file_total} 个视频"
                         f"（画面时钟跳变 {n_jump} 处，码流异常 {n_def} 处，画面异常 {visual_total} 处）")
        self._notify_completion(
            summary,
            f"{file_total} 个视频｜画面时钟跳变 {n_jump} 处｜码流异常 {n_def} 处｜画面异常 {visual_total} 处")
        self._activate_phase("idle", log=False)
        self._refresh_merge_start_button()
        if self._service_priority_scan():
            return
        if self._merge_queue:
            self._run_next_merge()
        QTimer.singleShot(40, self._continue_work_queue)

    def _on_rescan_clock(self, path: str, anchor) -> None:
        if self._finish_scan_stop(path):
            return
        self._rescan_at[path] = time.monotonic()
        self._rescan_mtime[path] = self._file_mtime(path)
        self._rescan_size[path] = self._file_size(path)
        self._rescan_hash[path] = self._file_hash(path)
        self._track_pending.discard(path)
        record = self._scan_result_data(path)
        self._record_clock_result(path, anchor, record=record)
        if "scan_signature" not in record and self._rescan_hash.get(path):
            try:
                record["scan_signature"] = visual.fingerprint(path)
                info = ((self._active_set_scan.media if self._active_set_scan else self.cache)
                        .get(path) or {}).get("info")
                if info:
                    record.update(duration=info.duration, fps=info.fps_float)
            except OSError:
                pass
        if record["clock_failed"]:
            self._rescan_failures.add("clock")
        n = len(record["jumps"])
        rollbacks = ([ev for ev in anchor.jump_events()
                      if float(ev.get("delta") or 0.0) < 0]
                     if anchor.ok else [])
        self._rescan_stats[0] += n
        if path == self.cur_path and self._scan_visible():
            self._apply_current_clock(path, anchor)
        if self._scan_visible():
            self._sync_tracks()
        if anchor.ok and (record["clock_failed"] or getattr(anchor, "assisted", False)):
            self.log("warn", f"{os.path.basename(path)}：{anchor.message}")
        elif anchor.ok:
            if n and rollbacks:
                msg = f"{os.path.basename(path)}：{n} 处跳变（另有 {len(rollbacks)} 处回拨）"
            elif n:
                msg = f"{os.path.basename(path)}：{n} 处跳变"
            elif rollbacks:
                msg = f"{os.path.basename(path)}：未发现缺时跳变，{len(rollbacks)} 处时钟回拨"
            else:
                msg = f"{os.path.basename(path)}：未发现画面时钟突变"
            self.log("info", msg)
        else:
            self.log("warn", f"{os.path.basename(path)}：未读到画面时间"
                             f"（{anchor.message}）")
        self._rescan_step_done(path, "clock")

    def _on_rescan_defects(self, path: str, report) -> None:
        if self._finish_scan_stop(path):
            return
        self._rescan_at[path] = time.monotonic()
        self._rescan_mtime[path] = self._file_mtime(path)
        self._rescan_size[path] = self._file_size(path)
        self._rescan_hash[path] = self._file_hash(path)
        self._track_pending.discard(path)
        self._defect_cache[path] = report
        data = self._scan_result_data(path)
        if hasattr(report, "visual"):
            if data.get("scan_signature") != report.signature:
                data.pop("scan_ignored", None)
            data["duration"] = report.duration or data.get("duration", 0)
            data["fps"] = report.fps or data.get("fps", 0)
            data["visual"] = report.visual
            data["scan_profile"] = repr(self._visual_options)
            data["scan_signature"] = report.signature
            data["visual_engine"] = report.engine
            if report.visual_error:
                self._rescan_failures.add("defects")
            self.log("warn" if report.visual_error else "info",
                     f"{os.path.basename(path)}：{report.engine}，画面异常 {len(report.visual)} 处")
        data["defects"] = [d.to_dict() for d in report.defects]
        data["freezes"] = [d.to_dict() for d in report.freezes]
        data["integrity"] = report.message
        data["done"] = True
        data["defect_done"] = True
        data["defect_failed"] = report.frames <= 0 or bool(getattr(report, "visual_error", False))
        if data["defect_failed"]:
            self._rescan_failures.add("defects")
        self._rescan_stats[1] += len(report.defects)
        self.log("info", f"{os.path.basename(path)}：{report.message}")
        for freeze in report.freezes[:20]:
            self.log("warn", describe_defect(freeze, report.fps))
        if path == self.cur_path and self._scan_visible():
            self._apply_defects(path, report)
        elif self._scan_visible():
            self._sync_tracks()
        self._rescan_step_done(path, "defects")

    def _on_rescan_error(self, path: str, message: str) -> None:
        if self._finish_scan_stop(path):
            return
        kind = self._rescan_inflight.get(path, "")
        self._track_pending.discard(path)
        if kind in ("clock", "defects"):
            self._rescan_failures.add(kind)
            failure = "clock_failed" if kind == "clock" else "defect_failed"
            self._scan_result_data(path)[failure] = True
        self.log("error", f"重扫失败：{os.path.basename(path)}：{message}")
        if self._scan_visible():
            self._sync_tracks()
        self._rescan_step_done(path, kind)

    def _on_clock_progress(self, path: str, text: str) -> None:
        """把当前文件的采样进度折算进整个时钟扫描队列。"""
        self._phase_progress_at["scan"] = time.monotonic()
        pct_match = re.search(r"(\d+)\s*%", text or "")
        ratio_match = re.search(r"(\d+)\s*/\s*(\d+)", text or "")
        if self._rescan_inflight.get(path) == "clock":
            if pct_match:
                fraction = min(0.99, max(0.0, int(pct_match.group(1)) / 100.0))
            elif ratio_match:
                done = int(ratio_match.group(1))
                total = max(1, int(ratio_match.group(2)))
                fraction = min(0.99, max(0.0, done / total))
            elif "解码" in (text or ""):
                fraction = 0.02
            elif "识别" in (text or ""):
                fraction = 0.05
            elif "完成" in (text or ""):
                fraction = 0.99
            else:
                fraction = 0.0
            key = (path, "clock")
            self._scan_file_progress[key] = max(
                fraction, self._scan_file_progress.get(key, 0.0))
            self._update_scan_labels()
            if self._scan_visible():
                self.lbl_jumps.setToolTip(text or "")
            return
        if path != self.cur_path or not self.clock_mode():
            return
        if pct_match:
            pct = min(99, max(0, int(pct_match.group(1))))
        elif ratio_match:
            done = int(ratio_match.group(1))
            total = max(1, int(ratio_match.group(2)))
            pct = min(99, max(0, int(done / total * 100)))
        elif "解码" in (text or ""):
            pct = 2
        elif "识别" in (text or ""):
            pct = 5
        elif "完成" in (text or ""):
            pct = 99
        else:
            pct = 0
        self._clock_progress_text = f"时钟 {pct}%"
        self.lbl_jumps.setText(self._clock_progress_text)
        self.lbl_jumps.setToolTip(text or "")

    def _on_defect_progress(self, path: str, text: str) -> None:
        """更新非 MP4 通读码流时的扫描百分比。"""
        self._phase_progress_at["scan"] = time.monotonic()
        pct_match = re.search(r"(\d+)\s*%", text or "")
        if not pct_match:
            return
        fraction = min(0.99, max(0.0, int(pct_match.group(1)) / 100.0))
        if self._rescan_inflight.get(path) == "defects":
            key = (path, "defects")
            self._scan_file_progress[key] = max(
                fraction, self._scan_file_progress.get(key, 0.0))
            self._update_scan_labels()
            if self._scan_visible():
                self.lbl_defects.setToolTip(text or "")
            return
        if path == self.cur_path:
            self.lbl_defects.setText(f"码流 {int(fraction * 100)}%")
            self.lbl_defects.setToolTip(text or "")

    def _apply_pending_clock_switch(self, path: str, anchor) -> None:
        """扫描晚到时，把切轨后的播放头校正到同一画面内置时间。"""
        target = self._clock_switch_target
        if (target is None or path != self.cur_path or anchor is None
                or not getattr(anchor, "ok", False)):
            return
        self._clock_switch_target = None
        metrics = getattr(self, "_timeline_metrics", None)
        if metrics is not None:
            _base, span, master_path = metrics()
        else:
            span = float(getattr(getattr(self, "cur_info", None), "duration", 0.0)
                         or 0.0)
            master_path = getattr(self, "_timeline_master_path", lambda _p: "")([])
        master_anchor = self._anchor_for_path(master_path)
        if (master_anchor is not None and getattr(master_anchor, "ok", False)):
            display = float(master_anchor.pts_of_epoch(target))
        else:
            display = max(0.0, float(anchor.pts_of_epoch(target)))
        display = max(0.0, min(display, span or display))
        pts = max(0.0, float(self._local_from_display(path, display)))
        if self.cur_info is not None:
            pts = min(pts, self.cur_info.duration)
        set_axis = getattr(self.timeline, "set_axis_duration", None)
        if set_axis is not None:
            set_axis(span)
        if abs(display - self.timeline.playhead) < 0.02:
            self._open_start = pts
            self._open_display = display
            return
        self._open_start = pts
        self._open_display = display
        self.timeline.set_playhead(display, follow=False)
        self.vplayer.seek(pts)
        self._update_now_label(pts, force=True)
        self.log("info", f"轨道切换已按统一画面时间校准：画面 "
                         f"{anchor.osd_text_at(pts, with_date=False)}")

    def _on_clock_done(self, path: str, anchor) -> None:
        self._clock_single_inflight.discard(path)
        self._full_clock_inflight.discard(path)
        if self._set_work or self._pending_job_rows:
            QTimer.singleShot(0, self._continue_work_queue)
        if path in self.rows:
            self._record_clock_result(path, anchor)
            if path == self.cur_path and self.clock_mode():
                self._apply_current_clock(path, anchor)
            self._sync_tracks()
        if self._rescan_queue:
            self._pump_rescan()
        self._refresh_scan_buttons()

    def _record_clock_result(self, path: str, anchor, *, record: dict | None = None) -> None:
        data = self._track_data.setdefault(path, {}) if record is None else record
        data["clock_done"] = bool(anchor.scanned or not anchor.ok)
        data["clock_failed"] = not anchor.ok or (not anchor.scanned and anchor.scan_version > 0)
        data["done"] = True
        data["jumps"] = anchor.missing_time_events() if anchor.ok else []
        if anchor.ok:
            data["anchor"] = anchor
            data["sub"] = anchor.osd_text_at(0.0, with_date=False)
        else:
            data.pop("anchor", None)
            data.pop("sub", None)



    def _apply_current_clock(self, path: str, anchor) -> None:
        self.cur_clock = anchor
        self.timeline.set_clock(anchor if anchor.ok else None)
        self.vplayer.set_clock(anchor if anchor.ok else None)
        self._apply_pending_clock_switch(path, anchor)
        self._apply_jumps(anchor)
        self._clock_progress_text = self.lbl_jumps.text()
        self._schedule_replan()

    def _apply_jumps(self, anchor) -> None:
        """把全片扫描到的画面时钟跳变画到时间轴上，并写一行摘要 + 逐条日志。"""
        events = anchor.missing_time_events() if (anchor is not None and anchor.ok) else []
        rollbacks = (
            [ev for ev in anchor.jump_events() if float(ev.get("delta") or 0.0) < 0]
            if (anchor is not None and anchor.ok) else []
        )
        if anchor is None or not anchor.ok:
            self.lbl_jumps.setText("时钟 失败")
            self.lbl_jumps.setToolTip(anchor.message if anchor is not None else "")
            return
        if anchor.scanned and anchor.scan_version != _SCAN_VERSION:
            self.lbl_jumps.setText("时钟 待扫描")
            self.lbl_jumps.setToolTip("当前预览使用旧版时钟记录，启用跳时扫描时将在输出前重新校验")
            return
        if not anchor.scanned:
            self.lbl_jumps.setText("时钟 未完成" if anchor.scan_version else "时钟 --")
            self.lbl_jumps.setToolTip(anchor.message if anchor.scan_version else "本片未做全片扫描")
            return
        for ev in rollbacks:
            key = (self.cur_path, round(float(ev.get("pts") or 0.0), 1))
            if key in self._logged_jumps:
                continue
            self._logged_jumps.add(key)
            d = float(ev.get("delta") or 0.0)
            self.log("info",
                     f"画面时钟回退 {abs(d):.0f} 秒：码流 "
                     f"{format_tc(float(ev.get('pts') or 0.0))} 处，画面 "
                     f"{str(ev.get('before') or '')[-8:]} → "
                     f"{str(ev.get('after') or '')[-8:]}（已纳入时间映射）")
        if not events:
            self.lbl_jumps.setText("时钟 100%")
            tip = f"未发现跳过的画面时间，全片 {len(anchor.samples)} 个采样点"
            if rollbacks:
                tip += f"（另有 {len(rollbacks)} 处时钟回拨）"
            self.lbl_jumps.setToolTip(tip)
            return
        parts = []
        for ev in events:
            d = float(ev.get("delta") or 0.0)
            parts.append(f"{format_tc_short(float(ev.get('pts') or 0.0))} "
                         f"{'+' if d >= 0 else '-'}{abs(d):.0f}s")
        if rollbacks:
            parts.append(f"另有 {len(rollbacks)} 处回拨")
        self.lbl_jumps.setText(f"时钟 100% · {len(events)} 处")
        self.lbl_jumps.setToolTip("；".join(parts))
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
        self._clock_single_inflight.discard(path)
        self._full_clock_inflight.discard(path)
        if self._set_work or self._pending_job_rows:
            QTimer.singleShot(0, self._continue_work_queue)
        if self._rescan_queue:
            self._pump_rescan()
        self._refresh_scan_buttons()
        if path != self.cur_path:
            return
        self._clock_switch_target = None
        self._clock_progress_text = "时钟 失败"
        self.lbl_jumps.setText(self._clock_progress_text)
        self.lbl_jumps.setToolTip(message)

    # ------------------------------------------------------------ 素材完整性
    def _load_defects(self, path: str, force: bool = False) -> None:
        if not allow_run("load_defects"):
            return
        if not force:
            cached = self._defect_cache.get(path)
            if cached is not None:
                self._apply_defects(path, cached)
                return
        if path in self._rescan_inflight:
            self.lbl_defects.setText("码流 …")
            return
        if (self._background_job_running() or self._merge_queue or self._active_set_scan
                or self._current_set_work(_SetScan) or self._jobs_running_in_other_set is not None):
            return
        info = (self.cache.get(path) or {}).get("info") or self.cur_info
        self.lbl_defects.setText("码流 0%")
        # 帧率未知时传 0，免得拿 25 去比 30 得出「探测值 25.00fps」这种误导提示
        task = _DefectTask(
            path, info.duration if info else 0.0,
            info.fps_float if info else 0.0,
            deep=False,
            freeze_min=float(self.settings.freeze_min_duration or 0.5))
        task.signals.done.connect(self._on_defect_done)
        task.signals.error.connect(self._on_defect_error)
        task.signals.progress.connect(self._on_defect_progress)
        self._rescan_inflight[path] = "defects"
        self._refresh_scan_buttons()
        self._scan_pool.start(task)

    def _on_defect_done(self, path: str, report) -> None:
        self._rescan_inflight.pop(path, None)
        self._refresh_scan_buttons()
        if self._set_work or self._pending_job_rows:
            QTimer.singleShot(0, self._continue_work_queue)
        if path != self.cur_path:
            return
        self._defect_cache[path] = report
        self._apply_defects(path, report)

    def _on_defect_error(self, path: str, message: str) -> None:
        self._rescan_inflight.pop(path, None)
        self._refresh_scan_buttons()
        if self._set_work or self._pending_job_rows:
            QTimer.singleShot(0, self._continue_work_queue)
        if path != self.cur_path:
            return
        self.lbl_defects.setText("码流 失败")
        self.lbl_defects.setToolTip(message)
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
        data["freezes"] = [d.to_dict() for d in report.freezes]
        data["done"] = True
        self.timeline.set_defects(
            [d.to_dict() for d in (*report.defects, *report.freezes)])
        self._sync_tracks()

        if report.frames <= 0:
            self.lbl_defects.setText("码流 失败")
            self.lbl_defects.setToolTip(report.message)
            return

        if not report.defects:
            if report.freezes:
                self.lbl_defects.setText(f"码流 100% · 卡顿 {len(report.freezes)}")
                self.lbl_defects.setToolTip(report.message)
                self.log("warn", f"码流检测：{report.message}"
                                 f"（{_elapsed_text(report.elapsed)}）")
            else:
                self.lbl_defects.setText("码流 100%")
                self.lbl_defects.setToolTip(report.message)
            key = (path, 0.0, 0)
            if key not in self._logged_defects:
                self._logged_defects.add(key)
                self.log("ok" if not report.freezes else "warn",
                         f"码流检测：{report.message}"
                         f"（{_elapsed_text(report.elapsed)}）")
            for freeze in report.freezes[:20]:
                self.log("warn", describe_defect(freeze, report.fps))
            return

        worst = max(report.defects, key=lambda d: d.missing)
        self.lbl_defects.setText(
            f"码流 100% · {len(report.defects)} 处"
            + (f" · 卡顿 {len(report.freezes)}" if report.freezes else ""))
        self.lbl_defects.setToolTip(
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
        for freeze in report.freezes[:20]:
            self.log("warn", describe_defect(freeze, report.fps))
        if report.truncated:
            self.log("warn", f"　└ 异常点过多，只保留了最严重的 {len(report.defects)} 处")

    # ------------------------------------------------------------ 规划预览
    def _mark_range_text(self) -> str:
        """当前首尾标记 → 「起-止」文本；画面时间按整秒（与落地口径一致）。"""
        if self.mark_in is None or self.mark_out is None:
            return ""
        if self.mark_out <= self.mark_in:
            return ""
        path, anchor, _info = self._mark_source()
        if (self.clock_mode() and path and anchor is not None
                and getattr(anchor, "ok", False)):
            def _tod(display: float) -> int:
                local = self._local_from_display(path, display)
                ep = anchor.osd_epoch_at(local)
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
            return
        fps = info.fps_float
        anchor = self.cur_clock
        if anchor is None or not anchor.ok:
            self.cur_segments = []
            self._seg_owner = []
            self.timeline.set_segments([])
            return
        pinned = any(marked_master_range(job) for job in self._jobs)
        try:
            ranges_osd = parse_clock_ranges(self._plan_ranges_text()) if not pinned else []
        except ValueError:
            self.cur_segments = []
            self._seg_owner = []
            self.timeline.set_segments([])
            return
        if not ranges_osd and not pinned:
            self.cur_segments = []
            self._seg_owner = []
            self.timeline.set_segments([])
            return
        # 输入时间四舍五入到最近整秒，段长按帧数固定（四个镜头帧数一致）
        if pinned:
            items = [(seg, row) for row, job in enumerate(self._jobs)
                     for seg in self._job_geometry.segments(
                         self.cur_path, anchor, info, job.get("ranges") or "", job)]
            items.sort(key=lambda item: item[0].start)
            self.cur_segments = [replace(seg, idx=index) for index, (seg, _) in enumerate(items, 1)]
            self._seg_owner = [row for _, row in items]
            self._cur_clock_pairs = []
            self.timeline.set_segments(self._display_segments(self.cur_segments))
            return
        ranges, _, day0, clock_pairs = clock_ranges_to_pts(
            ranges_osd, anchor, info.duration, fps)
        if not ranges:
            self.cur_segments = []
            self._seg_owner = []
            self.timeline.set_segments([])
            return
        segs, _ = plan_ranges(ranges, self.cur_keys, info.duration, fps, "floor", "encode")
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
        self.timeline.set_segments(self._display_segments(segs))

    def seek_preview(self, seconds: float, immediate: bool = False) -> None:
        if not allow_run("seek_preview"):
            return
        self._reserve_preview()
        self._stop_frame_hold()
        display = max(0.0, min(float(seconds), self.timeline.duration or seconds))
        self.timeline.set_playhead(display, follow=True)   # 主动定位才接管视野
        local = self._local_from_display(self.cur_path, display)
        if self.cur_path:
            self.vplayer.seek(local, immediate=immediate)
        self._update_now_label(local, force=True)

    def timeline_follow(self, seconds: float) -> None:
        """播放时让时间轴播放头跟着走。"""
        local = float(seconds)
        display = self._display_from_local(self.cur_path, local)
        self.timeline.set_playhead(display)
        self._update_now_label(local)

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
            self._copy_log()
        elif chosen is a_save:
            default = os.path.join(
                os.path.expanduser("~"), f"哨兵日志_{time.strftime('%Y%m%d_%H%M')}.txt")
            path, _ = QFileDialog.getSaveFileName(self, "保存日志", default, "文本文件 (*.txt)")
            if not path:
                return
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(self._full_log_text())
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

    def _apply_default_right_ratio(self) -> None:
        """首屏约分视频/轨道/日志为 60/20/20；之后仍可手动拖动。"""
        total = self.split_right.height()
        if total <= 0:
            QTimer.singleShot(50, self._apply_default_right_ratio)
            return
        inner_total = max(260, int(total * 0.80))
        log_h = max(80, total - inner_total)
        video_h = int(total * 0.60)
        track_h = max(70, inner_total - video_h)
        self.split_right_inner.setSizes([video_h, track_h])
        self.split_right.setSizes([inner_total, log_h])

    def _install_christmas_egg(self) -> None:
        """仅当程序在 12 月 25 日启动时触发的本地彩蛋。"""
        parent = self.centralWidget()
        self._christmas_overlay = SnowOverlay(parent)
        self._christmas_expiry_timer = QTimer(self)
        self._christmas_expiry_timer.setSingleShot(True)
        self._christmas_expiry_timer.timeout.connect(self._expire_christmas_egg)
        QTimer.singleShot(900, self._check_christmas_egg)

    def _check_christmas_egg(self) -> None:
        if not christmas_egg_active():
            return
        self.setWindowTitle(f"{APP_NAME} {TOOL_VERSION} 🎄")
        self._place_christmas_egg()
        self._christmas_overlay.start_effect(6_000)
        self._christmas_expiry_timer.start(milliseconds_until_next_day())

    def _expire_christmas_egg(self) -> None:
        self.setWindowTitle(f"{APP_NAME} {TOOL_VERSION}")
        self._christmas_overlay.stop_effect()

    def _place_christmas_egg(self) -> None:
        overlay = getattr(self, "_christmas_overlay", None)
        if overlay is None:
            return
        overlay.resize_to_parent()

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
        if self._background_job_running() or self._pending_job_rows:
            self.log("info", "任务处理中，暂不转预览代理；先保证切段/抽帧的媒体槽位")
            return
        if proxy_ready(path, height):
            return
        key = (os.path.normcase(os.path.abspath(path)), height)
        if key in self._proxy_building:
            return
        self._proxy_building.add(key)
        self.log("info", f"预览画质 {height}p：后台转码一次（切段、抽帧仍用原片）…")
        cancel = threading.Event()
        self._proxy_cancel = cancel
        task = _ProxyTask(path, height, low_spec=self._low_spec, cancel=cancel)
        task.signals.done.connect(self._on_proxy_done)
        task.signals.error.connect(
            lambda p, msg, h=height: self._on_proxy_failed(p, h, msg))
        self._proxy_pool.start(task)

    def _cancel_preview_proxy(self) -> None:
        """开始处理/关闭时取消预览代理，把媒体槽位让给切段和抽帧。"""
        cancel = self._proxy_cancel
        self._proxy_cancel = None
        if cancel is not None:
            cancel.set()
        self._proxy_building.clear()

    def _on_proxy_done(self, src: str, payload: object) -> None:
        data = payload or {}
        height = int(data.get("height") or 0)
        self._proxy_cancel = None
        self._proxy_building.discard((os.path.normcase(os.path.abspath(src)), height))
        out = data.get("proxy") or ""
        if not out:
            return
        same = (self.cur_path
                and os.path.normcase(os.path.abspath(self.cur_path))
                == os.path.normcase(os.path.abspath(src)))
        if not same or self.vplayer.quality_height() != height:
            return                     # 人已经换片子或换档位了，这份代理留着下次用
        if self.vplayer.defer_proxy(out):
            return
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
        self._proxy_cancel = None
        self._proxy_building.discard((os.path.normcase(os.path.abspath(src)), height))
        self.log("warn", f"{height}p 预览代理转码失败，继续用原画播放：{message}")

    def _reset_preview_quality(self, *, reopen: bool = False) -> None:
        """新任务和新镜头始终从原画开始，手动降画质只影响当前预览。"""
        if not self.settings.preview_quality and not self.vplayer.quality_height():
            return
        self.vplayer.set_quality(0)
        if reopen:
            self._on_preview_quality(0)
        else:
            self._cancel_preview_proxy()
            self.settings.preview_quality = 0

    def _on_preview_quality(self, height: int) -> None:
        """换了预览画质：记住设置，当前片子按新档位重新打开（保持进度）。"""
        self._cancel_preview_proxy()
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

    def _mark_source(self) -> tuple[str, object | None, object | None]:
        """选段和横轴统一使用主镜头；预览其他镜头时仍保留主镜头口径。"""
        path = self._timeline_master_path(self._sibling_tracks(self.cur_path)) or self.cur_path
        anchor = self._anchor_for_path(path) if path else None
        info = (self.cur_info if path == self.cur_path else
                (self.cache.get(path) or {}).get("info"))
        return path, anchor, info

    def _mark_text(self, seconds: float) -> str:
        """横轴秒数 → 当前预览轨道画面上烧录的时间。"""
        path, anchor, _info = self._mark_source()
        if (self.clock_mode() and path and anchor is not None
                and getattr(anchor, "ok", False)):
            local = self._local_from_display(path, seconds)
            return anchor.osd_text_at(local, with_date=False)
        return format_tc_short(seconds)

    def _sync_marks(self) -> None:
        """把首尾同步到时间轴与播放进度条上的标记。"""
        self.timeline.set_marks(self.mark_in, self.mark_out)
        start = (self._local_from_display(self.cur_path, self.mark_in)
                 if self.mark_in is not None else None)
        end = (self._local_from_display(self.cur_path, self.mark_out)
               if self.mark_out is not None else None)
        self.vplayer.slider.set_marks(start, end)
        self._schedule_endpoint_warm()

    def _schedule_endpoint_warm(self) -> None:
        path, anchor, _info = self._mark_source()
        if (self._background_job_running() or not path or anchor is None
                or self.mark_in is None or self.mark_out is None
                or not self.cur_path):
            return
        self._endpoint_warm_timer.start()

    def _start_endpoint_warm(self) -> None:
        path, anchor, _info = self._mark_source()
        if (not self._endpoint_warm_enabled or not path
                or self._background_job_running() or anchor is None
                or self.mark_in is None or self.mark_out is None):
            return
        try:
            targets = [
                float(anchor.osd_epoch_at(
                    self._local_from_display(path, self.mark_in))),
                float(anchor.osd_epoch_at(
                    self._local_from_display(path, self.mark_out))),
            ]
        except (OverflowError, OSError, ValueError):
            return
        self._endpoint_warm_cancel.set()
        self._endpoint_warm_cancel = threading.Event()
        task = _EndpointWarmTask(
            self._sibling_tracks(self.cur_path), targets,
            self._endpoint_warm_cancel)
        task.signals.done.connect(self._on_endpoint_warm_done)
        task.signals.error.connect(self._on_endpoint_warm_error)
        self._endpoint_warm_task = task
        self._endpoint_warm_pool.start(task)

    def _on_endpoint_warm_done(self, _path: str, payload: object) -> None:
        data = payload or {}
        if data.get("cancelled"):
            return
        self._endpoint_warm_task = None
        missing: list[str] = []
        results = data.get("results") or {}
        for path, item in results.items():
            values = list((item.get("targets") or {}).values())
            ok = bool(item.get("ok") and values
                      and all(v is not None for v in values))
            self._track_data.setdefault(path, {})["selection_map"] = {
                "ok": ok, "targets": list(values),
                "reason": str(item.get("reason") or ""),
            }
            if not ok:
                missing.append(camera_tag(path))
        self.log(
            "info",
            f"主镜头选区已映射到四轨：{data.get('found', 0)}/"
            f"{data.get('requested', 0)} 个端点｜"
            f"{float(data.get('elapsed') or 0.0):.1f}s")
        if missing:
            self.log(
                "warn",
                "这些轨道有端点未能可靠定位，正式处理时会隔离到 _待调整："
                + "、".join(missing))
        self._sync_tracks()

    def _on_endpoint_warm_error(self, _path: str, message: str) -> None:
        self._endpoint_warm_task = None
        self.log("info", f"后台端点预定位未完成：{message}")

    def set_mark(self, which: str) -> None:
        """把播放器当前画面设为起点/终点；终点设好即自动加入时间段。"""
        if not allow_run("mark_point"):
            return
        if not self.cur_path or self.cur_info is None:
            QMessageBox.information(self, "提示", "先在左侧队列里选一个视频。")
            return
        seconds = self._display_from_local(
            self.cur_path, self.vplayer.current_seconds())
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
            self._commit_and_clear_marks()

    def _commit_and_clear_marks(self) -> None:
        before = len(self._jobs)
        self.commit_mark_range(snapshot=False)
        if len(self._jobs) > before:
            self.clear_marks()
            self.lbl_mark.setText(f"已排 {len(self._jobs)} 条｜下一段请先设起点")

    def add_typed_range(self) -> None:
        """直接提交两个输入框里的时间，两个值都有效才改变当前标记。"""
        start_text, end_text = self.ed_mark_in.text().strip(), self.ed_mark_out.text().strip()
        if not start_text or not end_text:
            QMessageBox.information(self, "添加任务", "请先填写起点和终点。")
            return
        start = self._parse_mark_text(start_text)
        if start is None:
            return
        end = self._parse_mark_text(end_text)
        if end is None:
            return
        if end <= start:
            QMessageBox.warning(self, "时间段有误", "终点必须大于起点。")
            return
        self._snapshot()
        self.mark_in, self.mark_out = start, end
        self._sync_marks()
        self._commit_and_clear_marks()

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
        start = (self._local_from_display(self.cur_path, self.mark_in)
                 if self.mark_in is not None else None)
        end = (self._local_from_display(self.cur_path, self.mark_out)
               if self.mark_out is not None else None)
        self.vplayer.slider.set_marks(start, end)

    def on_mark_released(self, which: str, seconds: float) -> None:
        self.on_mark_moved(which, seconds)
        self._sync_marks()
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
                path, anchor, info = self._mark_source()
                if (not path or anchor is None or not anchor.ok):
                    raise ValueError("当前轨道的画面时间还没读出来")
                first = anchor.osd_epoch_at(0.0)
                target = self._day_base(first) + tod
                if target < first - 43200:      # 视频跨零点
                    target += 86400.0
                local = anchor.pts_of_epoch(target)
                if info is not None:
                    local = min(max(0.0, local), info.duration)
                return float(self._display_from_local(path, local))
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
        mark_master, _mark_anchor, _mark_info = self._mark_source()
        selection = None
        if self.clock_mode():
            path, anchor, info = self._mark_source()
            if not path or anchor is None or not anchor.ok:
                QMessageBox.warning(
                    self, "还没有画面时间",
                    f"{self._clock_progress_text}。\n"
                    "当前轨道的画面时间读取完成后会显示“时钟 100%”，届时再标记即可。")
                return
            first = anchor.osd_epoch_at(0.0)
            base = self._day_base(first)
            local_in = self._local_from_display(path, self.mark_in)
            local_out = self._local_from_display(path, self.mark_out)
            ei = anchor.osd_epoch_at(local_in)
            eo = anchor.osd_epoch_at(local_out)
            start = round(ei - self._day_base(ei)) % 86400
            end = round(eo - self._day_base(eo)) % 86400
            # 标记也吸附到整秒，进度条上看得到实际会切的位置
            d_in = int((ei - base) // 86400)
            d_out = int((eo - base) // 86400)
            snapped_in = base + d_in * 86400 + start
            snapped_out = base + d_out * 86400 + end
            mapped_in = anchor.pts_of_epoch(snapped_in)
            mapped_out = anchor.pts_of_epoch(snapped_out)
            if (end <= start or getattr(anchor, "jump_crossing", lambda *_: False)(
                    max(0.0, local_in - 1.0), local_out + 1.0)
                    or abs(mapped_in - local_in) > 1.0 or abs(mapped_out - local_out) > 1.0):
                start, end = int(ei - base), int(eo - base)
                selection = {"source": path, "pts": [local_in, local_out],
                             "clock": [start, end], "day": base}
            else:
                local_in, local_out = mapped_in, mapped_out
            if info is not None:
                local_in = min(max(0.0, local_in), info.duration)
                local_out = min(max(0.0, local_out), info.duration)
            self.mark_in = self._display_from_local(path, local_in)
            self.mark_out = self._display_from_local(path, local_out)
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
        self._push_job(line, master=mark_master, snapshot=snapshot, selection=selection)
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

    def _push_job(self, text: str, master: str | None = None, snapshot: bool = True,
                  selection: dict | None = None) -> bool:
        """把一段「起-止」排进任务列表；同一段 + 同一主镜头不重复加。"""
        if not allow_run("add_job"):
            return False
        text = (text or "").strip()
        try:
            pairs = job_clock_ranges({"ranges": text, "master_selection": selection})
        except ValueError as exc:
            QMessageBox.warning(self, "时间段有误", str(exc))
            return False
        if not pairs:
            return False
        if master is None:
            master = self._mark_source()[0]
        if any(j.get("ranges") == text and (j.get("master") or "") == master
               and j.get("master_selection") == selection
               for j in self._jobs):
            self.lbl_mark.setText(f"{text} 已在任务列表里（换个终点或换主镜头会另排一条）")
            return False
        head = f"{format_clock(round(pairs[0][0]))} → {format_clock(round(pairs[0][1]))}"
        label = head + (f" 等 {len(pairs)} 段" if len(pairs) > 1 else "")
        if snapshot:
            self._snapshot()
        no = self._next_job_no()
        self._jobs.append({"ranges": text, "master": master, "no": no, "name": "",
                           "label": label, "count": len(pairs), "master_selection": selection})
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
        rows = sorted({i.row() for i in self.tbl_jobs.selectedIndexes()
                       if 0 <= i.row() < len(self._jobs)}, reverse=True)
        if not rows:
            QMessageBox.information(self, "提示", "先在任务列表里选一行（可按住 Ctrl 多选）。")
            return
        protected = self._protected_job_rows()
        available = [row for row in rows if row not in protected]
        if not available:
            QMessageBox.information(self, "删除所选任务", "所选任务已交给后台处理，请等处理结束。")
            return
        title = "删除所选任务" if available == rows else "删除所选任务（保留后台任务）"
        if not self._confirm_remove_jobs(available, title, keep_outputs_on_no=True):
            return
        self._delete_job_rows(available)
        self._select_job(min(available[-1], len(self._jobs) - 1) if self._jobs else None)
        self.log("info", f"已删除 {len(available)} 条任务，剩 {len(self._jobs)} 条")

    def clear_jobs(self) -> None:
        if not self._jobs:
            self._clear_track_selection()
            return
        protected = self._protected_job_rows()
        rows = [row for row in range(len(self._jobs)) if row not in protected]
        if not rows:
            QMessageBox.information(self, "清空任务列表", "列表中的任务已交给后台处理，请等处理结束。")
            return
        title = "清空其他任务（保留后台任务）" if protected else "清空任务列表"
        if not self._confirm_remove_jobs(rows, title, keep_outputs_on_no=True):
            return
        self._delete_job_rows(rows)
        self._clear_track_selection()
        self.log("info", f"已清除 {len(rows)} 条任务" if self._jobs else "已清空任务列表")

    def _protected_job_rows(self) -> set[int]:
        """已交给后台或正在启动的任务不能删除或改写。"""
        if self._jobs_running_in_other_set is not None:
            return set()
        rows = set(self._task_run_rows) if self._task_progress_active else set()
        if self._starting_job_row >= 0:
            rows.add(self._starting_job_row)
        return rows

    def _delete_job_rows(self, rows: list[int]) -> None:
        """压缩任务行时，同步重定位后台任务及其进度、结果和排队位置。"""
        self._remove_saved_job_rows(rows)
        self._snapshot()
        removed = set(rows)
        kept = [row for row in range(len(self._jobs)) if row not in removed]
        shifted = {old: new for new, old in enumerate(kept)}
        self._jobs[:] = [self._jobs[row] for row in kept]
        if self._jobs_running_in_other_set is None:
            self._remap_background_rows(shifted)
        waiting = self._waiting_set_output()
        if waiting:
            keep = {self._set_job_key(job, self.files) for job in self._jobs}
            waiting.requested = [(job, retry) for job, retry in waiting.requested
                                 if self._set_job_key(job, waiting.files) in keep]
            if not waiting.requested:
                self._set_work.remove(waiting)
            self._save_set_queue()
        self._checkpoint_running()
        self._job_geometry.clear()
        self._sync_jobs(preserve_progress=True)
        self._refresh_queue_progress()

    def _remap_background_rows(self, shifted: dict[int, int]) -> None:
        self._task_run_rows = [shifted[row] for row in self._task_run_rows if row in shifted]
        self._queue_rows = [shifted[row] for row in self._queue_rows if row in shifted]
        self._pending_job_rows = deque(shifted[row] for row in self._pending_job_rows if row in shifted)
        self._queue_file_done = {(shifted[row], camera) for row, camera in self._queue_file_done
                                 if row in shifted}
        self._starting_job_row = shifted.get(self._starting_job_row, -1)
        for values in (self._pending_retry_jobs, self._task_progress_values, self._task_results,
                       self._task_profiles, self._task_output_locations, self._task_issues,
                       self._task_result_roots):
            updated = {shifted[row]: value for row, value in values.items() if row in shifted}
            values.clear()
            values.update(updated)
    def _remove_saved_job_rows(self, rows: list[int]) -> None:
        """从每个相关素材套的恢复快照移除同一任务，保留其他已保存的条目。"""
        current = self._current_segment_output() if self.files else ""
        keys_by_root: dict[str, set[str]] = {}
        for row in rows:
            for root, _, identity in self._job_output_refs(row, current):
                keys_by_root.setdefault(root, set()).add(identity)
        for root, identities in keys_by_root.items():
            snapshot = self._read_set(batch_dir=root)
            if snapshot is None:
                continue
            files = snapshot.get("files")
            jobs = snapshot.get("jobs")
            if not isinstance(files, list) or not all(isinstance(p, str) for p in files) or not isinstance(jobs, list):
                continue
            kept = []
            for i, job in enumerate(jobs, 1):
                if isinstance(job, dict):
                    ref = task_output_ref(root, files, job, self._job_no(job, i))
                    known = {ref[2], *(item[2] for item in output_refs(job.get("output_refs")))}
                    if identities & known:
                        continue
                kept.append(job)
            if len(kept) != len(jobs):
                saved_context = {key: snapshot[key] for key in (
                    "active_file", "master_file", "active_tab", "selected_job_no",
                    "selected_segment", "timeline_view", "scan_records", "clock_errors", "task_states") if key in snapshot}
                marks = snapshot.get("marks") if marks_are_compatible(snapshot) else None
                ok, message = self._stage_set(kept, marks or {}, files, batch_dir=root,
                                                    context=saved_context)
                if not ok:
                    self.log("warn", f"未能更新删除后的任务快照：{root}（{message}）")

    def _confirm_remove_jobs(
            self, rows: list[int], title: str, *, keep_outputs_on_no: bool = False) -> bool:
        jobs = [self._jobs[row] for row in rows]
        if self._protected_job_rows().intersection(rows):
            QMessageBox.information(self, title, "这些任务已交给后台处理，请等处理结束后再删除。")
            return False
        buttons = QMessageBox.StandardButton
        answer = self._ask_delete_job_outputs(len(rows), title, keep_outputs_on_no=keep_outputs_on_no)
        if answer not in (buttons.Yes, buttons.No):
            return False
        if (self._protected_job_rows().intersection(rows)
                or any(row >= len(self._jobs) or self._jobs[row] is not job
                       for row, job in zip(rows, jobs))):
            QMessageBox.information(self, title, "任务状态已变化，请重新选择后再删除。")
            return False
        if answer == buttons.No and keep_outputs_on_no:
            return True
        if not self._trash_job_outputs(rows, title):
            return False
        if answer == buttons.No:
            current = self.tbl_jobs.currentRow()
            self._sync_jobs()
            self._select_job(current if current >= 0 else rows[0])
            return False
        return True

    def _ask_delete_job_outputs(
            self, count: int, title: str, *, keep_outputs_on_no: bool) -> QMessageBox.StandardButton:
        buttons = QMessageBox.StandardButton
        question = f"如何处理这 {count} 条任务及其输出？"
        no_action = "否：保留任务，只将对应输出移入回收站。"
        if keep_outputs_on_no:
            question = f"删除这 {count} 条任务时，是否同步删除对应的输出结果？"
            no_action = "否：只删除任务，保留对应输出。"
        return QMessageBox.question(
            self, title,
            f"{question}\n\n"
            "是：删除任务，将对应输出移入回收站。\n"
            f"{no_action}\n"
            "取消：保留任务和输出。",
            buttons.Yes | buttons.No | buttons.Cancel, buttons.Cancel)

    def _trash_job_outputs(self, rows: list[int], title: str, *, root: str = "",
                           background: Settings | None = None) -> bool:
        """仅回收可确认归属的任务输出，先回收媒体，再移除记录。"""
        try:
            current_root = root or self._current_segment_output()
            jobs = self._processing_jobs() if background else self._jobs
            files = self._active_paths if background else self.files
            output_busy = self._segmentation_output_busy()
            refs = []
            for row in rows:
                job = jobs[row]
                refs.extend(output_refs(job.get("output_refs")))
                previous = (self._execution_state.roots.get(row) if background
                            else self._task_result_roots.get(row))
                if files:
                    for location in {current_root, previous} - {None, ""}:
                        refs.append(task_output_ref(location, files, job, self._job_no(job, row + 1)))
            if output_busy:
                if not self._task_progress_active:
                    QMessageBox.information(self, title, "后台正在使用输出。可选择只删除任务，保留输出。")
                    return False
                active_names = set()
                running_jobs = self._processing_jobs()
                for row in self._task_run_rows:
                    if not 0 <= row < len(running_jobs):
                        continue
                    job = running_jobs[row]
                    name = task_storage_name(job, self._job_no(job, row + 1), job.get("ranges") or "")
                    active_names.add(name.casefold())
                active_root = os.path.normcase(os.path.realpath(self._last_batch))
                if any(action.casefold() in active_names
                       and os.path.normcase(os.path.realpath(location)) == active_root
                       for location, action, _ in refs):
                    QMessageBox.information(self, title, "所选输出与后台任务同名。可选择只删除任务，保留输出。")
                    return False
            media, records = collect_task_outputs(
                refs, frames_root=background.frames_output_root if background else self.ed_frames_out.text().strip(),
                sources=[*self.files, *self._active_paths]
                if self._jobs_running_in_other_set is not None or output_busy else files)
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            QMessageBox.warning(self, title, f"未能确认任务的输出路径，已保留任务。\n{exc}")
            return False
        return self._move_job_outputs_to_trash((media, records), title)

    def _move_job_outputs_to_trash(self, groups, title: str) -> bool:
        removed = 0
        for group in groups:
            failures = []
            for path in group:
                if not os.path.exists(path):
                    continue
                ok, _ = QFile.moveToTrash(str(path))
                if ok:
                    removed += 1
                else:
                    failures.append(str(path))
            if failures:
                QMessageBox.warning(
                    self, title, f"已移入回收站 {removed} 项，以下输出未能移入。"
                    "\n任务仍在列表中，可处理后重试。\n\n"
                    + "\n".join(failures[:8]) + ("\n……" if len(failures) > 8 else ""))
                return False
        self.log("info", f"任务输出已移入回收站 {removed} 项" if removed else "未找到可确认归属的任务输出")
        return True

    # ------------------------------------------------------ 任务表：改时间 / 批量主镜头 / 复制行
    def _jobs_context_menu(self, pos) -> None:
        """任务表右键：定位分段，以及切换主镜头、复制或删除选中行。"""
        rows = sorted({i.row() for i in self.tbl_jobs.selectedIndexes()})
        if not rows:
            return
        menu = QMenu(self)
        if len(rows) == 1:
            row = rows[0]
            parts = self._job_segment_indices(row)
            if parts:
                self._add_job_segment_actions(menu.addMenu("定位到分段"), row, parts)
                menu.addSeparator()
            if self._jobs_running_in_other_set is None and (
                    self._task_output_locations.get(row) or any(
                        issue.pending for issue in self._task_issues.get(row, {}).values())):
                open_output = menu.addAction("打开这条任务的输出目录")
                open_output.triggered.connect(lambda _checked=False, r=row: self._open_job_output(r))
        editable = len(set(rows) - self._protected_job_rows())
        sub = menu.addMenu(f"可编辑的 {editable} 条：主镜头设为")
        sub.setEnabled(bool(editable))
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
        protected = self._protected_job_rows()
        editable = [row for row in rows if 0 <= row < len(self._jobs) and row not in protected]
        if not editable:
            return
        self._snapshot()
        for row in editable:
            self._remember_job_output(row)
            self._jobs[row]["master"] = master
        self._sync_jobs(preserve_progress=True)
        who = camera_tag(master) if master else "自动"
        self.log("info", f"{len(editable)} 条任务的主镜头设为 {who}")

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
                j.pop("output_refs", None)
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
        if self._background_job_running() or self._protected_job_rows() or self._pending_job_rows:
            QMessageBox.information(self, "重置任务列表", "请等后台任务和排队任务结束后再重置。")
            return
        n = len(self._jobs)
        if n and not self._confirm_remove_jobs(list(range(n)), "重置任务列表"):
            return
        if n:
            self._remove_saved_job_rows(list(range(n)))
        self._snapshot()
        self._jobs.clear()
        self.clear_marks()
        self._sync_jobs()                    # 表格与四条轨道一起清，不等重算
        self._clear_track_selection()
        self.lbl_mark.setText("已重置：轨道段块、任务列表与首尾标记都已清空")
        self.status_label.setText("空闲")
        self.log("info", f"已重置（清掉 {n} 条任务、轨道段块与首尾标记）")

    def undo_job(self) -> None:
        """撤销上一步：首尾标记与任务列表一起回到操作前。"""
        if self._protected_job_rows() or self._pending_job_rows:
            self.status_label.setText("请等后台任务和排队任务结束后再撤销")
            return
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
        self._sync_background_view_state()
        self._refresh_task_summary()
        self.tbl_jobs.blockSignals(True)          # 重填期间别触发选中联动
        self._job_buttons = []
        try:
            self.tbl_jobs.setRowCount(len(self._jobs))
            for i, job in enumerate(self._jobs):
                values = [f"{self._job_no(job, i + 1):02d}",
                          job.get("name", ""),
                          job.get("label", ""),
                          camera_tag(job["master"]) if job.get("master") else "自动",
                          str(job.get("count", 1)),
                          self._task_progress_text(i)]
                for j, v in enumerate(values):
                    item = QTableWidgetItem(v)
                    if j in (0, 2, 4, 5):
                        font = self.tbl_jobs.font()
                        font.setFamilies(["Cascadia Mono", "Consolas", "Microsoft YaHei UI"])
                        item.setFont(font)
                    if j in (0, 2, 3):
                        item.setForeground(QColor("#a6b2c2"))
                    if j == 1:
                        item.setToolTip(
                            f"{v}\n双击编辑名称" if v else "双击编辑名称")
                    elif j == 2:
                        help_text = "双击编辑内置时间；多段用逗号或换行分隔。"
                        item.setToolTip(
                            f"{job.get('ranges') or v}\n\n{help_text}" if v else help_text)
                    elif j == 4:
                        if job.get("count", 1) > 1:
                            item.setForeground(QColor("#8dbdff"))
                            item.setToolTip("点击查看各段，或右键选择「定位到分段」")
                        else:
                            item.setToolTip("点击定位到本任务的起点")
                    elif j == 5:
                        attached = (self._jobs_running_in_other_set is None
                                    or self._viewing_background_set())
                        item.setToolTip("点击查看各镜头的结果" if attached and self._task_issues.get(i)
                                        else "上次输出已完成，点击打开这条任务的成品目录"
                                        if attached and self._task_results.get(i) == "completed"
                                        else "显示任务的处理进度或最终结果")
                        item.setIcon(self._status_dot(v))
                    # 名称、时间段直接双击就地编辑，其余列保持只读
                    if j in (1, 2):
                        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
                    else:
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if j in (0, 3):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    elif j in (4, 5):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    if j == 0:
                        warnings = self._job_findings(job)
                        if warnings:
                            item.setText(f"{v} ⚠")
                            item.setForeground(QColor("#ffb24e"))
                            item.setToolTip("\n".join(warnings[:30]))
                    self.tbl_jobs.setItem(i, j, item)
                button = QPushButton("开始")
                button.setProperty("rowAction", True)
                button.setFixedHeight(24)
                button.setToolTip(
                    "只处理这一条已选好的任务，不等待其他任务。")
                # 刷新任务表会重建行按钮；用 pressed 而不是 clicked，
                # 保证鼠标按下后即使 cellWidget 被替换，首次点击也不会丢失。
                button.pressed.connect(
                    lambda _checked=False, row=i: self._job_row_action(row))
                self.tbl_jobs.setCellWidget(i, 6, button)
                self._job_buttons.append(button)
            self._sync_job_buttons()
        finally:
            self.tbl_jobs.blockSignals(False)

    def _status_dot(self, status: str) -> QIcon:
        if status in ("完成", "completed", "已解决", "100%"):
            color = "#59c49b"
        elif status in ("失败", "failed", "待调整", "部分失败"):
            color = "#e9757e"
        elif status in ("排队", "已排队", "重复", "已停止", "stopped"):
            color = "#d5a454"
        elif status in ("处理中", "启动中…") or status.endswith("%") and status != "0%":
            color = "#6e9ffc"
        else:
            color = "#8593a5"
        if color not in self._status_dots:
            dot = QPixmap(10, 10)
            dot.fill(Qt.GlobalColor.transparent)
            painter = QPainter(dot)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(color))
            painter.drawEllipse(2, 2, 6, 6)
            painter.end()
            self._status_dots[color] = QIcon(dot)
        return self._status_dots[color]

    def _job_row_action(self, row: int) -> None:
        if not allow_run("job_row_action"):
            return
        if (row == self._running_job_row()
                and (self._jobs_running_in_other_set is None
                     or self._viewing_background_set())):
            self.toggle_pause()
            return
        self.start_job_one(row)

    def _open_job_output(self, row: int) -> None:
        if (self._jobs_running_in_other_set is not None
                and not self._viewing_background_set()):
            return
        for issue in self._task_issues.get(row, {}).values():
            path = pending_output_dir(issue.folder) if issue.pending and issue.folder else ""
            if path:
                QDesktopServices.openUrl(QUrl.fromLocalFile(path))
                return
        for root, meta in self._task_output_locations.get(row, []):
            payload = load_payload(meta)
            for entry in rows_from_payload(payload or {}):
                path = os.path.join(root, entry.rel_path)
                if os.path.isfile(path):
                    QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path)))
                    return
        self.log("warn", "找不到这条任务的成品文件。")

    def _show_task_edit_error(self, item, old: str, message: str) -> None:
        self.tbl_jobs.blockSignals(True)
        item.setText(old)
        item.setData(_EDIT_ERROR_ROLE, message)
        item.setToolTip(message)
        self.tbl_jobs.blockSignals(False)
        self.status_label.setText(message)
        rect = self.tbl_jobs.visualItemRect(item)
        QToolTip.showText(self.tbl_jobs.viewport().mapToGlobal(rect.bottomLeft()),
                          message, self.tbl_jobs.viewport(), rect)

    def _on_job_item_changed(self, item) -> None:
        """名称/时间段在当前单元格内提交，非法值立即回退。"""
        if item is None or item.column() not in (1, 2):
            return
        row = item.row()
        if not (0 <= row < len(self._jobs)):
            return
        job = self._jobs[row]
        old = str(job.get("name") if item.column() == 1
                  else job.get("ranges") or "")
        if row in self._protected_job_rows():
            previous = old if item.column() == 1 else job.get("label", old)
            self._show_task_edit_error(item, previous, "任务已交给后台处理，请等处理完成后再编辑。")
            return
        raw = item.text().strip()
        if item.column() == 1:
            name, err = self._check_job_name(raw)
            if err:
                self._show_task_edit_error(item, old, err)
                return
            if name == old:
                return
            self._snapshot()
            self._remember_job_output(row)
            job["name"] = name
            self.log("info", f"任务 {self._job_no(job, row + 1):02d} 名称改为 {name}")
            self.status_label.setText("任务名称已修改")
        else:
            text = " ".join(raw.replace("→", "-").replace("—", "-").split())
            if not text:
                self._show_task_edit_error(item, job.get("label", old), "请输入时间段。")
                return
            if text == old.strip():
                return
            try:
                pairs = parse_clock_ranges(text)
            except ValueError as exc:
                self._show_task_edit_error(item, job.get("label", old), str(exc))
                return
            if not pairs:
                self._show_task_edit_error(item, job.get("label", old), "没读到有效的时间段。")
                return
            self._snapshot()
            self._remember_job_output(row)
            job["ranges"] = text
            job.pop("master_selection", None)
            job["label"] = self._range_label(text, True)
            job["count"] = len(pairs)
            self.log("info", f"任务 {self._job_no(job, row + 1):02d} 时间段改为 {job['label']}")
            self.status_label.setText("任务时间段已修改")
        self._sync_jobs()
        self._resync_selection()

    # ------------------------------------------------------------ 任务命名
    def _number_duplicate_jobs(self) -> None:
        protected = self._protected_job_rows()
        for row, name in enumerate(numbered_task_names(self._jobs, protected)):
            job = self._jobs[row]
            if row not in protected and name and name != task_storage_name(job, row + 1, ""):
                self._remember_job_output(row)
                job["name"] = name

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
        protected = self._protected_job_rows()
        pairs = [(r, n) for r, n in zip(rows, names)
                 if n.strip() and 0 <= r < len(self._jobs) and r not in protected]
        real = [(r, n) for r, n in pairs if (self._jobs[r].get("name") or "") != n]
        if not real:
            self.log("info", "选择的名称和现在一样，没有改动")
            return 0
        self._snapshot()
        for row, name in real:
            self._remember_job_output(row)
            self._jobs[row]["name"] = name
        self._sync_jobs()
        self._resync_selection()
        for row, name in real:
            self.log("info", f"任务 {self._job_no(self._jobs[row], row + 1):02d} ← {name}")
        self.log("ok", f"已逐条命名 {len(real)} 条任务（来源：{sheet}）")
        self.status_label.setText(f"已命名 {len(real)} 条任务")
        return len(real)

    def pick_structured_task_names(self) -> None:
        if not self._jobs:
            QMessageBox.information(self, "批量取名", "请先添加任务。")
            return
        protected = self._protected_job_rows()
        rows = [row for row in range(len(self._jobs)) if row not in protected]
        if not rows:
            QMessageBox.information(self, "批量取名", "任务已交给后台处理，请等处理结束。")
            return
        history = clean_action_history(self.settings.batch_name_history)
        self.settings.batch_name_history = history

        def recent(key):
            values = history.get(key)
            return [value for value in values if isinstance(value, str) and value.strip()
                    ][:30] if isinstance(values, list) else []

        site_history = recent("site")
        weather_history = recent("weather")
        preset_defaults = {"action": _BATCH_ACTIONS, "site": _BATCH_SITES,
                           "weather": _BATCH_WEATHER}

        def hidden_presets(key: str) -> set[str]:
            values = self.settings.batch_name_hidden
            values = values.get(key) if isinstance(values, dict) else None
            return {value for value in values if isinstance(value, str)
                    } if isinstance(values, list) else set()

        def presets(key: str) -> list[str]:
            hidden = hidden_presets(key)
            return [value for value in preset_defaults[key] if value not in hidden]

        known_weather = set(_BATCH_WEATHER) | set(weather_history)
        known_sites = set(_BATCH_SITES) | set(site_history)
        names = []
        for job in self._jobs:
            parts = str(job.get("name") or "").split("_", 2)
            parts[0] = action_base(parts[0])
            if (len(parts) == 3 and parts[2] not in known_weather
                    and (parts[1] in known_weather or parts[2] in known_sites)):
                parts[1], parts[2] = parts[2], parts[1]
            names.append(parts)
        dlg = QDialog(self)
        dlg.setWindowTitle("批量取名")
        dlg.resize(800, min(520, max(250, 165 + len(self._jobs) * 32)))
        layout = QVBoxLayout(dlg)
        shared = QHBoxLayout()
        layout.addLayout(shared)

        def editable(values, initial):
            combo = QComboBox()
            combo.setEditable(True)
            combo.addItems(list(dict.fromkeys(values)))
            combo.setEditText(initial)
            combo.lineEdit().setToolTip("可直接输入；右键可删除历史项/预置项")
            return combo

        current = self.tbl_jobs.currentRow()
        first = names[current if 0 <= current < len(names) else rows[0]]
        default_site = (site_history[0] if site_history else
                        (first[1] if len(first) == 3 else ""))
        default_weather = (weather_history[0] if weather_history else
                           (first[2] if len(first) == 3 else ""))
        scene = editable(
            [*site_history, *presets("site"), *(n[1] for n in names if len(n) == 3)],
            default_site)
        weather = editable(
            [*weather_history, *presets("weather"), *(n[2] for n in names if len(n) == 3)],
            default_weather)
        for text, combo in (("场地", scene), ("天气", weather)):
            shared.addWidget(QLabel(text))
            shared.addWidget(combo, 1)
        table = QTableWidget(len(self._jobs), 6, dlg)
        table.setHorizontalHeaderLabels(["编号", "名称", "时间段", "主镜头", "段数", "总进度"])
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setDefaultSectionSize(32)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setAlternatingRowColors(True)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(table, 1)

        choices = [*presets("action"), *recent("action"), *(n[0] for n in names if n[0])]
        edits, result = [], []
        for row, job in enumerate(self._jobs):
            values = (f"{self._job_no(job, row + 1):02d}", job.get("name") or "",
                      job.get("label") or job.get("ranges") or "",
                      camera_tag(job["master"]) if job.get("master") else "自动",
                      str(job.get("count", 1)), self._task_progress_text(row))
            for col, value in enumerate(values):
                if col == 1 and row not in protected:
                    action = editable(choices, names[row][0])
                    action.lineEdit().setPlaceholderText("选择或输入动作")
                    table.setCellWidget(row, col, action)
                    edits.append(action)
                else:
                    item = QTableWidgetItem(str(value))
                    if col in (0, 3, 4, 5):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    table.setItem(row, col, item)
        history_widgets = {"action": edits, "site": [scene], "weather": [weather]}

        def remove_option(key: str, text: str) -> None:
            history_now = self.settings.batch_name_history
            history_now = history_now if isinstance(history_now, dict) else {}
            values = history_now.get(key)
            kept = ([value for value in values
                     if isinstance(value, str) and value != text]
                    if isinstance(values, list) else [])
            self.settings.batch_name_history = {**history_now, key: kept}
            if text in preset_defaults.get(key, ()):
                hidden_now = self.settings.batch_name_hidden
                hidden_now = hidden_now if isinstance(hidden_now, dict) else {}
                old = hidden_now.get(key)
                old = [value for value in old if isinstance(value, str)] if isinstance(old, list) else []
                self.settings.batch_name_hidden = {
                    **hidden_now, key: list(dict.fromkeys([*old, text]))}
            save_settings(self.settings)
            for widget in history_widgets.get(key, []):
                for index in range(widget.count() - 1, -1, -1):
                    if widget.itemText(index) == text:
                        widget.removeItem(index)
                if widget.currentText().strip() == text:
                    widget.setEditText("")
            refresh()

        def restore_presets(key: str) -> None:
            hidden_now = self.settings.batch_name_hidden
            if isinstance(hidden_now, dict) and key in hidden_now:
                hidden_now = {k: v for k, v in hidden_now.items() if k != key}
                self.settings.batch_name_hidden = hidden_now
                save_settings(self.settings)
            for widget in history_widgets.get(key, []):
                for value in preset_defaults.get(key, ()):
                    if widget.findText(value) < 0:
                        widget.addItem(value)
            refresh()

        def attach_history_menu(combo: QComboBox, key: str) -> None:
            def show_for(text: str, global_pos) -> None:
                text = (text or "").strip()
                menu = QMenu(combo)
                is_preset = text in preset_defaults.get(key, ())
                label = ("删除预置项" if is_preset else "删除历史项") if text else "删除选项"
                action = menu.addAction(f"{label}「{text}」" if text else label)
                action.setEnabled(bool(text))
                action.triggered.connect(lambda: remove_option(key, text))
                menu.addSeparator()
                reset = menu.addAction("恢复默认预置")
                reset.setEnabled(bool(hidden_presets(key)))
                reset.triggered.connect(lambda: restore_presets(key))
                menu.exec(global_pos)

            combo.lineEdit().setContextMenuPolicy(
                Qt.ContextMenuPolicy.CustomContextMenu)

            def show_line_menu(pos) -> None:
                show_for(combo.currentText(), combo.lineEdit().mapToGlobal(pos))

            combo.lineEdit().customContextMenuRequested.connect(show_line_menu)
            # 下拉列表里的预置/历史项也要能右键删除，而不是只认输入框当前文字。
            view = combo.view()
            if view is not None:
                view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

                def show_list_menu(pos) -> None:
                    index = view.indexAt(pos)
                    text = str(index.data() or "") if index.isValid() else combo.currentText()
                    show_for(text, view.viewport().mapToGlobal(pos))

                view.customContextMenuRequested.connect(show_list_menu)

        for key, widgets in history_widgets.items():
            for widget in widgets:
                attach_history_menu(widget, key)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        confirm = buttons.button(QDialogButtonBox.StandardButton.Ok)
        confirm.setText("确认取名")
        confirm.setAutoDefault(False)
        confirm.setDefault(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)

        def refresh():
            result.clear()
            site_text, weather_text = scene.currentText().strip(), weather.currentText().strip()
            valid = True
            for row, action in zip(rows, edits):
                text = action_base(action.currentText())
                name, error = ("", "")
                if text:
                    if site_text and weather_text:
                        name, error = self._check_job_name("_".join((text, site_text, weather_text)))
                        original = self._jobs[row].get("name") or ""
                        old_action, sep, rest = original.partition("_")
                        if name == action_base(old_action) + sep + rest:
                            name = original
                    else:
                        error = "请填写场地和天气"
                action.setToolTip(error or name or "选择或输入动作，留空可跳过")
                valid = valid and not error
                result.append(name)
            confirm.setEnabled(valid and any(result))

        for combo in [weather, scene, *edits]:
            combo.editTextChanged.connect(refresh)
        for i, edit in enumerate(edits[:-1]):
            edit.lineEdit().returnPressed.connect(lambda i=i: edits[i + 1].lineEdit().setFocus())
        refresh()
        if dlg.exec() == QDialog.DialogCode.Accepted and confirm.isEnabled():
            self._apply_picked_names(rows, result, "动作、场地、天气")
            selections = {"action": edits, "site": [scene], "weather": [weather]}
            self.settings.batch_name_history = {
                key: list(dict.fromkeys([*(value for widget in widgets if (value := widget.currentText().strip())),
                                         *recent(key)]))[:30]
                for key, widgets in selections.items()
            }
            save_settings(self.settings)

    def pick_task_names(self) -> None:
        """从拍摄表批量取名。

        流程：选拍摄表 → 弹窗中为每条任务单独选名称 → 确定后一次性写入。
        · 始终列出当前任务列表的全部任务，不受表格选中行影响
        · 每条任务必须选一个名称；允许多条任务选择同一个名称
        · 手动单条改名走名称列双击
        """
        if not self._jobs:
            QMessageBox.information(self, "提示", "任务列表是空的，先排任务再取名。")
            return
        rows = list(range(len(self._jobs)))
        scope = f"当前任务列表共 {len(rows)} 条"
        remembered = os.path.expandvars(self.settings.task_sheet_path).strip()
        if remembered and os.path.isfile(remembered):
            path = remembered
            self.log("info", f"使用已保存的拍摄表：{path}")
        else:
            root = (os.path.dirname(remembered) if remembered
                    else self.settings.last_input_dir
                    or self.ed_out.text().strip() or output_root())
            dlg_pick = _TaskSheetPickDialog(
                self, remembered or root, self.settings.task_sheet_pinned)
            if dlg_pick.exec() != QDialog.DialogCode.Accepted:
                return
            path = dlg_pick.selected_path()
            if dlg_pick.remember():
                self.settings.task_sheet_pinned = True
            self.settings.task_sheet_path = (
                path if self.settings.task_sheet_pinned else "")
            self.settings.last_input_dir = os.path.dirname(path)
            save_settings(self.settings)
        try:
            names, notes = read_task_names(path)
        except Exception as exc:  # noqa: BLE001
            if remembered and not self.settings.task_sheet_pinned:
                self.settings.task_sheet_path = ""
                save_settings(self.settings)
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
        initial_names = [str(self._jobs[r].get("name") or "") for r in rows]
        dlg = _NamePickDialog(
            self, usable, targets, os.path.basename(path), scope,
            initial_names)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        picked = dlg.picked_names()
        if len(picked) != len(rows):
            return
        self._apply_picked_names(rows, picked, os.path.basename(path))

    def start_job(self) -> None:
        """一个按钮跑完整流程：分段 → 抽帧（抽帧可在「抽帧」页关掉）。"""
        if not allow_run("start_job"):
            return
        if self._needs_set_output_queue():
            self.start_unstarted_jobs()
            return
        if self._task_is_running():
            if not self._jobs:
                self.log("warn", "已有任务正在处理，任务列表为空，无法排队。")
                return
            self._enqueue_job_rows(range(len(self._jobs)))
            self.log("info", f"全部 {len(self._jobs)} 条任务已加入队列")
            return
        self._start_task("both")

    def _confirm_retry(self, job, files, folder) -> bool:
        label = os.path.basename(folder) or (os.path.basename(os.path.dirname(files[0])) if files else "")
        identity = self._set_job_key(job, files)
        accepted = QMessageBox.question(
            self, "重试任务", f"是否删除这条任务的旧输出并重新处理？\n\n"
            f"{label} · 任务 {self._job_no(job)} · {job.get('name', '')}\n"
            f"{job.get('ranges', '')}\n\n"
            "是：开始重试时将本条任务的旧视频、图片和记录移入回收站。\n"
            "否：保留旧输出，取消本次重试。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

        approval = (self._merge_set_key(folder), identity)
        if accepted:
            self._retry_approvals.add(approval)
        else:
            self._retry_approvals.discard(approval)
        return accepted

    def _confirm_visible_retry(self, row: int) -> bool:
        job = self._jobs[row]
        files = tuple(self.files)
        folder = self._output_root_for_current_set()
        identity = self._set_job_key(job, files)
        return (self._confirm_retry(job, files, folder)
                and row < len(self._jobs) and self._jobs[row] is job
                and self._set_job_key(job, self.files) == identity
                and self._output_root_for_current_set() == folder
                and row not in self._protected_job_rows())

    def start_job_one(self, row: int) -> None:
        """只启动任务表里指定的一行，不等其他任务。"""
        if not allow_run("start_job_one"):
            return
        if not (0 <= row < len(self._jobs)):
            return
        if self._needs_set_output_queue():
            self._enqueue_set_output([row], batch=False)
            return
        job = self._jobs[row]
        retry = self._task_results.get(row) in ("completed", "pending", "failed", "stopped")
        if retry and not self._confirm_visible_retry(row):
            return
        if self._batch_run_paused and not self._task_is_running() and row in self._pending_job_rows:
            previous = self._pending_retry_jobs.pop(row, None)
            if previous is not None and previous is not job:
                self.log("warn", "排队重试的任务已变更，请重新选择")
                return
            self._pending_job_rows.remove(row)
            retry = retry or previous is not None
        if self._task_is_running():
            self._show_job_starting(row)
            self._enqueue_job_rows([row])
            if retry and row in self._pending_job_rows:
                self._pending_retry_jobs[row] = job
            self._checkpoint_running()
            self._starting_job_row = -1
            self._refresh_jobs()
            ui_row = self._task_ui_row(self._current_task_index)
            if row == ui_row and self._background_job_running():
                return
            self.log("info", f"任务 {self._job_no(self._jobs[row], row + 1):02d} 已加入队列")
            self.status_label.setText(
                f"任务 {self._job_no(self._jobs[row], row + 1):02d} 已排队")
            return
        self._start_job_with_feedback(row, retry=retry)

    def _needs_set_output_queue(self) -> bool:
        return (self._jobs_running_in_other_set is not None
                or self._waiting_set_output() is not None
                or ((self._scan_busy() or self._set_work) and not
                    (self._task_progress_active or self._pending_job_rows)))

    def _set_output_rows(self) -> set[int]:
        waiting = self._waiting_set_output()
        if waiting is None:
            return set()
        # 同一列表内已在恢复时重新绑定，刷新单元格时避免反复解析磁盘路径。
        if self._jobs is waiting.jobs:
            queued = {id(job) for job, _ in waiting.requested}
            return {row for row, job in enumerate(self._jobs) if id(job) in queued}
        keys = {self._set_job_key(job, waiting.files) for job, _ in waiting.requested}
        return {row for row, job in enumerate(self._jobs)
                if self._set_job_key(job, self.files) in keys}

    def _unstarted_job_rows(self) -> list[int]:
        queued = self._set_output_rows()
        if self._jobs_running_in_other_set is not None:
            return [row for row in range(len(self._jobs)) if row not in queued and row not in self._task_results]
        unavailable = (self._protected_job_rows() | set(self._pending_job_rows)
                       | set(self._task_results) | queued)
        return [row for row in range(len(self._jobs)) if row not in unavailable]

    def _enqueue_set_output(self, rows: list[int], *, batch: bool) -> None:
        waiting = self._waiting_set_output()
        if waiting is not None:
            self._dedupe_output_requested(waiting)
        root = self.ed_out.text().strip() or output_root()
        folder = self._output_root_for_current_set(root)
        if folder == root:
            try:
                folder = source_set_dir(root, self.files, create=True)
            except OSError as exc:
                self.log("error", f"无法创建素材套目录：{exc}")
                return
        queued = self._set_output_rows()
        requested = []
        for row in rows:
            if row in queued:
                continue
            saved = self._read_saved_job_result(row, folder)
            retry = (self._task_results.get(row) in ("completed", "pending", "failed", "stopped")
                     or (saved is not None and saved[0].result in ("completed", "pending", "failed", "stopped")))
            if batch and (saved is not None or retry):
                continue
            if retry and not self._confirm_visible_retry(row):
                continue
            requested.append((self._jobs[row], retry))
        if not requested:
            self.log("info", "当前套没有未开始的任务")
            return
        if not self._save_set_tasks(folder, self._jobs):
            return
        # 确认弹窗期间后台可能已取走原先的整批任务。
        waiting = self._waiting_set_output()
        if waiting is None:
            settings = replace(self._low_spec_run_settings(self.collect_settings()))
            waiting = _SetOutput(tuple(self.files), folder, self._jobs, [], settings)
            self._set_work.append(waiting)
        waiting.batch = waiting.batch or batch
        if batch and self.settings.fine_clock_before_start:
            waiting.fine_path = self.cur_path
        waiting.requested.extend(requested)
        self._dedupe_output_requested(waiting)
        self._save_set_queue()
        self._refresh_source_set_header()
        self.log("info", f"「{os.path.basename(waiting.folder)}」{len(requested)} 条任务已排队")
        self._refresh_jobs()
        self._continue_work_queue()

    def _dedupe_output_requested(self, work: _SetOutput) -> int:
        """同一套同一任务只留一个排队身份，防止重复点开始把队列翻倍。"""
        seen: set[str] = set()
        unique = []
        removed = 0
        for job, retry in work.requested:
            key = self._set_job_key(job, work.files)
            if key in seen:
                removed += 1
                continue
            seen.add(key)
            unique.append((job, retry))
        if removed:
            work.requested = unique
            self.log("info", f"已清理 {removed} 条重复排队任务："
                             f"{os.path.basename(work.folder)}")
        return removed

    def _normalize_set_work_queue(self) -> int:
        """合并同套重复输出批次，并去掉批次内部重复任务。"""
        merged: list[_SetScan | _SetOutput | _SetMerge] = []
        output_by_set: dict[str, _SetOutput] = {}
        original_count = len(self._set_work)
        removed = 0
        changed = False
        for work in self._set_work:
            if not isinstance(work, _SetOutput):
                merged.append(work)
                continue
            removed += self._dedupe_output_requested(work)
            key = (os.path.normcase(os.path.abspath(work.folder)),) + tuple(
                sorted(os.path.normcase(os.path.abspath(path))
                       for path in work.files))
            existing = output_by_set.get(str(key))
            if existing is None:
                output_by_set[str(key)] = work
                merged.append(work)
                continue
            before = len(existing.requested)
            by_key = {self._set_job_key(job, existing.files): job for job in existing.jobs}
            for job, retry in work.requested:
                identity = self._set_job_key(job, work.files)
                if identity not in by_key:
                    existing.jobs.append(job)
                    by_key[identity] = job
                existing.requested.append((by_key[identity], retry))
            self._dedupe_output_requested(existing)
            existing.batch = existing.batch or work.batch
            existing.fine_path = existing.fine_path or work.fine_path
            removed += max(0, before + len(work.requested)
                           - len(existing.requested))
            changed = True
        total_changes = removed + max(0, original_count - len(merged))
        if changed or total_changes:
            self._set_work = deque(merged)
        return total_changes

    def _claim_queued_output(self, folder: str, files, jobs: list[dict]) -> int:
        """前台开始的任务从跨套队列中认领，避免同套重复再跑一遍。"""
        folder_key = os.path.normcase(os.path.abspath(folder))
        started = {self._set_job_key(job, files) for job in jobs}
        if not started:
            return 0
        kept: deque[_SetScan | _SetOutput | _SetMerge] = deque()
        removed = 0
        changed = False
        for work in self._set_work:
            if (not isinstance(work, _SetOutput)
                    or os.path.normcase(os.path.abspath(work.folder)) != folder_key
                    or {os.path.normcase(os.path.abspath(path))
                        for path in work.files}
                    != {os.path.normcase(os.path.abspath(path)) for path in files}):
                kept.append(work)
                continue
            self._dedupe_output_requested(work)
            remaining = []
            for job, retry in work.requested:
                if self._set_job_key(job, work.files) in started:
                    removed += 1
                    changed = True
                else:
                    remaining.append((job, retry))
            if remaining:
                work.requested = remaining
                kept.append(work)
            else:
                changed = True
        if changed:
            self._set_work = kept
            self._save_set_queue()
            self._refresh_source_set_header()
        if removed:
            self.log("info", f"已认领 {removed} 条原排队任务，不再重复放入队列："
                             f"{os.path.basename(folder)}")
        return removed

    def start_unstarted_jobs(self) -> None:
        rows = self._unstarted_job_rows()
        if not rows:
            return
        if not self.files:
            QMessageBox.information(self, "开始处理", "请先添加素材。")
            return
        if self.settings.fine_clock_before_start and self.cur_path not in self.files:
            QMessageBox.information(self, "精扫跳时", "请先选中要精扫的镜头。")
            return
        if self._needs_set_output_queue() or self.settings.fine_clock_before_start:
            self._enqueue_set_output(rows, batch=True)
            return
        appending = self._batch_controls_background() or self.worker is not None or bool(self._pending_job_rows)
        self._batch_run_active = True
        if not appending:
            self._batch_run_paused = False
            self._batch_queue_paused = False
            self.btn_queue_pause.setText("暂停队列")
        self._enqueue_job_rows(rows)
        self.log("info", f"已将 {len(rows)} 条未开始的任务加入队列")
        self._continue_work_queue()

    def _on_task_run_control(self) -> None:
        if self._unstarted_job_rows() or not self._batch_controls_background():
            self.start_unstarted_jobs()
            return
        self._batch_run_paused = not self._batch_run_paused
        self._set_worker_paused(self._batch_run_paused)
        if not self._batch_run_paused:
            self._continue_work_queue()
        self._sync_job_buttons()

    def stop_output_set(self) -> None:
        if not allow_run("stop_output_set"):
            return
        if not (self._task_progress_active or self._pending_job_rows):
            return
        folder = self._last_batch if self._background_session else self._output_root_for_current_set()
        self._drop_set_work(_SetOutput, folder)
        self._queue_rows = [row for row in self._queue_rows if row not in self._pending_job_rows]
        self._pending_job_rows.clear()
        self._pending_retry_jobs.clear()
        self._batch_run_paused = self._batch_queue_paused = False
        self._discard_ahead()
        if self.worker is not None and self._task_progress_active:
            self.worker.cancel(force_cleanup=False)
        self._save_set_queue()
        self._sync_job_buttons()
        self.log("info", f"停止本套输出：{folder}")
        if self.worker is None:
            QTimer.singleShot(0, self._continue_work_queue)

    def _discard_ahead(self):
        if self._ahead is not None:
            self._ahead.cancel()
            self._ahead = None

    def toggle_batch_queue_pause(self) -> None:
        """只暂停本套后续任务，当前分段/抽帧进程继续完成。"""
        if not self.worker and not self._pending_job_rows:
            return
        self._batch_queue_paused = not self._batch_queue_paused
        if self._batch_queue_paused:
            self._discard_ahead()
            self.btn_queue_pause.setText("继续队列")
            self.status_label.setText(
                f"后续任务已暂停：当前任务继续，{len(self._pending_job_rows)} 条等待")
        else:
            self.btn_queue_pause.setText("暂停队列")
            self.status_label.setText("后续任务队列已继续")
            self._continue_work_queue()
        self._sync_task_run_controls()
        self._refresh_source_set_header()

    def _batch_controls_background(self) -> bool:
        return self._batch_run_active and self._jobs_running_in_other_set is None

    def _sync_task_run_controls(self) -> None:
        worker = self.worker
        stopping = worker is not None and getattr(worker, "cancelled", False) is True
        if self._last_batch and self._task_progress_active:
            self.btn_output_stop.setToolTip(f"停止「{os.path.basename(self._last_batch)}」输出，其他套继续")
        self.btn_output_stop.setEnabled(bool(self._task_progress_active or self._pending_job_rows)
                                        and not stopping)
        has_unstarted = bool(self._unstarted_job_rows())
        if has_unstarted or not self._batch_controls_background():
            waiting = self._waiting_set_output() is not None
            self.btn_start_unstarted.setText("任务已排队" if waiting and not has_unstarted else "开始处理")
            self.btn_start_unstarted.setToolTip(
                "仅追加当前套未开始的任务，保留当前处理和队列的暂停状态。"
                if self._batch_controls_background() else "按列表顺序处理当前套所有未开始的任务。")
            self.btn_start_unstarted.setEnabled(has_unstarted)
            queue_paused = self._batch_queue_paused
            self.btn_queue_pause.setText("继续队列" if queue_paused else "暂停队列")
            self.btn_queue_pause.setEnabled(bool(self.worker or self._pending_job_rows))
        else:
            paused = self._batch_run_paused
            self.btn_start_unstarted.setText("继续处理" if paused else "暂停任务")
            self.btn_start_unstarted.setToolTip(
                "继续原批次，当前进程会从暂停位置接着跑。"
                if paused else "立即挂起当前进程，保留现场以便继续。")
            self.btn_start_unstarted.setEnabled(not stopping)
            self.btn_queue_pause.setText(
                "继续队列" if self._batch_queue_paused else "暂停队列")
            self.btn_queue_pause.setEnabled(bool(self._pending_job_rows) and not stopping)

    def _show_job_starting(self, row: int) -> None:
        """按钮按下后先给出可见反馈，校验或建后台对象期间不像是没反应。"""
        if not (0 <= row < len(self._jobs)):
            return
        no = self._job_no(self._jobs[row], row + 1)
        self._starting_job_row = row
        self.status_label.setText(f"正在启动任务 {no:02d}…")
        item = self.tbl_jobs.item(row, 5)
        if item is not None:
            item.setText("启动中…")
            item.setToolTip("正在校验参数并创建后台任务")
        button = self.tbl_jobs.cellWidget(row, 6)
        if isinstance(button, QPushButton):
            button.setText("进行")
            button.setEnabled(False)
            button.setStyleSheet("color:#717983;")
        QApplication.processEvents(
            QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

    def _finish_job_start_feedback(self, success: bool) -> None:
        row = self._starting_job_row
        self._starting_job_row = -1
        if success or not (0 <= row < len(self._jobs)):
            return
        no = self._job_no(self._jobs[row], row + 1)
        if self._set_work:
            QTimer.singleShot(0, self._continue_work_queue)
        self.status_label.setText(f"任务 {no:02d} 启动失败")
        self._refresh_task_progress_cell(row)
        self._sync_job_buttons()

    def _start_job_with_feedback(self, row: int, *, retry: bool = False) -> None:
        retry_job = self._jobs[row] if retry else None
        self._show_job_starting(row)
        if retry:
            if row >= len(self._jobs) or self._jobs[row] is not retry_job:
                self._finish_job_start_feedback(False)
                self.log("warn", "重试的任务已变更，已跳过该项")
                return
            self._start_task("both", only_row=row, replace_previous=True)
        else:
            self._start_task("both", only_row=row)
        self._finish_job_start_feedback(self.worker is not None)

    def _background_job_running(self) -> bool:
        return (self.worker is not None or self._join_task is not None
                or self._merge_probe_pool is not None or bool(self._merge_active)
                or self._repair_task is not None or self._audit_task is not None)

    def _segmentation_output_busy(self) -> bool:
        """整套分段/抽帧输出是否仍在使用输出资源。"""
        return (self.worker is not None or self._repair_task is not None
                or self._audit_task is not None or self._batch_run_active)

    def _scan_busy(self) -> bool:
        return bool(self._rescan_inflight or self._rescan_queue or self._full_clock_inflight)

    def _task_is_running(self) -> bool:
        return self._background_job_running() or self._scan_busy()

    def _processing_jobs(self) -> list[dict]:
        jobs = self._jobs_running_in_other_set
        return self._jobs if jobs is None else jobs

    def _task_eta_rate(self) -> float:
        rates = [float(profile["elapsed"]) / float(profile["span"])
                 for profile in self._task_profiles.values()
                 if float(profile.get("span") or 0.0) > 0
                 and float(profile.get("elapsed") or 0.0) > 0]
        if rates:
            return sum(rates) / len(rates)
        return self.settings.eta_seconds_per_span

    def _task_work_weight(self, row: int, rate: float | None = None) -> float:
        """任务成本估计：已跑过的任务用实测，未跑任务用内容时长+固定开销。"""
        jobs = self._processing_jobs()
        if not (0 <= row < len(jobs)):
            return 1.0
        profile = self._task_profiles.get(row)
        if profile and float(profile.get("elapsed") or 0.0) > 0:
            return max(1.0, float(profile["elapsed"]))
        job = jobs[row]
        selection = marked_master_range(job)
        try:
            pairs = job_clock_ranges(job)
        except (TypeError, ValueError):
            pairs = []
        spans = [selection[1]] if selection else pairs
        span = max(1.0, sum(max(0.0, b - a) for a, b in spans))
        if rate is None:
            rate = self._task_eta_rate()
        if rate > 0:
            return max(1.0, span * rate)
        cameras = max(1, len(self._active_paths) or len(self.files))
        return max(1.0, span + cameras * 25.0 + len(pairs) * 10.0)

    def _queue_prepare(self, rows) -> None:
        """登记本轮队列；首次启动建立计时，后续追加只扩充分母。"""
        size = len(self._processing_jobs())
        valid = [int(r) for r in rows if 0 <= int(r) < size]
        if not self._queue_active:
            self._queue_active = True
            continuing = bool(self._queue_rows and self._pending_job_rows)
            if not continuing:
                self._queue_rows = []
                self._queue_file_done.clear()
                self._execution_state.progress.clear()
                self._task_profiles.clear()
                self._overall_progress_pct = 0
                self._queue_started_at = time.monotonic()
                self._queue_pause_started_at = None
                self._queue_paused_seconds = 0.0
                self._queue_eta_seconds = None
                self._queue_eta_timer.start()
        for row in valid:
            if row not in self._queue_rows:
                self._queue_rows.append(row)
            self._execution_state.progress.setdefault(row, 0)

    def _queue_elapsed(self) -> float:
        if not self._queue_started_at:
            return 0.0
        now = time.monotonic()
        paused = self._queue_paused_seconds
        if self._queue_pause_started_at is not None:
            paused += max(0.0, now - self._queue_pause_started_at)
        return max(0.0, now - self._queue_started_at - paused)

    @staticmethod
    def _remaining_text(seconds: float | None) -> str:
        if seconds is None:
            return "剩余 --"
        total = max(0, int(round(seconds)))
        hours, rem = divmod(total, 3600)
        minutes = (rem + 59) // 60
        if hours and minutes:
            return f"剩余 {hours}时{minutes:02d}分"
        if hours:
            return f"剩余 {hours}时"
        return f"剩余 {minutes}分"

    def _refresh_queue_progress(self) -> None:
        """右下角总进度：已完成、当前运行和所有排队任务占用同一个分母。"""
        if self._status_before_preplan is not None:
            return
        rows = list(self._queue_rows or self._task_run_rows)
        if not rows:
            return
        jobs = self._processing_jobs()
        rate = self._task_eta_rate()
        weights = {
            row: self._task_work_weight(row, rate)
            for row in rows if 0 <= row < len(jobs)
        }
        denom = sum(weights.values()) or float(len(rows))
        weighted = sum(
            weights.get(row, 1.0)
            * max(0, min(100, self._execution_state.progress.get(row, 0))) / 100.0
            for row in rows
        )
        overall = max(0, min(100, int(round(weighted / denom * 100))))
        if self._task_progress_active and self._current_task_index >= 0:
            overall = min(99, overall)
        self._overall_progress_pct = overall
        # 只要任务已经产出终态（成功、待调整、失败或停止），它就不再占用队列。
        done_tasks = sum(row in self._execution_state.results for row in rows)
        cameras = max(1, len(self._active_paths) or len(self.files))
        total_files = len(rows) * cameras
        done_files = min(total_files, len(self._queue_file_done))
        elapsed = self._queue_elapsed()
        ratio = min(0.99 if overall < 100 else 1.0, weighted / denom)
        raw_eta = 0.0 if overall >= 100 else (
            elapsed * (1.0 - ratio) / ratio if ratio > 0 and elapsed >= 3.0 else None)
        if raw_eta is not None:
            if self._queue_eta_seconds is None or raw_eta <= 0:
                self._queue_eta_seconds = raw_eta
            else:
                self._queue_eta_seconds = (
                    self._queue_eta_seconds * 0.75 + raw_eta * 0.25)
        eta = self._queue_eta_seconds
        if overall >= 100:
            eta = 0.0
        segment = ""
        if (self._task_progress_active and self._current_segment_total > 0
                and self._current_task_index >= 0):
            segment = (f" · 段 {self._current_segment_done}/"
                       f"{self._current_segment_total} "
                       f"{self._current_segment_pct}%")
        current_file = ""
        if (self._task_progress_active and self._current_file_row >= 0
                and self._task_files_total > 0):
            current_file = (f" · 镜头 {self._current_file_row + 1}/"
                            f"{self._task_files_total}")
            name = os.path.basename(self._current_file_label)
            if name:
                current_file += f" {name}"
        if self._task_progress_active and self._camera_stages and self._current_task_index >= 0:
            current_file = " · " + " ".join(
                f"{stage} {list(self._camera_stages.values()).count(stage)} 路"
                for stage in ("编码", "抽帧", "验收") if stage in self._camera_stages.values())
            segment = ""
        current_task = ""
        if self._task_progress_active and self._current_task_index >= 0:
            active_row = self._task_ui_row(self._current_task_index)
            job = jobs[active_row] if 0 <= active_row < len(jobs) else {}
            name = str(job.get("name") or "").strip()
            no = self._job_no(job, active_row + 1) if job else active_row + 1
            queue_pos = (rows.index(active_row) + 1
                         if active_row in rows else 1)
            label = (f"「{name}」" if name else f"任务 {no:02d}")
            current_task = f"当前 {label} {queue_pos}/{len(rows)}"
        task_text = current_task or f"任务 {done_tasks}/{len(rows)}"
        text = (f"总 {overall}% · {task_text}"
                f"{current_file}{segment} · 视频 {done_files}/{total_files} · "
                + self._remaining_text(eta))
        self.progress.setValue(overall)
        self.progress.setFormat(text)
        current = ""
        if self._task_progress_active and self._current_task_index >= 0:
            row = self._task_ui_row(self._current_task_index)
            job = jobs[row] if 0 <= row < len(jobs) else {}
            name = str(job.get("name") or "").strip()
            no = self._job_no(job, row + 1) if job else row + 1
            current = f"当前：任务 {no:02d}" + (f"「{name}」" if name else "")
            current += f"\n{current_file or '镜头 --'}｜{segment or '段 --'}"
        self.progress.setToolTip(
            f"{current}\n全部队列任务总进度（含排队）：{len(rows)} 条任务\n"
            f"已完成任务 {done_tasks} 条，视频 {done_files}/{total_files}\n"
            f"{self._remaining_text(eta)}")

    def _refresh_task_progress_cell(self, row: int, tooltip: str = "") -> None:
        if (self._jobs_running_in_other_set is not None
                and not self._viewing_background_set()):
            return
        item = self.tbl_jobs.item(row, 5)
        if item is None:
            return
        text = self._task_progress_text(row)
        if item.text() != text:
            item.setText(text)
        icon = self._status_dot(text)
        if item.icon().cacheKey() != icon.cacheKey():
            item.setIcon(icon)
        if self._task_issues.get(row):
            tooltip = "点击查看各镜头的抽帧结果和异常"
        elif not tooltip:
            tooltip = ("点击查看各镜头的抽帧结果"
                       if self._task_results.get(row) == "completed"
                       else "显示任务的处理进度或最终结果")
        if item.toolTip() != tooltip:
            item.setToolTip(tooltip)

    def _task_progress_text(self, row: int) -> str:
        """显示任务的处理进度或最终结果。"""
        background_elsewhere = (
            self._jobs_running_in_other_set is not None
            and not self._viewing_background_set())
        if row in self._set_output_rows():
            return "排队"
        if self._viewing_background_set():
            result = self._task_results.get(row)
            running_row = self._running_job_row()
            if (result not in ("completed", "pending", "failed", "stopped")
                    and row not in self._pending_job_rows
                    and row != running_row):
                return "待核对"
        if not background_elsewhere and row == self._starting_job_row:
            return "启动中…"
        result = self._task_results.get(row)
        if result == "pending":
            return "待调整"
        if result == "held":
            return "异常暂缓"
        if result == "completed":
            return "100%"
        if result == "failed":
            return "失败"
        if result == "stopped":
            return "已停止"
        saved = self._task_progress_values.get(row)
        if background_elsewhere:
            return "未开始"
        if row in self._pending_job_rows:
            return "排队"
        running_row = self._running_job_row()
        if row == running_row:
            if self._queue_pause_started_at is not None:
                return "已暂停"
            return f"{max(0, min(100, self._task_progress_values.get(row, 0)))}%"
        if self._task_progress_active and row in (self._task_run_rows or self._queue_rows):
            return "排队"
        return f"{max(0, min(100, saved))}%" if saved else "未开始"

    def _task_needs_adjustment(self, row: int) -> bool:
        issues = self._execution_state.issues.get(row)
        return bool(issues) and all(issue.pending for issue in issues.values())

    def _remember_task_issue(self, issue: _TaskIssue) -> None:
        if not self._task_progress_active or self._current_task_index < 0:
            return
        row = self._task_ui_row(self._current_task_index)
        if row < 0:
            return
        issues = self._execution_state.issues.setdefault(row, {})
        key = issue.source, issue.segment
        if issue.pending or key not in issues or not issues[key].pending:
            issues[key] = issue

    def _on_segment_issue(self, path: str, index: int, reason: str,
                          folder: str, pending: bool, local_start: float) -> None:
        self._remember_task_issue(_TaskIssue(path, index, reason, folder, pending, local_start))

    def _refresh_task_summary(self) -> None:
        if self._jobs_running_in_other_set is not None:
            self.task_summary.hide()
            return
        root = self._task_summary_root()
        counts = Counter(
            result for row, result in self._task_results.items()
            if self._task_result_roots.get(row) == root)
        self.task_summary.setVisible(bool(counts))
        self.lbl_task_summary.setText(
            f"导出结果  已完成 {counts['completed']} 条 · 待调整 {counts['pending']} 条 · "
            f"失败 {counts['failed']} 条"
            + (f" · 异常暂缓 {counts['held']} 条" if counts["held"] else "")
            + (f" · 已停止 {counts['stopped']} 条" if counts["stopped"] else ""))
        self.btn_summary_output.setEnabled(bool(root and os.path.isdir(root)))
        self.btn_summary_issues.setEnabled(any(
            issues and self._task_result_roots.get(row) == root
            for row, issues in self._task_issues.items()))

    def _task_summary_root(self) -> str:
        return next(reversed(self._task_result_roots.values()), "")

    def _open_task_summary_output(self) -> None:
        root = self._task_summary_root()
        if root and os.path.isdir(root):
            QDesktopServices.openUrl(QUrl.fromLocalFile(root))

    def _job_result_details(self, row: int) -> list[_TaskResultDetail]:
        issues = self._task_issues.get(row, {})
        entries = {}
        roots = self._task_output_locations.get(row, [])
        for root, record in roots:
            payload = load_payload(record) or {}
            source = str((payload.get("media") or {}).get("path") or "")
            for entry in rows_from_payload(payload):
                path = source or next((p for p in self.files
                                       if os.path.basename(p) == entry.source_file), entry.source_file)
                key = (path, entry.seg_index)
                entries[key] = (root, record, entry)
        sources = sorted(dict.fromkeys([*self.files, *(p for p, _ in entries), *(p for p, _ in issues)]),
                         key=lambda path: _CAM_ORDER.get(camera_tag(path), 4))
        count = max(1, int(self._jobs[row].get("count") or 0),
                    max((i for _, i in [*entries, *issues]), default=0))
        details = []
        for segment in range(1, count + 1):
            for source in sources:
                issue = issues.get((source, segment)) or issues.get((source, 0))
                root, record, entry = entries.get((source, segment), ("", "", None))
                descriptor = read_descriptor(issue.folder) if issue and issue.pending else {}
                expected = descriptor.get("expected_images", descriptor.get("images_expected"))
                actual = descriptor.get("actual_images", descriptor.get("images_actual"))
                reason = "暂无成品记录"
                if entry:
                    reason = entry.error or ("已完成" if entry.status in ("done", "skipped") else "待检查")
                if issue:
                    reason = issue.reason
                position = issue.local_start if issue else -1.0
                folder = pending_output_dir(issue.folder) if descriptor else ""
                frames_dir = ""
                if entry:
                    if entry.frames_expected >= 0:
                        expected = entry.frames_expected
                    elif expected is None and entry.status in ("done", "skipped") and entry.frames_extracted > 0:
                        # 旧清单状态通过时，保存的张数已与当次预期数量核对。
                        expected = entry.frames_extracted
                    if actual is None and (expected is not None or entry.frames_extracted):
                        actual = entry.frames_extracted
                    if entry.frames_dir:
                        frames_dir = os.path.join(root, entry.frames_dir)
                    if position < 0:
                        position = float(entry.actual_start)
                    if not folder and entry.rel_path:
                        folder = os.path.dirname(os.path.join(root, entry.rel_path))
                if position < 0 and isinstance(descriptor.get("start_pts"), (int, float)):
                    position = float(descriptor["start_pts"])
                if descriptor and not frames_dir:
                    frames_dir = str(descriptor.get("frames_dir") or "")
                names = frame_index_names(record, frames_dir, segment) if frames_dir else None
                if names is not None:
                    actual = sum(os.path.isfile(os.path.join(frames_dir, name))
                                 for name in set(names) if name == os.path.basename(name))
                    if expected is not None and actual != expected and not issue:
                        reason = "当前目录张数与预期不符"
                details.append(_TaskResultDetail(source, segment, expected, actual,
                                                 names is not None, reason, folder, position))
        return details

    def _show_job_result(self, row: int) -> None:
        if not 0 <= row < len(self._jobs):
            return
        job = self._jobs[row]
        details = self._job_result_details(row)
        if not details:
            self._show_task_issues(row)
            return
        dialog = QDialog(self)
        title = f"任务 {self._job_no(job, row + 1):02d} · {job.get('name') or '未命名'}"
        dialog.setWindowTitle(title)
        dialog.resize(760, 375)
        layout = QVBoxLayout(dialog)
        segments = QComboBox(dialog)
        parts = list(dict.fromkeys(detail.segment for detail in details))
        for part in parts:
            segments.addItem(f"第 {part} 段", part)
        layout.addWidget(segments)
        segments.setVisible(len(parts) > 1)
        table = QTableWidget(0, 4, dialog)
        table.setHorizontalHeaderLabels(["镜头", "应抽", "实有", "结果"])
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.horizontalHeader().setStretchLastSection(True)
        table.verticalHeader().hide()
        layout.addWidget(table)
        reason = QTextEdit(dialog)
        reason.setReadOnly(True)
        reason.setMaximumHeight(90)
        layout.addWidget(reason)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, dialog)
        preview = buttons.addButton("定位画面", QDialogButtonBox.ButtonRole.ActionRole)
        folder = buttons.addButton("打开成品目录", QDialogButtonBox.ButtonRole.ActionRole)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        shown = []

        def selection_changed() -> None:
            index = table.currentRow()
            detail = shown[index] if 0 <= index < len(shown) else None
            reason.setPlainText(detail.reason if detail else "")
            preview.setEnabled(bool(detail and detail.source in self.rows
                                    and (detail.position >= 0 or self._job_segment_indices(row))))
            folder.setEnabled(bool(detail and os.path.isdir(detail.folder)))

        def show_segment() -> None:
            shown[:] = [detail for detail in details if detail.segment == segments.currentData()]
            table.setRowCount(len(shown))
            for index, detail in enumerate(shown):
                values = (camera_tag(detail.source), str(detail.expected) if detail.expected is not None else "—",
                          str(detail.actual) if detail.actual is not None else "—", detail.reason)
                for col, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    if col == 2 and detail.actual is not None:
                        item.setToolTip("按段级索引核对文件" if detail.indexed else "来自已有产物记录")
                    table.setItem(index, col, item)
            table.resizeColumnsToContents()
            selected = next((i for i, detail in enumerate(shown) if detail.reason != "已完成"), 0)
            table.selectRow(selected)
            selection_changed()

        def locate() -> None:
            detail = shown[table.currentRow()]
            dialog.accept()
            self._select_job(row)
            if detail.position >= 0:
                self._seek_task_issue_source(detail.source, detail.position)
            else:
                index = self._job_segment_indices(row)[detail.segment - 1:detail.segment]
                if index:
                    start = self._display_from_local(self.cur_path, self.cur_segments[index[0]].start)
                    self._preview_anomaly(detail.source, start, lead=0)

        table.currentCellChanged.connect(selection_changed)
        segments.currentIndexChanged.connect(show_segment)
        preview.clicked.connect(locate)
        folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(shown[table.currentRow()].folder)))
        first_issue = next((detail.segment for detail in details if detail.reason not in ("已完成", "暂无成品记录")), 1)
        segments.setCurrentIndex(segments.findData(first_issue))
        show_segment()
        dialog.exec()
        dialog.deleteLater()

    def _show_task_issues(self, row: int | None = None) -> None:
        root = self._task_summary_root()
        entries = [(r, issue) for r, issues in self._task_issues.items()
                   if r == row or (row is None and self._task_result_roots.get(r) == root)
                   for issue in issues.values()]
        if not entries:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("查看任务异常")
        dialog.resize(650, 400)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(14, 14, 14, 12)
        layout.setSpacing(8)
        listing = QListWidget()
        listing.setObjectName("taskIssueList")
        listing.setUniformItemSizes(True)
        listing.setAlternatingRowColors(True)
        for r, issue in entries:
            job = self._jobs[r]
            title = f"{self._job_no(job, r + 1):02d} {job.get('name') or '未命名'}"
            part = f"第 {issue.segment} 段" if issue.segment else "整文件"
            kind = "待调整" if issue.pending else "失败"
            source = camera_tag(issue.source) if issue.source else "任务"
            text = f"{title} · {source} · {part} · {kind}"
            dot = self._status_dot("排队" if issue.pending else "失败")
            item = QListWidgetItem(dot, text)
            item.setToolTip(text)
            listing.addItem(item)
        layout.addWidget(listing, 3)
        reason_label = QLabel("异常原因")
        reason_label.setObjectName("taskIssueHeading")
        layout.addWidget(reason_label)
        reason = QTextEdit()
        reason.setObjectName("taskIssueReason")
        reason.setReadOnly(True)
        layout.addWidget(reason, 2)
        buttons = QDialogButtonBox()
        preview = buttons.addButton("定位预览", QDialogButtonBox.ButtonRole.ActionRole)
        preview.setProperty("resultAction", True)
        folder = buttons.addButton("打开输出目录", QDialogButtonBox.ButtonRole.ActionRole)
        buttons.addButton("关闭", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        def output_dir(issue: _TaskIssue) -> str:
            return pending_output_dir(issue.folder) if issue.pending and issue.folder else issue.folder

        def update(index: int) -> None:
            if index < 0:
                return
            r, issue = entries[index]
            parts = self._job_segment_indices(r)
            reason.setPlainText(f"{issue.source or '任务级异常'}\n\n{issue.reason}")
            preview.setEnabled(issue.source in self.rows and (
                not issue.segment or issue.local_start >= 0 or (issue.segment <= len(parts) and
                                      (issue.source == self.cur_path or
                                       self._same_group(self.cur_path, issue.source)))))
            folder.setEnabled(os.path.isdir(output_dir(issue)))

        def locate() -> None:
            r, issue = entries[listing.currentRow()]
            self._select_job(r)
            parts = self._job_segment_indices(r)
            dialog.accept()
            if issue.local_start >= 0 or not issue.segment:
                self._seek_task_issue_source(issue.source, max(0.0, issue.local_start))
                parts = self._job_segment_indices(r)
                if 0 < issue.segment <= len(parts):
                    self.timeline.set_selected_segment(parts[issue.segment - 1])
                return
            if 0 < issue.segment <= len(parts):
                index = parts[issue.segment - 1]
                start = self._display_from_local(self.cur_path, self.cur_segments[index].start)
                self.timeline.set_selected_segment(index)
                self._preview_anomaly(issue.source, start, lead=0)

        def open_folder() -> None:
            path = output_dir(entries[listing.currentRow()][1])
            if os.path.isdir(path):
                QDesktopServices.openUrl(QUrl.fromLocalFile(path))

        listing.currentRowChanged.connect(update)
        preview.clicked.connect(locate)
        folder.clicked.connect(open_folder)
        listing.setCurrentRow(0)
        dialog.exec()
        dialog.deleteLater()

    def _seek_task_issue_source(self, path: str, local: float) -> None:
        if path != self.cur_path:
            self._anomaly_preview_switch = True
            try:
                self._on_track_clicked(path)
            finally:
                self._anomaly_preview_switch = False
        if path != self.cur_path:
            return
        display = self._display_from_local(path, local)
        self._clock_switch_target = None
        self._open_start = local
        self._open_display = display
        self._keep_position = True
        if self.cur_info is not None:
            self.timeline.set_playhead(display, follow=True)
            self.vplayer.seek(local, immediate=True)
            self._update_now_label(local, force=True)

    def _enqueue_job_rows(self, rows) -> None:
        running_row = (self._task_ui_row(self._current_task_index)
                       if self._task_progress_active
                       and self._current_task_index >= 0 else -1)
        for row in rows:
            if (0 <= row < len(self._processing_jobs()) and row != running_row
                    and row not in self._pending_job_rows):
                self._pending_job_rows.append(row)
        queued = [running_row] if running_row >= 0 else []
        queued.extend(self._pending_job_rows)
        self._queue_prepare(queued)
        self._refresh_jobs()
        self._sync_job_buttons()
        self._refresh_queue_progress()

    def _running_job_row(self) -> int:
        if not self._task_progress_active:
            return -1
        if self._current_task_index >= 0:
            return self._task_ui_row(self._current_task_index)
        if self.worker is not None:
            return next((row for row in self._task_run_rows if row not in self._execution_state.results), -1)
        return -1

    def _sync_job_buttons(self) -> None:
        self._sync_background_view_state()
        self._sync_task_run_controls()
        running_row = self._running_job_row()
        protected = self._protected_job_rows()
        waiting = self._set_output_rows()
        # 正在看后台执行的那套时，按钮按执行套处理，否则无法暂停或查看进度。
        attached = (self._jobs_running_in_other_set is None
                    or self._viewing_background_set())
        for row, button in enumerate(self._job_buttons):
            result = self._task_results.get(row) if attached else None
            if row in waiting:
                text, enabled = "排队", False
            elif not attached:
                text, enabled = "开始", True
            elif row == running_row and self.worker is not None:
                text = "开始" if self._queue_pause_started_at is not None else "暂停"
                enabled = getattr(self.worker, "cancelled", False) is not True
            elif row == self._starting_job_row or row == running_row:
                text, enabled = "进行", False
            elif row in self._pending_job_rows:
                manual = self._batch_run_paused and not self._task_is_running()
                text, enabled = ("开始", True) if manual else ("排队", False)
            elif result in ("completed", "pending", "failed", "stopped"):
                text, enabled = "重试", row not in protected
            elif row in protected:
                text, enabled = "排队", False
            else:
                text, enabled = "开始", 0 <= row < len(self._jobs)
            button.setText(text)
            button.setEnabled(enabled)
            tips = {"重试": "将这条任务的旧输出移入回收站，再按当前设置重新处理",
                    "暂停": "立即挂起当前进程，继续时从原位置接着跑",
                    "排队": "等待前面的任务完成"}
            button.setToolTip("继续原任务" if row == running_row and text == "开始"
                              else tips.get(text, "只处理当前这条任务"))
            button.setStyleSheet("")

    def _continue_work_queue(self) -> None:
        if self._service_priority_scan():
            return
        if (self._background_job_running() or self._scan_busy() or self._starting_job_row >= 0
                or self._task_progress_active):
            return
        if self._set_work and self._normalize_set_work_queue():
            self._save_set_queue()
        if ((self._batch_run_paused or self._batch_queue_paused)
                and self._pending_job_rows):
            return
        jobs = self._processing_jobs()
        while self._pending_job_rows:
            row = self._pending_job_rows.popleft()
            retry_job = self._pending_retry_jobs.pop(row, None)
            if 0 <= row < len(jobs):
                if retry_job is not None and retry_job is not jobs[row]:
                    self.log("warn", "排队重试的任务已变更，已跳过该项")
                    continue
                if self._jobs_running_in_other_set is not None:
                    self._start_task(
                        "both", only_row=row,
                        replace_previous=retry_job is not None,
                        background_context=True)
                else:
                    self._refresh_jobs()
                    self._sync_job_buttons()
                    self._start_job_with_feedback(row, retry=retry_job is not None)
                if self._task_is_running():
                    return
        self._discard_ahead()
        if self._queue_active:
            self._queue_active = False
            self._queue_eta_timer.stop()
            self._refresh_queue_progress()
        self._batch_run_active = False
        self._batch_run_paused = False
        self._batch_queue_paused = False
        self.btn_queue_pause.setText("暂停队列")
        self._release_background_set()
        self._sync_job_buttons()
        if self._start_next_set_work():
            return
        self._refresh_scan_buttons()
        self._idle_release_timer.start()

    def _start_next_set_work(self) -> bool:
        while self._set_work:
            index = next((i for i, item in enumerate(self._set_work)
                          if isinstance(item, self._priority_kind())), 0)
            work = self._set_work[index]
            if isinstance(work, _SetOutput) and work.fine_path:
                scan = _SetScan(work.files, work.folder, dict(self.cache), fine_path=work.fine_path,
                                output_prerequisite=True)
                work.fine_path = ""
                self._save_set_queue()
                self._begin_set_scan(scan)
                return True
            del self._set_work[index]
            self._save_set_queue()
            self._scan_waiting = any(isinstance(item, _SetScan) for item in self._set_work)
            if isinstance(work, _SetScan):
                self._begin_set_scan(work)
                return True
            if isinstance(work, _SetMerge):
                self._upsert_merge_tasks(work.tasks, work.folder)
                self._merge_results = list(work.results)
                if not self._merge_view_set:
                    self._merge_view_set = os.path.abspath(work.folder)
                self._merge_run_root = work.merge_root
                self._merge_run_mode = work.merge_mode
                self._merge_run_encoder = work.merge_encoder
                self._merge_run_settings = work.settings
                self._merge_dispatch_cap = self._merge_worker_target()
                self._merge_paused = False
                self._merge_stopped = False
                self._merge_queue_paused = False
                self._merge_queue = [task["folder"] for task in work.tasks]
                self._checkpoint_running()
                self.refresh_merge_tasks()
                self.refresh_merge_results()
                self.log("info", f"开始后台合并「{os.path.basename(work.folder)}」")
                self._run_next_merge()
                return True
            visible = self._viewing_set(work)
            jobs = self._jobs if visible else work.jobs
            indexes = {self._set_job_key(job, work.files): row for row, job in enumerate(jobs)}
            retries = {indexes[key]: retry for job, retry in work.requested
                       if (key := self._set_job_key(job, work.files)) in indexes}
            rows = list(retries)
            if not rows:
                self._refresh_source_set_header()
                continue
            if not visible:
                snapshot = self._read_set(batch_dir=work.folder) or {}
                self._jobs_running_in_other_set = jobs
                self._active_paths = list(work.files)
                self._last_batch = work.folder
                current_details = {key: getattr(self.settings, key)
                                   for key in self._global_detail_fields()}
                self._background_set_settings = replace(work.settings, **current_details)
                self._background_set_marks = snapshot.get("marks") or {}
                self._background_set_context = {
                    key: value for key, value in snapshot.items()
                    if key in ("active_file", "master_file", "active_tab", "selected_job_no",
                               "selected_segment", "timeline_view", "scan_records",
                               "clock_errors")
                }
            self._batch_run_active = work.batch
            self._pending_retry_jobs.update(
                (row, jobs[row]) for row in rows if retries[row])
            self._enqueue_job_rows(rows)
            self._checkpoint_running()
            self._refresh_source_set_header()
            self._continue_work_queue()
            return True
        return False

    def _reserve_preview(self) -> None:
        was_idle = time.monotonic() >= self._preview_priority_until
        self._preview_priority_until = time.monotonic() + 1.5
        if was_idle:
            self._sync_resource_budget()

    def _sync_resource_budget(self) -> None:
        if not hasattr(self, "vplayer"):
            # 恢复会话可能在 _build_ui 完成前触发选中行。
            return
        preview = (self.vplayer.is_playing() or self.vplayer.slider.isSliderDown()
                   or time.monotonic() < self._preview_priority_until)
        interacting = (self.vplayer.slider.isSliderDown()
                       or time.monotonic() < self._preview_priority_until)
        available = available_memory_gb()
        encoder = (self.cmb_encoder.currentData()
                   if hasattr(self, "cmb_encoder") else "cpu") or "cpu"
        gpu = self.sp_gpu.value() if hasattr(self, "sp_gpu") else 0
        profile = getattr(self, "_phase_profile", None)
        stage = getattr(self, "_active_phase", "idle")
        if profile is not None:
            slots = {"scan": profile.scan_workers,
                     "merge": profile.merge_workers,
                     "segment": profile.segment_workers}.get(
                         stage, max(profile.scan_workers, profile.merge_workers,
                                    profile.segment_workers))
            if stage == "scan" and hasattr(self, "_adaptive_limits"):
                slots = self._adaptive_limits.scan
        else:
            slots = None
        if self.settings.performance_mode == "custom":
            if stage == "scan":
                slots = self._configured_scan_workers()
            elif stage == "segment":
                slots = self._memory_limited_workers(self.sp_conc.value())
        set_resource_policy(
            preview=preview, reserve=interacting,
            constrained=0 < available < 2.5,
            encoder="cpu" if encoder == "cpu" else encoder,
            gpu_sessions=gpu,
            io_bound=self.settings.precision_mode == "copy", slots=slots)
        self._refresh_budget_label()

    def _refresh_budget_label(self) -> None:
        """状态栏显示当前生效的并发额度、占用和排队情况。"""
        if not hasattr(self, "lbl_budget"):
            return
        s = GATE.stats()
        kinds = s["kinds"]
        encode = sum(kinds.get(k, 0) for k in ("encode", "extract", "gpu", "heavy"))
        scan = kinds.get("scan", 0)
        probe = kinds.get("probe", 0)
        busy = s["active"] + s["foreground"]
        mode_text = "自动" if self.settings.performance_mode == "auto" else "自定义"
        if busy == 0 and s["waiting"] == 0:
            text = f"并发 空闲｜{mode_text}"
        else:
            text = f"媒体 {busy}/{s['limit']}｜编 {encode}｜扫 {scan}｜排 {s['waiting']}"
            if s["foreground"]:
                text += f"｜前 {s['foreground']}"
            text += f"｜{mode_text}"
        self.lbl_budget.setText(text)
        encoder_text = (self.cmb_encoder.currentText()
                        if hasattr(self, "cmb_encoder") else "")
        self.lbl_budget.setToolTip(
            f"模式 {mode_text}｜编码器 {encoder_text}\n"
            f"总预算 {s['limit']}｜后台 {s['background_cap']}｜重任务 {s['heavy_cap']}"
            f"｜前台预留 {s['reserve']}\n"
            f"运行：编码 {encode}、扫描 {scan}、探测 {probe}、前台 {s['foreground']}\n"
            f"排队 {s['waiting']}（轻任务 {s['waiting_light']}）"
            f"｜等待 P95 {s['wait_p95']}s｜最长 {s['wait_max']}s")

    def _release_idle_resources(self) -> None:
        """空闲几分钟后释放 OCR 和隐藏窗口的预览解码器。"""
        if (self._background_job_running() or self._scan_busy()
                or self._endpoint_warm_task is not None or self._track_pending):
            self._idle_release_timer.start()
            return
        released = release_idle_resources(
            busy=False, active_window=self.isActiveWindow(), player=self.vplayer)
        if released:
            self.log("info", "已释放空闲 OCR 与预览资源，下次扫描时自动重新加载")

    def repair_pending_videos(self) -> None:
        """复验 _待调整，全部通过后回迁正式目录。"""
        if not allow_run("repair_pending"):
            return
        if self._task_is_running():
            self.log("warn", "已有任务正在处理，请等待结束后再检查待调整。")
            return
        root = self._current_segment_output()
        target = QFileDialog.getExistingDirectory(
            self, "选择输出根或待调整清单所在目录", root)
        if not target:
            return
        task = _PendingRepairTask(target)
        self._repair_task = task
        task.signals.done.connect(self._on_repair_done)
        task.signals.error.connect(self._on_repair_error)
        self.btn_start.setEnabled(False)
        self._refresh_merge_start_button()
        self.btn_frames_all.setEnabled(False)
        self.status_label.setText("复验待调整视频中")
        self.log("info", f"开始复验待调整：{target}")
        self._refresh_source_set_header()
        self._maintenance_pool.start(task)

    def archive_pending_videos(self) -> None:
        """把人工修改后的 _待调整 整体归档，不删除任何文件。"""
        if not allow_run("archive_pending"):
            return
        if self._task_is_running():
            self.log("warn", "已有任务正在处理，请等待结束后再归档待调整。")
            return
        root = self._current_segment_output()
        try:
            result = archive_pending(root)
        except Exception as exc:  # noqa: BLE001
            self.status_label.setText("待调整归档失败")
            self.log("error", f"待调整归档失败：{exc}")
            return
        if not result.get("ok"):
            message = str(result.get("message") or "没有可归档内容")
            self.status_label.setText("没有待调整可归档")
            self.log("info", message)
            return
        archive = str(result.get("archive") or "")
        moved = int(result.get("moved") or 0)
        self.status_label.setText(f"待调整已归档 {moved} 项")
        self.log("ok", f"待调整已归档：{moved} 项 → {archive}")

    def _on_repair_done(self, _target: str, payload: object) -> None:
        data = payload or {}
        self.btn_start.setEnabled(True)
        self._refresh_merge_start_button()
        self.btn_frames_all.setEnabled(True)
        self._repair_task = None
        self.refresh_frame_jobs()
        self._reload_job_results()
        self._refresh_jobs()
        if data.get("ok"):
            self.status_label.setText("待调整复验通过")
            self.log("ok", f"复验 {data.get('checked', 0)} 项；"
                            f"回迁 {data.get('repaired', 0)} 项；"
                            f"已修复跳过 {data.get('skipped', 0)} 项")
        else:
            self.status_label.setText("待调整仍有问题")
            for issue in data.get("issues") or []:
                self.log("warn", issue)
            self.log("warn", f"回迁 {data.get('repaired', 0)} 项，"
                              f"失败 {len(data.get('issues') or [])} 项")
        self._refresh_source_set_header()
        QTimer.singleShot(0, self._continue_work_queue)

    def _on_repair_error(self, _target: str, message: str) -> None:
        self.btn_start.setEnabled(True)
        self._refresh_merge_start_button()
        self.btn_frames_all.setEnabled(True)
        self._repair_task = None
        self.status_label.setText("待调整复验失败")
        self.log("error", f"待调整复验失败：{message}")
        self._refresh_source_set_header()
        QTimer.singleShot(0, self._continue_work_queue)

    def start_frames_all(self) -> None:
        """按当前抽帧参数处理已有结果列表中的全部任务/镜头。"""
        folders = list(self._frame_task_manifests)
        if not folders:
            QMessageBox.information(self, "抽帧", "输入任务为空，请先添加任务。")
            return
        self._start_frame_dirs(folders)

    def _start_frames_only(self, folder: str) -> None:
        self._start_frame_dirs([folder])

    def _start_frame_dirs(self, folders: list[str]) -> None:
        if not allow_run("start_frames_only"):
            return
        if self._task_is_running():
            self.log("warn", "已有任务正在处理，请等待结束后再启动抽帧。")
            return
        s = self.collect_settings()
        save_settings(s)
        roots = [os.path.abspath(folder) for folder in folders if folder]
        if not roots:
            return
        frames_out = self.ed_frames_out.text().strip()
        root = (os.path.abspath(frames_out)
                if frames_out else os.path.dirname(roots[0]) or roots[0])
        self._frames_only_root = root
        self._activate_phase("segment")
        self._frames_only_names = {}
        self._last_batch = root
        self._last_run_id = time.strftime("%Y%m%d_%H%M%S")
        self.worker = JobWorker(
            [], replace(s), root, task="frames", batch_dir=root,
            job_dirs=roots, frames_output_root=frames_out, parent=self,
            volume_cap=s.concurrency)
        self.worker.log_signal.connect(self._worker_log)
        self.worker.file_started.connect(self._on_file_started)
        self.worker.plan_ready.connect(self._on_plan_ready)
        self.worker.seg_progress.connect(self._on_seg_progress)
        self.worker.segment_activity.connect(self._on_segment_activity)
        self.worker.seg_done.connect(self._on_seg_done)
        self.worker.file_done.connect(self._on_file_done)
        self.worker.overall.connect(self._on_overall)
        self.worker.task_profile.connect(self._on_task_profile)
        self.worker.camera_progress.connect(self._on_camera_progress)
        self.worker.preplan_progress.connect(self._on_preplan_progress)
        self.worker.finished_all.connect(self._on_finished)
        self.worker.start()

        self._task_progress_active = False
        self._summary = {}
        self._run_meta_by_path = {}
        self._problems = []
        self.lbl_seg_pct.setText("0%")
        self.progress.setValue(0)
        self.progress.setFormat("总进度 0%")
        self.btn_start.setEnabled(False)
        self._refresh_merge_start_button()
        self.btn_frames_all.setEnabled(False)
        self._sync_job_buttons()
        self.status_label.setText("抽帧处理中")
        self.log("info", f"抽帧处理：{len(roots)} 个任务/镜头")
        self._refresh_source_set_header()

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

    def _start_task(self, task: str, only_row: int | None = None, *,
                    replace_previous: bool = False,
                    background_context: bool = False) -> None:
        if self._task_is_running():
            return
        self._cancel_preview_proxy()
        background, pending, source_jobs = self._start_task_context(
            force_background=background_context)
        if not pending:
            QMessageBox.information(self, "提示", "队列为空，请先添加视频。")
            return
        snapshot_root = (self._last_batch if background
                         else self._output_root_for_current_set())
        coherent = self._coherent_source_files(snapshot_root, source_jobs, pending)
        if coherent is None:
            QMessageBox.warning(
                self, "任务与素材不一致",
                "任务主镜头不属于当前输入素材套。已停止启动，避免串套处理。\n"
                "请检查切换套后的素材和任务缓存。")
            return
        pending = coherent
        if background:
            s = replace(background)
        else:
            self._refresh_performance_mode()
            self._active_paths = list(pending)
            s = self._low_spec_run_settings(self.collect_settings())
        self.log(
            "info",
            f"分段/抽帧输出并发：{max(1, int(s.concurrency))} 路，"
            f"扫描并发：{max(1, int(s.scan_concurrency))} 路")
        clock = True

        all_jobs = [dict(j) for j in source_jobs]
        run_rows = list(range(len(all_jobs)))
        if only_row is not None:
            if not (0 <= only_row < len(all_jobs)):
                return
            jobs = [all_jobs[only_row]]
            run_rows = [only_row]
        else:
            jobs = all_jobs
        if not jobs:
            # 任务列表空但标记还在：按当前标记的这一段跑一条
            text = self._mark_range_text()
            if text:
                jobs = [{"ranges": text, "master": self._mark_source()[0],
                         "no": 1, "name": "",
                         "label": self._range_label(text, clock), "count": 0}]
                self.log("info", "任务列表为空，按当前标记的这段时间跑一条任务")
        if not jobs:
            QMessageBox.information(self, "提示", "还没有任务：先在预览区标好起点和终点，"
                                            "点「设为终点」就会排进任务列表。")
            return
        if not run_rows:
            run_rows = [0]

        for job in jobs:
            text = job.get("ranges") or ""
            if not text:
                QMessageBox.warning(self, "提示", "任务里的时间段是空的，请先填入时间。")
                return
            try:
                pairs = job_clock_ranges(job)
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

        if not background:
            save_settings(s)
        try:
            output = s.output_root or output_root()
            root = self._last_batch if background else snapshot_root
            if not background and (not root or self._merge_set_key(root) == self._merge_set_key(output)
                                   or set(pending) != set(self.files)):
                root = source_set_dir(output, pending, create=True)
        except OSError as exc:
            self.log("error", f"无法创建素材套目录：{exc}")
            QMessageBox.warning(self, "输出目录不可用", str(exc))
            return
        claimed_jobs = [source_jobs[row] for row in run_rows
                        if 0 <= row < len(source_jobs)]
        self._claim_queued_output(root, pending, claimed_jobs)
        if replace_previous and only_row is not None:
            if s.anomaly_policy == "hold":
                hit = visual.serious_overlap(jobs[0], visual.saved_findings(root, pending))
                if hit:
                    self.log("warn", f"重试暂缓，保留已有成品：{hit}")
                    self.status_label.setText("异常暂缓，已保留原成品")
                    self._starting_job_row = -1
                    self._refresh_task_progress_cell(only_row)
                    self._sync_job_buttons()
                    return
            # 任务等待期间可能被重选、改名或换主镜头。旧确认不能授权删除新任务的输出。
            approval = (self._merge_set_key(root), self._set_job_key(source_jobs[only_row], pending))
            if approval not in self._retry_approvals:
                self.log("warn", "重试对象或输出目录已变化，已保留旧输出，请重新点重试")
                return
            self._retry_approvals.discard(approval)
            options = {"background": background} if background else {}
            if not self._trash_job_outputs([only_row], "重试任务", root=root, **options):
                return
        self._update_saved_task_states(root, pending, claimed_jobs, None)
        for index, (row, job) in enumerate(zip(run_rows, jobs), 1):
            if 0 <= row < len(source_jobs):
                ref = task_output_ref(root, pending, job, self._job_no(job, index))
                refs = output_refs(source_jobs[row].get("output_refs"))
                if ref not in refs:
                    refs.append(ref)
                source_jobs[row]["output_refs"] = job["output_refs"] = refs
        if background:
            ok, message = self._save_background_jobs(root, source_jobs, pending)
            if not ok:
                self.log("warn", f"后台套任务快照保存失败：{message}")
        else:
            self._save_set_tasks(root, source_jobs or jobs, pending)
        self._last_batch = root
        self._last_run_id = time.strftime("%Y%m%d_%H%M%S")
        heads = [(job.get("name") or f"任务{self._job_no(job, i):02d}")
                 for i, job in enumerate(jobs, 1)]
        show = "、".join(heads[:4]) + (f" 等 {len(heads)} 个" if len(heads) > 4 else "")
        self.log("info", f"本套输出：{root}｜{len(jobs)} 条任务（{show}）")
        for i, job in enumerate(jobs, 1):
            master = job.get("master") or ""
            no = self._job_no(job, i)
            title = job.get("name") or ""
            self.log("info", f"任务 {no:02d}" + (f"「{title}」" if title else "")
                             + f"：{job.get('label') or '按设置'}｜主镜头 "
                             f"{camera_tag(master) if master else '自动（各镜头各读自己的画面时间）'}")

        queued_next_job = None
        if only_row is not None and not self._batch_queue_paused and not self._prefer_other(_SetOutput):
            for row in self._pending_job_rows:
                if 0 <= row < len(source_jobs) and row != only_row:
                    retry = self._pending_retry_jobs.get(row)
                    if retry is None or retry is source_jobs[row]:
                        queued_next_job = source_jobs[row]
                        break

        self._activate_phase("segment")
        self.worker = JobWorker(pending, replace(s), root, task=task, batch_dir=root,
                                jobs=jobs, parent=self,
                                volume_cap=s.concurrency,
                                queued_next_job=queued_next_job)
        if (self._ahead is not None and len(jobs) == 1 and not replace_previous
                and self._ahead.matches(root, pending, jobs[0])):
            self.worker.ahead_in, self._ahead = self._ahead, None
        else:
            self._discard_ahead()
        if (queued_next_job and not self._batch_run_paused and not self._batch_queue_paused
                and not self._pending_retry_jobs and s.precision_mode == "encode"
                and s.time_base == "clock" and s.segment_mode == "ranges"
                and selected_encoder(s) == "h264_nvenc" and s.concurrency > 1):
            self._ahead = EncodeAhead(root, pending, queued_next_job)
            self.worker.ahead_out = self._ahead
        self.worker.encoder_detected.connect(self._accept_encoder_detection)
        self.worker.log_signal.connect(self._worker_log)
        self.worker.file_started.connect(self._on_file_started)
        self.worker.task_started.connect(self._on_task_started)
        self.worker.task_finished.connect(self._on_task_finished)
        self.worker.segment_issue.connect(self._on_segment_issue)
        self.worker.task_profile.connect(self._on_task_profile)
        self.worker.camera_progress.connect(self._on_camera_progress)
        self.worker.preplan_progress.connect(self._on_preplan_progress)
        self.worker.plan_ready.connect(self._on_plan_ready)
        self.worker.seg_progress.connect(self._on_seg_progress)
        self.worker.segment_activity.connect(self._on_segment_activity)
        self.worker.seg_done.connect(self._on_seg_done)
        self.worker.file_done.connect(self._on_file_done)
        self.worker.overall.connect(self._on_overall)
        self.worker.finished_all.connect(self._on_finished)

        self._task_progress_active = True
        self._task_total = len(jobs)
        self._task_run_rows = list(run_rows)
        run_jobs = tuple(claimed_jobs)
        self._task_run_binding = _TaskRunBinding(
            root, tuple(pending), run_jobs,
            tuple(self._set_job_key(job, pending) for job in run_jobs)
        ) if run_jobs else None
        self._queue_prepare(run_rows)
        for row in run_rows:
            self._execution_state.results.pop(row, None)
            self._execution_state.locations.pop(row, None)
            self._execution_state.issues.pop(row, None)
            self._execution_state.roots.pop(row, None)
            self._execution_state.progress[row] = 0
        self._current_task_index = -1
        self._checkpoint_running()
        self._task_files_done = 0
        self._task_files_total = max(1, len(self._active_paths))
        self._task_done_rows.clear()
        self._camera_fractions.clear()
        self._camera_stages.clear()
        self._refresh_jobs()
        self._refresh_scan_buttons()
        self._summary = {}
        self._run_meta_by_path = {}
        self._problems = []
        self.lbl_seg_pct.setText("0%")
        self._refresh_queue_progress()
        self.worker.start()
        self.btn_start.setEnabled(False)
        self._refresh_merge_start_button()
        self.btn_frames_all.setEnabled(False)
        self._refresh_source_set_header()
        for b in (self.btn_mark_reset, self.btn_mark_undo):
            b.setEnabled(self._jobs_running_in_other_set is not None)
        self._sync_job_buttons()
        self.status_label.setText("分段 + 抽帧中")

    def _save_background_jobs(self, root, jobs, files):
        # 后台连续启动时只复用界面设置，任务终态取本次启动前最新的记录。
        context = dict(self._background_set_context)
        context["task_states"] = self._saved_task_states(root)
        latest = self._read_set(batch_dir=root) or {}
        if set(latest.get("files") or []) == set(files) and latest.get("scan_records"):
            context["scan_records"] = latest["scan_records"]
        return self._stage_set(jobs, self._background_set_marks, files,
                                     batch_dir=root, context=context)

    def _start_task_context(self, *, force_background: bool = False):
        """启动任务时只认当前可见套；后台在跑另一套不能串用它的文件/任务。"""
        if ((force_background or self._viewing_background_set())
                and self._background_set_settings is not None):
            return self._background_set_settings, list(self._active_paths), self._processing_jobs()
        return None, list(self.files), self._jobs

    def _pause_preview_for_low_spec(self) -> None:
        """编码期间不再停预览：选段和播放保持可用，资源由并发预算让出。"""

    def _preferred_encode_preset(self) -> str:
        return self.settings.preset

    def _low_spec_run_settings(self, s: Settings) -> Settings:
        """沿用用户指定的编码配置，自动档只调整资源预算。"""
        return s

    def toggle_pause(self) -> None:
        if not allow_run("pause_job"):
            return
        self._set_worker_paused(self._queue_pause_started_at is None)

    def _set_worker_paused(self, paused: bool) -> None:
        worker = self.worker
        if worker is None or getattr(worker, "cancelled", False) is True:
            return
        if paused == (self._queue_pause_started_at is not None):
            return
        if paused:
            self._discard_ahead()
            worker.pause()
            self._queue_pause_started_at = time.monotonic()
            self.status_label.setText("已暂停")
        else:
            worker.resume()
            self._queue_paused_seconds += max(
                0.0, time.monotonic() - self._queue_pause_started_at)
            self._queue_pause_started_at = None
            self.status_label.setText("处理中")
            self._refresh_queue_progress()
        row = self._running_job_row()
        if row >= 0:
            self._refresh_task_progress_cell(row)
        self._sync_job_buttons()

    def _on_task_started(self, job_index: int, total_jobs: int) -> None:
        """后台开始一条任务：切换任务行进度，并重置本任务已完成的镜头数。"""
        if not self._task_progress_active:
            return
        ui_row = self._task_ui_row(job_index)
        if ui_row < 0:
            return
        self._status_before_preplan = None
        self._task_total = max(1, int(total_jobs))
        self._current_task_index = int(job_index)
        self.lbl_seg_pct.setText("0%")
        # 只用已完成任务的阶段耗时修正下一条的权重，避免运行中分母变化。
        samples = [p["phases"] for p in self._task_profiles.values()
                   if p.get("phases", {}).get("切段编码", 0) > 0]
        costs = [5.0, 75.0, 15.0, 5.0]
        for sample in samples[-8:]:
            times = [sum(sample.get(k, 0) for k in group) for group in (
                ("探测", "规划/落点"), ("切段编码",), ("抽帧",), ("段校验", "OSD验收", "报表"))]
            total = sum(times)
            for i, value in enumerate(times):
                costs[i] += 100 * value / total
        self._stage_weights = tuple(value / sum(costs) for value in costs[:3])
        self._task_files_done = 0
        self._task_files_total = max(1, len(self._active_paths))
        self._task_done_rows.clear()
        self._camera_fractions.clear()
        self._camera_stages.clear()
        self._current_segment_done = 0
        self._current_segment_total = 0
        self._current_segment_pct = 0
        self._current_file_row = -1
        self._current_file_label = ""
        self._run_meta_by_path.clear()
        self._run_folder_by_path.clear()
        if self._starting_job_row == ui_row:
            self._starting_job_row = -1
        self._queue_prepare(self._task_run_rows or [ui_row])
        self._queue_file_done = {
            item for item in self._queue_file_done if item[0] != ui_row}
        self._execution_state.results.pop(ui_row, None)
        self._execution_state.progress[ui_row] = 0
        self._set_task_progress(self._current_task_index, 0)
        queue_rows = self._queue_rows or list(self._task_run_rows)
        queue_pos = queue_rows.index(ui_row) + 1 if ui_row in queue_rows else 1
        self.status_label.setText(
            f"任务 {queue_pos}/{len(queue_rows)} 处理中"
            f"｜排队 {max(0, len(queue_rows) - queue_pos)}")
        self._sync_job_buttons()

    def _on_task_finished(self, job_index: int, result: str) -> None:
        if not self._task_progress_active:
            return
        ui_row = self._task_ui_row(job_index)
        binding = self._task_run_binding
        if binding is not None and not 0 <= job_index < len(binding.keys):
            return
        if ui_row < 0 and binding is None:
            return
        if result == "failed" and self._task_needs_adjustment(ui_row):
            result = "pending"
        root = binding.folder if binding is not None else self._last_batch
        source_jobs = self._processing_jobs()
        if binding is not None:
            self._update_saved_task_states(root, binding.files, [], result,
                                           task_keys=(binding.keys[job_index],))
        elif 0 <= ui_row < len(source_jobs):
            self._update_saved_task_states(root, self._active_paths, [source_jobs[ui_row]], result)
        if job_index == self._current_task_index:
            self._current_task_index = -1
            self._camera_stages.clear()
            if result == "completed":
                self.lbl_seg_pct.setText("100%")
        if ui_row < 0:
            return
        self._execution_state.results[ui_row] = result
        self._execution_state.roots[ui_row] = root
        # 终态统一记为 100%，队列继续下一条；具体成功/待调整/失败仍由结果列展示。
        self._execution_state.progress[ui_row] = 100
        self._checkpoint_running()
        self._refresh_task_progress_cell(ui_row)
        self._refresh_queue_progress()
        self._sync_job_buttons()

    def _on_task_profile(self, job_index: int, profile: dict) -> None:
        ui_row = self._task_ui_row(job_index)
        if ui_row < 0 or self._execution_state.results.get(ui_row) in ("failed", "pending", "stopped"):
            return
        self._task_profiles[ui_row] = dict(profile or {})
        elapsed = float((profile or {}).get("elapsed") or 0.0)
        span = float((profile or {}).get("span") or 0.0)
        if elapsed > 0 and span > 0:
            current = elapsed / span
            samples = max(0, int(self.settings.eta_samples))
            alpha = 1.0 if samples == 0 else max(0.15, 1.0 / (samples + 1))
            prior = float(self.settings.eta_seconds_per_span or 0.0)
            self.settings.eta_seconds_per_span = (
                current if prior <= 0 else prior * (1.0 - alpha) + current * alpha)
            self.settings.eta_samples = min(1000, samples + 1)
            save_settings(self.settings)
        self._refresh_queue_progress()

    def _on_segment_activity(self) -> None:
        """分段阶段收到 FFmpeg 或日志活动时，给阶段看门狗续期。"""
        if self._active_phase == "segment":
            self._phase_progress_at["segment"] = time.monotonic()
            self._phase_watchdog_empty_since = 0.0

    def _on_preplan_progress(self, current: int, total: int, text: str) -> None:
        self._on_segment_activity()
        if self.worker is not None and self.worker.cancelled:
            return
        if self._status_before_preplan is None:
            self._status_before_preplan = self.status_label.text()
        total = max(1, int(total))
        current = max(1, min(total, int(current)))
        pct = int((current - 1) / total * 100)
        self.status_label.setText(f"{text} {current}/{total}")
        self.progress.setValue(pct)
        self.progress.setFormat(f"{text} {current}/{total} · {pct}%")
        self.lbl_seg_pct.setText(f"{pct}%")

    def _task_ui_row(self, job_index: int) -> int:
        row = self._task_run_rows[job_index] if 0 <= job_index < len(self._task_run_rows) else job_index
        binding = self._task_run_binding
        if binding is None:
            return row
        if not 0 <= job_index < len(binding.jobs):
            return -1
        jobs = self._processing_jobs()
        target = binding.jobs[job_index]
        if 0 <= row < len(jobs) and jobs[row] is target:
            return row
        for index, job in enumerate(jobs):
            if job is target:
                return index
        matches = [index for index, job in enumerate(jobs)
                   if self._set_job_key(job, binding.files) == binding.keys[job_index]]
        return matches[0] if len(matches) == 1 else -1

    def _set_task_progress(self, job_index: int, pct: int) -> None:
        """刷新一条任务的进度百分比，并按各任务平均值刷新右下角总任务进度。"""
        pct = max(0, min(100, int(pct)))
        ui_row = self._task_ui_row(job_index)
        if ui_row < 0:
            return
        self._execution_state.progress[ui_row] = pct
        self._refresh_task_progress_cell(
            ui_row, f"已处理 {self._task_files_done}/{self._task_files_total} 个镜头")
        self._refresh_queue_progress()

    def _on_camera_progress(self, job: int, row: int, encoded: float, extracted: float) -> None:
        if (not self._task_progress_active or job < 0 or job != self._current_task_index
                or row in self._task_done_rows or (self.sender() is not None and self.sender() is not self.worker)):
            return
        plan, encode, frames = self._stage_weights
        if extracted < 0:
            encode += frames
            frames = 0.0
        fraction = plan + encode * encoded + frames * max(0.0, extracted)
        self._camera_stages[row] = ("编码" if encoded < 0.999999 else
                                    "抽帧" if 0 <= extracted < 0.999999 else "验收")
        self._update_camera_fraction(row, min(0.99, fraction))

    def _update_camera_fraction(self, row: int, fraction: float) -> None:
        self._camera_fractions[row] = max(self._camera_fractions.get(row, 0.0), fraction)
        count = max(1, self._task_files_total)
        pct = min(99, int(100 * sum(self._camera_fractions.values()) / count + 1e-8))
        ui_row = self._task_ui_row(self._current_task_index)
        if ui_row >= 0 and pct > self._execution_state.progress.get(ui_row, 0):
            self._set_task_progress(self._current_task_index, pct)
        if self._task_progress_active:
            self.lbl_seg_pct.setText(f"{pct}%")
            self.lbl_seg_pct.setToolTip("当前任务各镜头合计进度")

    def _advance_task_progress(self, row: int) -> None:
        if (not self._task_progress_active or self._current_task_index < 0
                or row in self._task_done_rows):
            return
        self._task_done_rows.add(row)
        ui_row = self._task_ui_row(self._current_task_index)
        if ui_row < 0:
            return
        self._queue_file_done.add((ui_row, int(row)))
        self._task_files_done = min(
            self._task_files_total, self._task_files_done + 1)
        self._camera_stages.pop(row, None)
        self._update_camera_fraction(row, 1.0)
        if self._task_files_done >= self._task_files_total:
            self._sync_job_buttons()

    def _on_file_started(self, row: int, path: str) -> None:
        previous_status = self._status_before_preplan
        self._status_before_preplan = None
        self.last_job_dir = ""
        if not self._camera_fractions:
            self.lbl_seg_pct.setText("0%")
        self._current_file_row = int(row)
        self._current_file_label = path
        self._current_segment_done = 0
        self._current_segment_total = 0
        self._current_segment_pct = 0
        if self._frames_only_root:
            self._frames_only_names[row] = path
        if previous_status is not None:
            self.status_label.setText(previous_status)
            self._refresh_queue_progress()

    def _on_seg_progress(self, row: int, done: int, total: int) -> None:
        """有媒体时间进度时只记录段数，其他任务按镜头分别累计已完成段数。"""
        self._on_segment_activity()
        total = max(1, total)
        pct = min(100, int(done / total * 100))
        self._current_segment_done = max(0, min(total, int(done)))
        self._current_segment_total = total
        self._current_segment_pct = pct
        if 0 <= row < len(self._active_paths):
            self._current_file_row = int(row)
            self._current_file_label = self._active_paths[row]
        if self._task_progress_active and (row in self._camera_stages or row in self._task_done_rows):
            return
        self.lbl_seg_pct.setText(f"{pct}%")
        self.lbl_seg_pct.setToolTip(f"当前文件已完成 {done}/{total} 段（{pct}%）")
        if self._task_progress_active and self._current_task_index >= 0:
            self._update_camera_fraction(row, min(1.0, done / total))

    def _on_plan_ready(self, row: int, segments: list, stats: dict) -> None:
        job_dir = stats.get("job_dir", "")
        if job_dir:
            self.last_job_dir = job_dir
        errors = list(stats.get("clock_errors") or [])
        path = self._active_paths[row] if row < len(self._active_paths) else ""
        if path:
            if job_dir:
                self._run_folder_by_path[path] = job_dir
            if path in self.files:
                self._clock_errors_by_path[path] = errors
            meta_dir = str(stats.get("meta_dir") or "")
            if meta_dir:
                self._run_meta_by_path[path] = meta_dir
        if self.cur_path and path == self.cur_path:
            # 运行计划只代表当前正在处理的镜头，不能覆盖任务列表形成的完整段块。
            if self._jobs:
                self._sync_tracks()
            else:
                self.cur_segments = segments
                self.timeline.set_segments(self._display_segments(segments))

    def _on_file_done(self, row: int, ok: bool, message: str) -> None:
        self._advance_task_progress(row)
        stopped = self.worker is not None and self.worker.cancelled
        if self._frames_only_root:
            name = os.path.basename(
                self._frames_only_names.get(row, f"文件 {row + 1}"))
            self.lbl_seg_pct.setText("100%" if ok else self.lbl_seg_pct.text())
            if not ok and not stopped:
                why = str(message or "原因未记录").strip().splitlines()[0]
                self._problems.append(
                    ("失败", f"{name} · 只抽帧 · {why[:160]}"))
            return
        if row >= len(self._active_paths):
            return
        path = self._active_paths[row]
        if ok and not self._task_progress_active:
            self.lbl_seg_pct.setText("100%")
        meta = self._run_meta_by_path.get(path, "")
        root = self._run_folder_by_path.get(path) or (message if ok else "")
        if self._current_task_index >= 0 and root and meta:
            ui_row = self._task_ui_row(self._current_task_index)
            if ui_row >= 0:
                self._execution_state.locations.setdefault(ui_row, []).append((root, meta))
        if ok:
            self.last_job_dir = message
            summary_dir = self._run_meta_by_path.get(path, "")
            if summary_dir:
                self._collect_summary(os.path.basename(path), summary_dir)
        elif not stopped:
            why = str(message or "原因未记录").strip().splitlines()[0]
            self._problems.append(("失败", f"{os.path.basename(path)} · 整文件 · {why[:160]}"))
            if self._task_progress_active and self._current_task_index >= 0:
                self._collect_task_file_issues(path, message or "原因未记录")

    def _collect_task_file_issues(self, path: str, message: str) -> None:
        row = self._task_ui_row(self._current_task_index)
        folder = self._run_folder_by_path.get(path) or self._last_batch
        if not any(issue.source == path for issue in self._execution_state.issues.get(row, {}).values()):
            self._remember_task_issue(_TaskIssue(path, 0, message, folder))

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
            params = payload.get("params") or {}
            task_no = int(params.get("task_no") or 0)
            storage_name = str(params.get("storage_name") or "").strip()
            if task_no or storage_name:
                task = (f"{task_no:02d}:{storage_name}"
                        if task_no and storage_name else
                        storage_name or f"{task_no:02d}")
            else:
                task = os.path.basename(os.path.normpath(os.path.abspath(job_dir)))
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
        name = (os.path.basename(self._active_paths[row])
                if 0 <= row < len(self._active_paths) else "?")
        err = str(payload.get("error") or "原因未记录").strip().replace("\n", " ")
        self._problems.append(("失败", f"{name} · 段 {idx:04d} · {err[:160]}"))
        if 0 <= row < len(self._active_paths):
            path = self._active_paths[row]
            self._remember_task_issue(_TaskIssue(
                path, idx, err, self._run_folder_by_path.get(path, "")))

    def _report_run_result(self, status: str, message: str, level: str) -> None:
        """集中显示运行结果和已有的异常明细。"""
        self._log_blank()
        details = f" · {len(self._problems)} 项待检查" if self._problems else ""
        self.log(level, f"{status} · {message}{details}")
        for i, (kind, text) in enumerate(self._problems, 1):
            self.log("warn", f"{i:02d}. [{kind}] {text}")

    def _on_overall(self, done: int, total: int, frac: float) -> None:
        self._on_segment_activity()
        if total <= 0:
            return
        if self._task_progress_active:
            return
        pct = min(100, int((done + frac) / total * 100))
        self.progress.setValue(pct)
        self.progress.setFormat(f"总进度 {pct}%")

    def _retire_worker(self) -> None:
        """等待旧 QThread 真正结束后再释放引用，避免下一单元与上一线程重叠。"""
        worker = self.worker
        self.worker = None
        self._task_run_binding = None
        if worker is None:
            return
        try:
            running = worker.isRunning()
            if running is True and callable(getattr(worker, "wait", None)):
                worker.wait(5000)
        except (AttributeError, RuntimeError):
            pass
        try:
            worker.deleteLater()
        except (AttributeError, RuntimeError):
            pass

    def _on_finished(self, ok: bool, message: str) -> None:
        frames_only = bool(self._frames_only_root)
        stopped = not ok and self.worker is not None and self.worker.cancelled
        self.btn_start.setEnabled(True)
        self._refresh_merge_start_button()
        self.btn_frames_all.setEnabled(True)
        for b in (self.btn_mark_reset, self.btn_mark_undo):
            b.setEnabled(True)
        if ok:
            if not self._task_progress_active:
                self.progress.setValue(100)
            self.lbl_seg_pct.setText("100%")
        if not frames_only:
            self._report_consistency()
        if stopped and self._task_progress_active:
            for index, row in enumerate(self._task_run_rows):
                if row not in self._execution_state.results:
                    self._on_task_finished(index, "stopped")
        if stopped:
            status, level = "已停止", "warn"
        elif (not ok and any(result == "pending" for result in self._execution_state.results.values())
              and all(result in ("completed", "pending")
                      for result in self._execution_state.results.values())):
            status, level = "完成（有待调整）", "warn"
        elif not ok:
            status, level = "失败", "error"
        elif self._problems:
            status, level = "完成（有待检查项）", "warn"
        else:
            status, level = "完成", "ok"
        self.status_label.setText(status)
        self._report_run_result(status, message, level)
        self._notify_completion("分段任务结束", f"{status}｜{message}")
        self._frames_only_root = ""
        self._frames_only_names.clear()
        task_progress_active = self._task_progress_active
        self._task_progress_active = False
        self._checkpoint_running()
        self._status_before_preplan = None
        if self._queue_pause_started_at is not None:
            self._queue_paused_seconds += max(
                0.0, time.monotonic() - self._queue_pause_started_at)
            self._queue_pause_started_at = None
        if task_progress_active:
            for row, result in self._execution_state.results.items():
                if result == "failed" and not self._execution_state.issues.get(row):
                    self._execution_state.issues[row] = {
                        ("", 0): _TaskIssue("", 0, str(message), self._execution_state.roots.get(row, ""))}
                    self._refresh_task_progress_cell(row)
            for row in range(self.tbl_jobs.rowCount()):
                if row not in self._execution_state.results:
                    self._refresh_task_progress_cell(row)
            self._refresh_queue_progress()
            self._refresh_task_summary()
        self.refresh_frame_jobs()
        self._retire_worker()
        if not ok or not self._pending_job_rows or self._batch_run_paused or self._batch_queue_paused:
            self._discard_ahead()
        if not self._pending_job_rows:
            self._release_background_set()
            self._batch_run_active = False
            self._batch_run_paused = False
            self._activate_phase("idle", log=False)
        if frames_only and self._jobs_running_in_other_set is None:
            self._reload_job_results()
            self._refresh_jobs()
        self._sync_job_buttons()
        self._refresh_source_set_header()
        QTimer.singleShot(40, self._continue_work_queue)

    def _release_background_set(self) -> None:
        session = self._background_session
        if session is None:
            return
        if session.state_loaded:
            self._remember_set_task_view(self._last_batch, session.files, session.jobs,
                                         self._background_state)
        else:
            self._set_task_views.pop(self._merge_set_key(self._last_batch), None)
        self._jobs_running_in_other_set = None
        self._background_set_settings = None
        self._background_set_marks = {}
        self._background_set_context = {}
        self._task_run_rows.clear()
        self._queue_rows.clear()
        self._queue_file_done.clear()
        self._task_profiles.clear()
        self._last_batch = self._current_segment_output() if self.files else ""
        self._processing_files = list(self.files)
        self.last_job_dir = ""
        self._refresh_jobs()
        self._refresh_source_set_header()

    # ------------------------------------------------------------ 输出/校验
    def choose_output(self) -> None:
        if not allow_run("choose_output"):
            return
        folder = QFileDialog.getExistingDirectory(self, "选择输出根目录",
                                                  self.ed_out.text() or output_root())
        if folder:
            self.ed_out.setText(folder)
            self._reload_job_results()
            self._refresh_jobs()

    def open_output_dir(self) -> None:
        if not allow_run("open_output_dir"):
            return
        target = ((self._current_segment_output() if self._jobs_running_in_other_set is not None else "")
                  or self._last_batch or self.last_job_dir
                  or self.ed_out.text().strip() or output_root())
        os.makedirs(target, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _current_segment_output(self, root: str = "") -> str:
        root = root or self.ed_out.text().strip() or output_root()
        try:
            return source_set_dir(root, self.files)
        except OSError:
            return root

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
        self._maintenance_pool.start(task)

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

    def audit_current_output(self) -> None:
        """按当前任务快照验收整批输出并生成报告。"""
        if not allow_run("audit_output"):
            return
        if self._task_is_running():
            self.log("warn", "当前仍有任务运行，结束后再验收输出。")
            return
        if not self._jobs or not self.files:
            QMessageBox.information(self, "无法验收", "当前没有任务或输入视频。")
            return
        root = QFileDialog.getExistingDirectory(
            self, "选择要验收的输出根目录",
            self._current_segment_output())
        if not root:
            return
        root = self._current_segment_output(root)
        snapshot = {
            "files": list(self.files),
            "jobs": [dict(job) for job in self._jobs],
        }
        task = _AuditTask(
            root, snapshot,
            max_workers=max(1, min(4, (os.cpu_count() or 4) // 2 or 1)))
        self._audit_task = task
        task.signals.done.connect(self._on_audit_done)
        task.signals.error.connect(self._on_audit_error)
        self.btn_start.setEnabled(False)
        self._refresh_merge_start_button()
        self.btn_frames_all.setEnabled(False)
        self.status_label.setText("验收输出中")
        self.log("info", f"开始验收输出：{root}")
        self._refresh_source_set_header()
        self._maintenance_pool.start(task)

    def _on_audit_done(self, report: str, payload: object) -> None:
        data = payload or {}
        result = data.get("result") or {}
        summary = result.get("summary") or {}
        self._audit_task = None
        self.btn_start.setEnabled(True)
        self._refresh_merge_start_button()
        self.btn_frames_all.setEnabled(True)
        ok = bool(result.get("ok"))
        self.status_label.setText("验收通过" if ok else "验收不通过")
        if ok:
            self.log("ok", "输出验收通过")
        else:
            self.log("warn",
                     f"输出验收不通过：缺失输出 {summary.get('missing_outputs', 0)}，"
                     f"缺失任务 {summary.get('missing_jobs', 0)}，"
                     f"图片异常 {summary.get('image_problems', 0)}，"
                     f"OSD 异常 {summary.get('osd_bad', 0)}")
        self.log("info", f"验收报告：{report}")
        self._refresh_source_set_header()
        QTimer.singleShot(0, self._continue_work_queue)

    def _on_audit_error(self, _root: str, message: str) -> None:
        self._audit_task = None
        self.btn_start.setEnabled(True)
        self._refresh_merge_start_button()
        self.btn_frames_all.setEnabled(True)
        self.status_label.setText("验收失败")
        self.log("error", f"输出验收失败：{message}")
        self._refresh_source_set_header()
        QTimer.singleShot(0, self._continue_work_queue)

    # ------------------------------------------------------------ 日志
    def _full_log_text(self) -> str:
        return "\n".join(plain for plain, _, _ in self._log_entries)

    def _copy_log(self) -> None:
        QApplication.clipboard().setText(self._full_log_text())
        self.status_label.setText("完整日志已复制")

    def _refresh_log_view(self, details: bool) -> None:
        entries = (rich for _, rich, detail in self._log_entries if details or not detail)
        self.log_view.setHtml("".join(f'<p style="margin:0">{entry}</p>' for entry in entries))
        bar = self.log_view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _append_log(self, plain: str, rich: str, *, detail: bool = False) -> None:
        self._log_entries.append((plain, rich, detail))
        if detail and not self.chk_log_details.isChecked():
            return
        bar = self.log_view.verticalScrollBar()
        stick = bar.value() >= bar.maximum() - 4
        self.log_view.append(rich)
        if stick:
            bar.setValue(bar.maximum())

    def _log_blank(self) -> None:
        self._append_log("", "&nbsp;", detail=True)

    def _log_rule(self, title: str = "", level: str = "info") -> None:
        title = str(title or "").strip()
        if title:
            color = LEVEL_COLOR.get(level, "#b8bec5")
            self._append_log(title, f'<b style="color:{color}">{html.escape(title)}</b>')
        else:
            self._log_blank()

    def _worker_log(self, level: str, message: str) -> None:
        """后台套的日志加套名前缀，避免和当前可见套混在一起。"""
        self._on_segment_activity()
        if self._jobs_running_in_other_set is not None:
            name = os.path.basename(self._last_batch) or "后台套"
            message = f"[后台 {name}] {message}"
        self.log(level, message)

    def log(self, level: str, message: str, indent: int = 0, *, detail: bool = False) -> None:
        message = str(message)
        detail = level == "info" and (detail or message.startswith((
            "文件耗时 ", "快速范围预检：", "端点预规划：", "本次以 ")))
        color = LEVEL_COLOR.get(level, "#b8bec5")
        stamp = time.strftime("%H:%M:%S")
        pad = "&nbsp;" * (2 * indent)
        label = {"warn": "警告", "error": "失败"}.get(level, "")
        emphasis = f'<b style="color:{color}">{label}</b> ' if label else ""
        pieces = re.split(r"([A-Za-z]:[\\/][^｜\n<>]+)", message)
        body = "".join(
            f'<span style="color:#929ead">{html.escape(piece)}</span>'
            if i % 2 else html.escape(piece)
            for i, piece in enumerate(pieces)).replace("\n", "<br>")
        plain_label = f"{label} " if label else ""
        self._append_log(
            f"[{stamp}] {' ' * (2 * indent)}{plain_label}{message}",
            f'<span style="color:#818b98">[{stamp}]</span> {pad}{emphasis}'
            f'<span style="color:{LEVEL_COLOR["ok"] if level == "ok" else "#c8d0da"}">{body}</span>',
            detail=detail)

    # ------------------------------------------------------------ 关闭
    def _save_before_exit(self) -> bool:
        """退出选“是”与 Ctrl+S 共用一次全局保存，失败时保留窗口。"""
        has_content = bool(self._jobs or self.files or self._set_drafts or self._merge_tasks or self._set_work
                           or self._active_set_scan or self._merge_queue or self._pending_job_rows
                           or self.mark_in is not None
                           or self.mark_out is not None)
        save = False
        interactive = (self.isVisible()
                       and os.environ.get("QT_QPA_PLATFORM", "").lower()
                       != "offscreen")
        if has_content and interactive:
            answer = QMessageBox.question(
                self, "退出程序",
                "是否全局保存各套的合成、分段抽帧、扫描结果和未完成队列？\n"
                "选择“是”会在下次启动时自动恢复。",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            save = answer == QMessageBox.StandardButton.Yes
        if save and not self.save_current_tasks():
            QMessageBox.warning(self, "全局保存失败", self.status_label.text())
            return False
        return True

    def _shutdown_background(self) -> None:
        """关闭窗口时尽量收掉后台线程，避免只关掉界面、进程还挂着。"""
        pools = (
            getattr(self, "_scan_pool", None),
            getattr(self, "_track_pool", None),
            getattr(self, "_probe_pool", None),
            getattr(self, "_endpoint_warm_pool", None),
            getattr(self, "_proxy_pool", None),
            getattr(self, "_maintenance_pool", None),
        )
        for pool in pools:
            if pool is None:
                continue
            try:
                pool.clear()
                # 总关闭时间必须短而确定；真正卡死的线程交给下面的
                # kill_all 和 main() 的冻结版进程收尾处理。
                pool.waitForDone(250)
            except Exception:  # noqa: BLE001
                pass
        try:
            global_pool = QThreadPool.globalInstance()
            global_pool.clear()
            global_pool.waitForDone(250)
        except Exception:  # noqa: BLE001
            pass

    def _arm_exit_watchdog(self) -> None:
        """兜底：窗口关了但还有线程卡住时，10 秒后结束进程（单文件版连引导进程一起收掉）。"""
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return

        def force_exit() -> None:
            try:
                kill_all()
            except Exception:  # noqa: BLE001
                pass
            try:
                onefile = (getattr(sys, "frozen", False)
                           and os.path.basename(getattr(sys, "_MEIPASS", "")).startswith("_MEI"))
                if onefile:
                    parent = os.getppid()
                    if parent and parent != os.getpid():
                        os.kill(parent, 9)
            except Exception:  # noqa: BLE001
                pass
            os._exit(0)

        timer = threading.Timer(6.0, force_exit)
        timer.daemon = True
        timer.start()

    def closeEvent(self, event) -> None:  # noqa: N802
        if not getattr(self, "_closing_for_update", False) and not self._save_before_exit():
            event.ignore()
            return
        self._closing = True
        self._cancel_merge_probe()
        self._visual_cancel.set()
        self._scan_pause.clear()
        self._performance_cancel.set()
        self._discard_ahead()
        self._arm_exit_watchdog()
        self._cancel_preview_proxy()
        self._resource_timer.stop()
        self._stop_frame_hold()
        self._idle_release_timer.stop()
        self._pending_job_rows.clear()
        self._pending_retry_jobs.clear()
        self._set_work.clear()
        self._scan_waiting = False
        self._endpoint_warm_timer.stop()
        self._endpoint_warm_cancel.set()
        self._endpoint_warm_pool.clear()
        self._endpoint_warm_pool.waitForDone(500)
        self._endpoint_warm_task = None
        # 关闭还开着的弹窗（例如批量取名、更新说明），否则主窗口关了进程仍在。
        try:
            for widget in QApplication.topLevelWidgets():
                if widget is not self and widget.isVisible():
                    widget.close()
        except Exception:  # noqa: BLE001
            pass
        if self.worker is not None:
            self.worker.cancel()
            if not self.worker.wait(1800):
                self.worker.terminate()
                self.worker.wait(500)
        self._shutdown_background()
        try:
            kill_all()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.vplayer.stop()
        except Exception:
            pass
        save_settings(self.collect_settings())
        super().closeEvent(event)
        if os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
            QTimer.singleShot(0, QApplication.instance().quit)
