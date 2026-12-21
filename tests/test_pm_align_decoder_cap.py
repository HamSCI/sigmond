"""pm-align caps the decoders' memory traffic on a host that has no cap.

Without one, a WSPR decode burst can slow radiod's FFT until the RX888's
buffer overwrites itself (AI6VN-1, 2026-12-16: 79 garbled blocks in 16 min
uncapped, none in 93 min at 8 GB/s).  The resctrl files here are a small
stand-in for the kernel's: a group's CPUs leave the group that had them.
"""
import shutil

import pytest

from tests.test_pm_align import FB_FULL, PROXMOX, WIZ, _fake_run, _mock_release, pm_align

SCRIPT = (PROXMOX / "sigmond-host-resctrl.sh").read_bytes()
UNIT = "etc/systemd/system/sigmond-host-resctrl.service"
BOOT = "usr/local/sbin/sigmond-host-resctrl.sh"
LINE = ("ExecStart=/usr/local/sbin/sigmond-host-resctrl.sh 12,13 "
        "0,1,2,3,4,5,6,7,8,9,10,11,14,15 0.62")
CAPPED = LINE + " 0,1,2,3,4,5,6,7,8,9,10,11 12"


def _src():
    return pm_align.Sources(FB_FULL, pm_align.render_wizard(WIZ, 100),
                            {"pm-heartbeat.py": b"hb", "sigmond-host-resctrl.sh": SCRIPT})


