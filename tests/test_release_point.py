"""sigmond.release_point: which pins a point release may move, and its manifest."""
import hashlib

import pytest

from sigmond import release_point as rp
from sigmond.align import _preamble
from sigmond.doctor import _parse_manifest_components
from sigmond.release_list import ROWS, ReleaseList, parse_list, format_list


def sha(i):
    return hashlib.sha1(str(i).encode()).hexdigest()


BASE = ReleaseList("v3.95", {n: sha(i) for i, n in enumerate(ROWS)})
SIGMOND_BASE = sha(500)
SIGMOND_POINT = sha(501)
FIX = sha(900)


def point(version="v3.95.1", **moves):
    comps = dict(BASE.components)
    comps.update({k.replace("_", "-") if k != "ubersdr_wsprd" else k: v
                  for k, v in moves.items()})
    return ReleaseList(version, comps)


def base_manifest(version="v3.95"):
    # The image row lives in the preamble (appliance_commit), not the block.
    rows = {n: s for n, s in BASE.components.items() if n != "sigmond-proxmox"}
    rows["sigmond"] = SIGMOND_BASE
    width = max(len(n) for n in rows)
    block = "\n".join(f"    {n:<{width}} {s[:7]}" for n, s in sorted(rows.items()))
    return (f"image_version: {version}\n"
            f"appliance_commit: {BASE.components['sigmond-proxmox']}\n"
            f"appliance_tag: {version}\n"
            f"wizard_commit: {SIGMOND_BASE}\n"
            "firstboot_sha256: " + "f" * 64 + "\n"
            "built_utc: 2026-11-24T16:15:33+00:00\n"
            "native_built_wsjtx: " + BASE.components["wsjtx"] + "\n"
            "image_sha256: " + "e" * 64 + "\n"
            "\n"
            "image:      (unstamped)\n"
            "\n"
            "components (live):\n"
            f"{block}\n"
            "\n"
            "what each is at (newest first):\n"
            f"    2026-11-24  sigmond   {SIGMOND_BASE[:8]}  release: v3.95 candidate 3\n")


def test_base_of():
    assert rp.base_of("v3.95.1") == "v3.95"
    assert rp.base_of("v3.100.12") == "v3.100"


@pytest.mark.parametrize("bad", ["v3.95", "v3.95.0", "3.95.1", "v3.95.1-rc1", "", None])
def test_base_of_refuses_a_non_point(bad):
    with pytest.raises(rp.PointError):
        rp.base_of(bad)


def test_one_moved_pin():
    assert rp.moved_rows(BASE, point(meteor_scatter=FIX)) == {
        "meteor-scatter": (BASE.components["meteor-scatter"], FIX)}


def test_two_moved_pins():
    moved = rp.moved_rows(BASE, point(meteor_scatter=FIX, hs_uploader=sha(901)))
    assert sorted(moved) == ["hs-uploader", "meteor-scatter"]


def test_three_moved_pins_refuse():
    with pytest.raises(rp.PointError, match="at most 2"):
        rp.moved_rows(BASE, point(meteor_scatter=FIX, hs_uploader=sha(901),
                                  callhash=sha(902)))


def test_no_moved_pin_refuses():
    with pytest.raises(rp.PointError, match="moves no pin"):
        rp.moved_rows(BASE, point())


@pytest.mark.parametrize("row", ["sigmond-proxmox", "ka9q-radio", "ft8_lib",
                                 "wsjtx", "ubersdr_wsprd"])
def test_fixed_rows_refuse(row):
    comps = dict(BASE.components, **{row: FIX})
    with pytest.raises(rp.PointError, match="cannot move " + row):
        rp.moved_rows(BASE, ReleaseList("v3.95.1", comps))


def test_wrong_base_refuses():
    with pytest.raises(rp.PointError, match="does not follow v3.95"):
        rp.moved_rows(BASE, point("v3.96.1", meteor_scatter=FIX))


def test_full_version_refuses():
    with pytest.raises(rp.PointError, match="not a point version"):
        rp.moved_rows(BASE, point("v3.96", meteor_scatter=FIX))


def test_added_or_dropped_row_refuses():
    comps = dict(BASE.components, newthing=FIX)
    with pytest.raises(rp.PointError, match="adds newthing"):
        rp.moved_rows(BASE, ReleaseList("v3.95.1", comps))
    comps = dict(BASE.components)
    del comps["callhash"]
    with pytest.raises(rp.PointError, match="drops callhash"):
        rp.moved_rows(BASE, ReleaseList("v3.95.1", comps))


