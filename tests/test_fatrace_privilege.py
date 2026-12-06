"""fatrace privilege resolution: the capability copy by default, sudo only on opt-in.

Default mode spawns fatrace directly — no sudo anywhere — from the capability
copy at <package>/bin/fatrace, which carries the file capabilities a direct
spawn needs and therefore wins over PATH. The copy's privilege depends on it
being current: a size or date mismatch with /usr/sbin/fatrace (an apt
upgrade) prints the re-install procedure and exits before any spawn. Startup
also rejects a degraded run — fatrace alive with every watch denied traces
nothing. `--sudo` is opt-in, runs the user's own fatrace via `sudo -n`, and a
refusal prints the copy procedure, never a sudoers command. dimergio never
authenticates sudo itself.
"""

import os
import shutil
import subprocess
from typing import Any, cast
from unittest import mock

import pytest

from dimergio import collector
from dimergio.cli import build_parser
from dimergio.collector import Collector
from tests.conftest import make_collector as _collector

FATRACE = "/opt/bin/fatrace"


def _fake_proc(*, exit_code=None, stderr_lines=()):
    proc = mock.Mock()
    proc.stdout = iter(())
    proc.stderr = iter(stderr_lines)
    proc.poll = lambda: exit_code
    return proc


def _stub_live_path(monkeypatch, *, proc=None):
    """Record subprocess calls and keep run() off the real terminal."""
    run_calls = []
    popen_calls = []

    def fake_run(cmd, **kw):
        run_calls.append(list(cmd))
        return mock.Mock(returncode=0)

    def fake_popen(cmd, **kw):
        popen_calls.append(list(cmd))
        return proc if proc is not None else _fake_proc()

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(Collector, "_run_passive", mock.Mock())
    monkeypatch.setattr(shutil, "which", lambda name: FATRACE)
    return run_calls, popen_calls


def _make_copy(monkeypatch, tmp_path, *, stale=None):
    """Put a capability copy and a system fatrace under test control.

    Fresh by default: same size and same date, what `cp -p` produces.
    stale="size" drifts the system binary's size; stale="date" drifts the
    copy's modification date.
    """
    copy_path = tmp_path / "pkg" / "bin" / "fatrace"
    copy_path.parent.mkdir(parents=True)
    copy_path.write_bytes(b"fatrace-v2")
    system_path = tmp_path / "usr" / "sbin" / "fatrace"
    system_path.parent.mkdir(parents=True)
    system_path.write_bytes(b"fatrace-v2-longer" if stale == "size" else b"fatrace-v2")
    t = 1_700_000_000_000_000_000
    os.utime(system_path, ns=(t, t))
    os.utime(copy_path, ns=(t, t if stale != "date" else t + 60_000_000_000))
    monkeypatch.setattr(collector, "FATRACE_COPY", copy_path)
    monkeypatch.setattr(collector, "FATRACE_SYSTEM", system_path)
    return copy_path


def test_default_mode_spawns_the_copy_without_sudo(tmp_path, monkeypatch):
    copy = _make_copy(monkeypatch, tmp_path)
    _, popen_calls = _stub_live_path(monkeypatch)

    _collector(tmp_path).run()

    assert popen_calls[0][0] == str(copy)
    assert "sudo" not in popen_calls[0]


def test_default_mode_never_runs_sudo(tmp_path, monkeypatch):
    run_calls, popen_calls = _stub_live_path(monkeypatch)

    _collector(tmp_path).run()

    assert ["sudo", "-v"] not in run_calls
    assert ["sudo", "-v"] not in popen_calls
    assert not any(cmd and cmd[0] == "sudo" for cmd in run_calls + popen_calls)


def test_copy_wins_over_path(tmp_path, monkeypatch):
    copy = _make_copy(monkeypatch, tmp_path)

    cmd = _collector(tmp_path)._build_fatrace_cmd()

    assert cmd[0] == str(copy)
    assert cmd[1:3] == ["-f", "RW"]


