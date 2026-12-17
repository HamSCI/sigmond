"""smd's cpu-freq keeps the Zen 3 2000/1600 default only where it fits (Rob 2026-11-16)."""
import importlib.machinery
import importlib.util
from pathlib import Path

_p = Path(__file__).resolve().parent.parent / "bin" / "smd"
_l = importlib.machinery.SourceFileLoader("smd_zen3_fit", str(_p))
_s = importlib.util.spec_from_loader("smd_zen3_fit", _l)
smd = importlib.util.module_from_spec(_s)
_l.exec_module(smd)


def n(rate):
    return {"instance": "X", "serial": "", "samprate": rate}


def test_one_radiod_at_129_does_not_fit():
    """KJ6MKI 2026-12-16: clean for an hour at 2.0 GHz, then the FFT never caught up."""
    assert not smd._zen3_default_fits([n(129_600_000)])


def test_one_radiod_at_64_8_fits():
    assert smd._zen3_default_fits([n(64_800_000)]) and smd._zen3_default_fits([n(None)])


def test_several_at_64_8_fit():
    assert smd._zen3_default_fits([n(64_800_000), n(None), n(64_800_000)])


def test_several_with_one_at_129_do_not_fit():
    assert not smd._zen3_default_fits([n(64_800_000), n(129_600_000)])


def test_clock_limits_fall_back_when_it_does_not_fit():
    cfg = {"radiod_max_mhz": 2000, "other_max_mhz": 1600, "zen3_default": True}
    r, o, why = smd._cpu_freq_limits(cfg, [n(129_600_000), n(129_600_000)])
    assert (r, o) == (3200, 1400) and "129.6" in why
    r, o, why = smd._cpu_freq_limits(cfg, [n(129_600_000)])
    assert (r, o) == (3200, 1400) and "129.6" in why
    assert smd._cpu_freq_limits(cfg, [n(64_800_000)]) == (2000, 1600, "")
    own = {"radiod_max_mhz": 2000, "other_max_mhz": 1600}
    assert smd._cpu_freq_limits(own, [n(129_600_000), n(129_600_000)])[:2] == (2000, 1600)


# ---- a station that already has smd-cpu-freq.service gets the new clock without a reboot

ZEN3 = {"cpu_freq": {"radiod_max_mhz": 2000, "other_max_mhz": 1600, "zen3_default": True}}


def _host(tmp_path, monkeypatch, khz, rate):
    for i, k in enumerate(khz):
        d = tmp_path / f"cpu{i}" / "cpufreq"
        d.mkdir(parents=True)
        (d / "scaling_max_freq").write_text(f"{k}\n")
    monkeypatch.setattr(smd, "_CPU_SYSFS", tmp_path)
    monkeypatch.setattr(smd, "_radiod_rx888_nominals", lambda *a: [n(rate)])


def test_stale_at_the_old_default_with_a_129_radiod(tmp_path, monkeypatch):
    _host(tmp_path, monkeypatch, [1600000, 2000000], 129_600_000)
    assert smd._zen3_clock_is_stale(ZEN3)
    assert not smd._zen3_clock_is_stale({"cpu_freq": {"radiod_max_mhz": 2000}})   # its own value


def test_not_stale_at_64_8_or_at_another_clock(tmp_path, monkeypatch):
    _host(tmp_path / "a", monkeypatch, [1600000, 2000000], 64_800_000)
    assert not smd._zen3_clock_is_stale(ZEN3)
    _host(tmp_path / "b", monkeypatch, [1400000, 3200000], 129_600_000)
    assert not smd._zen3_clock_is_stale(ZEN3)
    _host(tmp_path / "c", monkeypatch, [], 129_600_000)
    assert not smd._zen3_clock_is_stale(ZEN3)


def test_apply_runs_again_only_where_stale(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(smd, "_cpu_freq_policy_wanted", lambda t: (True, ""))
    monkeypatch.setattr(smd, "_cpu_freq_unit_enabled", lambda run=None: True)
    monkeypatch.setattr(smd, "cmd_diag_cpu_freq", lambda ns: ran.append(ns))
    _host(tmp_path / "a", monkeypatch, [1600000, 2000000], 129_600_000)
    assert smd._ensure_cpu_freq_policy(ZEN3) and len(ran) == 1
    _host(tmp_path / "b", monkeypatch, [1400000, 3200000], 129_600_000)
    assert not smd._ensure_cpu_freq_policy(ZEN3) and len(ran) == 1
