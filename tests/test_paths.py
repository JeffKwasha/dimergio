"""Canonical path resolution, the symlink display map, move-time source
validation, and the shared pool-space helpers.

These cover the real-world failure where a tracked path only existed as a
mergerfs/symlink artifact: moves used to fail with a wrong branch path. The
resolver canonicalizes tracked paths to the real file, shows a human-readable
symlink name in the UI, and keeps the real path for the move. The helper tests
pin that a live watch and an offline log replay track the same files.
"""

import os
from pathlib import Path
from typing import Any, cast

from dimergio.collector import Collector, IOWaitSampler
from dimergio.model import Branch, Pool, ReadEvent
from dimergio.mover import _resolve_source
from dimergio.pool import Mount, MountTable, PoolPaths


def _pool(root: Path) -> Pool:
    for name in ("branch_a", "branch_b", "pool"):
        (root / name).mkdir(parents=True, exist_ok=True)
    return Pool(
        mount=root / "pool",
        name="TEST",
        branches=[
            Branch(path=root / "branch_a", device="dm-0", rotational=True),
            Branch(path=root / "branch_b", device="dm-1", rotational=False),
        ],
    )


def _collector(root: Path, symlink_depth: int = 3) -> Collector:
    return Collector(pool=_pool(root), data_path=root / "pool", symlink_depth=symlink_depth)


def _real_file(root: Path) -> Path:
    real = root / "branch_a" / "data" / "real.bin"
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_bytes(b"x" * 16)
    return real


def test_symlink_map_shortest_wins(tmp_path):
    real = _real_file(tmp_path)
    (tmp_path / "pool" / "alias1").mkdir(parents=True)
    (tmp_path / "pool" / "alias2" / "deep").mkdir(parents=True)
    (tmp_path / "pool" / "alias1" / "xx.bin").symlink_to(real)
    (tmp_path / "pool" / "alias2" / "deep" / "yy.bin").symlink_to(real)

    c = _collector(tmp_path)
    assert c._symlink_map[tmp_path / "pool" / "data" / "real.bin"] == "alias1/xx.bin"


def test_symlink_map_depth_bound(tmp_path):
    real = _real_file(tmp_path)
    (tmp_path / "pool" / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "pool" / "a" / "link.bin").symlink_to(real)
    (tmp_path / "pool" / "a" / "b" / "c" / "deep.bin").symlink_to(real)

    c = _collector(tmp_path, symlink_depth=2)
    assert c._symlink_map.get(tmp_path / "pool" / "data" / "real.bin") == "a/link.bin"


def test_symlink_map_disabled(tmp_path):
    real = _real_file(tmp_path)
    (tmp_path / "pool" / "m").mkdir(parents=True)
    (tmp_path / "pool" / "m" / "x.bin").symlink_to(real)

    c = _collector(tmp_path, symlink_depth=0)
    assert c._symlink_map == {}


def test_display_name_uses_symlink(tmp_path):
    real = _real_file(tmp_path)
    (tmp_path / "pool" / "models").mkdir(parents=True)
    (tmp_path / "pool" / "models" / "MyModel.gguf").symlink_to(real)

    c = _collector(tmp_path)
    assert c._display_name_for(tmp_path / "pool" / "data" / "real.bin") == "models/MyModel.gguf"


def test_display_name_fallback(tmp_path):
    f = tmp_path / "branch_a" / "plain" / "file.bin"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"x")

    c = _collector(tmp_path)
    assert c._display_name_for(tmp_path / "pool" / "plain" / "file.bin") == "plain/file.bin"


def test_display_name_disabled(tmp_path):
    real = _real_file(tmp_path)
    (tmp_path / "pool" / "m").mkdir(parents=True)
    (tmp_path / "pool" / "m" / "x.bin").symlink_to(real)

    c = _collector(tmp_path, symlink_depth=0)
    assert c._display_name_for(tmp_path / "pool" / "data" / "real.bin") == "data/real.bin"


