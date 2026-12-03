"""界面后台线程池配置与空闲资源释放策略。"""
from __future__ import annotations

import gc

from ..clock import release_ocr


def configure_thread_pools(pools, expiry_ms: int = 8000) -> None:
    for pool in pools:
        pool.setExpiryTimeout(max(1000, int(expiry_ms)))


def release_idle_resources(*, busy: bool, active_window: bool, player) -> bool:
    """任务空闲时释放 OCR；窗口不活跃且未播放时同时释放播放器。"""
    if busy:
        return False
    if not active_window and player is not None and not player.is_playing():
        player.stop()
    released = release_ocr()
    gc.collect()
    return released
