"""The jt9_decode wrapper is a native build that can fall due (2026-12-05).

sigmond built /usr/local/bin/jt9_decode only inside the WSJT-X decoder
build, never when psk-recorder moved.  The fleet decodes with UberSDR's
jt9, so that build rarely runs: on 2026-12-05 seven of fifteen psk
stations ran a wrapper from before the 11-16 fixes (06434cbe or cccb1d0e)
while their checkouts held fc3ea13a, and the drift report called them
current.  These tests pin the three halves of the fix: the wrapper counts
as due when its marker differs from the vendored source, align runs its
build, psk-recorder restarts after a rebuild, and the drift report says so.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from sigmond import jt9_decode
from sigmond.drift import builds


def _vendor(base: Path, text: str = "int main(){}\n") -> Path:
    src = base / "psk-recorder" / "vendor" / "jt9-decode"
    (src / "wsjtx").mkdir(parents=True)
    (src / "jt9_decode.cpp").write_text(text)
    (src / "Makefile").write_text("all:\n")
    (src / "wsjtx" / "commons.h").write_text("// commons\n")
    return src


def _install(tmp: Path, srchash: str | None) -> tuple[Path, Path]:
    binpath = tmp / "bin" / "jt9_decode"
    marker = tmp / "bin" / ".jt9_decode.provenance"
    binpath.parent.mkdir(parents=True, exist_ok=True)
    binpath.write_text("elf\n")
    if srchash is not None:
        marker.write_text(f"jt9_decode src={srchash} (triggered-mode fork of "
                          "madpsy/jt9-decode)\n")
    return binpath, marker


# --- the hash and the verdict ---------------------------------------------

def test_source_hash_is_the_build_markers_hash(tmp_path):
    src = _vendor(tmp_path)
    h = hashlib.sha256()
    for p in ("jt9_decode.cpp", "Makefile", "wsjtx/commons.h"):
        h.update((src / p).read_bytes())
    assert jt9_decode.source_hash(src) == h.hexdigest()[:16]


def test_installed_hash_reads_the_marker(tmp_path):
    _, marker = _install(tmp_path, "06434cbe4dd79754")
    assert jt9_decode.installed_hash(marker) == "06434cbe4dd79754"
    assert jt9_decode.installed_hash(tmp_path / "absent") == ""


def test_stale_wrapper_is_due(tmp_path):
    src = _vendor(tmp_path)
    binpath, marker = _install(tmp_path, "06434cbe4dd79754")
    assert jt9_decode.due(src, binpath, marker) == (
        "06434cbe4dd79754", jt9_decode.source_hash(src))


def test_current_wrapper_is_not_due(tmp_path):
    src = _vendor(tmp_path)
    binpath, marker = _install(tmp_path, jt9_decode.source_hash(src))
    assert jt9_decode.due(src, binpath, marker) is None


def test_missing_binary_with_source_is_due(tmp_path):
    src = _vendor(tmp_path)
    binpath = tmp_path / "bin" / "jt9_decode"
    assert jt9_decode.due(src, binpath, tmp_path / "bin" / ".m") == (
        "", jt9_decode.source_hash(src))


def test_no_psk_source_is_never_due(tmp_path):
    binpath, marker = _install(tmp_path, "06434cbe4dd79754")
    assert jt9_decode.due(tmp_path / "nowhere", binpath, marker) is None


def test_binary_without_marker_is_due(tmp_path):
    src = _vendor(tmp_path)
    binpath, marker = _install(tmp_path, None)
    assert jt9_decode.due(src, binpath, marker) == (
        "", jt9_decode.source_hash(src))


# --- the drift report -------------------------------------------------------

def test_drift_reports_a_stale_wrapper(tmp_path, monkeypatch):
    src = _vendor(tmp_path)
    binpath, marker = _install(tmp_path, "06434cbe4dd79754")
    monkeypatch.setattr(jt9_decode, "SRC", src)
    monkeypatch.setattr(jt9_decode, "BIN", binpath)
    monkeypatch.setattr(jt9_decode, "MARKER", marker)
    items = builds.build_items(tmp_path, [], enabled={},
                               decoder_dir=tmp_path / "nodec")
    got = [(i.kind, i.severity, i.subject, i.fix) for i in items]
    assert got == [("build", "fault", "jt9-decode", "smd align --apply")]
    assert "06434cb" in items[0].detail
    assert jt9_decode.source_hash(src)[:7] in items[0].detail


def test_drift_is_quiet_for_a_current_wrapper(tmp_path, monkeypatch):
    src = _vendor(tmp_path)
    binpath, marker = _install(tmp_path, jt9_decode.source_hash(src))
    monkeypatch.setattr(jt9_decode, "SRC", src)
    monkeypatch.setattr(jt9_decode, "BIN", binpath)
    monkeypatch.setattr(jt9_decode, "MARKER", marker)
    assert builds.build_items(tmp_path, [], enabled={},
                              decoder_dir=tmp_path / "nodec") == []


# --- smd: the due list, the builder, the restart --------------------------

from unittest import mock

from sigmond.site_profile import LocallyManaged
from tests.test_align_cli import smd


def _smd_paths(monkeypatch, binpath, marker):
    monkeypatch.setattr(smd, "_JT9_DECODE_BIN", binpath)
    monkeypatch.setattr(smd, "_JT9_DECODE_MARKER", marker)
    # no pinned native sources: only the wrapper can be due
    monkeypatch.setattr(smd, "_native_build_pins", lambda: {})


def test_native_rebuilds_due_names_a_stale_wrapper(tmp_path, monkeypatch):
    src = _vendor(tmp_path)
    binpath, marker = _install(tmp_path, "06434cbe4dd79754")
    _smd_paths(monkeypatch, binpath, marker)
    assert smd._native_rebuilds_due(tmp_path) == [
        ("jt9-decode", "jt9-decode", "06434cbe4dd79754",
         jt9_decode.source_hash(src))]


def test_native_rebuilds_due_is_quiet_for_a_current_wrapper(tmp_path, monkeypatch):
    src = _vendor(tmp_path)
    binpath, marker = _install(tmp_path, jt9_decode.source_hash(src))
    _smd_paths(monkeypatch, binpath, marker)
    assert smd._native_rebuilds_due(tmp_path) == []


def test_native_builder_runs_the_wrapper_build(monkeypatch):
    calls = []
    monkeypatch.setattr(smd, "_build_jt9_decode",
                        lambda: calls.append("built") or True)
    assert smd._run_native_builder("jt9-decode", Path("/x")) is True
    assert calls == ["built"]


def test_align_rebuilds_a_due_wrapper(tmp_path, monkeypatch):
    _vendor(tmp_path)
    binpath, marker = _install(tmp_path, "06434cbe4dd79754")
    _smd_paths(monkeypatch, binpath, marker)
    built, recorded = [], []
    monkeypatch.setattr(smd, "_run_native_builder",
                        lambda b, base: built.append(b) or True)
    monkeypatch.setattr(smd, "_record_native_build",
                        lambda *a: recorded.append(a))
    monkeypatch.setattr(smd, "_clear_native_build_failed", lambda b: None)
    ran = []
    assert smd._align_native_decoders(True, tmp_path, ran_out=ran) == 0
    assert built == ["jt9-decode"] and ran == ["jt9-decode"]
    assert recorded[0][0] == "jt9-decode"


def test_align_dry_run_says_the_wrapper_is_due(tmp_path, monkeypatch, capsys):
    _vendor(tmp_path)
    binpath, marker = _install(tmp_path, None)
    _smd_paths(monkeypatch, binpath, marker)
    assert smd._align_native_decoders(False, tmp_path) == 1
    assert "native rebuild due: jt9-decode (built none, pin " in capsys.readouterr().out


def _staleness(tmp_path, monkeypatch, *, start, wrapper_at):
    binpath = tmp_path / "jt9_decode"
    binpath.write_text("elf\n")
    os.utime(binpath, (wrapper_at, wrapper_at))
    monkeypatch.setattr(smd, "_JT9_DECODE_BIN", binpath)
    services = {"psk-recorder": ["psk-recorder@AC0G-S.service"]}
    with mock.patch.object(smd, "_align_units_started_at", return_value=start), \
         mock.patch.object(smd, "_align_head_moved_at", return_value=500.0), \
         mock.patch.object(smd, "_align_consumes", return_value={}), \
         mock.patch.object(smd, "_locally_managed", return_value=LocallyManaged()):
        return smd._align_staleness("/x", services, {})


def test_wrapper_installed_after_psk_started_makes_it_stale(tmp_path, monkeypatch):
    st = _staleness(tmp_path, monkeypatch, start=1000.0, wrapper_at=2000.0)
    assert "jt9-decode moved" in st["stale"]["psk-recorder"]


def test_wrapper_older_than_psk_start_restarts_nothing(tmp_path, monkeypatch):
    st = _staleness(tmp_path, monkeypatch, start=3000.0, wrapper_at=2000.0)
    assert "psk-recorder" not in st["stale"]


def test_rebuild_component_builds_the_wrapper_after_psk_install(monkeypatch):
    calls = []
    monkeypatch.setattr(smd, "_locally_managed", lambda: LocallyManaged())
    monkeypatch.setattr(smd, "_do_install_client",
                        lambda *a, **k: calls.append("install") or True)
    monkeypatch.setattr(smd, "_build_jt9_decode",
                        lambda: calls.append("wrapper") or True)
    entry = mock.Mock(install_script="install.sh", repo="r", kind="client")
    assert smd._rebuild_component("psk-recorder", entry, "/x", {}) is True
    assert calls == ["install", "wrapper"]
    calls.clear()
    assert smd._rebuild_component("wspr-recorder", entry, "/x", {}) is True
    assert calls == ["install"]
