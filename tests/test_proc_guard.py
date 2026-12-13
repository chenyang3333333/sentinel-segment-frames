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
from src.proc_guard import (GATE, _Gate, auto_limit, compute_slots, encode_threads, is_paused, kill_all,   # noqa: E402
                            live_pids, register, resolve_low_spec, resume_all, suspend_all,
                            set_encode_thread_cap, set_limit, unregister)

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _spawn(code: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=_NO_WINDOW)


class WatchdogTest(unittest.TestCase):
    def tearDown(self):
        set_limit(4)
        GATE.set_foreground_reserve(False)
        GATE.set_job_limit(None)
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

    def test_pause_time_does_not_trigger_stall_watchdog(self):
        from unittest import mock

        proc = _spawn("import time; time.sleep(0.8)")
        calls = [0]

        def paused() -> bool:
            calls[0] += 1
            return calls[0] <= 5

        try:
            with mock.patch("src.ffmpeg_bin.is_paused", side_effect=paused):
                rc = supervise(proc, [time.monotonic()], None, 0.15, 0,
                               time.monotonic())
            self.assertIsNone(rc)
            self.assertEqual(proc.wait(2), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_individual_pause_does_not_trigger_stall_watchdog(self):
        from unittest import mock

        proc = _spawn("import time; time.sleep(0.8)")
        calls = [0]

        def suspended(_pid: int) -> bool:
            calls[0] += 1
            return calls[0] <= 5

        try:
            with mock.patch("src.ffmpeg_bin.pid_is_suspended",
                            side_effect=suspended):
                rc = supervise(proc, [time.monotonic()], None, 0.15, 0,
                               time.monotonic())
            self.assertIsNone(rc)
            self.assertEqual(proc.wait(2), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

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

    def test_shared_budget_leaves_direct_preview_slot_when_background_is_full(self):
        gate = _Gate()
        gate.set_limit(4)
        gate.set_policy_limit(1)
        self.assertTrue(gate.acquire())
        self.assertTrue(gate.acquire(foreground=True))
        admitted = threading.Event()

        def background():
            with gate.slot():
                admitted.set()

        waiter = threading.Thread(target=background, daemon=True)
        waiter.start()
        try:
            self.assertFalse(admitted.wait(0.1))
            gate.release(foreground=True)
            self.assertFalse(admitted.wait(0.1))
        finally:
            gate.release()
            waiter.join(2)
        self.assertTrue(admitted.is_set())

    def test_preview_and_low_memory_reduce_budget(self):
        from unittest import mock
        from src.proc_guard import set_resource_policy

        gate = _Gate()
        gate.set_limit(6)
        with mock.patch("src.proc_guard.GATE", gate), mock.patch("src.proc_guard._CPU_BUDGET") as cpu:
            # 8 核及以上在互斥阶段直接用满 4 路；预览只降 CPU 上限，不改路数。
            set_resource_policy(preview=False, constrained=False, cpu=8)
            self.assertEqual(gate.effective_limit, 4)
            cpu.set_percent.assert_called_with(80)
            set_resource_policy(preview=True, constrained=False, cpu=8)
            self.assertEqual(gate.effective_limit, 4)
            cpu.set_percent.assert_called_with(70)
            # 内存告急的紧急降载仍然锁 1 路。
            set_resource_policy(preview=True, constrained=True, cpu=16)
            self.assertEqual(gate.effective_limit, 1)
            # CPU 编码封顶 4 路。
            set_resource_policy(preview=False, constrained=False, cpu=16)
            self.assertEqual(gate.effective_limit, 4)
            # 硬件编码按 GPU 会话算，8 核以上再加 1 路 CPU 编码。
            set_resource_policy(preview=False, constrained=False, cpu=8,
                                encoder="h264_nvenc", gpu_sessions=2)
            self.assertEqual(gate.effective_limit, 3)

    def test_media_timeout_releases_process_and_shared_slot(self):
        from unittest import mock
        from src.ffmpeg_bin import run_media

        gate = _Gate()
        gate.set_limit(1)
        with mock.patch("src.ffmpeg_bin.GATE", gate):
            with self.assertRaises(subprocess.TimeoutExpired):
                run_media([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.25)
            entered = threading.Event()

            def next_worker():
                with gate.slot():
                    entered.set()

            waiter = threading.Thread(target=next_worker, daemon=True)
            waiter.start()
            self.assertTrue(entered.wait(2))
            waiter.join(2)

    def test_cancel_output_leaves_preview_and_probe_running(self):
        from unittest import mock

        register(231, "分段")
        register(232, "逐帧预览", cancel_with_output=False)
        self.addCleanup(unregister, 231)
        self.addCleanup(unregister, 232)
        with mock.patch("src.proc_guard._kill_pid") as kill:
            self.assertEqual(kill_all(output_only=True), 1)
        kill.assert_called_once_with(231)

    def test_suspend_and_resume_only_output_processes(self):
        from unittest import mock

        register(231, "分段")
        register(232, "逐帧预览", cancel_with_output=False)
        self.addCleanup(unregister, 231)
        self.addCleanup(unregister, 232)
        self.addCleanup(resume_all)
        with mock.patch("src.proc_guard._set_process_suspended",
                        return_value=True) as change:
            self.assertEqual(suspend_all(output_only=True), 1)
            self.assertTrue(is_paused())
            change.assert_called_once_with(231, True)
            self.assertEqual(resume_all(output_only=True), 1)
            self.assertFalse(is_paused())
            self.assertEqual(change.call_args_list[-1].args, (231, False))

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
            self.assertGreaterEqual(auto_limit(cpu), 1)
            self.assertLessEqual(auto_limit(cpu), 4)
        self.assertEqual(auto_limit(16), 4)
        self.assertEqual(auto_limit(16, io_bound=False), 4)

    def test_compute_slots_uses_full_budget_for_exclusive_phases(self):
        self.assertEqual(compute_slots(cores=8, encoder="cpu"), 4)
        self.assertEqual(compute_slots(cores=12, encoder="cpu"), 4)
        self.assertEqual(compute_slots(cores=12, io_bound=True), 4)
        self.assertEqual(compute_slots(
            cores=12, encoder="h264_nvenc", gpu_sessions=2), 3)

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
        proc.wait(timeout=5)
        proc.stdout.close()
        proc.stderr.close()
        unregister(proc.pid)
        self.assertFalse(any(pid == proc.pid for pid, _, _ in live_pids()))

    def test_foreground_reserve_keeps_one_slot_for_preview(self):
        """预览预留后：后台最多 limit-1，前台计入总数但不超发。"""
        gate = _Gate()
        gate.set_limit(4)
        gate.set_foreground_reserve(True)
        for _ in range(3):
            self.assertTrue(gate.acquire(kind="encode"))
        admitted = threading.Event()

        def background():
            gate.acquire(kind="encode")
            admitted.set()

        waiter = threading.Thread(target=background, daemon=True)
        waiter.start()
        try:
            self.assertFalse(admitted.wait(0.15))
            self.assertTrue(gate.acquire(foreground=True))
            self.assertEqual(gate.stats()["active"] + gate.stats()["foreground"], 4)
            self.assertFalse(admitted.wait(0.15))
            gate.release(foreground=True)
            self.assertFalse(admitted.wait(0.15))
            gate.release(kind="encode")
            self.assertTrue(admitted.wait(2))
        finally:
            gate.release(kind="encode")
            for _ in range(2):
                gate.release(kind="encode")
            waiter.join(2)

    def test_foreground_counts_toward_limit_without_reserve(self):
        """没有预览预留时，前台也不能突破总额度。"""
        gate = _Gate()
        gate.set_limit(2)
        self.assertTrue(gate.acquire(kind="encode"))
        self.assertTrue(gate.acquire(kind="encode"))
        admitted = threading.Event()

        def preview():
            gate.acquire(foreground=True)
            admitted.set()

        waiter = threading.Thread(target=preview, daemon=True)
        waiter.start()
        try:
            self.assertFalse(admitted.wait(0.15))
            gate.release(kind="encode")
            self.assertTrue(admitted.wait(2))
            self.assertEqual(gate.peak, 2)
        finally:
            gate.release(foreground=True)
            gate.release(kind="encode")
            waiter.join(2)

    def test_job_limit_only_caps_heavy_tasks(self):
        """worker 的作业额度只压重任务，扫描/探测仍按策略额度。"""
        gate = _Gate()
        gate.set_limit(4)
        gate.set_job_limit(1)
        self.assertTrue(gate.acquire(kind="encode"))
        heavy_wait = threading.Event()

        def second_encode():
            gate.acquire(kind="encode")
            heavy_wait.set()

        heavy = threading.Thread(target=second_encode, daemon=True)
        heavy.start()
        try:
            self.assertFalse(heavy_wait.wait(0.15))
            self.assertTrue(gate.acquire(kind="scan"))
            self.assertTrue(gate.acquire(kind="probe"))
        finally:
            gate.release(kind="probe")
            gate.release(kind="scan")
            gate.release(kind="encode")
            gate.set_job_limit(None)
            heavy.join(2)

    def test_gpu_sessions_are_capped(self):
        """硬件编码单独限会话数，超出的排队，但不挡 CPU 编码。"""
        from src.proc_guard import GPU_SESSIONS
        gate = _Gate()
        gate.set_limit(GPU_SESSIONS + 2)
        for _ in range(GPU_SESSIONS):
            self.assertTrue(gate.acquire(kind="gpu"))
        gpu_wait = threading.Event()

        def extra_gpu():
            gate.acquire(kind="gpu")
            gpu_wait.set()

        thread = threading.Thread(target=extra_gpu, daemon=True)
        thread.start()
        try:
            self.assertFalse(gpu_wait.wait(0.15))
            self.assertTrue(gate.acquire(kind="encode"))
        finally:
            gate.release(kind="encode")
            for _ in range(GPU_SESSIONS):
                gate.release(kind="gpu")
            thread.join(2)

    def test_gpu_sessions_can_be_tuned_at_runtime(self):
        gate = _Gate()
        gate.set_limit(4)
        gate.set_gpu_sessions(1)
        self.assertTrue(gate.acquire(kind="gpu"))
        gpu_wait = threading.Event()

        def extra_gpu():
            gate.acquire(kind="gpu")
            gpu_wait.set()

        thread = threading.Thread(target=extra_gpu, daemon=True)
        thread.start()
        try:
            self.assertFalse(gpu_wait.wait(0.15))
        finally:
            gate.release(kind="gpu")
            thread.join(2)
        self.assertTrue(gpu_wait.is_set())

    def test_usb_fixed_ssd_is_treated_as_slow(self):
        """USB SSD 常报告为固定盘且无寻道惩罚，必须再按 BusType 判慢。"""
        from unittest import mock
        from src.proc_guard import _DISK_BUS_CACHE, _DISK_SLOW_CACHE, disk_is_slow

        root = os.path.abspath(os.sep)
        with mock.patch("src.proc_guard._storage_bus_type", return_value=7), \
                mock.patch.dict(_DISK_SLOW_CACHE, clear=True), \
                mock.patch.dict(_DISK_BUS_CACHE, clear=True):
            self.assertTrue(disk_is_slow(root))

    def test_partitions_share_physical_budget(self):
        from unittest import mock
        from src.proc_guard import _VolumeBudget
        budget = _VolumeBudget()
        with mock.patch("src.proc_guard._disk_key", return_value="disk:3"), \
                mock.patch("src.proc_guard.volume_cap", return_value=1):
            keys = budget.acquire(["D:/source", "E:/output"])
            self.assertEqual(keys, ["disk:3"])
            self.assertEqual(budget._counts, {"disk:3": 1})
            budget.release(keys)
            self.assertFalse(budget._counts)

    def test_volume_budget_serializes_same_disk(self):
        """同一块机械盘/网络盘只放 1 个后台媒体进程。"""
        from unittest import mock
        from src.proc_guard import _VolumeBudget

        budget = _VolumeBudget()
        with mock.patch("src.proc_guard._disk_key",
                        side_effect=lambda p: p.split("\\")[0]), \
                mock.patch("src.proc_guard.volume_cap", return_value=1):
            self.assertEqual(budget.acquire([r"D:\a.mp4", r"D:\b.mp4"]), ["D:"])
            entered = threading.Event()

            def second():
                keys = budget.acquire([r"D:\c.mp4"])
                entered.set()
                return keys

            waiter = threading.Thread(target=second, daemon=True)
            waiter.start()
            try:
                self.assertFalse(entered.wait(0.15))
                budget.release(["D:"])
                self.assertTrue(entered.wait(2))
            finally:
                budget.release(["D:"])
                waiter.join(2)

    def test_volume_budget_different_disks_are_independent(self):
        from unittest import mock
        from src.proc_guard import _VolumeBudget

        budget = _VolumeBudget()
        with mock.patch("src.proc_guard._disk_key",
                        side_effect=lambda p: p.split("\\")[0]), \
                mock.patch("src.proc_guard.volume_cap", return_value=1):
            self.assertEqual(budget.acquire([r"D:\a.mp4"]), ["D:"])
            self.assertEqual(budget.acquire([r"E:\b.mp4"]), ["E:"])
            budget.release(["D:"])
            budget.release(["E:"])

    def test_volume_budget_cap_override_allows_user_concurrency(self):
        from unittest import mock
        from src.proc_guard import _VolumeBudget

        budget = _VolumeBudget()
        with mock.patch("src.proc_guard._disk_key",
                        side_effect=lambda p: p.split("\\")[0]), \
                mock.patch("src.proc_guard.volume_cap", return_value=1):
            self.assertEqual(
                budget.acquire([r"F:\a.mp4"], cap_override=2), ["F:"])
            self.assertEqual(
                budget.acquire([r"F:\b.mp4"], cap_override=2), ["F:"])
            budget.release(["F:", "F:"])

    def test_task_volume_override_scope_is_visible_to_media_calls(self):
        from src.ffmpeg_bin import _active_volume_cap, volume_cap_override

        with volume_cap_override(3, owner=object()):
            self.assertEqual(_active_volume_cap(None), 3)
        with volume_cap_override(3, owner=object(), step_seconds=0):
            self.assertEqual(_active_volume_cap(None), 3)
            self.assertEqual(_active_volume_cap(2), 2)
        self.assertIsNone(_active_volume_cap(None))

    def test_wait_for_memory_returns_after_recovery(self):
        from unittest import mock
        from src.proc_guard import wait_for_memory

        with mock.patch("src.proc_guard.available_memory_gb",
                        side_effect=[0.2, 0.2, 1.5]):
            self.assertTrue(wait_for_memory(minimum_gb=0.7, timeout=3))
        cancel = threading.Event()
        cancel.set()
        with mock.patch("src.proc_guard.available_memory_gb", return_value=0.2):
            self.assertFalse(wait_for_memory(minimum_gb=0.7, timeout=3, cancel=cancel))

    def test_priority_prefers_output_over_scan(self):
        """同时排队时输出先于扫描；扫描等久了由老化机制补位。"""
        gate = _Gate()
        gate.set_limit(1)
        self.assertTrue(gate.acquire(kind="encode"))
        order: list[str] = []

        def wait_one(kind):
            self.assertTrue(gate.acquire(kind=kind))
            order.append(kind)
            gate.release(kind=kind)

        scan = threading.Thread(target=wait_one, args=("scan",), daemon=True)
        scan.start()
        time.sleep(0.15)
        encode = threading.Thread(target=wait_one, args=("encode",), daemon=True)
        encode.start()
        time.sleep(0.15)
        gate.release(kind="encode")
        scan.join(3)
        encode.join(3)
        self.assertEqual(order, ["encode", "scan"])

    def test_aging_promotes_long_waiting_probe(self):
        from src.proc_guard import _Waiter

        gate = _Gate()
        waiter = _Waiter(3, 1, "probe", False)
        waiter.enqueued = time.monotonic() - 65.0
        self.assertLessEqual(gate._effective_priority(waiter, time.monotonic()), 1)

    def test_wait_metrics_are_recorded(self):
        gate = _Gate()
        gate.set_limit(1)
        self.assertTrue(gate.acquire(kind="encode"))
        thread = threading.Thread(
            target=lambda: (gate.acquire(kind="scan"), gate.release(kind="scan")),
            daemon=True)
        thread.start()
        time.sleep(0.2)
        gate.release(kind="encode")
        thread.join(3)
        stats = gate.stats()
        self.assertGreaterEqual(stats["wait_max"], 0.0)
        self.assertIn("wait_p95", stats)

    def test_run_media_cancel_kills_running_process(self):
        """预览代理这类长命令要能被取消真正打断，而不是等它跑完。"""
        from unittest import mock
        from src.ffmpeg_bin import run_media

        gate = _Gate()
        gate.set_limit(4)
        cancel = threading.Event()
        threading.Timer(0.3, cancel.set).start()
        started = time.monotonic()
        with mock.patch("src.ffmpeg_bin.GATE", gate), \
                mock.patch("src.ffmpeg_bin.attach_media_process"):
            with self.assertRaises(InterruptedError):
                run_media([sys.executable, "-c", "import time; time.sleep(10)"],
                          timeout=10, cancel=cancel)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(gate.stats()["active"], 0)

    def test_scan_uses_full_budget_and_probe_is_capped(self):
        """扫描是主业务，可用满后台额度；探测只占 1 个，避免元数据请求扎堆。"""
        gate = _Gate()
        gate.set_limit(4)
        for _ in range(4):
            self.assertTrue(gate.acquire(kind="scan"))
        scan_wait = threading.Event()

        def fifth_scan():
            gate.acquire(kind="scan")
            scan_wait.set()

        scan_thread = threading.Thread(target=fifth_scan, daemon=True)
        scan_thread.start()
        try:
            self.assertFalse(scan_wait.wait(0.15))
        finally:
            for _ in range(4):
                gate.release(kind="scan")
            self.assertTrue(scan_wait.wait(2))
            scan_thread.join(2)

        probe_gate = _Gate()
        probe_gate.set_limit(4)
        self.assertTrue(probe_gate.acquire(kind="probe"))
        probe_wait = threading.Event()

        def second_probe():
            probe_gate.acquire(kind="probe")
            probe_wait.set()

        probe_thread = threading.Thread(target=second_probe, daemon=True)
        probe_thread.start()
        try:
            self.assertFalse(probe_wait.wait(0.15))
            probe_gate.release(kind="probe")
            self.assertTrue(probe_wait.wait(2))
        finally:
            probe_gate.release(kind="probe")
            probe_thread.join(2)

    def test_foreground_media_process_joins_cpu_budget(self):
        """前台预览/探测子进程也要进同一个作业对象，不能留在限额外。"""
        from unittest import mock
        from src.ffmpeg_bin import run_media

        gate = _Gate()
        gate.set_limit(4)
        with mock.patch("src.ffmpeg_bin.GATE", gate), \
                mock.patch("src.ffmpeg_bin.attach_media_process") as attach:
            run_media([sys.executable, "-c", "pass"], timeout=5, foreground=True)
        attach.assert_called_once()

    def test_main_thread_probe_waits_for_budget(self):
        """主线程的 ffprobe 不再绕过闸门，要排队等槽位。"""
        from unittest import mock
        from src.ffmpeg_bin import run_media

        gate = _Gate()
        gate.set_limit(2)
        self.assertTrue(gate.acquire(kind="encode"))
        self.assertTrue(gate.acquire(kind="encode"))
        threading.Thread(
            target=lambda: (time.sleep(0.4), gate.release(kind="encode")),
            daemon=True).start()
        started = time.monotonic()
        with mock.patch("src.ffmpeg_bin.GATE", gate), \
                mock.patch("src.ffmpeg_bin.attach_media_process"):
            run_media([sys.executable, "-c", "pass"], timeout=5, foreground=True)
        self.assertGreaterEqual(time.monotonic() - started, 0.3)
        gate.release(kind="encode")

    def tearDown(self):
        set_limit(4)
        GATE.set_foreground_reserve(False)
        GATE.set_job_limit(None)
        kill_all()


class VolumeCapTest(unittest.TestCase):
    """按实测吞吐分路：USB 3.0 硬盘不该被盘型判成 1 路。"""

    def setUp(self):
        from unittest import mock
        self.mock = mock
        from src import proc_guard
        self.guard = proc_guard
        for cache in (proc_guard._VOLUME_CAPS, proc_guard._THROUGHPUT_CACHE,
                      proc_guard._DISK_SLOW_CACHE):
            patcher = mock.patch.dict(cache, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_cap_for_mbps_boundaries(self):
        cap = self.guard.cap_for_mbps
        self.assertEqual(cap(1200), 4)
        self.assertEqual(cap(400), 4)
        self.assertEqual(cap(350), 4)
        self.assertEqual(cap(300), 4)
        self.assertEqual(cap(214), 4)
        self.assertEqual(cap(180), 4)
        self.assertEqual(cap(179), 3)
        self.assertEqual(cap(90), 3)
        self.assertEqual(cap(70), 3)
        self.assertEqual(cap(50), 2)
        self.assertEqual(cap(30), 2)
        self.assertEqual(cap(29), 1)
        self.assertEqual(cap(0), 0)

    def test_cap_uses_measured_throughput_not_disk_kind(self):
        with self.mock.patch.object(self.guard, "measure_volume_mbps", return_value=250.0), \
                self.mock.patch.object(self.guard, "disk_kind", return_value="usb"):
            self.assertEqual(self.guard.volume_cap(r"F:\media\a.mp4"), 4)

    def test_cap_falls_back_to_disk_kind_when_unmeasurable(self):
        with self.mock.patch.object(self.guard, "measure_volume_mbps", return_value=0.0), \
                self.mock.patch.object(self.guard, "disk_kind", return_value="usb"):
            self.assertEqual(self.guard.volume_cap(r"F:\media\a.mp4"), 1)
        self.guard._VOLUME_CAPS.clear()
        with self.mock.patch.object(self.guard, "measure_volume_mbps", return_value=0.0), \
                self.mock.patch.object(self.guard, "disk_kind", return_value="nvme"):
            self.assertEqual(self.guard.volume_cap(r"F:\media\a.mp4"), 4)

    def test_cached_speed_falls_back_to_disk_kind(self):
        """测出来远超真盘速度说明命中了系统缓存，不能据此放宽到 4 路。"""
        with self.mock.patch.object(self.guard, "measure_volume_mbps", return_value=1500.0), \
                self.mock.patch.object(self.guard, "disk_kind", return_value="usb"):
            self.assertEqual(self.guard.volume_cap(r"F:\media\a.mp4"), 1)

    def test_cap_cached_per_volume(self):
        with self.mock.patch.object(self.guard, "measure_volume_mbps", return_value=200.0) as measure:
            self.assertEqual(self.guard.volume_cap(r"F:\media\a.mp4"), 4)
            self.assertEqual(self.guard.volume_cap(r"F:\media\b.mp4"), 4)
        self.assertEqual(measure.call_count, 1)

    def test_clear_throughput_cache_reprobes_after_busy_measurement(self):
        path = r"F:\media\a.mp4"
        with self.mock.patch.object(self.guard, "measure_volume_mbps",
                                    side_effect=[20.0, 220.0]) as measure:
            self.assertEqual(self.guard.volume_cap(path), 1)
            self.guard.clear_volume_throughput_cache([path])
            self.assertEqual(self.guard.volume_cap(path), 4)
        self.assertEqual(measure.call_count, 2)

    def test_disk_is_slow_uses_throughput(self):
        """USB 3.0 硬盘实测够快就不算慢盘；实测很慢才算。"""
        root = r"F:\media\a.mp4"
        with self.mock.patch.object(self.guard, "measure_volume_mbps", return_value=200.0):
            self.assertFalse(self.guard.disk_is_slow(root))
        self.guard._DISK_SLOW_CACHE.clear()
        with self.mock.patch.object(self.guard, "measure_volume_mbps", return_value=90.0):
            self.assertFalse(self.guard.disk_is_slow(root))
        self.guard._DISK_SLOW_CACHE.clear()
        with self.mock.patch.object(self.guard, "measure_volume_mbps", return_value=30.0):
            self.assertTrue(self.guard.disk_is_slow(root))

    def test_disk_is_slow_falls_back_when_unmeasurable(self):
        root = r"F:\media\a.mp4"
        with self.mock.patch.object(self.guard, "measure_volume_mbps", return_value=0.0), \
                self.mock.patch.object(self.guard, "_slow_by_disk_type", return_value=True):
            self.assertTrue(self.guard.disk_is_slow(root))
        self.guard._DISK_SLOW_CACHE.clear()
        with self.mock.patch.object(self.guard, "measure_volume_mbps", return_value=0.0), \
                self.mock.patch.object(self.guard, "_slow_by_disk_type", return_value=None):
            self.assertTrue(self.guard.disk_is_slow(root, unknown_is_slow=True))
if __name__ == "__main__":
    unittest.main()