def test_accumulate_sets_display_name(tmp_path):
    real = _real_file(tmp_path)
    (tmp_path / "pool" / "models").mkdir(parents=True)
    (tmp_path / "pool" / "models" / "M.bin").symlink_to(real)

    c = _collector(tmp_path)
    ev = ReadEvent(
        file_path=tmp_path / "pool" / "data" / "real.bin",
        pid=1,
        process_name="app",
        uid=os.getuid(),
        gid=1000,
        timestamp=1.0,
        branch_idx=0,
    )
    c._accumulate(ev, IOWaitSampler([[]], [0], 10))
    acc = c._accumulators[tmp_path / "pool" / "data" / "real.bin"]
    assert acc.display_name == "models/M.bin"


def test_canonicalize_symlink_to_real(tmp_path):
    real = _real_file(tmp_path)
    (tmp_path / "pool" / "models").mkdir(parents=True)
    (tmp_path / "pool" / "models" / "M.bin").symlink_to(real)

    c = _collector(tmp_path)
    assert c._paths.tracked(tmp_path / "pool" / "models" / "M.bin") == tmp_path / "pool" / "data" / "real.bin"


def test_canonicalize_outside_pool_returns_none(tmp_path):
    (tmp_path / "pool" / "models").mkdir(parents=True)
    (tmp_path / "pool" / "models" / "bad.bin").symlink_to("/etc/hostname")

    c = _collector(tmp_path)
    assert c._paths.tracked(tmp_path / "pool" / "models" / "bad.bin") is None


def _subdir_pool(root: Path) -> Pool:
    for name in ("r1", "ssd", "pool", "pool/models"):
        (root / name).mkdir(parents=True, exist_ok=True)
    return Pool(
        mount=root / "pool",
        name="TEST",
        branches=[
            Branch(path=root / "r1", device="dm-0", rotational=True),
            Branch(path=root / "ssd", device="dm-1", rotational=False),
        ],
    )


def _subdir_collector(root: Path) -> Collector:
    return Collector(pool=_subdir_pool(root), data_path=root / "pool" / "models", symlink_depth=3)


def _huggingface_blob(root: Path) -> Path:
    """Create the HF-hub layout: real blob on branch r1, symlink in data_path."""
    blob = root / "r1" / "huggingface" / "hub" / "models--x--GGUF" / "blobs" / "176a6a3f"
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(b"x" * 16)
    # data_path symlink -> pool path of the blob (resolves outside data_path)
    models = root / "pool" / "models"
    models.mkdir(parents=True, exist_ok=True)
    (models / "Model.gguf").symlink_to(
        root / "pool" / "huggingface" / "hub" / "models--x--GGUF" / "blobs" / "176a6a3f"
    )
    return blob


def _volume_collector(tmp_path):
    c = _subdir_collector(tmp_path)
    table = MountTable([
        Mount(source="/dev/dm-0", mountpoint=tmp_path / "r1", fstype="btrfs", subvol="/@/ai"),
        Mount(source="/dev/dm-0", mountpoint=tmp_path / "volroot", fstype="btrfs", subvol="/"),
    ])
    c._paths = PoolPaths(c.pool, table, c.data_path, extra_targets=c._symlink_map)
    return c


def test_tracked_volume_path_uses_pool_mount(tmp_path):
    pool = _subdir_pool(tmp_path)
    table = MountTable([
        Mount(source="/dev/dm-0", mountpoint=tmp_path / "r1", fstype="btrfs", subvol="/@/ai"),
        Mount(source="/dev/dm-0", mountpoint=tmp_path / "volroot", fstype="btrfs", subvol="/"),
    ])
    paths = PoolPaths(pool, table, tmp_path / "pool")

    vol = tmp_path / "volroot" / "@" / "ai" / "huggingface" / "hub" / "f.bin"
    assert paths.tracked(vol) == (
        tmp_path / "pool" / "huggingface" / "hub" / "f.bin"
    )


def test_resolve_tracked_symlink_escape_outside_data(tmp_path):
    """A file outside data_path but linked from it is tracked (HF-blob style)."""
    _huggingface_blob(tmp_path)
    c = _volume_collector(tmp_path)

    vol = tmp_path / "volroot" / "@" / "ai" / "huggingface" / "hub" / "models--x--GGUF" / "blobs" / "176a6a3f"
    canonical = c._paths.tracked(vol)
    assert canonical == tmp_path / "pool" / "huggingface" / "hub" / "models--x--GGUF" / "blobs" / "176a6a3f"
    assert canonical is not None
    assert c._display_name_for(canonical) == "Model.gguf"