def test_manifest_names_the_point_and_moves_the_rows():
    text = rp.point_manifest(base_manifest(), BASE, point(meteor_scatter=FIX), SIGMOND_POINT)
    assert _preamble(text, "image_version") == "v3.95.1"
    assert _preamble(text, "appliance_tag") == "v3.95.1"
    assert _preamble(text, "point_of") == "v3.95"
    assert _preamble(text, "wizard_commit") == SIGMOND_POINT
    assert _preamble(text, "appliance_commit") == BASE.components["sigmond-proxmox"]
    assert _preamble(text, "image_sha256") is None
    assert _preamble(text, "native_built_wsjtx") == BASE.components["wsjtx"]
    rows = _parse_manifest_components(text)
    assert rows["sigmond"] == SIGMOND_POINT[:9]
    assert rows["meteor-scatter"] == FIX[:9]
    assert rows["callhash"] == BASE.components["callhash"][:7]
    assert set(rows) == (set(BASE.components) - {"sigmond-proxmox"}) | {"sigmond"}
    assert "what each is at" not in text


def test_manifest_reads_back_through_align(tmp_path):
    """align's own candidate reader takes the point manifest whole."""
    from sigmond.align import load_candidate
    p = tmp_path / "point.manifest.txt"
    p.write_text(rp.point_manifest(base_manifest(), BASE, point(meteor_scatter=FIX),
                                   SIGMOND_POINT))
    rel = load_candidate(str(p))
    assert rel.tag == "v3.95.1"
    assert rel.appliance_commit == BASE.components["sigmond-proxmox"]
    assert rel.components["meteor-scatter"] == FIX[:9]
    assert rel.components["sigmond"] == SIGMOND_POINT[:9]


def test_manifest_refuses_a_base_that_disagrees_with_its_list():
    other = ReleaseList("v3.95", dict(BASE.components, callhash=sha(777)))
    with pytest.raises(rp.PointError, match="callhash"):
        rp.point_manifest(base_manifest(), other,
                          ReleaseList("v3.95.1", dict(other.components, **{"meteor-scatter": FIX})),
                          SIGMOND_POINT)


def test_manifest_refuses_another_versions_manifest():
    with pytest.raises(rp.PointError, match="names 'v3.94'"):
        rp.point_manifest(base_manifest("v3.94"), BASE, point(meteor_scatter=FIX), SIGMOND_POINT)


def test_manifest_refuses_a_short_sigmond_commit():
    with pytest.raises(rp.PointError, match="full commit"):
        rp.point_manifest(base_manifest(), BASE, point(meteor_scatter=FIX), SIGMOND_POINT[:9])


def test_cli_moved_and_manifest(tmp_path, capsys):
    b, p, m = tmp_path / "b.toml", tmp_path / "p.toml", tmp_path / "m.txt"
    b.write_text(format_list(BASE))
    p.write_text(format_list(point(meteor_scatter=FIX)))
    m.write_text(base_manifest())
    assert rp.main(["moved", "--base-list", str(b), "--point-list", str(p)]) == 0
    assert capsys.readouterr().out == (
        f"meteor-scatter {BASE.components['meteor-scatter']} {FIX}\n")
    assert rp.main(["manifest", "--base-list", str(b), "--point-list", str(p),
                    "--base-manifest", str(m), "--sigmond-commit", SIGMOND_POINT]) == 0
    assert "point_of: v3.95" in capsys.readouterr().out
    p.write_text(format_list(point()))
    assert rp.main(["moved", "--base-list", str(b), "--point-list", str(p)]) == 1
    assert "moves no pin" in capsys.readouterr().err


def test_point_list_round_trips():
    assert parse_list(format_list(point(meteor_scatter=FIX))).version == "v3.95.1"


def test_prev_of():
    assert rp.prev_of("v3.95.1") == "v3.95"
    assert rp.prev_of("v3.95.2") == "v3.95.1"
    assert rp.prev_of("v3.95.10") == "v3.95.9"


def test_second_point_moves_from_the_first():
    first = point(meteor_scatter=FIX, ka9q_python=sha(901))
    second = ReleaseList("v3.95.2", dict(first.components, **{"hfdl-recorder": sha(902)}))
    assert rp.moved_rows(first, second) == {
        "hfdl-recorder": (BASE.components["hfdl-recorder"], sha(902))}
    with pytest.raises(rp.PointError, match="does not follow v3.95"):
        rp.moved_rows(BASE, second)          # three pins past v3.95, and skips v3.95.1


