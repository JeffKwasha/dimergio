from __future__ import annotations

import os
import stat
import subprocess

from dimergio import setup


def _fake_fatrace(path):
    path.write_bytes(b"fatrace")
    os.utime(path, (1_700_000_000, 1_700_000_000))
    return path


def test_install_fatrace_copies_and_preserves_date(tmp_path):
    system = _fake_fatrace(tmp_path / "system-fatrace")
    bin_dir = tmp_path / "bin"

    copy = setup.install_fatrace(bin_dir, system)

    assert copy is not None
    assert copy == bin_dir / "fatrace"
    assert copy.read_bytes() == b"fatrace"
    assert stat.S_IMODE(copy.stat().st_mode) == 0o750
    assert copy.stat().st_mtime_ns == system.stat().st_mtime_ns


def test_install_fatrace_keeps_a_current_copy(tmp_path):
    system = _fake_fatrace(tmp_path / "system-fatrace")
    bin_dir = tmp_path / "bin"
    copy = setup.install_fatrace(bin_dir, system)
    assert copy is not None
    inode = copy.stat().st_ino

    assert setup.install_fatrace(bin_dir, system) == copy
    assert copy.stat().st_ino == inode


def test_install_fatrace_refreshes_a_stale_copy(tmp_path):
    system = _fake_fatrace(tmp_path / "system-fatrace")
    bin_dir = tmp_path / "bin"
    copy = setup.install_fatrace(bin_dir, system)
    assert copy is not None
    copy.write_bytes(b"old")

    assert setup.install_fatrace(bin_dir, system) == copy
    assert copy.read_bytes() == b"fatrace"


def test_install_fatrace_missing_system(tmp_path):
    assert setup.install_fatrace(tmp_path / "bin", tmp_path / "missing") is None


def test_install_mmap_runs_make_and_finds_the_binary(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bpf_dir = tmp_path / "bpf"
    bpf_dir.mkdir()
    (bpf_dir / "Makefile").write_text("install:\n\ttrue\n")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "dimergio-mmap").write_bytes(b"tracer")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(setup.subprocess, "run", fake_run)

    assert setup.install_mmap(bin_dir, bpf_dir) == bin_dir / "dimergio-mmap"
    assert calls == [["make", "-C", str(bpf_dir), "install"]]


def test_install_mmap_skips_a_present_binary(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "dimergio-mmap").write_bytes(b"tracer")
    monkeypatch.setattr(setup.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))

    assert setup.install_mmap(bin_dir, tmp_path / "bpf") == bin_dir / "dimergio-mmap"


def test_install_mmap_rebuilds_when_asked(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "dimergio-mmap").write_bytes(b"old")
    bpf_dir = tmp_path / "bpf"
    bpf_dir.mkdir()
    (bpf_dir / "Makefile").write_text("install:\n\ttrue\n")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        (bin_dir / "dimergio-mmap").write_bytes(b"new")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(setup.subprocess, "run", fake_run)

    setup.install_mmap(bin_dir, bpf_dir, rebuild=True)
    assert calls and (bin_dir / "dimergio-mmap").read_bytes() == b"new"


def test_install_mmap_without_sources_is_not_fatal(tmp_path):
    assert setup.install_mmap(tmp_path / "bin", tmp_path / "bpf") is None


def test_caps_shell_lists_both_binaries(tmp_path):
    fatrace = tmp_path / "bin" / "fatrace"
    tracer = tmp_path / "bin" / "dimergio-mmap"

    shell = setup.caps_shell(fatrace, tracer)

    assert f"cap_sys_admin,cap_dac_read_search+ep {fatrace}" in shell
    assert f"cap_bpf,cap_perfmon+ep {tracer}" in shell
    assert "&&" in shell