def test_resolve_tracked_unrelated_outside_data_dropped(tmp_path):
    """A volume-path read outside data_path and not linked from it is dropped."""
    (tmp_path / "r1" / "unrelated").mkdir(parents=True)
    c = _volume_collector(tmp_path)

    vol = tmp_path / "volroot" / "@" / "ai" / "unrelated" / "f.bin"
    assert c._paths.tracked(vol) is None


def test_resolve_branch_pool_space_outside_data(tmp_path):
    _huggingface_blob(tmp_path)
    c = _subdir_collector(tmp_path)

    pool_path = tmp_path / "pool" / "huggingface" / "hub" / "models--x--GGUF" / "blobs" / "176a6a3f"
    assert c._paths.branch(pool_path) == 0  # held by branch r1


def test_mover_dry_run_symlink_escape_blob(tmp_path, monkeypatch):
    """execute_move_plan succeeds for a symlink escape recorded in pool space."""
    _huggingface_blob(tmp_path)
    monkeypatch.setattr(
        "dimergio.state.load_config",
        lambda: {"prefix": "_dimergio_", "state_dir": str(tmp_path / "state"), "cleanup_days": 7, "default_pool": "/tmp"},
    )
    from dimergio.mover import execute_move_plan
    from dimergio.model import FileAccumulator, MovePlan

    pool = _subdir_pool(tmp_path)
    blob = tmp_path / "pool" / "huggingface" / "hub" / "models--x--GGUF" / "blobs" / "176a6a3f"
    acc = FileAccumulator(path=blob, branch_idx=0, total_reads=10, iowait_debt=2.0)
    plan = MovePlan(file=acc, target_branch_idx=1)

    succeeded, failed, failed_list, operations, total_bytes = execute_move_plan(
        [plan], pool, dry_run=True
    )
    assert succeeded == 1
    assert failed == 0
    assert failed_list == []
    assert operations == []  # dry-run records no operations
    assert total_bytes == 0


def test_resolve_branch_none_when_unlocatable(tmp_path):
    _real_file(tmp_path)

    c = _collector(tmp_path)
    assert c._paths.branch(tmp_path / "pool" / "ghost" / "x.bin") is None
    assert c._paths.branch(tmp_path / "pool" / "data" / "real.bin") == 0


def test_feed_line_drops_unresolvable_read(tmp_path):
    _real_file(tmp_path)
    c = _collector(tmp_path)

    ghost = f"1748573021.456789 app(123) [{os.getuid()}:1000]: R {tmp_path / 'pool' / 'ghost' / 'x.bin'}"
    assert c.feed_line(ghost) is None

    real = f"1748573021.456789 app(123) [{os.getuid()}:1000]: R {tmp_path / 'pool' / 'data' / 'real.bin'}"
    ev = c.feed_line(real)
    assert ev is not None
    assert ev.branch_idx == 0


def test_mover_resolve_source_symlink(tmp_path):
    pool = _pool(tmp_path)
    real = tmp_path / "branch_b" / "data" / "real.bin"
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_bytes(b"x" * 16)
    (tmp_path / "branch_a" / "data").mkdir(parents=True)
    (tmp_path / "branch_a" / "data" / "link.bin").symlink_to(real)

    src, rel = _resolve_source(pool, pool.branches[0], Path("data/link.bin"), PoolPaths(pool, MountTable([]), pool.mount))
    assert src == real
    assert rel == Path("data/real.bin")


def test_mover_resolve_source_missing_returns_unchanged(tmp_path):
    pool = _pool(tmp_path)
    src, rel = _resolve_source(pool, pool.branches[0], Path("data/missing.bin"), PoolPaths(pool, MountTable([]), pool.mount))
    assert src == tmp_path / "branch_a" / "data" / "missing.bin"
    assert rel == Path("data/missing.bin")


