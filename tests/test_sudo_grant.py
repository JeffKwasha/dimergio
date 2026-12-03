"""dimergio never authenticates sudo; a refusal prints the grant command.

An interactive sudo prompt raced the 1 s liveness grace: it could never be
answered once the TUI owned the tty. The model is now: spawn fatrace with
`sudo -n` (the spawn IS the permission check), never run `sudo -v`, never
prompt, never write /etc/sudoers.d. When sudo refuses, dimergio exits
non-zero and prints the one-time grant command for the user to run in their
own terminal.
"""

import getpass
import os
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from dimergio.collector import Collector
from dimergio.model import Branch, Pool

FATRACE = "/opt/bin/fatrace"


def _collector(tmp_path: Path, **kw) -> Collector:
    pool = Pool(
        mount=tmp_path / "pool",
        name="TEST",
        branches=[Branch(path=tmp_path / "a", device="dm-0", rotational=True)],
    )
    kw.setdefault("no_interactive", True)
    return Collector(pool=pool, data_path=tmp_path / "pool", **kw)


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


def test_live_path_never_runs_sudo_v(tmp_path, monkeypatch):
    run_calls, popen_calls = _stub_live_path(monkeypatch)

    _collector(tmp_path, use_sudo=True).run()

    assert ["sudo", "-v"] not in run_calls
    assert popen_calls[0][:2] == ["sudo", "-n"]


def test_sudo_refusal_prints_grant_command(tmp_path, monkeypatch, capsys):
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
    assert f"ALL=(root) NOPASSWD: {FATRACE}" in err
    assert "Run this once in your own terminal" in err


def test_fanotify_failure_prints_no_grant_command(tmp_path, monkeypatch, capfd):
    _stub_live_path(
        monkeypatch,
        proc=_fake_proc(
            exit_code=1,
            stderr_lines=[b"fanotify: Operation not permitted\n"],
        ),
    )

    with pytest.raises(SystemExit) as exc:
        _collector(tmp_path, use_sudo=True).run()

    assert exc.value.code == 1
    captured = capfd.readouterr()
    assert "fatrace exited during startup with exit code 1" in captured.err
    assert "fanotify: Operation not permitted" in captured.err
    assert "NOPASSWD" not in captured.err + captured.out


def test_build_fatrace_cmd_prints_nothing(tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(shutil, "which", lambda name: FATRACE)

    cmd = _collector(tmp_path, use_sudo=True)._build_fatrace_cmd()

    captured = capfd.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert cmd[:2] == ["sudo", "-n"]
    assert cmd[2] == FATRACE


def test_grant_command_names_the_invoking_user(tmp_path, monkeypatch, capsys):
    _stub_live_path(
        monkeypatch,
        proc=_fake_proc(
            exit_code=1,
            stderr_lines=[b"sudo: sorry, user x is not allowed to run fatrace\n"],
        ),
    )

    with pytest.raises(SystemExit):
        _collector(tmp_path, use_sudo=True).run()

    err = capsys.readouterr().err
    assert f"echo '{getpass.getuser()} ALL=(root) NOPASSWD: {FATRACE}'" in err
