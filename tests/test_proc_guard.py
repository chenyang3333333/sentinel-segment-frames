"""进程闸门与看门狗。

锁死三件事：
1. 看门狗能认出「进程活着但一个字都不吐」的卡死，并把它掐掉（返回 -3）；
2. 总耗时超过硬上限也能掐掉（返回 -4），用户点停止时排队中的进程立刻放弃（-2）；
3. 全局闸门真的限住了并发 ffmpeg 的数量 —— 以前切段 2 路 + 抽帧 4 路叠加，
   机械盘被打满，界面跟着卡。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.ffmpeg_bin import supervise                       # noqa: E402
from src.proc_guard import (GATE, _Gate, auto_limit, encode_threads, kill_all,   # noqa: E402
                            live_pids, register, resolve_low_spec,
                            set_encode_thread_cap, set_limit, unregister)

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _spawn(code: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=_NO_WINDOW)


class WatchdogTest(unittest.TestCase):
    def tearDown(self):
        kill_all()

    def test_stalled_process_is_killed(self):
        """进程活着但迟迟不输出：等够 stall 就该动手。"""
        proc = _spawn("import time; time.sleep(30)")
        beat = [time.monotonic() - 5.0]        # 假装已经 5 秒没心跳
        note = []
        rc = supervise(proc, beat, None, 1.0, 0, time.monotonic(),
                       tag="卡死测试", on_stall=note.append)
        self.assertEqual(rc, -3)
        self.assertIsNotNone(proc.poll(), "卡死的进程必须被终止")
        self.assertTrue(note and "看门狗" in note[0])

    def test_normal_exit_returns_none(self):
        proc = _spawn("print('done')")
        beat = [time.monotonic()]
        rc = supervise(proc, beat, None, 30.0, 0, time.monotonic())
        self.assertIsNone(rc)
        self.assertEqual(proc.returncode, 0)

    def test_cancel_while_queued_stops_immediately(self):
        proc = _spawn("import time; time.sleep(30)")
        ev = threading.Event()
        ev.set()
        rc = supervise(proc, [time.monotonic()], ev, 0, 0, time.monotonic())
        self.assertEqual(rc, -2)

    def test_hard_limit_kills_slow_process(self):
        """一直有输出但慢到没意义：硬上限仍然要生效。"""
        proc = _spawn("import time; time.sleep(30)")
        rc = supervise(proc, [time.monotonic()], None, 0, 0.3,
                       time.monotonic() - 10.0)   # 假装 10 秒前就开跑了
        self.assertEqual(rc, -4)
        self.assertIsNotNone(proc.poll())

    def test_acquire_gives_up_when_cancelled(self):
        """槽位排满时点「停止」：排队的人要立刻放弃，不能等前面跑完。"""
        set_limit(1)
        self.assertTrue(GATE.acquire(None))     # 唯一的槽被占住
        ev = threading.Event()

        def _set_later():
            time.sleep(0.4)
            ev.set()

        threading.Thread(target=_set_later, daemon=True).start()
        started = time.monotonic()
        self.assertFalse(GATE.acquire(ev), "排队中应当认取消并放弃")
        self.assertLess(time.monotonic() - started, 3.0)
        GATE.release()


class GateTest(unittest.TestCase):
    def test_limit_decrease_tracks_existing_leases(self):
        gate = _Gate()
        gate.set_limit(2)
        self.assertTrue(gate.acquire())
        self.assertTrue(gate.acquire())
        gate.set_limit(1)
        entered = threading.Event()

        def wait_for_slot():
            with gate.slot():
                entered.set()

        waiter = threading.Thread(target=wait_for_slot, daemon=True)
        waiter.start()
        try:
            self.assertFalse(entered.wait(0.1))
            gate.release()
            self.assertFalse(entered.wait(0.1))
        finally:
            gate.release()
            waiter.join(2)
        self.assertTrue(entered.is_set())

    def test_cancelled_request_cannot_take_an_available_slot(self):
        gate = _Gate()
        cancelled = threading.Event()
        cancelled.set()
        self.assertFalse(gate.acquire(cancelled))
        self.assertEqual(gate.peak, 0)

    def test_concurrency_never_exceeds_limit(self):
        set_limit(2)
        cur = peak = 0
        lock = threading.Lock()

        def _work():
            nonlocal cur, peak
            with GATE.slot():
                with lock:
                    cur += 1
                    peak = max(peak, cur)
                time.sleep(0.05)
                with lock:
                    cur -= 1

        threads = [threading.Thread(target=_work) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLessEqual(peak, 2, f"并发到了 {peak}，闸门没拦住")

    def test_auto_limit_is_sane(self):
        for cpu in (1, 2, 4, 8, 16, 64):
            self.assertGreaterEqual(auto_limit(cpu), 2)
            self.assertLessEqual(auto_limit(cpu), 6)
        # 重编码模式更吃 CPU，上限要更低
        self.assertLessEqual(auto_limit(16, io_bound=False), 4)

    def test_encode_threads_leave_headroom_on_low_end_machines(self):
        self.assertEqual(encode_threads(2), 1)
        self.assertEqual(encode_threads(4), 3)
        self.assertEqual(encode_threads(8), 4)
        self.assertEqual(encode_threads(16), 0)

    def test_performance_mode_can_override_cpu_auto_detection(self):
        self.assertTrue(resolve_low_spec(
            "auto", cpu=4, memory_gb=16, disk_slow=False))
        self.assertFalse(resolve_low_spec(
            "auto", cpu=8, memory_gb=16, disk_slow=False))
        self.assertTrue(resolve_low_spec("low", cpu=8))
        self.assertFalse(resolve_low_spec("standard", cpu=4))

    def test_runtime_thread_cap_can_be_applied_and_cleared(self):
        set_encode_thread_cap(1)
        try:
            self.assertEqual(encode_threads(8), 1)
        finally:
            set_encode_thread_cap(None)
        self.assertEqual(encode_threads(8), 4)

    def test_auto_low_spec_uses_memory_and_slow_disk(self):
        self.assertTrue(resolve_low_spec(
            "auto", cpu=8, memory_gb=8, disk_slow=False))
        self.assertTrue(resolve_low_spec(
            "auto", cpu=16, memory_gb=32, disk_slow=True))
        self.assertFalse(resolve_low_spec(
            "auto", cpu=16, memory_gb=32, disk_slow=False))

    def test_register_and_kill(self):
        proc = _spawn("import time; time.sleep(30)")
        register(proc.pid, "登记测试")
        self.assertTrue(any(pid == proc.pid for pid, _, _ in live_pids()))
        kill_all()
        time.sleep(0.3)
        self.assertIsNotNone(proc.poll(), "登记过的进程应当被清理")
        unregister(proc.pid)
        self.assertFalse(any(pid == proc.pid for pid, _, _ in live_pids()))

    def tearDown(self):
        set_limit(4)
        kill_all()


if __name__ == "__main__":
    unittest.main()