def test_config_default_symlink_depth():
    from dimergio.config import DEFAULTS

    assert DEFAULTS["symlink_depth"] == 3

def _paths(tmp_path):
    pool = _pool(tmp_path)
    return pool, PoolPaths(pool, MountTable([]), pool.mount)


def test_canonical_maps_branch_to_pool_space(tmp_path):
    pool, paths = _paths(tmp_path)
    real = _real_file(tmp_path)
    assert paths.canonical(real) == tmp_path / "pool" / "data" / "real.bin"
    assert paths.canonical(tmp_path / "pool" / "data" / "real.bin") == (
        tmp_path / "pool" / "data" / "real.bin"
    )


def test_canonical_rejects_outside_pool(tmp_path):
    _, paths = _paths(tmp_path)
    outside = tmp_path / "elsewhere.bin"
    outside.write_bytes(b"x")
    assert paths.canonical(outside) is None


def test_canonical_caches(tmp_path):
    _, paths = _paths(tmp_path)
    real = _real_file(tmp_path)
    paths.canonical(real)
    assert paths._canonical_cache == {real: tmp_path / "pool" / "data" / "real.bin"}


def test_branch_returns_index_or_none(tmp_path):
    _, paths = _paths(tmp_path)
    _real_file(tmp_path)
    assert paths.branch(tmp_path / "pool" / "data" / "real.bin") == 0
    assert paths.branch(tmp_path / "pool" / "ghost" / "x.bin") is None


def test_rel_falls_back_to_name(tmp_path):
    _, paths = _paths(tmp_path)
    assert paths.rel(tmp_path / "pool" / "a" / "b.bin") == "a/b.bin"
    assert paths.rel(Path("/somewhere/else/b.bin")) == "b.bin"


def test_io_domains_group_branches_by_device_set(tmp_path, monkeypatch):
    from dimergio import pool as pool_mod

    pool = _pool(tmp_path)
    devices = {pool.branches[0].path: ["dm-0", "dm-1"], pool.branches[1].path: ["dm-0", "dm-1"]}
    monkeypatch.setattr(pool_mod, "branch_devices", lambda path, mounts: devices[path])

    domains, branch_to_domain = pool_mod.io_domains(pool.branches, MountTable([]))

    assert domains == [["dm-0", "dm-1"]]
    assert branch_to_domain == [0, 0]


def test_io_domains_split_distinct_devices(tmp_path, monkeypatch):
    from dimergio import pool as pool_mod

    pool = _pool(tmp_path)
    devices = {pool.branches[0].path: ["dm-0"], pool.branches[1].path: []}
    monkeypatch.setattr(pool_mod, "branch_devices", lambda path, mounts: devices[path])

    domains, branch_to_domain = pool_mod.io_domains(pool.branches, MountTable([]))

    assert domains == [["dm-0"], []]
    assert branch_to_domain == [0, 1]


def test_offline_log_and_live_watch_track_the_same_symlink_escape(tmp_path):
    """The offline parser used to drop a file the live collector tracked."""
    from dimergio.cli import _parse_log

    _huggingface_blob(tmp_path)
    line = (
        f"1748573021.456789 app(123) [{os.getuid()}:1000]: R "
        f"{tmp_path / 'pool' / 'models' / 'Model.gguf'}"
    )

    live = _subdir_collector(tmp_path).feed_line(line)
    assert live is not None

    log = tmp_path / "fatrace.log"
    log.write_text(line + "\n")
    offline = _parse_log(log, _subdir_pool(tmp_path), tmp_path / "pool" / "models")

    assert list(offline) == [live.file_path]
    assert offline[live.file_path].branch_idx == live.branch_idx


def test_on_mmap_folds_faults_into_reads_and_iowait(tmp_path):
    _real_file(tmp_path)
    pool_path = tmp_path / "pool" / "data" / "real.bin"
    c = _collector(tmp_path)
    sampler = IOWaitSampler([[]], [0], 10)
    c._sampler = sampler
    cast(Any, c._mmap_watcher).resolve_path = lambda pid, ino: pool_path

    c._on_mmap(99, 1234, 5)

    acc = c._accumulators[tmp_path / "pool" / "data" / "real.bin"]
    assert acc.total_reads == 5
    assert c._pid_stats[99].read_count == 5
    assert sampler._counts[0] == {(pool_path, 99): 5}


