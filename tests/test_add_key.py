"""`sigmond-add-key`: a key login to the decoder VM, granted from the host.

The script is a quoted heredoc the wizard writes to /usr/local/sbin/sigmond-add-key
(spec: docs/superpowers/specs/2026-12-23-console-add-key-design.md).  These
tests cut it out of the shipped wizard with pm-align's own reader and import it
as a module.  Every outside effect (ssh-keygen, qm, the network, mount) comes
through an argument the test fills, so nothing here touches a real station."""
import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PROXMOX = REPO / "scripts" / "proxmox"
WIZARD_TEXT = (PROXMOX / "sigmond-wizard.sh").read_text()
_pa_spec = importlib.util.spec_from_file_location("pm_align_for_add_key", PROXMOX / "pm-align.py")
pm_align = importlib.util.module_from_spec(_pa_spec)
sys.modules[_pa_spec.name] = pm_align
_pa_spec.loader.exec_module(pm_align)

ADD_KEY_PATH = "/usr/local/sbin/sigmond-add-key"
NOW = datetime(2026, 12, 23, 18, 2, 41, tzinfo=timezone.utc)
ED = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGd3eW5zLWtleS1mb3ItdGVzdGluZy1vbmx5LTAx"
ED2 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHJvYnMta2V5LWZvci10ZXN0aW5nLW9ubHktMDI"
RSA = "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQDfakefakefakefake"


@pytest.fixture(scope="module")
def ak(tmp_path_factory):
    docs = pm_align.extract_heredocs(WIZARD_TEXT)
    assert ADD_KEY_PATH in docs, "the wizard writes no sigmond-add-key heredoc"
    p = tmp_path_factory.mktemp("ak") / "add_key.py"
    p.write_text(docs[ADD_KEY_PATH])
    spec = importlib.util.spec_from_file_location("sigmond_add_key", p)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def keygen_for(rsa_bits=4096):
    def keygen(key):
        if key.type == "ssh-rsa":
            return (rsa_bits, "SHA256:rsa")
        return (256, "SHA256:" + key.blob[-8:])
    return keygen


# -- Task 1: key lines -------------------------------------------------------

def test_a_plain_ed25519_line_is_accepted(ak):
    keys, msgs = ak.parse_offered(ED + " gwyn@laptop\n", "pasted", NOW, keygen_for())
    assert msgs == []
    assert len(keys) == 1
    k = keys[0]
    assert (k.type, k.blob, k.comment) == ("ssh-ed25519", ED.split()[1], "gwyn@laptop")
    assert k.added == "pasted,2026-12-23T18:02Z"
    assert k.line() == ED + " gwyn@laptop added=pasted,2026-12-23T18:02Z"


def test_stamp_names_source_and_minute(ak):
    assert ak.stamp("github:g3zil", NOW) == "github:g3zil,2026-12-23T18:02Z"


def test_a_line_with_options_is_refused(ak):
    keys, msgs = ak.parse_offered('command="/bin/sh" ' + ED + " c\n", "pasted", NOW, keygen_for())
    assert keys == []
    assert len(msgs) == 1 and "options" in msgs[0]


def test_short_rsa_is_refused(ak):
    keys, msgs = ak.parse_offered(RSA + " old\n", "pasted", NOW, keygen_for(2048))
    assert keys == []
    assert len(msgs) == 1 and "3072" in msgs[0]


def test_rsa_4096_is_accepted(ak):
    keys, msgs = ak.parse_offered(RSA + " new\n", "pasted", NOW, keygen_for(4096))
    assert msgs == [] and len(keys) == 1


def test_an_unknown_type_is_refused(ak):
    keys, msgs = ak.parse_offered("ssh-dss AAAAB3NzaC1kc3MAAACB c\n", "pasted", NOW, keygen_for())
    assert keys == [] and len(msgs) == 1


def test_an_unreadable_key_is_refused(ak):
    keys, msgs = ak.parse_offered(ED + " c\n", "pasted", NOW, lambda key: None)
    assert keys == [] and len(msgs) == 1


def test_non_ascii_is_stripped_from_the_comment(ak):
    keys, _ = ak.parse_offered(ED + " gwyn@caf\u00e9\n", "pasted", NOW, keygen_for())
    assert keys[0].comment == "gwyn@caf"
    assert keys[0].line().isascii()


