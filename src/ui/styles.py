"""深色主题样式表。

QSS 只要改到 QSpinBox / QCheckBox 的边框与 padding，Qt 就不再画原生箭头和对勾，
必须自己提供图片，否则就是「箭头点不到、勾选框只有色块没有√」。这里在启动时
用 QPainter 现画三张小图（上箭头 / 下箭头 / 对勾）落到 config\\_ui 下再引用，
不额外带图片资源，也不依赖第三方图标主题。
"""
from __future__ import annotations

import os
import tempfile

from ..paths import app_dir


def _icon_dir() -> str:
    """图片落盘目录：优先进程序目录，不可写（如只读部署）时退回临时目录。"""
    for base in (os.path.join(app_dir(), "config", "_ui"),
                 os.path.join(tempfile.gettempdir(), "sentinel_ui")):
        try:
            os.makedirs(base, exist_ok=True)
            probe = os.path.join(base, ".write_test")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("1")
            os.remove(probe)
            return base
        except OSError:
            continue
    return ""


def _paint(name: str, draw) -> str:
    """画一张 32×32 透明 PNG（高分屏下缩放也清晰），返回 QSS 可用的正斜杠路径。"""
    d = _icon_dir()
    if not d:
        return ""
    path = os.path.join(d, name)
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path.replace("\\", "/")
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QPainter, QPixmap

    pm = QPixmap(32, 32)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    try:
        draw(p)
    finally:
        p.end()
    try:
        pm.save(path, "PNG")
    except Exception:  # noqa: BLE001
        return ""
    return path.replace("\\", "/")


def _draw_triangle(p, up: bool, color: str = "#d6d8db") -> None:
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QColor, QPolygonF

    p.setPen(QColor(color))
    p.setBrush(QColor(color))
    pts = ([QPointF(9, 19), QPointF(23, 19), QPointF(16, 11)] if up
           else [QPointF(9, 13), QPointF(23, 13), QPointF(16, 21)])
    p.drawPolygon(QPolygonF(pts))


def _draw_check(p) -> None:
    from PyQt6.QtCore import QPointF, Qt
    from PyQt6.QtGui import QColor, QPen

    pen = QPen(QColor("#ffffff"), 4)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.drawPolyline([QPointF(8, 17), QPointF(14, 23), QPointF(24, 10)])


def _draw_chevron(p, color: str = "#c6ccd3") -> None:
    from PyQt6.QtCore import QPointF, Qt
    from PyQt6.QtGui import QColor, QPen

    pen = QPen(QColor(color), 4)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.drawPolyline([QPointF(10, 13), QPointF(16, 20), QPointF(22, 13)])


_ICON_FILES = {
    "@ARROW_UP@": ("arrow_up_v1.png", lambda p: _draw_triangle(p, True)),
    "@ARROW_DOWN@": ("arrow_down_v1.png", lambda p: _draw_triangle(p, False)),
    "@ARROW_UP_OFF@": ("arrow_up_off_v1.png",
                       lambda p: _draw_triangle(p, True, "#5a616a")),
    "@ARROW_DOWN_OFF@": ("arrow_down_off_v1.png",
                         lambda p: _draw_triangle(p, False, "#5a616a")),
    "@CHEVRON_OFF@": ("chevron_off_v1.png",
                      lambda p: _draw_chevron(p, "#5a616a")),
    "@CHECK@": ("check_v1.png", _draw_check),
    "@CHEVRON@": ("chevron_v1.png", _draw_chevron),
}


def icon_paths() -> dict[str, str]:
    """生成/复用图标，返回 {占位符: 路径}；生成失败时值为空串。"""
    return {key: _paint(fname, fn) for key, (fname, fn) in _ICON_FILES.items()}


