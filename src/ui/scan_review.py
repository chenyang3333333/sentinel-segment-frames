"""扫描设置、异常复核与分段区间联动。"""
from __future__ import annotations

import csv
import os
import time

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog,
                            QFormLayout, QGridLayout, QHBoxLayout, QLabel, QMessageBox,
                            QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout)

from .. import visual_scan as vs
from ..config import save_settings
from ..proc_guard import GATE
from ..paths import allow_run
from ..timecode import format_tc

MODES = {"fast": "快速扫描", "smart": "智能扫描", "deep": "深度扫描"}
CHECKS = {"clock": "时间跳变", "drop": "码流丢帧", "jump": "画面跳帧", "freeze": "重复和冻结",
          "black": "黑屏和花屏", "sync": "多路同步和漂移", "join": "合并接缝"}
POLICIES = {"warn": "仅提醒，正常输出", "hold": "明确异常暂缓该任务", "skip": "跳过异常采样点并记录"}


class ScanReview:
    def _add_scan_controls(self, grid):
        self.btn_visual = QPushButton("智能扫描")
        self.btn_review = QPushButton("异常列表")
        self.btn_scan_pause = QPushButton("暂停扫描")
        self.btn_scan_pause.setEnabled(False)
        self.btn_scan_stop = QPushButton("停止本套")
        self.btn_scan_stop.setEnabled(False)
        self.btn_scan_stop.setToolTip("停止正在扫描的一套，继续下一套扫描")
        buttons = ((self.btn_visual, self._edit_visual),
                   (self.btn_scan_pause, self._toggle_scan_pause),
                   (self.btn_scan_stop, self.stop_scan_set),
                   (self.btn_review, self._review_events))
        for col, (btn, slot) in enumerate(buttons, 1):
            btn.clicked.connect(slot)
            btn.setFixedHeight(32)
            grid.setColumnStretch(col, 1)
            grid.addWidget(btn, 0, col)

    def _visual_settings_changed(self, *_):
        s = self.settings
        profile = self._phase_profile
        threads = max(1, min(4, (profile.physical_cores-1)//max(1, self._configured_scan_workers())))
        previous = self._visual_options
        self._visual_options = vs.Options(
            "deep" if s.detect_freezes else s.visual_mode,
            s.visual_sensitivity, tuple(s.visual_checks or ()), s.visual_gpu, s.visual_cache,
            float(s.freeze_min_duration or .5), self._resolved_encoder_key(), threads,
            max(1, int(s.gpu_sessions or (2 if "nvenc" in self._resolved_encoder_key() else 1))),
            s.performance_mode == "auto")
        opt = self._visual_options
        if self._active_phase == "scan" and not self._merge_active and self.worker is None:
            GATE.set_gpu_sessions(opt.sessions)
        if (previous.mode != opt.mode and self._active_set_scan
                and not self._active_set_scan.fine_path):
            self._restart_scan_options = True
        self.btn_visual.setText(MODES.get(opt.mode, "智能扫描") + " ⚙")
        self.btn_visual.setToolTip(f"扫描设置 · {opt.backend or 'CPU'} · 软解每路 {threads} 线程\n"
                                   "硬解不可用时自动改用 CPU。按住 Shift 扫描可忽略已有画面缓存。")

    def _toggle_scan_pause(self):
        if not allow_run("toggle_scan_pause"):
            return
        if self._scan_pause.is_set():
            self._scan_pause.clear()
            self._phase_progress_at["scan"] = time.monotonic()
            self._pump_rescan()
        else:
            self._scan_pause.set()
        self._refresh_scan_buttons()

    def _edit_visual(self):
        if not allow_run("visual_settings"):
            return
        s = self.settings
        dlg = QDialog(self)
        dlg.setWindowTitle("异常扫描设置")
        layout = QVBoxLayout(dlg)
        form = QFormLayout()
        layout.addLayout(form)
        def combo(label, values, selected):
            box = QComboBox()
            for k, text in values.items():
                box.addItem(text, k)
            box.setCurrentIndex(max(0, box.findData(selected)))
            form.addRow(label, box)
            return box
        mode = combo("模式", MODES, self._visual_options.mode)
        sensitivity = combo("灵敏度", {"low": "保守", "normal": "标准", "high": "灵敏"}, s.visual_sensitivity)
        policy = combo("分段处理", POLICIES, s.anomaly_policy)
        grid = QGridLayout()
        layout.addLayout(grid)
        boxes = {}
        for i, (k, label) in enumerate({**CHECKS, "gpu": "优先硬件解码", "cache": "缓存和断点续扫"}.items()):
            b = QCheckBox(label)
            b.setChecked(getattr(s, "visual_"+k) if k in ("gpu", "cache") else k in s.visual_checks)
            grid.addWidget(b, i//3, i%3)
            boxes[k] = b
        fine = QCheckBox("开始处理前精扫当前镜头跳时")
        fine.setChecked(s.fine_clock_before_start)
        layout.addWidget(fine)
        hint = QLabel("快速模式仅检查时间和码流。智能、深度模式检查每帧。\n"
                      "画面异常为推断结果。跳过采样可能减少交付图片，请先复核。")
        layout.addWidget(hint)
        apply = QPushButton("应用")
        layout.addWidget(apply)
        def update():
            for k in ("gpu", "cache", "jump", "freeze", "black", "join"):
                boxes[k].setEnabled(mode.currentData() != "fast")
            apply.setEnabled(any(boxes[k].isChecked() and boxes[k].isEnabled() for k in CHECKS))
        mode.currentIndexChanged.connect(update)
        for b in boxes.values():
            b.toggled.connect(update)
        update()
        apply.clicked.connect(dlg.accept)
        if not dlg.exec():
            return
        previous = self._visual_options
        s.visual_mode = "fast" if mode.currentData() == "fast" else "smart"
        s.visual_sensitivity = sensitivity.currentData()
        s.anomaly_policy = policy.currentData()
        s.visual_checks = [k for k in CHECKS if boxes[k].isChecked()]
        s.visual_gpu, s.visual_cache = boxes["gpu"].isChecked(), boxes["cache"].isChecked()
        s.detect_freezes = mode.currentData() == "deep"
        s.fine_clock_before_start = fine.isChecked()
        self._visual_settings_changed()
        self._reload_detail_settings()
        save_settings(s)
        # 轨道标记按勾选项显示，设置一变就按新选项重画。
        self._sync_tracks()
        if previous != self._visual_options and self._active_set_scan and not self._active_set_scan.fine_path:
            self._restart_scan_options = True
            self.log("info", "扫描设置已更新，当前套将按新设置复核，复用匹配的画面缓存")

    def _finish_visual_scan(self, scan, visible):
        records = self._set_scan_updates if scan else self._track_data
        paths = list(scan.files) if scan else list(self.files)
        groups = []
        for path in paths:
            if path in records:
                for group in groups:
                    if self._same_group(group[0], path):
                        group.append(path)
                        break
                else:
                    groups.append([path])
        for group in groups:
            if visible:
                master = self._timeline_master_path(group)
                group.sort(key=lambda p: p != master)
            timed = vs.clock_events(records, group, self._visual_options)
            for p in group:
                records[p]["timing"] = timed[p]
        if visible:
            self._sync_tracks()
            self._refresh_jobs()
            self._refresh_review_count()

    def _refresh_review_count(self):
        count = sum(1 for p in self.files for _ in vs.findings(self._track_data.get(p, {})))
        self.btn_review.setText(f"异常列表 ({count})" if count else "异常列表")

    def _job_findings(self, job):
        result = []
        for p in self.files:
            data = self._track_data.get(p) or {}
            if not (data.get("visual") or data.get("timing") or data.get("defects")):
                continue
            info = (self.cache.get(p) or {}).get("info")
            if not info and data.get("duration"):
                from types import SimpleNamespace
                info = SimpleNamespace(duration=data["duration"], fps_float=data.get("fps") or 30)
            segs = self._job_geometry.segments(p, data.get("anchor"), info, job.get("ranges"), job)
            for ev in vs.findings(data):
                if any(ev["pts"] < seg.end and ev["pts"]+ev["span"] >= seg.start for seg in segs):
                    result.append(f"{os.path.basename(p)} · {vs.LABELS.get(ev['kind'], '异常')} · "
                                  f"{format_tc(ev['pts'])} · {ev['level']}")
        return result

    def _review_events(self):
        if not allow_run("review_events"):
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("本套异常复核")
        dlg.resize(890, 480)
        layout = QVBoxLayout(dlg)
        bar = QHBoxLayout()
        layout.addLayout(bar)
        camera, kind, level = QComboBox(), QComboBox(), QComboBox()
        for box, label, values in ((camera, "全部镜头", {p: os.path.basename(p) for p in self.files}),
                                   (kind, "全部类型", vs.LABELS),
                                   (level, "全部可信度", {v: v for v in ("明确", "疑似", "复核")})):
            box.addItem(label, "")
            for key, text in values.items():
                box.addItem(text, key)
            bar.addWidget(box)
        show = QCheckBox("包含已忽略")
        bar.addWidget(show)
        table = QTableWidget(0, 6)
        table.setHorizontalHeaderLabels(["镜头", "开始", "持续", "类型", "可信度", "详情"])
        table.horizontalHeader().setStretchLastSection(True)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        layout.addWidget(table)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        loop = QCheckBox("循环前后 2 秒")
        buttons.addWidget(loop)
        rows = []
        timer = QTimer(dlg)
        timer.setInterval(100)
        def populate():
            rows.clear()
            for p in self.files:
                if camera.currentData() and p != camera.currentData():
                    continue
                data = self._track_data.get(p, {})
                for ev in vs.findings({**data, "scan_ignored": []} if show.isChecked() else data):
                    if kind.currentData() and ev["kind"] != kind.currentData():
                        continue
                    if level.currentData() and ev["level"] != level.currentData():
                        continue
                    rows.append((p, ev))
            rows.sort(key=lambda r: r[1]["pts"])
            table.setRowCount(len(rows))
            for i, (p, ev) in enumerate(rows):
                ignored = vs.event_key(ev) in self._track_data[p].get("scan_ignored", [])
                for j, value in enumerate((os.path.basename(p), format_tc(ev["pts"]),
                                           f"{ev['span']:.3f}s", vs.LABELS.get(ev["kind"], "异常"),
                                           "已忽略" if ignored else ev["level"], ev["detail"])):
                    table.setItem(i, j, QTableWidgetItem(value))
            if rows:
                table.selectRow(0)
        def locate(step=0):
            if rows:
                i = (max(0, table.currentRow())+step) % len(rows)
                table.selectRow(i)
                p, ev = rows[i]
                self._seek_task_issue_source(p, max(0., ev["pts"]-(2 if loop.isChecked() else 0)))
                if loop.isChecked():
                    self.vplayer.play()
        def tick():
            if rows and loop.isChecked() and table.currentRow() >= 0:
                p, ev = rows[table.currentRow()]
                slider = self.vplayer.slider
                end = min(slider.maximum()/1000-.05, ev["pts"]+ev["span"]+2)
                if self.cur_path == p and end > 0 and slider.value()/1000 >= end:
                    locate()
        def ignore():
            if table.currentRow() < 0:
                return
            p, ev = rows[table.currentRow()]
            data = self._track_data[p]
            ignored = set(data.get("scan_ignored") or [])
            ignored.symmetric_difference_update({vs.event_key(ev)})
            data["scan_ignored"] = sorted(ignored)
            self._sync_tracks()
            self._refresh_jobs()
            self._refresh_review_count()
            populate()
        def export():
            file, _ = QFileDialog.getSaveFileName(dlg, "导出当前筛选", "异常报告.csv", "CSV (*.csv)")
            if file:
                try:
                    with open(file, "w", encoding="utf-8-sig", newline="") as f:
                        writer = csv.writer(f)
                        writer.writerow(["素材", "开始秒", "持续秒", "类型", "可信度", "详情"])
                        for i, (p, ev) in enumerate(rows):
                            writer.writerow([p, ev["pts"], ev["span"], *[table.item(i,j).text() for j in (3,4,5)]])
                except OSError as exc:
                    QMessageBox.warning(dlg, "导出失败", str(exc))
        for label, slot in (("上一处", lambda: locate(-1)), ("下一处", lambda: locate(1)),
                            ("定位", lambda: locate()), ("忽略 / 恢复", ignore), ("导出报告", export),
                            ("关闭", dlg.accept)):
            b = QPushButton(label)
            b.clicked.connect(slot)
            buttons.addWidget(b)
        for box in (camera, kind, level):
            box.currentIndexChanged.connect(populate)
        show.toggled.connect(populate)
        def toggle_loop(checked):
            if checked:
                locate()
            elif self.vplayer.player is not None:
                self.vplayer.player.pause()
        loop.toggled.connect(toggle_loop)
        timer.timeout.connect(tick)
        timer.start()
        table.cellDoubleClicked.connect(lambda *_: locate())
        populate()
        dlg.exec()
        timer.stop()
        loop.setChecked(False)
        dlg.deleteLater()
