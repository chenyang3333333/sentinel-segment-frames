"""低成本、中配、高配机器的阶段自动档位。"""
import unittest
from unittest import mock

from src.phase_policy import detect_phase_profile


class PhasePolicyTest(unittest.TestCase):
    def _profile(self, *, physical, logical, memory, encoder="cpu",
                 caps=None, kinds=None, gpu=2, io_bound=False):
        caps = caps or {"source": 4, "output": 4}
        kinds = kinds or {"source": "nvme", "output": "nvme"}

        def cap(path):
            return caps[path]

        def kind(path):
            return kinds[path]

        with mock.patch("src.phase_policy.volume_cap", side_effect=cap), \
                mock.patch("src.phase_policy.disk_kind", side_effect=kind):
            return detect_phase_profile(
                encoder=encoder, gpu_sessions=gpu, io_bound=io_bound,
                source_paths=["source"], output_paths=["output"],
                logical_cores=logical, physical_cores=physical,
                memory_gb=memory)

    def test_low_end_machine_uses_single_segment_and_small_scan(self):
        profile = self._profile(
            physical=4, logical=4, memory=8,
            caps={"source": 2, "output": 2},
            kinds={"source": "hdd", "output": "hdd"})
        self.assertEqual(profile.tier, "低配")
        self.assertEqual(profile.segment_workers, 1)
        self.assertEqual(profile.follower_workers, 2)
        self.assertEqual(profile.merge_workers, 2)
        self.assertEqual(profile.scan_workers, 2)

    def test_six_core_cpu_machine_balances_main_and_followers(self):
        profile = self._profile(physical=6, logical=12, memory=32)
        self.assertEqual(profile.tier, "中配")
        self.assertEqual(profile.segment_workers, 3)
        self.assertEqual(profile.follower_workers, 3)
        self.assertGreater(profile.main_encoder_threads,
                           profile.follower_encoder_threads)
        self.assertEqual(profile.scan_workers, 4)
        self.assertEqual(profile.prefetch_lookahead, 1)

    def test_high_end_machine_scales_merge_and_scan(self):
        profile = self._profile(
            physical=16, logical=32, memory=64,
            caps={"source": 4, "output": 4})
        self.assertEqual(profile.tier, "高配")
        self.assertEqual(profile.segment_workers, 4)
        self.assertEqual(profile.merge_workers, 4)
        self.assertEqual(profile.scan_workers, 4)

    def test_hardware_encoder_is_limited_by_gpu_sessions(self):
        profile = self._profile(
            physical=12, logical=24, memory=32,
            encoder="h264_nvenc", gpu=2)
        self.assertEqual(profile.segment_workers, 2)
        self.assertEqual(profile.follower_workers, 2)

    def test_copy_mode_is_limited_by_volume_throughput(self):
        profile = self._profile(
            physical=12, logical=24, memory=32,
            caps={"source": 3, "output": 3}, io_bound=True)
        self.assertEqual(profile.segment_workers, 3)
        self.assertEqual(profile.follower_workers, 3)
        self.assertEqual(profile.merge_workers, 3)


if __name__ == "__main__":
    unittest.main()
