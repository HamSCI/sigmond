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
    with pytest.raises(ak.SourceError, match=r"no usable \.pub file"):
        ak.from_usb(run=run, mkdtemp=lambda **kw: str(tmp_path / "mp") if (tmp_path / "mp").mkdir() is None else "")
    assert run.calls[-1][0] == "umount"


# -- Task 3: the VM side, through the guest agent ----------------------------

import base64
import os
import shlex

DROPIN_REL = "etc/ssh/sshd_config.d/10-sigmond-operator.conf"
WIZARD_DROPIN = ("PasswordAuthentication yes\nPermitRootLogin no\nStrictModes no\n"
                 "AuthorizedKeysFile .ssh/authorized_keys /etc/ssh/authorized_keys.d/%u\n")


def vm_env(tmp_path, sshd_rc=0):
    """A fake VM root and a PATH whose sshd and systemctl log their calls."""
    root = tmp_path / "vmroot"
    root.mkdir(exist_ok=True)
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    log = tmp_path / "calls"
    p = bin_ / "systemctl"
    p.write_text(f'#!/bin/bash\necho "systemctl $*" >> "{log}"\nexit 0\n')
    p.chmod(0o755)
    p = bin_ / "sshd"
    p.write_text(
        "#!/bin/bash\n"
        f'echo "sshd $*" >> "{log}"\n'
        'if [ "$1" = -T ]; then\n'
        '  if [ -n "${FAKE_SSHD_T:-}" ]; then echo "$FAKE_SSHD_T"; exit 0; fi\n'
        f'  grep -i "^AuthorizedKeysFile" "{root}/etc/ssh/sshd_config.d/10-sigmond-operator.conf" | head -1 | sed "s/^AuthorizedKeysFile/authorizedkeysfile/"\n'
        '  exit 0\n'
        'fi\n'
        '[ -n "${FAKE_SSHD_ERR:-}" ] && echo "$FAKE_SSHD_ERR" >&2\n'
        f"exit {sshd_rc}\n")
    p.chmod(0o755)
    env = dict(os.environ, SIGMOND_KEYS_ROOT=str(root), PATH=f"{bin_}:{os.environ['PATH']}")
    return root, env, log


def vm_run(ak, env, *args):
    return subprocess.run(["bash", "-c", ak.VM_SCRIPT, "bash", *args], env=env,
                          capture_output=True, text=True, timeout=30)


def test_vm_script_put_get_round_trip(ak, tmp_path):
    root, env, _ = vm_env(tmp_path)
    body = ED + " gwyn added=github:g3zil,2026-12-23T18:02Z\n"
    r = vm_run(ak, env, "put", "sigmond", base64.b64encode(body.encode()).decode())
    assert r.returncode == 0, r.stderr
    f = root / "etc/ssh/operator_keys.d/sigmond"
    assert f.read_text() == body
    assert oct(f.stat().st_mode & 0o777) == "0o644"
    assert oct(f.parent.stat().st_mode & 0o777) == "0o755"
    assert not list(f.parent.glob("*.tmp"))
    g = vm_run(ak, env, "get", "sigmond")
    assert g.returncode == 0 and g.stdout == body
    assert vm_run(ak, env, "get", "hamsci").stdout == ""


def test_vm_script_refuses_an_account_it_does_not_serve(ak, tmp_path):
    _, env, _ = vm_env(tmp_path)
    assert vm_run(ak, env, "put", "root", "eA==").returncode != 0
    assert vm_run(ak, env, "put", "../x", "eA==").returncode != 0


def test_ensure_sshd_appends_the_path_once(ak, tmp_path):
    root, env, log = vm_env(tmp_path)
    d = root / DROPIN_REL
    d.parent.mkdir(parents=True)
    d.write_text(WIZARD_DROPIN)
    assert vm_run(ak, env, "ensure-sshd").returncode == 0
    assert vm_run(ak, env, "ensure-sshd").returncode == 0
    lines = [l for l in d.read_text().splitlines() if l.startswith("AuthorizedKeysFile")]
    assert lines == ["AuthorizedKeysFile .ssh/authorized_keys /etc/ssh/authorized_keys.d/%u /etc/ssh/operator_keys.d/%u"]
    calls = log.read_text().splitlines()
    assert calls.count("sshd -t") == 1
    assert [c for c in calls if c.startswith("systemctl reload")] == ["systemctl reload ssh"]


