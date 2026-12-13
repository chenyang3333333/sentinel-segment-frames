"""运行期并发浮动：按 CPU、内存和当前阶段额度调整重任务与扫描车道。"""
from __future__ import annotations

import ctypes
import os
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class AdaptiveTarget:
    heavy: int
    scan: int
    cpu_percent: float
    available_gb: float
    changed: bool
    reason: str


class SystemCpuSampler:
    """低成本读取系统 CPU 利用率；Windows 使用 GetSystemTimes，无需 psutil。"""

    def __init__(self) -> None:
        self._last: tuple[int, int, int] | None = None

    def _read(self) -> tuple[int, int, int] | None:
        if os.name != "nt":
            return None
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            idle = ctypes.c_ulonglong()
            kernel = ctypes.c_ulonglong()
            user = ctypes.c_ulonglong()
            if not kernel32.GetSystemTimes(
                    ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                return None
            return int(idle.value), int(kernel.value), int(user.value)
        except Exception:  # noqa: BLE001
            return None

    def sample(self) -> float:
        current = self._read()
        if current is None:
            try:
                return max(0.0, min(100.0, os.getloadavg()[0] / max(1, os.cpu_count() or 1) * 100))
            except (AttributeError, OSError):
                return 0.0
        previous, self._last = self._last, current
        if previous is None:
            return 0.0
        idle = max(0, current[0] - previous[0])
        kernel = max(0, current[1] - previous[1])
        user = max(0, current[2] - previous[2])
        total = kernel + user
        return 0.0 if total <= 0 else max(
            0.0, min(100.0, (total - idle) / total * 100.0))


class AdaptiveConcurrency:
    """带迟滞的并发控制器。

    高负载立即降载；恢复需要连续低负载一段时间，避免采样抖动导致频繁变化。
    """

    def __init__(self, heavy: int = 1, scan: int = 1) -> None:
        self.heavy = max(1, int(heavy))
        self.scan = max(1, int(scan))
        self._last_change = 0.0
        self._low_since = 0.0
        self._rate = 0.0
        self._declines = 0

    def update(self, *, base_heavy: int, base_scan: int, cpu_percent: float,
               available_gb: float, output_active: bool, now: float | None = None,
               allow_scan_boost: bool = True, throughput: float | None = None) -> AdaptiveTarget:
        now = time.monotonic() if now is None else float(now)
        base_heavy = max(1, min(4, int(base_heavy)))
        base_scan = max(1, min(4, int(base_scan)))
        cpu = max(0.0, min(100.0, float(cpu_percent)))
        memory = max(0.0, float(available_gb))

        heavy = min(self.heavy, base_heavy)
        # 比较同档连续采样；稳定满载不用降档，内存保护始终有效。
        measured = output_active and throughput is not None and throughput > 0
        if measured:
            slower = self._rate > 0 and throughput < self._rate * 0.8
            self._declines = self._declines + 1 if slower and cpu >= 78 else 0
            if not self._declines:
                self._rate = throughput if not self._rate else 0.7 * self._rate + 0.3 * throughput
        else:
            self._rate = 0.0
            self._declines = 0
        if memory and memory < 1.5:
            heavy = 1
        elif memory and memory < 2.5:
            heavy = min(heavy, 1)
        elif (memory and memory < 4.0) or (cpu >= 88.0 and not measured) or self._declines >= 2:
            heavy = max(1, heavy - 1)
        elif cpu >= 78.0 and not measured:
            heavy = max(1, min(heavy, base_heavy - 1 or 1))

        low_load = (cpu <= 62.0
                    and (not memory or memory >= 5.0))
        if low_load:
            if self._low_since <= 0:
                self._low_since = now
            if now - self._low_since >= 5.0 and now - self._last_change >= 5.0:
                heavy = min(base_heavy, heavy + 1)
        else:
            self._low_since = 0.0

        if output_active:
            scan = 1 if cpu >= 70.0 or (memory and memory < 4.0) else min(2, base_scan)
        elif (allow_scan_boost and low_load and self._low_since > 0
              and now - self._low_since >= 5.0):
            scan = min(4, max(self.scan, base_scan, 3 if cpu <= 45.0 else 2))
        else:
            scan = base_scan
        if memory and memory < 2.0:
            scan = 1

        changed = heavy != self.heavy or scan != self.scan
        if changed:
            if heavy != self.heavy:
                self._rate = 0.0
                self._declines = 0
            self.heavy, self.scan = heavy, scan
            self._last_change = now
            if not low_load:
                self._low_since = 0.0
        reasons = []
        if cpu >= 78:
            reasons.append("CPU 高")
        if memory and memory < 4:
            reasons.append("可用内存低")
        if low_load:
            reasons.append("低负载")
        return AdaptiveTarget(
            heavy=max(1, heavy), scan=max(1, scan), cpu_percent=cpu,
            available_gb=memory, changed=changed, reason="、".join(reasons))
