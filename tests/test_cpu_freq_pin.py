"""`smd admin diag cpu-freq --apply` pins each core: scaling_min_freq ==
scaling_max_freq (Rob, 2026-12-22: the four test systems run min==max -- radiod's
cores at 3.2 GHz, the rest at 1.4 GHz -- and every station carries that tuning).
A max-only cap let a core idle down and ramp back up under the FFT's bursts.

The kernel refuses a write that would leave min above max, so the order matters:
raising writes max first, lowering writes min first."""
from __future__ import annotations

import unittest
import unittest.mock
from pathlib import Path

from tests.test_cpu_freq_default import REPO, _tmpdir, smd


class FakeCpufreq:
    """A cpufreq dir whose writes refuse min > max, like the kernel."""

    def __init__(self, d: Path, *, cur_min, cur_max, hw_min=400000, hw_max=4300000):
        self.d = d
        for name, v in (("scaling_min_freq", cur_min), ("scaling_max_freq", cur_max),
                        ("cpuinfo_min_freq", hw_min), ("cpuinfo_max_freq", hw_max)):
            (d / name).write_text(f"{v}\n")
        self.writes = []
        real_write = Path.write_text
        fake = self

        def guarded(path, text, *a, **kw):
            if path.parent == fake.d and path.name in ("scaling_min_freq", "scaling_max_freq"):
                lo = int(text) if path.name == "scaling_min_freq" else fake.get("scaling_min_freq")
                hi = int(text) if path.name == "scaling_max_freq" else fake.get("scaling_max_freq")
                if lo > hi:
                    raise OSError(22, "Invalid argument")
                fake.writes.append((path.name, int(text)))
            return real_write(path, text, *a, **kw)
        self.guarded = guarded

    def get(self, name):
        return int((self.d / name).read_text())


class PinTests(unittest.TestCase):
    def _fake(self, **kw):
        f = FakeCpufreq(_tmpdir(self), **kw)
        p = unittest.mock.patch.object(Path, "write_text", f.guarded)
        p.start()
        self.addCleanup(p.stop)
        return f

    def test_raising_writes_max_then_min(self):
        f = self._fake(cur_min=400000, cur_max=1400000)
        smd._pin_cpu_freq(f.d, 3200000)
        self.assertEqual(f.writes, [("scaling_max_freq", 3200000), ("scaling_min_freq", 3200000)])
        self.assertEqual((f.get("scaling_min_freq"), f.get("scaling_max_freq")), (3200000, 3200000))

    def test_lowering_writes_min_then_max(self):
        f = self._fake(cur_min=3200000, cur_max=3200000)
        smd._pin_cpu_freq(f.d, 1400000)
        self.assertEqual(f.writes, [("scaling_min_freq", 1400000), ("scaling_max_freq", 1400000)])
        self.assertEqual((f.get("scaling_min_freq"), f.get("scaling_max_freq")), (1400000, 1400000))

    def test_a_target_below_the_hardware_floor_pins_at_the_floor(self):
        f = self._fake(cur_min=400000, cur_max=4300000, hw_min=1100000)
        smd._pin_cpu_freq(f.d, 800000)
        self.assertEqual((f.get("scaling_min_freq"), f.get("scaling_max_freq")), (1100000, 1100000))

    def test_an_already_pinned_core_is_left_alone(self):
        f = self._fake(cur_min=1400000, cur_max=1400000)
        smd._pin_cpu_freq(f.d, 1400000)
        self.assertEqual(f.writes, [])

    def test_the_verb_pins_rather_than_caps(self):
        src = (REPO / "bin" / "smd").read_text()
        i = src.index("def cmd_diag_cpu_freq(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("_pin_cpu_freq(freq_dir, applied_khz)", body)
        self.assertNotIn("(freq_dir / 'scaling_max_freq').write_text(str(applied_khz))", body)
        self.assertIn("scaling_min_freq", body)   # the verdict reads min too


if __name__ == "__main__":
    unittest.main()
