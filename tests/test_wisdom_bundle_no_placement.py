"""Shipped wisdom bundles never block on radiod placement.

wisdom_verdict() compares a sidecar's radiod_l3_bytes with the host's
radiod placement and calls a mismatch 'fresh' (discard, replan for hours).
A bundle is planned on ONE reference machine, so the L3 slice it records
(VM vs bare metal, CAT or not) says nothing about the host it seeds.
N6GN5 (bare-metal 5825U, 2026-12-07) threw the 5825U bundle away because
it recorded the appliance VM's 10 MiB slice.  Every shipped sidecar must
read "unknown..." so the placement check skips it, as the docstring says.
"""

from pathlib import Path

import pytest

from sigmond import wisdom

WISDOM_DIR = Path(__file__).resolve().parent.parent / "wisdom"
SIDECARS = sorted(WISDOM_DIR.glob("wisdomf-*.cpu"))


def test_there_are_bundles():
    assert SIDECARS


@pytest.mark.parametrize("sidecar", SIDECARS, ids=lambda p: p.name)
def test_bundle_records_no_radiod_placement(sidecar):
    side = wisdom.read_sidecar(sidecar)
    assert side.get("model"), "a bundle must name its CPU model"
    l3 = side.get("radiod_l3_bytes")
    assert l3 is None or l3.startswith("unknown"), (
        f"{sidecar.name}: radiod_l3_bytes={l3!r} would make wisdom_verdict "
        "replan every host whose radiod L3 differs from the reference machine")


@pytest.mark.parametrize("sidecar", SIDECARS, ids=lambda p: p.name)
def test_bundle_seeded_wisdom_is_not_fresh_for_another_l3(sidecar, tmp_path):
    side = wisdom.read_sidecar(sidecar)
    wf = tmp_path / "wisdomf"
    wf.write_text("(fftw-3.3.10 fftwf_wisdom)\n")
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text(f"model name\t: {side['model']}\n")
    verdict = wisdom.wisdom_verdict(
        wisdom_file=wf, sidecar=sidecar, miss_log=tmp_path / "no-fft.log",
        cpuinfo=cpuinfo,
        placement={"radiod_core_type": side.get("radiod_core_type", "uniform"),
                   "radiod_l3_bytes": 123456789})
    assert verdict != "fresh"