def test_windows_line_endings_bom_and_trailing_space_are_accepted(ak):
    keys, msgs = ak.parse_offered("\ufeff" + ED + " c \r\n", "usb:me.pub", NOW, keygen_for())
    assert msgs == [] and len(keys) == 1
    assert keys[0].blob == ED.split()[1] and keys[0].comment == "c"


def test_blank_and_hash_lines_are_ignored(ak):
    keys, msgs = ak.parse_offered("\n# my keys\n   \n" + ED + "\n", "pasted", NOW, keygen_for())
    assert msgs == [] and len(keys) == 1 and keys[0].comment == ""


def test_the_record_round_trips(ak):
    keys, _ = ak.parse_offered(ED + " Gwyn Griffiths laptop\n" + ED2 + "\n", "github:g3zil", NOW, keygen_for())
    text = ak.render(keys)
    assert ak.parse_stored(text) == keys
    assert keys[0].comment == "Gwyn Griffiths laptop"


def test_merge_skips_a_blob_already_stored(ak):
    keys, _ = ak.parse_offered(ED + " a\n", "pasted", NOW, keygen_for())
    stored, added = ak.merge([], keys)
    assert added == keys
    again, _ = ak.parse_offered(ED + " other comment\n", "github:x", NOW, keygen_for())
    stored2, added2 = ak.merge(stored, again)
    assert added2 == [] and stored2 == stored


def test_remove_counts_from_one(ak):
    keys, _ = ak.parse_offered(ED + " a\n" + ED2 + " b\n", "pasted", NOW, keygen_for())
    left, gone = ak.remove(keys, 2)
    assert gone.comment == "b" and [k.comment for k in left] == ["a"]


def test_remove_out_of_range_raises(ak):
    keys, _ = ak.parse_offered(ED + " a\n", "pasted", NOW, keygen_for())
    for n in (0, 2, -1):
        with pytest.raises(ValueError):
            ak.remove(keys, n)


def test_ssh_keygen_reads_a_real_key(ak, tmp_path):
    import shutil, subprocess
    if not shutil.which("ssh-keygen"):
        pytest.skip("no ssh-keygen")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / "k")], check=True)
    t, b = (tmp_path / "k.pub").read_text().split()[:2]
    bits, fp = ak.ssh_keygen(ak.Key(t, b, "", ""))
    assert bits == 256 and fp.startswith("SHA256:")
    assert ak.ssh_keygen(ak.Key("ssh-ed25519", "AAAAnotakey", "", "")) is None


# -- Task 2: where keys come from ---------------------------------------------

import io
import json
import urllib.error


class FakeUrlopen:
    def __init__(self, body=b"", error=None):
        self.body, self.error, self.calls = body, error, []

    def __call__(self, url, timeout=None):
        self.calls.append((url, timeout))
        if self.error is not None:
            raise self.error
        return io.BytesIO(self.body)


def test_github_rejects_a_bad_user_name_without_fetching(ak):
    fake = FakeUrlopen(ED.encode())
    for bad in ("g3zil/../x", "", "a" * 40, "gwyn griffiths", "-x\u00e9"):
        with pytest.raises(ak.SourceError):
            ak.from_github(bad, urlopen=fake)
    assert fake.calls == []


def test_github_fetches_the_users_keys_url(ak):
    fake = FakeUrlopen((ED + "\n").encode())
    assert ak.from_github("g3zil", urlopen=fake) == ED + "\n"
    assert fake.calls == [("https://github.com/g3zil.keys", 15)]


def test_github_404_says_no_such_user(ak):
    err = urllib.error.HTTPError("https://github.com/nobody.keys", 404, "Not Found", {}, None)
    with pytest.raises(ak.SourceError, match="no GitHub user"):
        ak.from_github("nobody", urlopen=FakeUrlopen(error=err))


def test_github_offline_says_no_network(ak):
    with pytest.raises(ak.SourceError, match="could not reach GitHub"):
        ak.from_github("g3zil", urlopen=FakeUrlopen(error=urllib.error.URLError("dns")))


def test_github_user_with_no_keys_says_so(ak):
    with pytest.raises(ak.SourceError, match="no public keys"):
        ak.from_github("g3zil", urlopen=FakeUrlopen(b"\n"))


