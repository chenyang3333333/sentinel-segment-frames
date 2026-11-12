"""测试期间把任务快照指到临时目录：避免 UI 测试互相污染真实配置。

MainWindow 启动会恢复崩溃快照、任务/标记变化会写快照——不隔离的话，
一个测试写下的快照会被下一个测试创建的窗口「恢复」，产生随机失败。
"""
from __future__ import annotations

import tempfile
from unittest.mock import patch

from src import session_backup as _sb


def isolate(testcase) -> None:
    """把 session_backup 的存储指到临时目录，用例结束后自动清理。"""
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    patcher = patch.object(_sb, "config_dir", lambda: tmp.name)
    patcher.start()
    testcase.addCleanup(patcher.stop)
