"""圣诞节轻量雪花动画层。"""
from __future__ import annotations

import random

from PyQt6.QtCore import QRectF, Qt, QTimer
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import QWidget


class SnowOverlay(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self._particles: list[list[float]] = []
        self._remaining = 0.0
        self._elapsed = 0.0
        self._duration = 1.0
        self.hide()

    def start_effect(self, duration_ms: int = 12_000) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        self.setGeometry(parent.rect())
        rng = random.Random(20261225)
        self._particles = [
            [rng.random(), rng.uniform(-0.08, 0.92), rng.uniform(0.012, 0.03),
             rng.uniform(-0.002, 0.002), rng.uniform(1.5, 4.5),
             rng.uniform(0, 6.283)]
            for _ in range(26)
        ]
        self._duration = max(0.1, duration_ms / 1000.0)
        self._remaining = self._duration
        self._elapsed = 0.0
        self.show()
        self.raise_()
        self._timer.start()

    def stop_effect(self) -> None:
        self._timer.stop()
        self.hide()

    def resize_to_parent(self) -> None:
        parent = self.parentWidget()
        if parent is not None:
            self.setGeometry(parent.rect())

    def _tick(self) -> None:
        self._remaining -= self._timer.interval() / 1000.0
        self._elapsed += self._timer.interval() / 1000.0
        if self._remaining <= 0:
            self.stop_effect()
            return
        for item in self._particles:
            item[1] += item[2]
            item[0] += item[3]
            if item[1] > 1.08:
                item[1] = -0.08
            if item[0] < -0.03:
                item[0] = 1.03
            elif item[0] > 1.03:
                item[0] = -0.03
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        if not self._particles:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        width, height = max(1, self.width()), max(1, self.height())
        for index, (x, y, _speed, _drift, size, phase) in enumerate(self._particles):
            px, py = x * width, y * height
            color = QColor(255, 238, 190, 175) if index % 5 == 0 else QColor(235, 247, 255, 150)
            if size < 3:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawEllipse(QRectF(px, py, size, size))
            else:
                painter.setPen(QPen(color, 1.1))
                painter.drawLine(int(px - size), int(py), int(px + size), int(py))
                painter.drawLine(int(px), int(py - size), int(px), int(py + size))
                if int(phase) % 2:
                    painter.drawLine(int(px - size * 0.7), int(py - size * 0.7),
                                     int(px + size * 0.7), int(py + size * 0.7))
        painter.end()