def test_on_mmap_drops_paths_outside_the_pool(tmp_path):
    c = _collector(tmp_path)
    c._sampler = IOWaitSampler([[]], [0], 10)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"x")
    cast(Any, c._mmap_watcher).resolve_path = lambda pid, ino: outside

    c._on_mmap(99, 1234, 1)

    assert c._accumulators == {}


def test_feed_line_accepts_other_uid_when_root(tmp_path, monkeypatch):
    _real_file(tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    c = _collector(tmp_path)
    c._my_uid = 1000

    line = f"1748573021.456789 app(123) [993:1000]: R {tmp_path / 'pool' / 'data' / 'real.bin'}"
    ev = c.feed_line(line)

    assert ev is not None
    assert ev.branch_idx == 0


def test_fatrace_stderr_drain_surfaces_denied_watch(tmp_path):
    from types import SimpleNamespace

    c = _collector(tmp_path)
    proc = SimpleNamespace(stderr=iter([b"fatrace: Failed to add watch for /: Operation not permitted\n"]))

    c._drain_fatrace_stderr(proc)

    assert c._fatrace_warning is not None
    assert "Operation not permitted" in c._fatrace_warning
    assert any("Operation not permitted" in line for line in c._fatrace_stderr)


def test_fatrace_exit_is_noted_with_stderr_tail(tmp_path):
    from types import SimpleNamespace

    c = _collector(tmp_path)
    c._fatrace_stderr.append("fanotify: boom")
    proc = SimpleNamespace(poll=lambda: 1)

    c._note_fatrace_exit(proc)

    assert c._fatrace_error is not None
    assert "exited (code 1)" in c._fatrace_error
    assert "fanotify: boom" in c._fatrace_error


def test_on_mmap_unreadable_maps_counts_faults_and_sets_notice(tmp_path):
    _real_file(tmp_path)
    c = _collector(tmp_path)
    c._sampler = IOWaitSampler([[]], [0], 10)
    cast(Any, c._mmap_watcher).resolve_path = lambda pid, ino: None
    c._mmap_watcher.maps_denied.add(99)

    c._on_mmap(99, 1234, 5)

    assert c._mmap_unreadable == 5
    assert c._mmap_notice is not None and "unreadable" in c._mmap_notice
    assert "dimergio watch" in c._mmap_notice


def test_root_watch_command_names_pid_pool_and_data(tmp_path, monkeypatch):
    import shutil

    monkeypatch.setattr(
        shutil, "which",
        lambda name: "/var/uv/env/bin14/bin/dimergio" if name == "dimergio" else None,
    )
    monkeypatch.setenv("HOME", "/home/jk")
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    c = Collector(
        pool=_pool(tmp_path),
        data_path=tmp_path / "pool" / "models",
        no_interactive=True,
    )
    exe = "/var/uv/env/bin14/bin/dimergio"
    assert c._root_watch_command() == (
        f"sudo env HOME=/home/jk {exe} watch --pool {tmp_path / 'pool'} "
        f"--data {tmp_path / 'pool' / 'models'}"
    )
    assert c._root_watch_command(99) == (
        f"sudo env HOME=/home/jk {exe} watch --mmap-pid 99 --pool {tmp_path / 'pool'} "
        f"--data {tmp_path / 'pool' / 'models'}"
    )


def test_unresolved_mmap_is_reported_once(tmp_path, caplog):
    """Faults that cannot be named must be visible, not silently dropped."""
    c = _collector(tmp_path)
    c._sampler = IOWaitSampler([[]], [0], 10)
    cast(Any, c._mmap_watcher).resolve_path = lambda pid, ino: None

    c._on_mmap(99, 1234, 3)
    assert c._mmap_notice is not None
    assert "no mapping matched" in c._mmap_notice
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1

    c._mmap_notice = None
    c._on_mmap(99, 1235, 1)
    # The notice persists and carries the running count; only the log
    # warning is once-only.
    assert c._mmap_notice is not None and "(2)" in c._mmap_notice
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1
