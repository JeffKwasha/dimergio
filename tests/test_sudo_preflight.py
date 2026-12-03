"""sudo credentials must be settled before the TUI takes the terminal.

fatrace runs under sudo, and an interactive sudo prompt that starts after the
TUI owns the tty is unreachable: the password can never be typed, fatrace
never starts, and the TUI shows an empty screen forever. The collector
therefore validates sudo credentials up front (sudo -v, prompting on the
normal screen) and exits non-zero when authentication fails, and fatrace's
own sudo is always non-interactive.
"""

import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from dimergio.collector import Collector
from dimergio.model import Branch, Pool


def _collector(tmp_path: Path, **kw) -> Collector:
    pool = Pool(
        mount=tmp_path / "pool",
        name="TEST",
        branches=[Branch(path=tmp_path / "a", device="dm-0", rotational=True)],
    )
    kw.setdefault("no_interactive", True)
    return Collector(pool=pool, data_path=tmp_path / "pool", **kw)


def _fake_proc():
    proc = mock.Mock()
    proc.stdout = iter(())
    proc.stderr = iter(())
    proc.poll = lambda: None
    return proc


def _stub_live_path(monkeypatch, *, sudo_returncode=0, sudo_side_effect=None):
    """Record subprocess invocations and keep run() off the real terminal."""
    calls = []

    def fake_run(cmd, **kw):
        calls.append(("run", list(cmd)))
        if sudo_side_effect is not None:
            raise sudo_side_effect
        return mock.Mock(returncode=sudo_returncode)

    def fake_popen(cmd, **kw):
        calls.append(("popen", list(cmd)))
        return _fake_proc()

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(Collector, "_run_passive", lambda self, *a: None)
    return calls


def test_sudo_v_runs_before_fatrace_spawn(tmp_path, monkeypatch):
    calls = _stub_live_path(monkeypatch, sudo_returncode=0)

    _collector(tmp_path, use_sudo=True).run()

    assert calls[0] == ("run", ["sudo", "-v"])
    assert any(kind == "popen" for kind, _ in calls)


def test_sudo_v_failure_exits_before_fatrace(tmp_path, monkeypatch):
    calls = _stub_live_path(monkeypatch, sudo_returncode=1)

    with pytest.raises(SystemExit) as exc:
        _collector(tmp_path, use_sudo=True).run()

    assert exc.value.code == 1
    assert [cmd for kind, cmd in calls if kind == "popen"] == []


def test_missing_sudo_binary_exits_before_fatrace(tmp_path, monkeypatch):
    calls = _stub_live_path(monkeypatch, sudo_side_effect=OSError("no sudo"))

    with pytest.raises(SystemExit) as exc:
        _collector(tmp_path, use_sudo=True).run()

    assert exc.value.code == 1
    assert [cmd for kind, cmd in calls if kind == "popen"] == []


def test_no_sudo_validation_when_disabled(tmp_path, monkeypatch):
    calls = _stub_live_path(monkeypatch)

    _collector(tmp_path, use_sudo=False).run()

    assert [cmd for kind, cmd in calls if kind == "run"] == []


def test_no_sudo_validation_as_root(tmp_path, monkeypatch):
    calls = _stub_live_path(monkeypatch)
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    _collector(tmp_path, use_sudo=True).run()

    assert [cmd for kind, cmd in calls if kind == "run"] == []
