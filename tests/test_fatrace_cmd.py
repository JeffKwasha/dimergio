"""The fatrace command line is a contract with the line parser and the host.

fatrace prints hour:minute:second.microsecond with one -t and epoch seconds
with two. The parser reads epoch seconds, so the duplicate -t is required.
Without the capability copy (test_fatrace_privilege) the binary on PATH wins
over the distro path, so a local build works. Under the opt-in `--sudo` the
command is prefixed `sudo -n`: an interactive prompt while the TUI owns the
tty can never be answered.
"""

from pathlib import Path
from unittest import mock

from dimergio.collector import Collector
from dimergio.model import Branch, Pool


def _collector(tmp_path: Path, **kw) -> Collector:
    pool = Pool(
        mount=tmp_path / "pool",
        name="TEST",
        branches=[Branch(path=tmp_path / "a", device="dm-0", rotational=True)],
    )
    return Collector(pool=pool, data_path=tmp_path / "pool", **kw)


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


def test_fatrace_sudo_is_non_interactive(tmp_path):
    with mock.patch("os.geteuid", return_value=1000):
        cmd = _collector(tmp_path, use_sudo=True)._build_fatrace_cmd()

    assert cmd[:2] == ["sudo", "-n"]
