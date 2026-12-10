"""圣诞节轻量雪花动画层。"""
from __future__ import annotations

import math
import random

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer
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
            [rng.random(), rng.uniform(-0.08, 0.92), rng.uniform(0.006, 0.015),
             rng.uniform(-0.0012, 0.0012), rng.uniform(3.4, 8.5),
             rng.uniform(0, 6.283)]
            for _ in range(30)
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
            if size < 3.8:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawEllipse(QRectF(px, py, size, size))
            else:
                self._draw_snowflake(painter, px, py, size, color, phase)
        painter.end()

    @staticmethod
    def _draw_snowflake(painter: QPainter, x: float, y: float, size: float,
                        color: QColor, phase: float) -> None:
        """绘制六重对称标准雪花，主枝各带两组侧枝。"""
        painter.setPen(QPen(color, max(0.75, size * 0.11),
                            Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        center = QPointF(x, y)
        for arm in range(6):
            angle = phase + arm * math.pi / 3.0
            dx, dy = math.cos(angle), math.sin(angle)
            end = QPointF(x + dx * size, y + dy * size)
            painter.drawLine(center, end)
            for fraction, branch in ((0.52, 0.38), (0.76, 0.24)):
                bx, by = x + dx * size * fraction, y + dy * size * fraction
                for sign in (-1.0, 1.0):
                    branch_angle = angle + sign * math.pi / 3.0
                    bdx, bdy = math.cos(branch_angle), math.sin(branch_angle)
                    painter.drawLine(
                        QPointF(bx, by),
                        QPointF(bx + bdx * size * branch,
                                by + bdy * size * branch))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QRectF(x - 1.0, y - 1.0, 2.0, 2.0))