def _w(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def _expand(text):
    out = set()
    for part in text.strip().split(","):
        if part:
            a, _, b = part.partition("-")
            out |= set(range(int(a), int(b or a) + 1))
    return out


@pytest.fixture
def host(tmp_path, monkeypatch):
    """N8UR-PM's layout (5825U) before its cap, with a pretend resctrl."""
    r = tmp_path / "sys/fs/resctrl"
    _w(tmp_path / "proc/cpuinfo", "vendor_id\t: AuthenticAMD\nflags\t\t: fpu cat_l3 mba\n")
    _w(tmp_path / "proc/mounts", "resctrl /sys/fs/resctrl resctrl rw,relatime 0 0\n")
    for c in range(16):
        _w(tmp_path / f"sys/devices/system/cpu/cpu{c}/topology/thread_siblings_list",
           f"{c & ~1}-{c | 1}\n")
    _w(r / "info/MB/bandwidth_gran", "1\n")
    _w(r / "schemata", "    MB:0=2048\n    L3:0=fc00\n")
    _w(r / "cpus_list", "\n")
    _w(r / "radiod/schemata", "    MB:0=2048\n    L3:0=03ff\n")
    _w(r / "radiod/cpus_list", "12-13\n")
    _w(r / "others/schemata", "    MB:0=2048\n    L3:0=fc00\n")
    _w(r / "others/cpus_list", "0-11,14-15\n")
    _w(tmp_path / UNIT, f"[Service]\nType=oneshot\n{LINE}\n")
    _w(tmp_path / BOOT, SCRIPT.decode())
    _w(tmp_path / "var/lib/vz/snippets/cpu-pin-100.sh",
       "RADIOD_CPUS=(12 13)\nWORKER_CPUS=(0 1 2 3 4 5 6 7 8 9 10 11)\n"
       "VCPU_TO_PCPU=(0 1 2 3 4 5 6 7 8 9 10 11 12 13)\n")
    writes = []

    def write(path, text):
        group, name = path.parent, path.name
        writes.append((group.name, text.strip()))
        if name == "cpus_list":
            mine = _expand(text)
            for g in (r, r / "radiod", r / "others", r / "decoders"):
                if g != group and (g / "cpus_list").exists():
                    left = _expand((g / "cpus_list").read_text()) - mine
                    (g / "cpus_list").write_text(",".join(map(str, sorted(left))) + "\n")
            path.write_text(text)
        else:
            key = text.split(":")[0].strip()
            have = {ln.split(":")[0].strip(): ln.strip() for ln in path.read_text().splitlines()} \
                if path.exists() else {}
            have[key] = text.strip()
            path.write_text("\n".join(have.values()) + "\n")

    monkeypatch.setattr(pm_align, "_resctrl_write", write)
    monkeypatch.setattr(pm_align, "_resctrl_rmdir", shutil.rmtree)
    monkeypatch.setattr(pm_align, "_geteuid", lambda: 0)
    return tmp_path, r, writes


def test_the_dry_run_names_the_cap_and_changes_nothing(host):
    root, r, writes = host
    msg, pending = pm_align.decoder_cap_note(root, _src(), 100)
    assert pending and "12 GB/s" in msg and "0,1,2,3,4,5,6,7,8,9,10,11" in msg
    assert writes == [] and not (r / "decoders").exists()
    assert (root / UNIT).read_text().splitlines()[-1] == LINE


def test_apply_caps_live_and_at_boot(host):
    root, r, writes = host
    calls = []
    msg, rc = pm_align.decoder_cap_apply(root, _src(), 100, root / "bk", run=_fake_run(calls))
    assert rc == 0 and "12 GB/s" in msg
    assert "MB:0=96" in (r / "decoders/schemata").read_text()
    assert "L3:0=fc00" in (r / "decoders/schemata").read_text()
    assert _expand((r / "decoders/cpus_list").read_text()) == set(range(12))
    assert _expand((r / "others/cpus_list").read_text()) == {14, 15}
    assert _expand((r / "radiod/cpus_list").read_text()) == {12, 13}
    # Limits first, CPUs last: the decoders never run in radiod's cache.
    assert [t.split(":")[0] for _, t in writes[:2]] == ["L3", "MB"]
    assert (root / UNIT).read_text().splitlines()[-1] == CAPPED
    assert (root / "bk" / UNIT).read_text().splitlines()[-1] == LINE
    # A restart of the unit steps the guest's clock by 2 s.
    assert calls == [["systemctl", "daemon-reload"]]


def test_a_capped_host_is_current(host):
    root, r, writes = host
    pm_align.decoder_cap_apply(root, _src(), 100, root / "bk", run=_fake_run([]))
    writes.clear()
    msg, pending = pm_align.decoder_cap_note(root, _src(), 100)
    assert not pending and "12 GB/s" in msg
    assert pm_align.decoder_cap_apply(root, _src(), 100, root / "bk2", run=_fake_run([]))[1] == 0
    assert writes == [] and (root / UNIT).read_text().count(" 12\n") == 1


def test_a_cap_waiting_for_the_next_boot_is_left_alone(host):
    root, r, writes = host
    _w(root / UNIT, f"[Service]\n{CAPPED}\n")
    msg, pending = pm_align.decoder_cap_note(root, _src(), 100)
    assert not pending and "next host boot" in msg


def test_an_old_boot_script_is_replaced_by_the_releases(host):
    root, r, writes = host
    _w(root / BOOT, "#!/bin/bash\n# old: three arguments\n")
    pm_align.decoder_cap_apply(root, _src(), 100, root / "bk", run=_fake_run([]))
    assert (root / BOOT).read_bytes() == SCRIPT
    assert (root / BOOT).stat().st_mode & 0o777 == 0o755
    assert (root / "bk" / BOOT).read_text().startswith("#!/bin/bash\n# old")


def test_an_old_script_with_none_in_the_release_is_refused(host):
    root, r, writes = host
    _w(root / BOOT, "#!/bin/bash\n")
    src = pm_align.Sources(FB_FULL, "", {})
    msg, rc = pm_align.decoder_cap_apply(root, src, 100, root / "bk", run=_fake_run([]))
    assert rc == 1 and "REFUSED" in msg and writes == []


def test_the_small_cpu_gets_eight(host):
    # 5560U: six cores, eight threads for the decoders -> 4 cores x 2 = 8 GB/s.
    root, r, writes = host
    _w(root / UNIT, "[Service]\nExecStart=/usr/local/sbin/sigmond-host-resctrl.sh "
                    "10,11 0,1,2,3,4,5,6,7,8,9 0.62\n")
    _w(root / "var/lib/vz/snippets/cpu-pin-100.sh",
       "RADIOD_CPUS=(8 9)\nWORKER_CPUS=(0 1 2 3 4 5 6 7)\nVCPU_TO_PCPU=(0 1 2 3 4 5 6 7 10 11)\n")
    _w(r / "radiod/cpus_list", "10-11\n")
    _w(r / "others/cpus_list", "0-9\n")
    assert "8 GB/s" in pm_align.decoder_cap_note(root, _src(), 100)[0]


def test_the_cap_never_goes_under_eight(host):
    root, r, writes = host
    _w(root / "var/lib/vz/snippets/cpu-pin-100.sh",
       "RADIOD_CPUS=(12 13)\nWORKER_CPUS=(0 1)\n"
       "VCPU_TO_PCPU=(0 1 2 3 4 5 6 7 8 9 10 11 12 13)\n")
    assert "8 GB/s" in pm_align.decoder_cap_note(root, _src(), 100)[0]


@pytest.mark.parametrize("path,text,word", [
    ("proc/cpuinfo", "vendor_id\t: GenuineIntel\nflags\t\t: cat_l3 mba\n", "AMD"),
    ("proc/cpuinfo", "vendor_id\t: AuthenticAMD\nflags\t\t: cat_l3\n", "AMD"),
    ("etc/sigmond-appliance/no-decoder-cap", "", "no-decoder-cap"),
])
def test_a_host_that_cannot_or_must_not_cap_is_not_pending(host, path, text, word):
    root, r, writes = host
    _w(root / path, text)
    msg, pending = pm_align.decoder_cap_note(root, _src(), 100)
    assert not pending and word in msg
    assert pm_align.decoder_cap_apply(root, _src(), 100, root / "bk", run=_fake_run([]))[1] == 0
    assert writes == []


def test_a_host_without_the_cache_split_is_not_pending(host):
    root, r, writes = host
    shutil.rmtree(r / "radiod")
    msg, pending = pm_align.decoder_cap_note(root, _src(), 100)
    assert not pending and "cache split" in msg


@pytest.mark.parametrize("path,text", [
    ("var/lib/vz/snippets/cpu-pin-101.sh", "x\n"),                       # two pinned VMs
    ("sys/fs/resctrl/radiod/cpus_list", "10-11\n"),                      # live split disagrees
    ("sys/fs/resctrl/others/cpus_list", "14-15\n"),                      # decoders elsewhere
    ("sys/fs/resctrl/info/MB/bandwidth_gran", "10\n"),                   # a percentage
    ("proc/mounts", "resctrl /sys/fs/resctrl resctrl rw,mba_MBps 0 0\n"),
    (UNIT, "[Service]\nExecStart=/usr/local/sbin/sigmond-host-resctrl.sh 10,11 0,1 0.62\n"),
    (UNIT, "[Service]\nExecStart=/usr/local/sbin/sigmond-host-resctrl.sh 12,13 0,1\n"),
    ("var/lib/vz/snippets/cpu-pin-100.sh",
     "RADIOD_CPUS=(12 13)\nWORKER_CPUS=(11 12)\n"
     "VCPU_TO_PCPU=(0 1 2 3 4 5 6 7 8 9 10 11 12 13)\n"),                # decoders on radiod's
])
def test_a_layout_it_does_not_know_is_refused_untouched(host, path, text):
    root, r, writes = host
    _w(root / path, text)
    unit = (root / UNIT).read_text()
    msg, rc = pm_align.decoder_cap_apply(root, _src(), 100, root / "bk", run=_fake_run([]))
    assert rc == 1 and "REFUSED" in msg
    assert writes == [] and (root / UNIT).read_text() == unit


def test_a_failed_write_puts_the_decoders_back(host, monkeypatch):
    root, r, writes = host
    real = pm_align._resctrl_write

    def write(path, text):
        if path.parent.name == "decoders" and path.name == "cpus_list":
            real(path, text)
            raise OSError("invalid argument")
        real(path, text)
    monkeypatch.setattr(pm_align, "_resctrl_write", write)
    msg, rc = pm_align.decoder_cap_apply(root, _src(), 100, root / "bk", run=_fake_run([]))
    assert rc == 1 and "invalid argument" in msg
    assert not (r / "decoders").exists()
    assert _expand((r / "others/cpus_list").read_text()) == set(range(12)) | {14, 15}
    assert (root / UNIT).read_text().splitlines()[-1] == LINE


def test_main_reports_it_and_apply_runs_it(host, monkeypatch, capsys):
    root, r, writes = host
    _mock_release(monkeypatch, _src)
    assert pm_align.main([], root=root, run=_fake_run([])) == 1
    assert "decoder memory cap: --apply would hold" in capsys.readouterr().out
    pm_align.main(["--apply"], root=root, run=_fake_run([]))
    assert "MB:0=96" in (r / "decoders/schemata").read_text()
    assert "decoder memory cap: 12 GB/s" in capsys.readouterr().out


def test_the_release_fetch_includes_the_script_and_the_docs_say_so():
    assert "sigmond-host-resctrl.sh" in pm_align.PROXMOX_FILES
    assert "sigmond-host-resctrl.sh" in pm_align.OPTIONAL_PROXMOX_FILES
    assert "decoder memory cap" in " ".join(pm_align.NOT_TOUCHED)


def test_a_refused_cap_makes_apply_exit_one(host, monkeypatch):
    root, r, writes = host
    _mock_release(monkeypatch, _src)
    for step in ("_apply_pairing", "_apply_heartbeat", "_apply_tunnel"):
        monkeypatch.setattr(pm_align, step, lambda *a, **k: 0)
    _w(r / "radiod/cpus_list", "10-11\n")
    assert pm_align.main(["--apply"], root=root, run=_fake_run([])) == 1


def test_decoders_left_in_the_default_group_are_capped(host):
    """KPH1-PM, 12-21: a hand-made decoders group was removed, and rmdir drops
    its CPUs into resctrl's default group, not back into others.  Those CPUs
    are no closer to radiod's cache than others' are, so the cap takes them."""
    root, r, writes = host
    _w(r / "cpus_list", "0-11\n")
    _w(r / "others/cpus_list", "14-15\n")
    calls = []
    msg, rc = pm_align.decoder_cap_apply(root, _src(), 100, root / "bk", run=_fake_run(calls))
    assert rc == 0 and "12 GB/s" in msg
    assert _expand((r / "decoders/cpus_list").read_text()) == set(range(12))
    assert _expand((r / "cpus_list").read_text()) == set()
    assert _expand((r / "others/cpus_list").read_text()) == {14, 15}
    assert _expand((r / "radiod/cpus_list").read_text()) == {12, 13}
    assert (root / UNIT).read_text().splitlines()[-1] == CAPPED
    assert calls == [["systemctl", "daemon-reload"]]


def test_decoders_split_between_others_and_the_default_group_are_capped(host):
    root, r, writes = host
    _w(r / "cpus_list", "0-5\n")
    _w(r / "others/cpus_list", "6-11,14-15\n")
    msg, rc = pm_align.decoder_cap_apply(root, _src(), 100, root / "bk", run=_fake_run([]))
    assert rc == 0
    assert _expand((r / "decoders/cpus_list").read_text()) == set(range(12))