def test_ensure_sshd_adds_the_line_when_the_dropin_has_none(ak, tmp_path):
    root, env, _ = vm_env(tmp_path)
    d = root / DROPIN_REL
    d.parent.mkdir(parents=True)
    d.write_text("PasswordAuthentication yes\n")
    assert vm_run(ak, env, "ensure-sshd").returncode == 0
    assert ("AuthorizedKeysFile .ssh/authorized_keys /etc/ssh/authorized_keys.d/%u "
            "/etc/ssh/operator_keys.d/%u") in d.read_text().splitlines()


def test_ensure_sshd_restores_the_file_when_sshd_t_refuses(ak, tmp_path):
    root, env, log = vm_env(tmp_path, sshd_rc=1)
    d = root / DROPIN_REL
    d.parent.mkdir(parents=True)
    d.write_text(WIZARD_DROPIN)
    r = vm_run(ak, env, "ensure-sshd")
    assert r.returncode == 1 and "sshd -t refused" in r.stdout + r.stderr
    assert d.read_text() == WIZARD_DROPIN
    assert "systemctl" not in log.read_text()


def test_ensure_sshd_without_a_dropin_exits_2(ak, tmp_path):
    _, env, _ = vm_env(tmp_path)
    r = vm_run(ak, env, "ensure-sshd")
    assert r.returncode == 2 and "sigmond-setup --reconfigure" in r.stdout + r.stderr


class FakeQm:
    """Plays qm: records argv; answers a guest exec with the JSON Proxmox
    prints, after running the decoded request locally when `env` is set."""
    def __init__(self, env=None, dead=False, exitcode=None):
        self.env, self.dead, self.exitcode, self.calls = env, dead, exitcode, []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if self.dead:
            return subprocess.CompletedProcess(argv, 255, "", "QEMU guest agent is not running\n")
        rc, out = (self.exitcode or 0), ""
        if self.env is not None:
            i = argv.index("--")
            r = subprocess.run(argv[i + 1:], env=self.env, capture_output=True, text=True, timeout=30)
            rc, out = r.returncode, r.stdout
        return subprocess.CompletedProcess(argv, 0, json.dumps({"exitcode": rc, "exited": 1, "out-data": out}), "")


def test_every_vm_call_request_is_ascii(ak):
    fake = FakeQm()
    body = ak.render(ak.parse_offered(ED + " gwyn@caf\u00e9\n", "pasted", NOW, keygen_for())[0])
    ak.vm_call("100", "put", "sigmond", base64.b64encode(body.encode()).decode(), run=fake)
    ak.vm_call("100", "ensure-sshd", run=fake)
    for argv in fake.calls:
        assert argv[:4] == ["qm", "guest", "exec", "100"]
        assert all(a.isascii() for a in argv), argv


def test_vm_call_runs_the_operation_in_the_guest(ak, tmp_path):
    root, env, _ = vm_env(tmp_path)
    body = ED + " x\n"
    fake = FakeQm(env=env)
    rc, _ = ak.vm_call("100", "put", "hamsci", base64.b64encode(body.encode()).decode(), run=fake)
    assert rc == 0
    assert ak.vm_call("100", "get", "hamsci", run=fake) == (0, body)


def test_a_dead_agent_raises_vm_error(ak):
    with pytest.raises(ak.VMError, match="guest agent"):
        ak.vm_call("100", "get", "sigmond", run=FakeQm(dead=True))


