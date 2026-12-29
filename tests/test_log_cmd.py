"""Tests for sigmond.log_cmd."""

import os
from pathlib import Path
from unittest import mock

import pytest

from sigmond.log_cmd import (
    client_env_key,
    flatten_log_paths,
    get_inventory_log_paths,
    set_log_level,
    _upsert_env_line,
    send_sighup,
)


class TestClientEnvKey:
    def test_simple(self):
        assert client_env_key('psk-recorder') == 'PSK_RECORDER_LOG_LEVEL'

    def test_hf_timestd(self):
        assert client_env_key('hf-timestd') == 'HF_TIMESTD_LOG_LEVEL'

    def test_wsprdaemon_client(self):
        assert client_env_key('wsprdaemon-client') == 'WSPRDAEMON_CLIENT_LOG_LEVEL'

    def test_wspr_recorder(self):
        assert client_env_key('wspr-recorder') == 'WSPR_RECORDER_LOG_LEVEL'


class TestFlattenLogPaths:
    def test_simple_dict(self):
        paths = flatten_log_paths({
            'process': '/var/log/foo/foo.log',
            'spots': '/var/log/foo/spots.log',
        })
        assert sorted(paths) == ['/var/log/foo/foo.log', '/var/log/foo/spots.log']

    def test_nested_dict(self):
        paths = flatten_log_paths({
            'process': '/var/log/psk/main.log',
            'spots': {
                'ft8': '/var/log/psk/ft8.log',
                'ft4': '/var/log/psk/ft4.log',
            },
        })
        assert sorted(paths) == [
            '/var/log/psk/ft4.log',
            '/var/log/psk/ft8.log',
            '/var/log/psk/main.log',
        ]

    def test_bare_string(self):
        paths = flatten_log_paths('/var/log/x.log')
        assert paths == ['/var/log/x.log']

    def test_empty(self):
        assert flatten_log_paths({}) == []


class TestUpsertEnvLine:
    def test_creates_new_file(self, tmp_path):
        env = tmp_path / 'coordination.env'
        _upsert_env_line(env, 'FOO', 'bar')
        assert env.read_text() == 'FOO=bar\n'

    def test_updates_existing_key(self, tmp_path):
        env = tmp_path / 'coordination.env'
        env.write_text('# header\nFOO=old\nBAR=baz\n')
        _upsert_env_line(env, 'FOO', 'new')
        lines = env.read_text().splitlines()
        assert '# header' in lines
        assert 'FOO=new' in lines
        assert 'BAR=baz' in lines

    def test_appends_new_key(self, tmp_path):
        env = tmp_path / 'coordination.env'
        env.write_text('# header\nEXISTING=yes\n')
        _upsert_env_line(env, 'NEW_KEY', 'val')
        text = env.read_text()
        assert 'EXISTING=yes' in text
        assert 'NEW_KEY=val' in text

    def test_creates_parent_dirs(self, tmp_path):
        env = tmp_path / 'sub' / 'dir' / 'coordination.env'
        _upsert_env_line(env, 'X', 'Y')
        assert env.read_text() == 'X=Y\n'


class TestSetLogLevel:
    def test_client_specific(self, tmp_path):
        env = tmp_path / 'coordination.env'
        key = set_log_level('psk-recorder', 'debug', env_path=env)
        assert key == 'PSK_RECORDER_LOG_LEVEL'
        assert 'PSK_RECORDER_LOG_LEVEL=DEBUG' in env.read_text()

    def test_generic_fallback(self, tmp_path):
        env = tmp_path / 'coordination.env'
        key = set_log_level(None, 'WARNING', env_path=env)
        assert key == 'CLIENT_LOG_LEVEL'
        assert 'CLIENT_LOG_LEVEL=WARNING' in env.read_text()

    def test_invalid_level_raises(self, tmp_path):
        env = tmp_path / 'coordination.env'
        with pytest.raises(ValueError, match='invalid log level'):
            set_log_level('foo', 'VERBOSE', env_path=env)

    def test_update_preserves_other_keys(self, tmp_path):
        env = tmp_path / 'coordination.env'
        env.write_text('STATION_CALL=AC0G\nPSK_RECORDER_LOG_LEVEL=INFO\n')
        set_log_level('psk-recorder', 'debug', env_path=env)
        text = env.read_text()
        assert 'STATION_CALL=AC0G' in text
        assert 'PSK_RECORDER_LOG_LEVEL=DEBUG' in text
        assert 'INFO' not in text