def test_second_point_manifest_from_the_first():
    first = point(meteor_scatter=FIX, ka9q_python=sha(901))
    m1 = rp.point_manifest(base_manifest(), BASE, first, SIGMOND_POINT)
    second = ReleaseList("v3.95.2", dict(first.components, **{"hfdl-recorder": sha(902)}))
    m2 = rp.point_manifest(m1, first, second, sha(502))
    assert _preamble(m2, "image_version") == "v3.95.2"
    assert _preamble(m2, "point_of") == "v3.95"
    assert m2.count("point_of:") == 1
    assert _preamble(m2, "wizard_commit") == sha(502)
    rows = _parse_manifest_components(m2)
    assert rows["hfdl-recorder"] == sha(902)[:9]
    assert rows["meteor-scatter"] == FIX[:9]
    assert rows["sigmond"] == sha(502)[:9]


# An exception (Michael, 2026-12-19, v3.99.1: radiod's memory lock) lifts the
# fixed-row rule and the two-pin cap, never the image row, and only by name.

def test_exception_allows_a_fixed_row_and_three_pins():
    moved = rp.moved_rows(BASE, point(ka9q_radio=FIX, ka9q_python=sha(901),
                                      hf_timestd=sha(902)), exception=True)
    assert sorted(moved) == ["hf-timestd", "ka9q-python", "ka9q-radio"]


def test_without_exception_the_same_list_still_refuses():
    with pytest.raises(rp.PointError, match="cannot move ka9q-radio"):
        rp.moved_rows(BASE, point(ka9q_radio=FIX, ka9q_python=sha(901),
                                  hf_timestd=sha(902)))


def test_exception_never_moves_the_image():
    comps = dict(BASE.components, **{"sigmond-proxmox": FIX})
    with pytest.raises(rp.PointError, match="cannot move sigmond-proxmox"):
        rp.moved_rows(BASE, ReleaseList("v3.95.1", comps), exception=True)


def test_exception_still_refuses_an_empty_point():
    with pytest.raises(rp.PointError, match="moves no pin"):
        rp.moved_rows(BASE, point(), exception=True)


def test_cli_moved_takes_exception(tmp_path, capsys):
    b, p = tmp_path / "b.toml", tmp_path / "p.toml"
    b.write_text(format_list(BASE))
    p.write_text(format_list(point(ka9q_radio=FIX)))
    assert rp.main(["moved", "--base-list", str(b), "--point-list", str(p)]) == 1
    assert "cannot move ka9q-radio" in capsys.readouterr().err
    assert rp.main(["moved", "--exception", "--base-list", str(b),
                    "--point-list", str(p)]) == 0
    assert capsys.readouterr().out == (
        f"ka9q-radio {BASE.components['ka9q-radio']} {FIX}\n")


def test_cli_manifest_takes_exception(tmp_path, capsys):
    b, p, m = tmp_path / "b.toml", tmp_path / "p.toml", tmp_path / "m.txt"
    b.write_text(format_list(BASE))
    p.write_text(format_list(point(ka9q_radio=FIX)))
    m.write_text(base_manifest())
    args = ["--base-list", str(b), "--point-list", str(p),
            "--base-manifest", str(m), "--sigmond-commit", SIGMOND_POINT]
    assert rp.main(["manifest", *args]) == 1
    assert "cannot move ka9q-radio" in capsys.readouterr().err
    assert rp.main(["manifest", "--exception", *args]) == 0
    out = capsys.readouterr().out
    assert "point_of: v3.95" in out
    assert {r: s for r, s in _parse_manifest_components(out).items()}["ka9q-radio"] \
        .startswith(FIX[:7])


@pytest.mark.parametrize("row", ["ft8_lib", "wsjtx", "ubersdr_wsprd"])
def test_exception_lifts_only_rows_with_an_owner_check(row):
    # bless-point.sh checks a moved ka9q-radio against ka9q-python's compat
    # pin; no gate checks the others against their owners, so they stay fixed.
    comps = dict(BASE.components, **{row: FIX})
    with pytest.raises(rp.PointError, match="cannot move " + row):
        rp.moved_rows(BASE, ReleaseList("v3.95.1", comps), exception=True)
