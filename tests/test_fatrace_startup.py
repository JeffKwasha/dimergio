"""fatrace must be proven alive before the TUI takes the terminal.

Startup drains the child's stderr into a bounded buffer, gives the child a
short grace period to prove it is still alive, and exits non-zero with the
captured error output when it does not.
"""

import subprocess
from pathlib import Path
from unittest import mock

import pytest

from dimergio.collector import Collector, IOWaitSampler
from dimergio.model import Branch, Pool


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


def _stub_live_path(monkeypatch, *, proc=None, popen_error=None):
    """Keep run() off the real terminal; return the _run_passive spy."""

    def fake_popen(cmd, **kw):
        if popen_error is not None:
            raise popen_error
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    passive = mock.Mock()
    monkeypatch.setattr(Collector, "_run_passive", passive)
    return passive


def test_dead_child_exits_with_fatrace_error(tmp_path, monkeypatch, capsys):
    passive = _stub_live_path(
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
    assert "exit code 1" in err
    assert "fanotify: Operation not permitted" in err
    passive.assert_not_called()


def test_child_alive_through_grace_reaches_loop(tmp_path, monkeypatch):
    passive = _stub_live_path(monkeypatch, proc=_fake_proc())

    _collector(tmp_path).run()

    passive.assert_called_once()


def test_popen_oserror_exits_with_clean_error(tmp_path, monkeypatch, capsys):
    passive = _stub_live_path(
        monkeypatch,
        popen_error=FileNotFoundError("No such file or directory: '/usr/sbin/fatrace'"),
    )

    with pytest.raises(SystemExit) as exc:
        _collector(tmp_path).run()

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "could not start fatrace" in err
    assert "Traceback" not in err
    passive.assert_not_called()


def test_sampler_stopped_when_startup_aborts(tmp_path, monkeypatch):
    _stub_live_path(monkeypatch, proc=_fake_proc(exit_code=1))
    stopped = []
    real_stop = IOWaitSampler.stop

    def spy(sampler):
        stopped.append(sampler)
        real_stop(sampler)

    monkeypatch.setattr(IOWaitSampler, "stop", spy)

    with pytest.raises(SystemExit) as exc:
        _collector(tmp_path).run()

    assert exc.value.code == 1
    assert stopped, "sampler left running after startup abort"


def test_killed_child_reports_missing_error_output(tmp_path, monkeypatch, capsys):
    _stub_live_path(monkeypatch, proc=_fake_proc(exit_code=-9))

    with pytest.raises(SystemExit) as exc:
        _collector(tmp_path).run()

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "exit code -9" in err
    assert "no error output" in err


def test_requested_mmap_pid_failure_exits_before_the_tui(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("dimergio.collector.io_domains", lambda *a, **k: ({}, {}))
    monkeypatch.setattr("dimergio.collector.IOWaitSampler", lambda *a, **k: mock.Mock())
    c = _collector(tmp_path, mmap_pids=[101])
    monkeypatch.setattr(c, "start_fatrace", lambda sampler: None)
    monkeypatch.setattr(c._mmap_watcher, "enable", lambda pid, cb: False)
    c._mmap_watcher.last_error = "Operation not permitted"

    with pytest.raises(SystemExit) as exc:
        c.run()

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "mmap tracing for pid 101 could not start" in err
    assert "dimergio setup" in err