class TestGetInventoryLogPaths:
    def test_missing_binary_returns_none(self, monkeypatch):
        monkeypatch.setattr('sigmond.log_cmd.shutil.which', lambda n: None)
        assert get_inventory_log_paths('nonexistent') is None

    def test_parses_log_paths(self, monkeypatch):
        import sigmond.log_cmd as mod
        monkeypatch.setattr(mod.shutil, 'which', lambda n: '/usr/bin/fake')
        fake_result = mock.Mock(
            returncode=0,
            stdout='{"log_paths": {"process": "/var/log/x.log"}}',
        )
        monkeypatch.setattr(mod.subprocess, 'run', lambda *a, **kw: fake_result)
        result = get_inventory_log_paths('fake')
        assert result == {'process': '/var/log/x.log'}

    def test_no_log_paths_returns_none(self, monkeypatch):
        import sigmond.log_cmd as mod
        monkeypatch.setattr(mod.shutil, 'which', lambda n: '/usr/bin/fake')
        fake_result = mock.Mock(returncode=0, stdout='{"client": "fake"}')
        monkeypatch.setattr(mod.subprocess, 'run', lambda *a, **kw: fake_result)
        assert get_inventory_log_paths('fake') is None


def _status(tmp_path, pid, mask):
    d = tmp_path / str(pid)
    d.mkdir()
    (d / 'status').write_text(f'Name:\tx\nSigIgn:\tffffffffffffffff\nSigCgt:\t{mask}\n')


class TestCatchesSighup:
    def test_the_lowest_bit_decides(self, tmp_path):
        from sigmond.log_cmd import catches_sighup
        _status(tmp_path, 10, '0000000000004003')   # HUP, INT, TERM
        _status(tmp_path, 11, '0000000000004002')   # INT, TERM: HUP kills it
        assert catches_sighup(10, tmp_path) is True
        assert catches_sighup(11, tmp_path) is False

    def test_unreadable_counts_as_no(self, tmp_path):
        from sigmond.log_cmd import catches_sighup
        assert catches_sighup(12, tmp_path) is False
        _status(tmp_path, 13, 'junk')
        assert catches_sighup(13, tmp_path) is False


class TestSendSighup:
    """units: name -> (MainPID, catches SIGHUP, exit code of the kill)"""

    def _run(self, monkeypatch, units):
        import sigmond.log_cmd as mod
        kills = []

        def fake_run(cmd, **kw):
            pid, _, rc = units[cmd[-1]]
            if cmd[1] == 'show':
                return mock.Mock(returncode=0, stdout=f'{pid}\n')
            kills.append(cmd)
            return mock.Mock(returncode=rc)

        monkeypatch.setattr(mod.subprocess, 'run', fake_run)
        monkeypatch.setattr(mod, 'catches_sighup',
                            lambda pid: {p: c for p, c, _ in units.values()}[pid])
        return send_sighup(list(units)), kills

    def test_only_the_main_process_is_signalled(self, monkeypatch):
        failed, kills = self._run(monkeypatch, {'foo.service': (10, True, 0)})
        assert failed == []
        assert kills == [['systemctl', 'kill', '--kill-who=main',
                          '--signal=HUP', 'foo.service']]

    def test_a_service_without_a_handler_is_left_alone(self, monkeypatch):
        failed, kills = self._run(monkeypatch, {
            'timestd-fusion.service': (11, False, 0),
            'foo.service': (10, True, 0)})
        assert failed == []
        assert [k[-1] for k in kills] == ['foo.service']

    def test_a_stopped_service_is_left_alone(self, monkeypatch):
        failed, kills = self._run(monkeypatch, {'off.service': (0, True, 0)})
        assert failed == [] and kills == []

    def test_partial_failure(self, monkeypatch):
        failed, _ = self._run(monkeypatch, {
            'good.service': (10, True, 0), 'bad.service': (12, True, 1)})
        assert failed == ['bad.service']

    def test_a_real_process_without_a_handler_survives(self, monkeypatch):
        """No fake /proc: a Python child with the default SIGHUP action."""
        import subprocess as sp
        import sys
        from sigmond.log_cmd import catches_sighup
        wait = 'import signal,sys;{}print("up",flush=True);sys.stdin.read()'
        for setup, want in (('', False),
                            ('signal.signal(signal.SIGHUP,lambda *a:None);', True)):
            p = sp.Popen([sys.executable, '-c', wait.format(setup)],
                         stdin=sp.PIPE, stdout=sp.PIPE, text=True)
            try:
                assert p.stdout.readline() == 'up\n'
                assert catches_sighup(p.pid) is want
            finally:
                p.communicate('')