def test_a_missing_file_is_a_source_error(ak, tmp_path):
    with pytest.raises(ak.SourceError):
        ak.from_file(str(tmp_path / "nope.pub"))


def test_an_oversized_file_is_refused(ak, tmp_path):
    big = tmp_path / "big.pub"
    big.write_text("x" * (ak.MAX_KEYS_BYTES + 1))
    with pytest.raises(ak.SourceError, match="too large"):
        ak.from_file(str(big))


def test_a_file_is_read(ak, tmp_path):
    f = tmp_path / "me.pub"
    f.write_text(ED + " me\n")
    assert ak.from_file(str(f)) == ED + " me\n"


LSBLK_ONE = json.dumps({"blockdevices": [
    {"name": "nvme0n1", "path": "/dev/nvme0n1", "rm": False, "type": "disk", "fstype": None,
     "children": [{"name": "nvme0n1p3", "path": "/dev/nvme0n1p3", "rm": False, "type": "part", "fstype": "ext4"}]},
    {"name": "sda", "path": "/dev/sda", "rm": True, "type": "disk", "fstype": None,
     "children": [{"name": "sda1", "path": "/dev/sda1", "rm": True, "type": "part", "fstype": "vfat"}]},
]})


class FakeRun:
    """Plays lsblk, mount and umount.  `files` lands in the mount point when
    mount runs; `fail_read` makes the mount point unreadable after mounting."""
    def __init__(self, lsblk=LSBLK_ONE, files=None, fail_read=False):
        self.lsblk, self.files, self.fail_read, self.calls = lsblk, files or {}, fail_read, []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[0] == "lsblk":
            return subprocess.CompletedProcess(argv, 0, self.lsblk, "")
        if argv[0] == "mount":
            mp = Path(argv[-1])
            for name, text in self.files.items():
                (mp / name).write_text(text)
            if self.fail_read:
                mp.chmod(0)
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "umount":
            Path(argv[-1]).chmod(0o700)
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)


import subprocess


def test_usb_reads_pub_files_and_unmounts(ak, tmp_path):
    run = FakeRun(files={"gwyn.pub": ED + " gwyn\n", "notes.txt": "hello", "rob.pub": ED2 + "\n"})
    got = ak.from_usb(run=run, mkdtemp=lambda **kw: str(tmp_path / "mp") if (tmp_path / "mp").mkdir() is None else "")
    assert sorted(got) == [("gwyn.pub", ED + " gwyn\n"), ("rob.pub", ED2 + "\n")]
    mounts = [c for c in run.calls if c[0] == "mount"]
    assert mounts == [["mount", "-o", "ro,nosuid,nodev,noexec", "/dev/sda1", str(tmp_path / "mp")]]
    assert run.calls[-1] == ["umount", str(tmp_path / "mp")]


def test_usb_unmounts_even_when_reading_fails(ak, tmp_path):
    import os
    if os.geteuid() == 0:
        pytest.skip("root reads a mode-0 directory")
    run = FakeRun(files={"gwyn.pub": ED + "\n"}, fail_read=True)
    with pytest.raises(ak.SourceError):
        ak.from_usb(run=run, mkdtemp=lambda **kw: str(tmp_path / "mp") if (tmp_path / "mp").mkdir() is None else "")
    assert run.calls[-1] == ["umount", str(tmp_path / "mp")]


def test_usb_with_no_removable_partition_says_so(ak):
    lsblk = json.dumps({"blockdevices": [json.loads(LSBLK_ONE)["blockdevices"][0]]})
    run = FakeRun(lsblk=lsblk)
    with pytest.raises(ak.SourceError, match="no USB stick"):
        ak.from_usb(run=run)
    assert not [c for c in run.calls if c[0] == "mount"]


def test_usb_with_no_pub_file_says_so(ak, tmp_path):
    run = FakeRun(files={"notes.txt": "hello"})
    with pytest.raises(ak.SourceError, match=r"no \.pub file"):
        ak.from_usb(run=run, mkdtemp=lambda **kw: str(tmp_path / "mp") if (tmp_path / "mp").mkdir() is None else "")
    assert run.calls[-1][0] == "umount"