def test_apply_caps_runs_one_sudo_command(tmp_path, monkeypatch):
    monkeypatch.setattr(setup.os, "geteuid", lambda: 1000)
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(setup.subprocess, "run", fake_run)

    assert setup.apply_caps(tmp_path / "fatrace", tmp_path / "tracer") is True
    assert seen[0][:3] == ["sudo", "-n", "sh"]
    assert "cap_sys_admin" in seen[0][-1]
    assert "cap_bpf" in seen[0][-1]


def test_apply_caps_prints_command_when_sudo_is_not_cached(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(setup.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        setup.subprocess, "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1),
    )

    assert setup.apply_caps(tmp_path / "fatrace", tmp_path / "tracer") is False
    out = capsys.readouterr().out
    assert "sudo sh -c" in out
    assert "cap_bpf,cap_perfmon+ep" in out


def test_apply_caps_reports_missing_sudo(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(setup.os, "geteuid", lambda: 1000)

    def no_sudo(cmd, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", "sudo")

    monkeypatch.setattr(setup.subprocess, "run", no_sudo)

    assert setup.apply_caps(tmp_path / "fatrace", tmp_path / "tracer") is False
    captured = capsys.readouterr()
    assert "could not run sudo" in captured.err
    assert "sudo sh -c" in captured.out


def test_apply_caps_prompts_when_interactive(tmp_path, monkeypatch):
    monkeypatch.setattr(setup.os, "geteuid", lambda: 1000)
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(setup.subprocess, "run", fake_run)

    assert setup.apply_caps(tmp_path / "fatrace", tmp_path / "tracer", interactive=True) is True
    assert seen[0][:3] == ["sudo", "sh", "-c"]
    assert "cap_sys_admin" in seen[0][-1]


def _stub_run_setup(monkeypatch, tmp_path, caps):
    monkeypatch.setattr(setup, "package_bin", lambda: tmp_path)
    monkeypatch.setattr(setup, "package_bpf", lambda: tmp_path / "bpf")
    monkeypatch.setattr(setup, "install_fatrace", lambda d: tmp_path / "fatrace")
    monkeypatch.setattr(setup, "install_mmap", lambda d, b, rebuild=False: tmp_path / "tracer")
    monkeypatch.setattr(setup, "apply_caps", lambda f, t, interactive=False: caps)


def test_run_setup_fails_when_caps_are_not_applied(tmp_path, monkeypatch):
    _stub_run_setup(monkeypatch, tmp_path, False)
    assert setup.run_setup() == 1


def test_run_setup_succeeds_when_caps_are_applied(tmp_path, monkeypatch):
    _stub_run_setup(monkeypatch, tmp_path, True)
    assert setup.run_setup() == 0


def test_run_setup_fails_when_the_tracer_build_fails(tmp_path, monkeypatch):
    bpf = tmp_path / "bpf"
    bpf.mkdir()
    (bpf / "Makefile").write_text("install:\n\tfalse\n")
    monkeypatch.setattr(setup, "package_bin", lambda: tmp_path)
    monkeypatch.setattr(setup, "package_bpf", lambda: bpf)
    monkeypatch.setattr(setup, "install_fatrace", lambda d: tmp_path / "fatrace")
    monkeypatch.setattr(setup, "install_mmap", lambda d, b, rebuild=False: None)
    monkeypatch.setattr(setup, "apply_caps", lambda f, t, interactive=False: True)
    assert setup.run_setup() == 1


def test_run_setup_prompts_only_on_a_tty(tmp_path, monkeypatch):
    _stub_run_setup(monkeypatch, tmp_path, True)
    seen = []
    monkeypatch.setattr(
        setup, "apply_caps",
        lambda f, t, interactive=False: seen.append(interactive) or True,
    )
    monkeypatch.setattr(setup.sys, "stdin", type("S", (), {"isatty": lambda self: True})())

    assert setup.run_setup() == 0
    assert seen == [True]


def test_parser_exposes_setup():
    from dimergio.cli import build_parser

    args = build_parser().parse_args(["setup", "--rebuild"])
    assert args.command == "setup"
    assert args.rebuild is True
