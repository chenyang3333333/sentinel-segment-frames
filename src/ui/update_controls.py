"""主窗口的检查更新和安装提示。"""
from __future__ import annotations

import sys
from functools import partial
from pathlib import Path

from PyQt6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, pyqtSignal
from PyQt6.QtGui import QTextDocument
from PyQt6.QtWidgets import (QDialog, QDialogButtonBox, QLabel, QMenu,
                             QMessageBox, QPushButton, QTextEdit, QVBoxLayout)

from ..paths import TOOL_VERSION
from ..updater import can_install, check_update, download_update, start_install


class _UpdateTask(QRunnable):
    class Signals(QObject):
        result = pyqtSignal(object)
        error = pyqtSignal(str)
        progress = pyqtSignal(int)

    def __init__(self, operation):
        super().__init__()
        self.operation = operation
        self.signals = self.Signals()

    def run(self) -> None:
        try:
            self.signals.result.emit(self.operation())
        except Exception as exc:
            self.signals.error.emit(str(exc))


class UpdateControls(QObject):
    def __init__(self, window, toolbar):
        super().__init__(window)
        self.window = window
        self.supported = can_install()
        self.update = None
        self.stage = None
        self.task = None
        help_button = QPushButton("帮助")
        help_button.setFixedHeight(30)
        menu = QMenu(help_button)
        help_button.setMenu(menu)
        menu.addAction("快捷键", window.show_shortcuts)
        menu.addAction("检查更新", lambda: self.check(manual=True))
        toolbar.addWidget(help_button)
        self.button = QPushButton()
        self.button.hide()
        self.button.clicked.connect(self.show_update)
        window.statusBar().addPermanentWidget(self.button)
        if self.supported:
            QTimer.singleShot(2200, self.check)

    def _run(self, operation, success, failure, progress=None):
        self.task = _UpdateTask(operation)
        self.task.signals.result.connect(success)
        self.task.signals.error.connect(failure)
        if progress is not None:
            self.task.signals.progress.connect(progress)
        QThreadPool.globalInstance().start(self.task)

    def check(self, manual=False):
        if not self.supported:
            if manual:
                QMessageBox.information(self.window, "检查更新", "软件内更新适用于 Windows 单文件版。")
        elif self.task is not None:
            if manual:
                self.window.statusBar().showMessage("正在检查或下载更新", 4000)
        elif self.stage or (self.update and not manual):
            self.show_update()
        else:
            if manual:
                self.window.statusBar().showMessage("正在检查更新…")
            self._run(check_update, partial(self._checked, manual),
                      partial(self._check_failed, manual))

    def _checked(self, manual, update):
        self.task = None
        if manual:
            self.window.statusBar().clearMessage()
        if update is None:
            self.update = None
            self.button.hide()
            if manual:
                QMessageBox.information(self.window, "检查更新", f"当前版本 {TOOL_VERSION} 已是最新正式版。")
            return
        self.update = update
        self.button.setText(f"有新版本 {update.version}")
        self.button.show()
        if manual or not self.window._task_is_running():
            self.show_update()

    def _check_failed(self, manual, error):
        self.task = None
        if manual:
            self.window.statusBar().clearMessage()
            QMessageBox.warning(self.window, "检查更新失败", error)

    def show_update(self):
        if not self.update or self.task is not None:
            return
        dialog = QDialog(self.window)
        dialog.setWindowTitle("软件更新")
        dialog.resize(560, 380)
        layout = QVBoxLayout(dialog)
        update = self.update
        layout.addWidget(QLabel(f"{TOOL_VERSION} → {update.version}　　{update.size / 1024**2:.1f} MiB"))
        notes = QTextEdit()
        notes.setReadOnly(True)
        notes.document().setMarkdown(
            update.notes, QTextDocument.MarkdownFeature.MarkdownDialectGitHub
            | QTextDocument.MarkdownFeature.MarkdownNoHTML)
        layout.addWidget(notes)
        buttons = QDialogButtonBox()
        buttons.addButton("暂不更新", QDialogButtonBox.ButtonRole.RejectRole)
        action = "重启并更新" if self.stage else "下载更新"
        start = buttons.addButton(action, QDialogButtonBox.ButtonRole.AcceptRole)
        start.setObjectName("primary")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if self.stage:
                self._install()
            else:
                self._download()

    def _download(self):
        target = Path(sys.executable).resolve()
        self.button.setEnabled(False)
        self.button.setText("下载更新 0%")
        last_pct = -1

        def operation():
            def progress(done, total):
                nonlocal last_pct
                percent = done * 100 // total
                if percent != last_pct:
                    last_pct = percent
                    signals.progress.emit(percent)
            return download_update(self.update, target, progress)

        # 信号在任务入队前连接，下载完成后才恢复按钮。
        self.task = _UpdateTask(operation)
        signals = self.task.signals
        signals.result.connect(self._downloaded)
        signals.error.connect(self._download_failed)
        signals.progress.connect(self._show_progress)
        QThreadPool.globalInstance().start(self.task)

    def _show_progress(self, percent):
        self.button.setText(f"下载更新 {percent}%")

    def _downloaded(self, stage):
        self.task = None
        self.stage = stage
        self.button.setText("重启并更新")
        self.button.setEnabled(True)

    def _download_failed(self, error):
        self.task = None
        self.button.setText(f"有新版本 {self.update.version}")
        self.button.setEnabled(True)
        QMessageBox.warning(self.window, "更新下载失败", error)

    def _install(self):
        window = self.window
        if (window._task_is_running() or window._merge_queue
                or window._pending_job_rows or window._scan_waiting):
            QMessageBox.information(window, "软件更新", "请等当前任务和队列处理完，再重启更新。")
            return
        if not window.save_current_tasks():
            QMessageBox.warning(window, "软件更新", "任务保存失败，请先处理保存问题。")
            return
        try:
            start_install(self.stage, Path(sys.executable).resolve(), self.update)
        except OSError as exc:
            QMessageBox.warning(window, "无法启动更新", str(exc))
            return
        window._closing_for_update = True
        window.close()
