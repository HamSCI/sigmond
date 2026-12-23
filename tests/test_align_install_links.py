"""align's installs run deploy.toml's link steps, as `smd install` does.

v3.100 roll, AB4EJ and AC1SN, 2026-12-23: the chirp cutover found a
chirp-recorder checkout nobody had installed and ran its install.sh.  That
built the venv but linked nothing: /usr/local/bin/chirp-recorder and the
chirp-recorder@.service unit come from deploy.toml's [[install.steps]], which
only `smd install` ran.  The cutover then refused ("chirp-recorder is not
installed") and codar-sounder kept running.
"""
import importlib.machinery
import importlib.util
import os
import subprocess
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent


def _load_smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    loader = importlib.machinery.SourceFileLoader(
        "smd_under_test_install_links", str(REPO / "bin" / "smd"))
    spec = importlib.util.spec_from_loader("smd_under_test_install_links", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


smd = _load_smd()


def _run_ok(*a, **k):
    return subprocess.CompletedProcess([], 0, "", "")


def test_install_links_deploy_steps_after_a_good_install(tmp_path):
    repo = tmp_path / "chirp-recorder"
    repo.mkdir()
    with mock.patch.object(smd, "_align_run_install", return_value=0), \
         mock.patch.object(smd, "_align_repair_ownership"), \
         mock.patch("sigmond.installer.apply_deploy_toml_links",
                    return_value=["  linked chirp-recorder → /x"]) as links, \
         mock.patch("subprocess.run", side_effect=_run_ok) as run:
        rc = smd._align_install_and_repair(repo, tmp_path)
    assert rc == 0
    links.assert_called_once_with(repo)
    assert not any(c.args and c.args[0][:2] == ["systemctl", "daemon-reload"]
                   for c in run.call_args_list)


def test_a_unit_link_reloads_systemd(tmp_path):
    repo = tmp_path / "chirp-recorder"
    repo.mkdir()
    msg = "  linked chirp-recorder@.service → /etc/systemd/system/chirp-recorder@.service"
    with mock.patch.object(smd, "_align_run_install", return_value=0), \
         mock.patch.object(smd, "_align_repair_ownership"), \
         mock.patch("sigmond.installer.apply_deploy_toml_links", return_value=[msg]), \
         mock.patch("subprocess.run", side_effect=_run_ok) as run:
        rc = smd._align_install_and_repair(repo, tmp_path)
    assert rc == 0
    assert any(c.args and list(c.args[0]) == ["systemctl", "daemon-reload"]
               for c in run.call_args_list)


def test_a_failed_install_links_nothing(tmp_path):
    repo = tmp_path / "chirp-recorder"
    repo.mkdir()
    with mock.patch.object(smd, "_align_run_install", return_value=3), \
         mock.patch.object(smd, "_align_repair_ownership") as repair, \
         mock.patch("sigmond.installer.apply_deploy_toml_links") as links:
        rc = smd._align_install_and_repair(repo, tmp_path)
    assert rc == 3
    links.assert_not_called()
    repair.assert_called_once()


def test_real_links_land_for_a_deploy_toml(tmp_path):
    # No mocks on the linker: a deploy.toml link step makes its symlink.
    repo = tmp_path / "client"
    (repo / "venv" / "bin").mkdir(parents=True)
    (repo / "venv" / "bin" / "client").write_text("#!/bin/sh\n")
    dst = tmp_path / "bin" / "client"
    (repo / "deploy.toml").write_text(
        f'[[install.steps]]\nkind = "link"\nsrc = "venv/bin/client"\ndst = "{dst}"\n')
    with mock.patch.object(smd, "_align_run_install", return_value=0), \
         mock.patch.object(smd, "_align_repair_ownership"), \
         mock.patch("subprocess.run", side_effect=_run_ok):
        rc = smd._align_install_and_repair(repo, tmp_path)
    assert rc == 0
    assert dst.is_symlink() and dst.resolve() == (repo / "venv/bin/client").resolve()