def test_resolve_vmid_order(ak, tmp_path):
    unit = tmp_path / "sigmond-import.service"
    unit.write_text("[Service]\nEnvironment=SIGMOND_VMID=104\n")

    def qm_list(n):
        rows = "".join(f"      {100 + i} vm{i}  running 4096 32.00 1{i}\n" for i in range(n))
        return lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "      VMID NAME STATUS MEM BOOTDISK PID\n" + rows, "")

    assert ak.resolve_vmid(env={"SIGMOND_VMID": "107"}, unit=str(unit), run=qm_list(1)) == "107"
    assert ak.resolve_vmid(env={}, unit=str(unit), run=qm_list(1)) == "104"
    missing = str(tmp_path / "none.service")
    assert ak.resolve_vmid(env={}, unit=missing, run=qm_list(1)) == "100"
    one = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "      VMID NAME\n       121 sig running\n", "")
    assert ak.resolve_vmid(env={}, unit=missing, run=one) == "121"
    assert ak.resolve_vmid(env={}, unit=missing, run=qm_list(2)) == "100"


def test_the_wizard_dropin_lists_operator_keys():
    line = next(l for l in WIZARD_TEXT.splitlines() if "10-sigmond-operator.conf" in l and "printf" in l)
    assert "/etc/ssh/authorized_keys.d/%%u /etc/ssh/operator_keys.d/%%u" in line


# -- Task 4: the command ----------------------------------------------------------

def real_key(tmp_path, name):
    p = tmp_path / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(p)], check=True)
    return (tmp_path / (name + ".pub")).read_text().strip()