@pytest.mark.parametrize("stale", ["size", "date"])
def test_stale_copy_exits_before_spawning(tmp_path, monkeypatch, capsys, stale):
    copy = _make_copy(monkeypatch, tmp_path, stale=stale)
    _, popen_calls = _stub_live_path(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        _collector(tmp_path).run()

    assert exc.value.code == 1
    assert popen_calls == []
    err = capsys.readouterr().err
    assert "out of date" in err
    assert f"cp --reflink=auto -p {collector.FATRACE_SYSTEM} {copy}" in err
    assert f"sudo setcap cap_sys_admin,cap_dac_read_search+ep {copy}" in err


def test_fresh_copy_spawns(tmp_path, monkeypatch):
    _make_copy(monkeypatch, tmp_path)
    _, popen_calls = _stub_live_path(monkeypatch)

    _collector(tmp_path).run()

    assert popen_calls, "fresh copy was not spawned"


def test_missing_system_binary_skips_the_staleness_check(tmp_path, monkeypatch):
    copy = _make_copy(monkeypatch, tmp_path)
    (tmp_path / "usr" / "sbin" / "fatrace").unlink()
    _, popen_calls = _stub_live_path(monkeypatch)

    _collector(tmp_path).run()

    assert popen_calls[0][0] == str(copy)


def test_sudo_mode_runs_the_granted_binary_not_the_copy(tmp_path, monkeypatch):
    copy = _make_copy(monkeypatch, tmp_path)
    _, popen_calls = _stub_live_path(monkeypatch)

    _collector(tmp_path, use_sudo=True).run()

    assert popen_calls[0][:2] == ["sudo", "-n"]
    assert popen_calls[0][2] == FATRACE
    assert str(copy) not in popen_calls[0]


def test_sudo_refusal_prints_the_copy_procedure(tmp_path, monkeypatch, capsys):
    _stub_live_path(
        monkeypatch,
        proc=_fake_proc(
            exit_code=1,
            stderr_lines=[b"sudo: a password is required\n"],
        ),
    )

    with pytest.raises(SystemExit) as exc:
        _collector(tmp_path, use_sudo=True).run()

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "fatrace exited during startup with exit code 1" in err
    assert "sudo: a password is required" in err
    assert "setcap cap_sys_admin,cap_dac_read_search+ep" in err
    assert "NOPASSWD" not in err
    assert "ALL=(root)" not in err


def test_fanotify_denial_prints_the_copy_procedure(tmp_path, monkeypatch, capsys):
    _stub_live_path(
        monkeypatch,
        proc=_fake_proc(
            exit_code=1,
            stderr_lines=[b"fanotify: Operation not permitted\n"],
        ),
    )

    with pytest.raises(SystemExit) as exc:
        _collector(tmp_path).run()

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "fanotify: Operation not permitted" in err
    assert "setcap cap_sys_admin,cap_dac_read_search+ep" in err
    assert "NOPASSWD" not in err


def test_alive_but_denied_watches_exit_before_tui(tmp_path, monkeypatch, capsys):
    """A fatrace alive with every watch denied traces nothing; the TUI must not start."""
    _stub_live_path(
        monkeypatch,
        proc=_fake_proc(
            stderr_lines=[b"fatrace: Failed to add watch for /: Operation not permitted\n"],
        ),
    )

    with pytest.raises(SystemExit) as exc:
        _collector(tmp_path).run()

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "missing privilege" in err
    assert "Operation not permitted" in err
    assert "setcap cap_sys_admin,cap_dac_read_search+ep" in err
    assert "NOPASSWD" not in err
    cast(Any, Collector._run_passive).assert_not_called()


def test_alive_with_benign_stderr_still_runs(tmp_path, monkeypatch):
    _stub_live_path(
        monkeypatch,
        proc=_fake_proc(stderr_lines=[b"fatrace: some benign warning\n"]),
    )

    _collector(tmp_path).run()

    cast(Any, Collector._run_passive).assert_called_once()


def test_unrelated_startup_death_prints_no_procedure(tmp_path, monkeypatch, capsys):
    _stub_live_path(
        monkeypatch,
        proc=_fake_proc(exit_code=1, stderr_lines=[b"fatrace: unknown option\n"]),
    )

    with pytest.raises(SystemExit):
        _collector(tmp_path).run()

    err = capsys.readouterr().err
    assert "fatrace: unknown option" in err
    assert "setcap" not in err
    assert "NOPASSWD" not in err


def test_build_fatrace_cmd_prints_nothing(tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(shutil, "which", lambda name: FATRACE)

    cmd = _collector(tmp_path, use_sudo=True)._build_fatrace_cmd()

    captured = capfd.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert cmd[:2] == ["sudo", "-n"]
    assert cmd[2] == FATRACE


def test_sudo_is_opt_in(capsys):
    parser = build_parser()

    assert parser.parse_args(["watch"]).sudo is False
    assert parser.parse_args(["watch", "--sudo"]).sudo is True
    with pytest.raises(SystemExit):
        parser.parse_args(["watch", "--no-sudo"])
    capsys.readouterr()


def test_fatrace_uses_double_timestamp_for_epoch_seconds(tmp_path):
    cmd = _collector(tmp_path)._build_fatrace_cmd()

    assert cmd.count("-t") == 2
    assert cmd[1:3] == ["-f", "RW"]
    assert "-u" in cmd


def test_fatrace_has_no_pid_filter(tmp_path):
    cmd = _collector(tmp_path)._build_fatrace_cmd()

    assert "-p" not in cmd


def test_fatrace_comes_from_path(tmp_path):
    with mock.patch("shutil.which", return_value="/home/me/bin/fatrace"):
        cmd = _collector(tmp_path)._build_fatrace_cmd()

    assert cmd[0] == "/home/me/bin/fatrace"


def test_fatrace_falls_back_to_the_distro_path(tmp_path):
    with mock.patch("shutil.which", return_value=None):
        cmd = _collector(tmp_path)._build_fatrace_cmd()

    assert cmd[0] == "/usr/sbin/fatrace"
