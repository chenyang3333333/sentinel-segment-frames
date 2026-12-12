"""按互斥阶段生成独立性能档位。

合并是 I/O 型，分段重编码是 CPU/GPU 型，扫描是解码 + OCR 型。三类任务不会
同时运行，因此自动档不能只维护一个全局并发数，而要按当前阶段切换预算。
"""
from __future__ import annotations

import ctypes
import os
from dataclasses import asdict, dataclass, replace

from .proc_guard import disk_kind, total_memory_gb, volume_cap


def physical_core_count() -> int:
    """返回物理核数；读取失败时保守按逻辑核数的一半估算。"""
    logical = max(1, os.cpu_count() or 1)
    if os.name != "nt":
        return max(1, logical // 2)
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        query = kernel32.GetLogicalProcessorInformationEx
        query.argtypes = [ctypes.c_uint, ctypes.c_void_p,
                          ctypes.POINTER(ctypes.c_uint)]
        query.restype = ctypes.c_int
        needed = ctypes.c_uint(0)
        # RelationProcessorCore = 0。第一次只取所需缓冲区大小。
        query(0, None, ctypes.byref(needed))
        if needed.value <= 0:
            return max(1, logical // 2)
        buffer = ctypes.create_string_buffer(needed.value)
        if not query(0, buffer, ctypes.byref(needed)):
            return max(1, logical // 2)
        offset = 0
        cores = 0
        while offset + 8 <= needed.value:
            # SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX:
            # DWORD Relationship, DWORD Size, 随后为关系数据。
            relationship, size = ctypes.c_uint.from_buffer(
                buffer, offset).value, ctypes.c_uint.from_buffer(
                    buffer, offset + 4).value
            if size < 8:
                break
            if relationship == 0:
                cores += 1
            offset += size
        return max(1, cores or logical // 2)
    except Exception:  # noqa: BLE001
        return max(1, logical // 2)


@dataclass(frozen=True)
class PhaseProfile:
    tier: str
    logical_cores: int
    physical_cores: int
    memory_gb: float
    encoder: str
    io_cap: int
    merge_workers: int
    merge_probe_workers: int
    segment_workers: int
    follower_workers: int
    main_encoder_threads: int
    follower_encoder_threads: int
    scan_workers: int
    prefetch_lookahead: int

    def as_dict(self) -> dict:
        return asdict(self)

    def summary(self) -> str:
        return (
            f"{self.tier}｜{self.physical_cores}核{self.logical_cores}线程"
            f"｜合并{self.merge_workers}路"
            f"｜分段{self.segment_workers}路"
            f"（主编码{self.main_encoder_threads}线程/路，跟随"
            f"{self.follower_workers}路×{self.follower_encoder_threads}线程）"
            f"｜扫描{self.scan_workers}路"
            f"｜预取{self.prefetch_lookahead}条"
        )


def _paths_cap(paths, *, default: int = 2) -> int:
    values: list[int] = []
    for path in paths or ():
        if not path:
            continue
        try:
            cap = volume_cap(path)
        except Exception:  # noqa: BLE001
            cap = 0
        if cap > 0:
            values.append(cap)
    return min(values) if values else default


def _has_hdd(paths) -> bool:
    return any(path and disk_kind(path) == "hdd" for path in (paths or ()))


def automatic_phase_budget(profile: PhaseProfile) -> PhaseProfile:
    """自动方案和执行阶段共用相同的并发预算。"""
    if profile.physical_cores < 6 or 0.0 < profile.memory_gb < 8.0:
        return profile
    return replace(profile, segment_workers=4,
                   scan_workers=max(3, min(4, profile.scan_workers)),
                   merge_workers=max(2, profile.merge_workers),
                   merge_probe_workers=max(4, profile.merge_probe_workers))


def detect_phase_profile(*, encoder: str = "cpu", gpu_sessions: int = 0,
                         io_bound: bool = False, source_paths=(),
                         output_paths=(), logical_cores: int | None = None,
                         physical_cores: int | None = None,
                         memory_gb: float | None = None) -> PhaseProfile:
    """生成当前机器的各阶段目标值。

    核数和内存决定基础档，卷实测吞吐决定 I/O 上限。编码器自动测速仍由现有
    benchmark 负责；这里只根据最终编码器调整进程与会话数。
    """
    logical = max(1, int(logical_cores or os.cpu_count() or 1))
    physical = max(1, int(physical_cores or physical_core_count()))
    memory = float(total_memory_gb() if memory_gb is None else memory_gb)
    encoder = encoder or "cpu"
    io_cap = _paths_cap([*source_paths, *output_paths])
    hdd = _has_hdd([*source_paths, *output_paths])

    if physical <= 4 or (0 < memory <= 8.5):
        tier = "低配"
    elif physical >= 10 or memory >= 64:
        tier = "高配"
    else:
        tier = "中配"

    if tier == "低配":
        segment_workers = 1
        followers = max(1, min(2, physical))
        main_threads = max(2, min(5, physical + 1))
        follower_threads = max(1, min(3, logical // 2))
    elif tier == "高配":
        segment_workers = min(4, max(2, physical // 2))
        followers = 3
        main_threads = max(4, min(10, physical + 2))
        follower_threads = max(2, min(4, max(1, (logical - 2) // followers)))
    else:
        segment_workers = min(3, max(1, physical // 2))
        followers = 3
        main_threads = max(3, min(8, physical + 2))
        follower_threads = max(2, min(4, max(1, (logical - 2) // followers)))

    if io_bound:
        segment_workers = min(4, max(1, io_cap))
        followers = min(3, max(1, io_cap))
    elif encoder != "cpu":
        sessions = max(1, min(4, int(gpu_sessions or 2)))
        segment_workers = max(1, min(segment_workers, sessions))
        followers = max(1, min(followers, sessions))

    merge_workers = min(4, max(1, io_cap))
    if hdd:
        # 机械盘多路并发会放大寻道，不能只看顺序测速。
        merge_workers = min(merge_workers, 2)
    merge_probe_workers = min(8, max(2, physical))

    scan_target = min(6, max(2, logical // 3))
    scan_workers = min(scan_target, max(1, io_cap))
    if hdd:
        scan_workers = min(scan_workers, 2)

    prefetch = 1 if memory <= 0 or memory >= 8 else 0
    return PhaseProfile(
        tier=tier, logical_cores=logical, physical_cores=physical,
        memory_gb=round(memory, 1), encoder=encoder, io_cap=io_cap,
        merge_workers=merge_workers,
        merge_probe_workers=merge_probe_workers,
        segment_workers=segment_workers,
        follower_workers=followers,
        main_encoder_threads=main_threads,
        follower_encoder_threads=follower_threads,
        scan_workers=scan_workers,
        prefetch_lookahead=prefetch,
    )