DARK_QSS = """
QWidget {
    background: #17191d;
    color: #d9dce0;
    font-family: "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI";
    font-size: 10pt;
}
QMainWindow, QDialog { background: #17191d; }
QGroupBox {
    border: 1px solid #2e333a;
    border-radius: 8px;
    margin-top: 14px;
    padding-top: 10px;
    background: #1e2126;
}
QGroupBox[workPanel="true"] { border: 0; background: #1c1f24; }
QLabel[previewSecondary="true"][previewPlaying="true"],
QComboBox[previewSecondary="true"][previewPlaying="true"] { color: #a0adbd; }
QComboBox[previewSecondary="true"][previewPlaying="true"]:hover,
QComboBox[previewSecondary="true"][previewPlaying="true"]:focus { color: #e4eaf2; }
QSlider[previewSecondary="true"][previewPlaying="true"]::handle:horizontal {
    background: #8292a8;
}
QSlider[previewSecondary="true"][previewPlaying="true"]::handle:horizontal:hover {
    background: #65a3ff;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
    color: #a9b6c2;
    font-size: 10pt;
    font-weight: 600;
}
QPushButton {
    background: #2b3138;
    border: 1px solid #3d434c;
    border-radius: 7px;
    padding: 5px 11px;
    color: #d9dce0;
    font-size: 10pt;
}
QPushButton:hover { background: #39404a; border-color: #4d5560; }
QPushButton:pressed { background: #23282e; border-color: #3d434c; }
QPushButton:disabled { color: #5d646c; background: #212429; border-color: #2a2e34; }
QPushButton#primary {
    background: #326ed1;
    border-color: #4b80d7; color: #ffffff; font-weight: 600;
}
QPushButton#primary:hover {
    background: #3e7be0;
    border-color: #6e9bdf;
}
QPushButton#primary:pressed { background: #2456a3; border-color: #2456a3; }
QPushButton#primary:disabled {
    background: #253247; border-color: #2e3d52; color: #7d94b3;
}
QPushButton#danger:enabled { background: #542b32; border-color: #754450; color: #ffe0e3; }
QPushButton#danger:enabled:hover { background: #6a3540; border-color: #8a5360; }
QPushButton#danger:enabled:pressed { background: #43252b; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit, QDateTimeEdit {
    background: #20242a;
    border: 1px solid #363c45;
    border-radius: 5px;
    padding: 4px 8px;
    selection-background-color: #2f6fd0;
    selection-color: #ffffff;
}
QLineEdit:hover, QSpinBox:hover, QDoubleSpinBox:hover, QComboBox:hover,
QPlainTextEdit:hover { border-color: #454d57; }
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus,
QPlainTextEdit:focus { border-color: #3d8bfd; }

/* 数字框：给右侧两个按钮留出固定宽度，否则默认按钮区只有几像素，箭头看得见点不到 */
QSpinBox, QDoubleSpinBox { padding-right: 22px; }
QSpinBox::up-button, QDoubleSpinBox::up-button {
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 21px;
    background: #2c323a;
    border-left: 1px solid #3d434c;
    border-top-right-radius: 4px;
}
QSpinBox::down-button, QDoubleSpinBox::down-button {
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 21px;
    background: #2c323a;
    border-left: 1px solid #3d434c;
    border-bottom-right-radius: 4px;
}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {
    background: #414a54;
}
QSpinBox::up-button:pressed, QDoubleSpinBox::up-button:pressed,
QSpinBox::down-button:pressed, QDoubleSpinBox::down-button:pressed {
    background: #4a545f;
}
QSpinBox::up-button:disabled, QDoubleSpinBox::up-button:disabled,
QSpinBox::down-button:disabled, QDoubleSpinBox::down-button:disabled {
    background: #212429;
}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {
    image: url("@ARROW_UP@");
    width: 12px;
    height: 12px;
}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {
    image: url("@ARROW_DOWN@");
    width: 12px;
    height: 12px;
}
QSpinBox::up-arrow:disabled, QDoubleSpinBox::up-arrow:disabled {
    image: url("@ARROW_UP_OFF@");
}
QSpinBox::down-arrow:disabled, QDoubleSpinBox::down-arrow:disabled {
    image: url("@ARROW_DOWN_OFF@");
}
QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {
    color: #5d646c;
    background: #1b1e22;
    border-color: #2a2e34;
}

/* 下拉框：同样要自己画三角，否则 QSS 化之后箭头会消失 */
QComboBox { padding-right: 20px; }
QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: center right;
    width: 22px;
    border-left: 1px solid #33383f;
    background: #2b3138;
    border-top-right-radius: 4px;
    border-bottom-right-radius: 4px;
}
QComboBox::drop-down:hover { background: #39404a; }
QComboBox::down-arrow {
    image: url("@CHEVRON@");
    width: 11px;
    height: 11px;
}
QComboBox::down-arrow:disabled { image: url("@CHEVRON_OFF@"); }
QComboBox QAbstractItemView {
    background: #23272d; border: 1px solid #3d434c; border-radius: 5px;
    padding: 3px;
    selection-background-color: #2f6fd0; selection-color: #ffffff;
    outline: none;
}
QMenu {
    background: #23272d;
    border: 1px solid #3d434c;
    border-radius: 6px;
    padding: 4px;
}
QMenu::item { padding: 6px 24px 6px 12px; border-radius: 4px; }
QMenu::item:selected { background: #2f6fd0; color: #ffffff; }
QMenu::separator { height: 1px; background: #33383f; margin: 4px 8px; }
QTableWidget, QListWidget, QTreeWidget {
    background: #1a1d22;
    alternate-background-color: #1f2329;
    border: 1px solid #2e333a;
    border-radius: 6px;
    gridline-color: #262b31;
    selection-background-color: #2f6fd0;
    selection-color: #ffffff;
    outline: none;
}
QTableWidget::item:hover, QListWidget::item:hover {
    background: rgba(61, 139, 253, 22);
}
QTableWidget::item:selected, QListWidget::item:selected {
    background: #263d60;
    color: #eef4ff;
}
QTableWidget[queueTable="true"]::item { border-bottom: 1px solid #2a3039; }
QTableWidget[queueTable="true"] QHeaderView::section { border-right: 0; }
QHeaderView::section {
    background: #23272e;
    color: #a9b6c2;
    font-size: 9pt;
    border: none;
    border-right: 1px solid #2e333a;
    border-bottom: 1px solid #2e333a;
    padding: 6px 8px;
}
QTableWidget::item, QListWidget::item { padding: 3px 6px; }
QTableCornerButton::section {
    background: #23272e; border: none; border-bottom: 1px solid #2e333a;
}
QTabWidget::pane {
    border: 1px solid #2e333a; border-radius: 6px; background: #1e2126;
    top: -1px;
}
QTabBar::tab {
    background: transparent; color: #8d97a1; font-size: 10pt; padding: 7px 20px;
    border: none;
    border-bottom: 2px solid transparent;
    margin-right: 2px;
}
QTabBar::tab:hover { color: #c9ced4; }
QTabBar::tab:selected {
    color: #ffffff; font-weight: 600;
    border-bottom: 2px solid #3d8bfd;
}
QProgressBar {
    background: #20262f; border: 1px solid #2e3743; border-radius: 5px;
    text-align: center; height: 16px; color: #cfd3d8;
}
QProgressBar::chunk {
    background: #365f9a;
    border-radius: 4px;
}
QTextEdit {
    background: #14161a; border: 1px solid #2e333a; border-radius: 6px;
    padding: 4px;
    font-family: "Cascadia Mono", Consolas, "Microsoft YaHei UI", monospace;
    font-size: 10pt;
    selection-background-color: #2f6fd0;
}
QFrame#taskSummary {
    background: #222a35;
    border: 1px solid #344253;
    border-radius: 8px;
}
QLabel#taskSummaryText { color: #dbe5f2; font-weight: 600; }
QPushButton[resultAction="true"]:enabled {
    background: #294b76; border-color: #41699b; color: #edf5ff;
}
QPushButton[resultAction="true"]:enabled:hover {
    background: #365f92; border-color: #6696ce;
}
QPushButton[resultAction="true"]:enabled:pressed { background: #254469; }
QListWidget#taskIssueList { padding: 3px; }
QListWidget#taskIssueList::item { padding: 7px 8px; border-radius: 4px; }
QLabel#taskIssueHeading { color: #b8c7da; font-weight: 600; }
QTextEdit#taskIssueReason {
    background: #20252e;
    color: #d9e3f0;
    padding: 8px;
    font-family: "Microsoft YaHei UI", "Segoe UI";
}
QPushButton#previewMore { background: #27313d; border-color: #354353; }
QPushButton#previewMore:hover { background: #303f50; border-color: #4a6079; }
QPushButton#previewMore:pressed { background: #263645; }
QDialog#previewOptions { background: #252e3a; border: 1px solid #435873; }
QGroupBox#previewWorkspace, QWidget#previewVideoPane, QWidget#previewTrackPane,
QSplitter#previewSplitter { background: #1b222c; }
QGroupBox#previewWorkspace::title { color: #c1cedf; }
QSplitter#previewSplitter::handle { background: #202935; }
QSplitter#previewSplitter::handle:hover { background: #374c66; }
QWidget#previewIdle {
    background: qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #151b24,stop:1 #1b222c);
}
QGroupBox#previewWorkspace QLabel, QGroupBox#workspaceLog QLabel,
QGroupBox#workspaceLog QCheckBox { background: transparent; }
QLabel#previewIdleGlyph { color: #7590ae; font-size: 28pt; }
QLabel#previewIdleMessage { color: #b2c1d4; }
QWidget#previewTransport, QWidget#previewMarkStrip { background: #1e2631; }
QWidget#previewMarkStrip QPushButton { padding-left: 6px; padding-right: 6px; }
QPushButton[frameStep="true"] { padding-left: 5px; padding-right: 5px; }
QWidget#previewMarkStrip QPushButton:enabled, QPushButton[frameStep="true"]:enabled,
QGroupBox#workspaceLog QPushButton:enabled {
    background: #27303a; border-color: #34404d;
}
QWidget#previewMarkStrip QPushButton:enabled:hover, QPushButton[frameStep="true"]:enabled:hover,
QGroupBox#workspaceLog QPushButton:enabled:hover { background: #303c49; border-color: #495b70; }
QWidget#previewMarkStrip QPushButton:enabled:pressed, QPushButton[frameStep="true"]:enabled:pressed,
QGroupBox#workspaceLog QPushButton:enabled:pressed { background: #222b36; }
QPushButton#primary[previewPlay="true"] {
    padding: 1px 5px; background: #325782; border-color: #496c94;
}
QPushButton#primary[previewPlay="true"]:hover { background: #3c6899; border-color: #6588ae; }
QPushButton#primary[previewPlay="true"]:pressed { background: #2b4b72; }
QLabel#previewTimecode {
    color: #d1deef;
    font-family: "Cascadia Mono", Consolas, "Microsoft YaHei UI", monospace;
    font-size: 10pt;
}
QFrame#suiteHeader {
    background: #202832; border: 1px solid #303d4c; border-radius: 7px;
}
QLabel#suiteName { color: #e0e9f4; font-weight: 600; }
QTableWidget#workspaceTasks { color: #e0e7f0; }
QPushButton[rowAction="true"]:enabled {
    background: #242e3b; border-color: #3a4a5d;
    padding: 2px 6px;
}
QPushButton[rowAction="true"]:enabled:hover { background: #30445d; border-color: #5b7ead; }
QPushButton[rowAction="true"]:enabled:pressed { background: #1e3047; }
QPushButton:focus { border-color: #5987bd; }
QPushButton#primary:focus, QPushButton[resultAction="true"]:focus { border-color: #85b2eb; }
QGroupBox#workspaceLog { background: #1b2027; }
QGroupBox#workspaceLog::title { color: #a3aec0; }
QTextEdit#workspaceLogText { background: #161b22; border-color: #29323e; }
QScrollBar:vertical { background: transparent; width: 9px; margin: 2px 1px 2px 1px; }
QScrollBar::handle:vertical { background: #3d434c; border-radius: 4px; min-height: 28px; }
QScrollBar::handle:vertical:hover { background: #4d5560; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QScrollBar:horizontal { background: transparent; height: 9px; margin: 1px 2px 1px 2px; }
QScrollBar::handle:horizontal { background: #3d434c; border-radius: 4px; min-width: 28px; }
QScrollBar::handle:horizontal:hover { background: #4d5560; }
QStatusBar {
    background: #17191d; color: #a9b6c2; font-size: 9pt;
    border-top: 1px solid #262b31;
}
QStatusBar::item { border: none; }
QCheckBox, QRadioButton { spacing: 7px; }
QCheckBox::indicator, QRadioButton::indicator {
    width: 15px; height: 15px; border: 1px solid #4d5560;
    border-radius: 4px; background: #20242a;
}
QCheckBox::indicator:hover, QRadioButton::indicator:hover { border-color: #5b9dff; }
QCheckBox::indicator:checked {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                                stop:0 #3d8bfd, stop:1 #2f6fd0);
    border-color: #3d8bfd;
    image: url("@CHECK@");
}
QRadioButton::indicator { border-radius: 8px; }
QRadioButton::indicator:checked {
    background: #3d8bfd; border-color: #3d8bfd;
}
QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {
    background: #1b1e22; border-color: #2a2e34;
}
QCheckBox:disabled, QRadioButton:disabled { color: #5d646c; }
QSplitter::handle { background: transparent; }
QSplitter::handle:vertical { height: 5px; }
QSplitter::handle:horizontal { width: 5px; }
QSplitter::handle:hover { background: #3d8bfd; }
QLabel#hint { color: #8d97a1; }
QLabel#segPct {
    color: #7fb0ff;
    font-family: Consolas, "Cascadia Mono", "Courier New", monospace;
    font-size: 15px; font-weight: 600;
}
QLabel#bad { color: #ff8a80; }
QLabel#good { color: #7bdc8a; }
QToolTip {
    background: #23272d; color: #d9dce0; border: 1px solid #3d434c;
    padding: 6px 8px; border-radius: 4px;
}
QSlider::groove:horizontal {
    height: 3px; background: #2b3138; border-radius: 1px;
}
QSlider::sub-page:horizontal {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                                stop:0 #2f6fd0, stop:1 #3d8bfd);
    border-radius: 2px;
}
QSlider::add-page:horizontal { background: #2b3138; border-radius: 2px; }
QSlider::handle:horizontal {
    width: 14px; height: 14px; margin: -5px 0; border-radius: 7px;
    background: #e8ebee; border: 1px solid #2f6fd0;
}
QSlider::handle:horizontal:hover { background: #ffffff; border-color: #5b9dff; }
QSlider::handle:horizontal:pressed { background: #3d8bfd; }
QSlider:disabled::sub-page:horizontal { background: #3d434c; }
QSlider:disabled::handle:horizontal { background: #5d646c; border-color: #3d434c; }
QSlider#previewSeek { background: transparent; }
QSlider#previewSeek::groove:horizontal, QSlider#previewSeek::add-page:horizontal {
    height: 3px; background: #303d4d; border-radius: 1px;
}
QSlider#previewSeek::sub-page:horizontal { background: #547aab; border-radius: 1px; }
QSlider#previewSeek::handle:horizontal {
    width: 9px; height: 9px; margin: -3px 0; border-radius: 5px;
    background: #8fa8c5; border: 1px solid #627e9f;
}
QSlider#previewSeek::handle:horizontal:hover { background: #b0c3d9; }
QSlider#previewSeek:disabled::sub-page:horizontal { background: #303d4d; }
QSlider#previewSeek:disabled::handle:horizontal { background: #526275; border-color: #526275; }
QPushButton#primary:checked { background: #2456a3; }
QVideoWidget { background: #000000; }
QStackedWidget { background: #000000; }
"""


def dark_qss() -> str:
    """把图标占位符换成实际图片路径；没画出来就退回不显示图片。"""
    qss = DARK_QSS
    from PyQt6.QtWidgets import QApplication

    if QApplication.instance() is not None:   # 没有 GUI 就画不了位图
        for key, path in icon_paths().items():
            qss = qss.replace(f'"{key}"', f'"{path}"' if path else '""')
    # 空路径会让 Qt 报错，直接去掉那一行
    lines = [ln for ln in qss.splitlines()
             if not (ln.strip().startswith("image:") and '""' in ln)]
    return "\n".join(lines)