class Station:
    """A fake host: `run` sends qm to a FakeQm that runs VM_SCRIPT in a fake
    VM root, and everything else (ssh-keygen) to the real thing."""
    def __init__(self, tmp_path, ak):
        root, env, _ = vm_env(tmp_path)
        d = root / DROPIN_REL
        d.parent.mkdir(parents=True)
        d.write_text(WIZARD_DROPIN)
        self.root, self.qm, self.log = root, FakeQm(env=env), tmp_path / "add-key.log"
        self.calls = []

    def run(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[0] == "qm":
            return self.qm(argv, **kw)
        return subprocess.run(argv, **kw)

    def keys(self, account):
        f = self.root / "etc/ssh/operator_keys.d" / account
        return f.read_text() if f.exists() else ""


def call(ak, st, argv, *, stdin="", answer="y", urlopen=None, euid=0, env=None):
    out = io.StringIO()
    rc = ak.main(argv, stdin=io.StringIO(stdin), out=out, run=st.run, urlopen=urlopen or FakeUrlopen(),
                 now=NOW, euid=lambda: euid, log_path=str(st.log),
                 env=env if env is not None else {"SIGMOND_VMID": "100", "SUDO_USER": "mjh"},
                 ask=lambda prompt: answer)
    return rc, out.getvalue()


def test_non_root_is_refused_before_any_fetch(ak, tmp_path):
    st, fake = Station(tmp_path, ak), FakeUrlopen(b"x")
    rc, out = call(ak, st, ["github", "g3zil"], urlopen=fake, euid=1000)
    assert rc == 1 and "root" in out
    assert fake.calls == [] and st.calls == []


def test_github_add_writes_both_accounts_and_logs(ak, tmp_path):
    st = Station(tmp_path, ak)
    k = real_key(tmp_path, "gwyn")
    rc, out = call(ak, st, ["github", "g3zil", "--yes"], urlopen=FakeUrlopen((k + "\n").encode()))
    assert rc == 0, out
    for acct in ("sigmond", "hamsci"):
        assert st.keys(acct) == k + " added=github:g3zil,2026-12-23T18:02Z\n"
    assert "Added 1 key" in out and "SHA256:" in out
    log = st.log.read_text()
    assert log.startswith("2026-12-23T18:02Z add github:g3zil SHA256:") and log.rstrip().endswith("by=mjh")
    assert "/etc/ssh/operator_keys.d/%u" in (st.root / DROPIN_REL).read_text()


def test_answering_no_writes_nothing_and_exits_3(ak, tmp_path):
    st = Station(tmp_path, ak)
    k = real_key(tmp_path, "gwyn")
    rc, out = call(ak, st, ["github", "g3zil"], urlopen=FakeUrlopen(k.encode()), answer="n")
    assert rc == 3
    assert st.keys("sigmond") == "" and not st.log.exists()
    # reading the VM's current keys is allowed; no write or sshd change is
    assert not [c for c in st.calls if c[0] == "qm" and any(
        op in base64.b64decode(c[-1]).decode().splitlines()[0] for op in ("put", "ensure-sshd"))]


def test_a_key_already_present_exits_4(ak, tmp_path):
    st = Station(tmp_path, ak)
    k = real_key(tmp_path, "gwyn")
    assert call(ak, st, ["github", "g3zil", "--yes"], urlopen=FakeUrlopen(k.encode()))[0] == 0
    rc, out = call(ak, st, ["paste", "--yes"], stdin=k + "\n")
    assert rc == 4 and "already" in out


def test_a_failed_put_for_hamsci_names_the_split_and_exits_1(ak, tmp_path):
    st = Station(tmp_path, ak)
    blocker = st.root / "etc/ssh/operator_keys.d/hamsci.tmp"
    blocker.mkdir(parents=True)
    (blocker / "x").write_text("x")
    k = real_key(tmp_path, "gwyn")
    rc, out = call(ak, st, ["paste", "--yes"], stdin=k + "\n")
    assert rc == 1
    assert "sigmond" in out and "hamsci" in out and "not" in out.lower()
    assert st.keys("sigmond") != "" and st.keys("hamsci") == ""


def test_a_dead_agent_fails_cleanly(ak, tmp_path):
    st = Station(tmp_path, ak)
    st.qm.dead = True
    rc, out = call(ak, st, ["paste", "--yes"], stdin=real_key(tmp_path, "gwyn") + "\n")
    assert rc == 1 and "guest agent" in out and not st.log.exists()


def test_list_numbers_the_keys(ak, tmp_path):
    st = Station(tmp_path, ak)
    k1, k2 = real_key(tmp_path, "gwyn"), real_key(tmp_path, "rob")
    call(ak, st, ["paste", "--yes"], stdin=k1 + "\n" + k2 + "\n")
    rc, out = call(ak, st, ["--list"])
    assert rc == 0
    lines = [l for l in out.splitlines() if l.strip()[:1].isdigit()]
    assert len(lines) == 2 and lines[0].lstrip().startswith("1") and "gwyn" in lines[0] and "rob" in lines[1]
    assert "SHA256:" in lines[0] and "pasted" in lines[0]


def test_list_with_no_keys_says_so(ak, tmp_path):
    rc, out = call(ak, Station(tmp_path, ak), ["--list"])
    assert rc == 0 and "No keys" in out


def test_remove_takes_the_key_from_both_accounts(ak, tmp_path):
    st = Station(tmp_path, ak)
    k1, k2 = real_key(tmp_path, "gwyn"), real_key(tmp_path, "rob")
    call(ak, st, ["paste", "--yes"], stdin=k1 + "\n" + k2 + "\n")
    rc, out = call(ak, st, ["--remove", "1"])
    assert rc == 0, out
    for acct in ("sigmond", "hamsci"):
        assert "gwyn" not in st.keys(acct) and "rob" in st.keys(acct)
    assert " remove pasted SHA256:" in st.log.read_text()


def test_remove_a_number_not_in_the_list_exits_1(ak, tmp_path):
    st = Station(tmp_path, ak)
    call(ak, st, ["paste", "--yes"], stdin=real_key(tmp_path, "gwyn") + "\n")
    assert call(ak, st, ["--remove", "5"])[0] == 1


def test_paste_reads_stdin_and_reports_refusals(ak, tmp_path):
    st = Station(tmp_path, ak)
    k = real_key(tmp_path, "gwyn")
    rc, out = call(ak, st, ["paste", "--yes"], stdin='command="x" ' + k + "\n" + k + "\n")
    assert rc == 0 and "options" in out
    assert st.keys("sigmond").count("\n") == 1


def test_nothing_acceptable_exits_1(ak, tmp_path):
    st = Station(tmp_path, ak)
    rc, out = call(ak, st, ["paste", "--yes"], stdin="ssh-dss AAAA x\n")
    assert rc == 1 and not [c for c in st.calls if c[0] == "qm"]


def test_usage_errors_exit_2(ak, tmp_path):
    st = Station(tmp_path, ak)
    for argv in ([], ["github"], ["--remove"], ["--remove", "x"], ["fly"], ["file"]):
        assert call(ak, st, argv)[0] == 2, argv


# -- final review fixes -------------------------------------------------------------

def test_ensure_sshd_refuses_when_another_setting_overrides(ak, tmp_path):
    root, env, log = vm_env(tmp_path)
    d = root / DROPIN_REL
    d.parent.mkdir(parents=True)
    d.write_text(WIZARD_DROPIN)
    env = dict(env, FAKE_SSHD_T="authorizedkeysfile .ssh/authorized_keys")
    r = vm_run(ak, env, "ensure-sshd")
    assert r.returncode == 1 and "overrides" in r.stdout
    assert d.read_text() == WIZARD_DROPIN
    assert "systemctl" not in log.read_text()


def test_ensure_sshd_already_listed_but_overridden_still_refuses(ak, tmp_path):
    root, env, _ = vm_env(tmp_path)
    d = root / DROPIN_REL
    d.parent.mkdir(parents=True)
    d.write_text(WIZARD_DROPIN.replace("%u\n", "%u /etc/ssh/operator_keys.d/%u\n"))
    env = dict(env, FAKE_SSHD_T="authorizedkeysfile .ssh/authorized_keys")
    assert vm_run(ak, env, "ensure-sshd").returncode == 1


def test_ensure_sshd_shows_why_sshd_t_refused(ak, tmp_path):
    root, env, _ = vm_env(tmp_path, sshd_rc=1)
    d = root / DROPIN_REL
    d.parent.mkdir(parents=True)
    d.write_text(WIZARD_DROPIN)
    r = vm_run(ak, dict(env, FAKE_SSHD_ERR="line 3: Bad configuration option"), "ensure-sshd")
    assert r.returncode == 1 and "Bad configuration option" in r.stdout


class DyingQm(FakeQm):
    """Answers until the first put has succeeded, then plays a dead agent."""
    def __call__(self, argv, **kw):
        op = base64.b64decode(argv[-1]).decode().splitlines()[0] if argv[0] == "qm" else ""
        r = super().__call__(argv, **kw)
        if op.startswith("set -- put"):
            self.dead = True
        return r


def put_blocker(st, account="hamsci"):
    b = st.root / "etc/ssh/operator_keys.d" / (account + ".tmp")
    b.mkdir(parents=True)
    (b / "x").write_text("x")
    return b


def test_rerun_after_a_split_add_completes_the_other_account(ak, tmp_path):
    import shutil as sh
    st = Station(tmp_path, ak)
    b = put_blocker(st)
    k = real_key(tmp_path, "gwyn")
    assert call(ak, st, ["paste", "--yes"], stdin=k + "\n")[0] == 1
    sh.rmtree(b)
    rc, out = call(ak, st, ["paste", "--yes"], stdin=k + "\n")
    assert rc == 0, out
    assert st.keys("hamsci") == st.keys("sigmond") != ""


def test_a_put_failure_prints_the_vms_reason(ak, tmp_path):
    st = Station(tmp_path, ak)
    put_blocker(st)
    rc, out = call(ak, st, ["paste", "--yes"], stdin=real_key(tmp_path, "gwyn") + "\n")
    assert rc == 1 and "cannot write" in out


def test_a_split_add_logs_the_account_that_got_it(ak, tmp_path):
    st = Station(tmp_path, ak)
    put_blocker(st)
    call(ak, st, ["paste", "--yes"], stdin=real_key(tmp_path, "gwyn") + "\n")
    lines = st.log.read_text().splitlines()
    assert len(lines) == 1 and " account=sigmond " in lines[0]


def test_an_agent_dying_after_the_first_write_names_the_split(ak, tmp_path):
    st = Station(tmp_path, ak)
    st.qm = DyingQm(env=st.qm.env)
    rc, out = call(ak, st, ["paste", "--yes"], stdin=real_key(tmp_path, "gwyn") + "\n")
    assert rc == 1
    assert "reached sigmond" in out and "NOT hamsci" in out


def test_list_marks_a_key_one_account_lacks(ak, tmp_path):
    st = Station(tmp_path, ak)
    k = real_key(tmp_path, "gwyn")
    d = st.root / "etc/ssh/operator_keys.d"
    d.mkdir(parents=True)
    (d / "hamsci").write_text(k + " added=pasted,2026-12-23T18:02Z\n")
    rc, out = call(ak, st, ["--list"])
    line = next(l for l in out.splitlines() if l.strip().startswith("1"))
    assert "gwyn" in line and "hamsci only" in line


def test_remove_reaches_a_key_only_one_account_holds(ak, tmp_path):
    st = Station(tmp_path, ak)
    k = real_key(tmp_path, "gwyn")
    d = st.root / "etc/ssh/operator_keys.d"
    d.mkdir(parents=True)
    (d / "hamsci").write_text(k + " added=pasted,2026-12-23T18:02Z\n")
    rc, out = call(ak, st, ["--remove", "1"])
    assert rc == 0, out
    assert st.keys("hamsci") == ""


def test_usb_skips_a_symlinked_pub(ak, tmp_path):
    secret = tmp_path / "host_authorized_keys"
    secret.write_text(ED + " host-root\n")
    mp = tmp_path / "mp"

    class LinkRun(FakeRun):
        def __call__(self, argv, **kw):
            r = super().__call__(argv, **kw)
            if argv[0] == "mount":
                (mp / "x.pub").symlink_to(secret)
            return r
    run = LinkRun(files={"me.pub": ED2 + " me\n"})
    got = ak.from_usb(run=run, mkdtemp=lambda **kw: str(mp) if mp.mkdir() is None else "")
    assert got == [("me.pub", ED2 + " me\n")]


# -- the deferred minors ---------------------------------------------------------------

def usb_mp(tmp_path):
    mp = tmp_path / "mp"
    return lambda **kw: str(mp) if mp.mkdir() is None else ""


def test_usb_skips_a_bad_pub_and_says_why(ak, tmp_path):
    class BadRun(FakeRun):
        def __call__(self, argv, **kw):
            r = super().__call__(argv, **kw)
            if argv[0] == "mount":
                (Path(argv[-1]) / "notepad.pub").write_bytes("\ufeffssh-ed25519 AAAA".encode("utf-16"))
            return r
    notes = []
    got = ak.from_usb(run=BadRun(files={"me.pub": ED + " me\n"}), mkdtemp=usb_mp(tmp_path), notes=notes)
    assert got == [("me.pub", ED + " me\n")]
    assert len(notes) == 1 and "notepad.pub" in notes[0] and "UTF-8" in notes[0]


def test_a_utf16_file_gets_a_hint(ak, tmp_path):
    f = tmp_path / "k.pub"
    f.write_bytes((ED + "\n").encode("utf-16"))
    with pytest.raises(ak.SourceError, match="UTF-8"):
        ak.from_file(str(f))


def test_putty_ssh2_format_gets_a_hint(ak):
    text = ("---- BEGIN SSH2 PUBLIC KEY ----\nComment: \"rsa-key\"\nAAAAB3NzaC1yc2EAAAAB\nJQAAAQEA\n"
            "---- END SSH2 PUBLIC KEY ----\n")
    keys, msgs = ak.parse_offered(text, "usb:putty.pub", NOW, keygen_for())
    assert keys == [] and len(msgs) == 1 and "OpenSSH" in msgs[0]


def test_usb_finds_a_disk_that_reports_rm_0_but_hotplug(ak, tmp_path):
    lsblk = json.dumps({"blockdevices": [
        {"name": "sdb", "path": "/dev/sdb", "rm": False, "hotplug": True, "tran": "usb", "type": "disk",
         "fstype": None, "mountpoint": None,
         "children": [{"name": "sdb1", "path": "/dev/sdb1", "rm": False, "hotplug": True, "tran": None,
                       "type": "part", "fstype": "exfat", "mountpoint": None}]}]})
    run = FakeRun(lsblk=lsblk, files={"me.pub": ED + "\n"})
    assert ak.from_usb(run=run, mkdtemp=usb_mp(tmp_path)) == [("me.pub", ED + "\n")]
    assert [c for c in run.calls if c[0] == "mount"][0][-2] == "/dev/sdb1"


def test_usb_never_touches_a_mounted_partition(ak):
    lsblk = json.dumps({"blockdevices": [
        {"name": "sda", "path": "/dev/sda", "rm": False, "hotplug": True, "tran": "usb", "type": "disk",
         "fstype": None, "mountpoint": None,
         "children": [{"name": "sda2", "path": "/dev/sda2", "rm": False, "hotplug": True, "tran": None,
                       "type": "part", "fstype": "ext4", "mountpoint": "/"}]}]})
    run = FakeRun(lsblk=lsblk)
    with pytest.raises(ak.SourceError, match="no USB stick"):
        ak.from_usb(run=run)
    assert not [c for c in run.calls if c[0] in ("mount", "umount")]


def test_a_failed_unmount_is_reported(ak, tmp_path):
    class StuckRun(FakeRun):
        def __call__(self, argv, **kw):
            if argv[0] == "umount":
                self.calls.append(list(argv))
                return subprocess.CompletedProcess(argv, 32, "", "target is busy\n")
            return super().__call__(argv, **kw)
    notes = []
    ak.from_usb(run=StuckRun(files={"me.pub": ED + "\n"}), mkdtemp=usb_mp(tmp_path), notes=notes)
    assert any("still mounted" in n for n in notes)


def test_github_refuses_an_oversized_answer(ak):
    with pytest.raises(ak.SourceError, match="too large"):
        ak.from_github("g3zil", urlopen=FakeUrlopen(b"x" * (ak.MAX_KEYS_BYTES + 1)))


def test_paste_with_no_terminal_says_add_yes(ak, tmp_path):
    st = Station(tmp_path, ak)
    out = io.StringIO()
    rc = ak.main(["paste"], stdin=io.StringIO(real_key(tmp_path, "gwyn") + "\n"), out=out, run=st.run,
                 urlopen=FakeUrlopen(), now=NOW, euid=lambda: 0, log_path=str(st.log),
                 env={"SIGMOND_VMID": "100"}, ask=lambda prompt: None)
    assert rc == 3 and "--yes" in out.getvalue()
    assert st.keys("sigmond") == ""


def test_the_command_names_the_vm_it_chose(ak, tmp_path):
    rc, out = call(ak, Station(tmp_path, ak), ["--list"], env={"SIGMOND_VMID": "107"})
    assert "VM 107" in out


def test_a_failed_ssh_reload_is_not_reported_as_success(ak, tmp_path):
    st = Station(tmp_path, ak)
    sc = Path(st.qm.env["PATH"].split(":")[0]) / "systemctl"
    sc.write_text("#!/bin/bash\nexit 1\n")
    rc, out = call(ak, st, ["paste", "--yes"], stdin=real_key(tmp_path, "gwyn") + "\n")
    assert rc == 1 and "did not reload" in out
    assert st.keys("sigmond") != ""     # stored; they work once ssh reloads


def test_a_key_list_too_large_for_one_request_is_refused(ak, tmp_path):
    st = Station(tmp_path, ak)
    d = st.root / "etc/ssh/operator_keys.d"
    d.mkdir(parents=True)
    big = "".join(f"{ED[:-4]}{i:04d} filler-comment-{'x' * 40} added=pasted,2026-12-23T18:02Z\n" for i in range(400))
    for acct in ("sigmond", "hamsci"):
        (d / acct).write_text(big)
    rc, out = call(ak, st, ["paste", "--yes"], stdin=real_key(tmp_path, "gwyn") + "\n")
    assert rc == 1 and "remove some keys" in out
    assert (d / "sigmond").read_text() == big


def test_usb_notes_reach_the_operator(ak, tmp_path, monkeypatch):
    st = Station(tmp_path, ak)
    k = real_key(tmp_path, "gwyn")

    def fake_from_usb(run=None, mkdtemp=None, notes=None):
        notes.append("usb:notepad.pub: skipped, saved as UTF-16")
        return [("gwyn.pub", k + "\n")]
    monkeypatch.setattr(ak, "from_usb", fake_from_usb)
    rc, out = call(ak, st, ["usb", "--yes"])
    assert rc == 0 and "notepad.pub: skipped" in out
