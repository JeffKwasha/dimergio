"""MountTable, branch-spec parsing, and pool discovery."""

import logging
import os
import shutil
from pathlib import Path

import pytest

from dimergio import pool as pool_mod
from dimergio.model import Branch, Pool
from dimergio.pool import Mount, MountTable, PoolPaths, parse_branch_spec, sanitize_cwd


def _mount(source, mountpoint, fstype="btrfs", subvol="", options=""):
    return Mount(source=source, mountpoint=Path(mountpoint), fstype=fstype, subvol=subvol, options=options)


def test_mount_for_exact_and_nested_longest_prefix():
    table = MountTable([
        _mount("/dev/sda1", "/mnt"),
        _mount("/dev/nvme1n1p1", "/mnt/@/n128", fstype="ext4"),
    ])

    n128 = table.mount_for(Path("/mnt/@/n128"))
    n128_ai = table.mount_for(Path("/mnt/@/n128/ai"))
    other = table.mount_for(Path("/mnt/other"))
    assert n128 is not None and n128.source == "/dev/nvme1n1p1"
    assert n128_ai is not None and n128_ai.source == "/dev/nvme1n1p1"
    assert other is not None and other.source == "/dev/sda1"
    assert table.mount_for(Path("/elsewhere")) is None


def test_readonly_for_uses_mount_options_token():
    table = MountTable([
        _mount("/dev/sda1", "/rw", fstype="ext4", options="rw,relatime,errors=remount-ro"),
        _mount("/dev/sdb1", "/ro", fstype="ext4", options="ro,noatime"),
    ])

    assert table.readonly_for(Path("/rw/branch")) is False
    assert table.readonly_for(Path("/ro/branch")) is True


def test_device_for_subdirectory_branch():
    table = MountTable([_mount("/dev/nvme1n1p1", "/mnt/@/n128", fstype="ext4")])

    assert table.device_for(Path("/mnt/@/n128/ai")) == "nvme1n1p1"


def test_read_decodes_octal_escapes_and_dedupes_mountpoints(tmp_path):
    mounts = tmp_path / "mounts"
    mounts.write_text(
        "/dev/sda1 /mnt/with\\040space ext4 rw 0 0\n"
        "AIM /mnt/ai fuse.mergerfs rw 0 0\n"
        "AIM /mnt/ai fuse.mergerfs rw 0 0\n"
        "/dev/sdb1 /mnt/ai fuse.mergerfs rw 0 0\n"
    )

    table = MountTable.read(mounts)

    assert table.mount_for(Path("/mnt/with space")) is not None
    assert table.mergerfs_mountpoints()[0].mountpoint == Path("/mnt/ai")
    # Stacked mountpoints collapse to the last entry.
    stacked = table.mount_for(Path("/mnt/ai"))
    assert stacked is not None and stacked.source == "/dev/sdb1"


def test_volume_roots_subvolume_and_subdirectory_of_subvolume():
    table = MountTable([
        _mount("/dev/dm-3", "/mnt/dev/HGST_r1", subvol="/"),
        _mount("/dev/dm-3", "/mnt/@/r1_ai", subvol="/@/ai"),
        _mount("/dev/nvme1n1p1", "/mnt/@/n128", fstype="ext4"),
    ])
    branches = [
        Branch(path=Path("/mnt/@/r1_ai"), device="dm-3", rotational=True),
        Branch(path=Path("/mnt/@/r1_ai/sub"), device="dm-3", rotational=True),
        Branch(path=Path("/mnt/@/n128/ai"), device="nvme1n1p1", rotational=False),
    ]

    assert table.volume_roots(branches) == [
        (Path("/mnt/dev/HGST_r1"), Path("@/ai")),
        (Path("/mnt/dev/HGST_r1"), Path("@/ai/sub")),
    ]


def _dirs(tmp_path, *names):
    paths = []
    for name in names:
        p = tmp_path / name
        p.mkdir(parents=True, exist_ok=True)
        paths.append(p)
    return paths


@pytest.mark.parametrize("suffix,mode", [
    ("", "RW"),
    ("=RW", "RW"),
    ("=RO", "RO"),
    ("=NC", "NC"),
    ("=RW,10G", "RW"),
    ("=NC,4G", "NC"),
    ("=RO,1234", "RO"),
])
def test_parse_branch_spec_modes(tmp_path, suffix, mode):
    (branch,) = _dirs(tmp_path, "a")

    specs = parse_branch_spec(f"{branch}{suffix}")

    assert [(s.path, s.mode) for s in specs] == [(branch.resolve(), mode)]


def test_parse_branch_spec_invalid_suffix_is_literal_path(tmp_path):
    (branch,) = _dirs(tmp_path, "a=ROSE")

    specs = parse_branch_spec(f"{branch}")

    assert [(s.path, s.mode) for s in specs] == [(branch.resolve(), "RW")]


def test_parse_branch_spec_equals_in_path_with_valid_mode(tmp_path):
    (branch,) = _dirs(tmp_path, "a=b")

    specs = parse_branch_spec(f"{branch}=NC")

    assert [(s.path, s.mode) for s in specs] == [(branch.resolve(), "NC")]


def test_parse_branch_spec_glob_expands_and_skips_files(tmp_path):
    a, b = _dirs(tmp_path, "disk0", "disk1")
    (tmp_path / "afile").write_text("x")

    specs = parse_branch_spec(f"{tmp_path}/*=NC")

    assert [(s.path, s.mode) for s in specs] == [(a.resolve(), "NC"), (b.resolve(), "NC")]


def test_parse_branch_spec_no_glob_match_keeps_literal(tmp_path):
    missing = tmp_path / "not-created-yet"

    specs = parse_branch_spec(f"{missing}=RO")

    assert [(s.path, s.mode) for s in specs] == [(missing, "RO")]


def test_parse_branch_spec_dedupes_keeping_first_mode(tmp_path):
    (branch,) = _dirs(tmp_path, "a")

    specs = parse_branch_spec(f"{branch}=NC:{branch}=RW")

    assert [(s.path, s.mode) for s in specs] == [(branch.resolve(), "NC")]


def _fake_mounts(tmp_path):
    mount = Mount(source="TESTPOOL", mountpoint=tmp_path / "pool", fstype="fuse.mergerfs")
    return MountTable([mount]), tmp_path / "pool"


def test_discover_via_runtime_xattr(tmp_path, monkeypatch):
    a, b = _dirs(tmp_path, "a", "b")
    mounts, mountpoint = _fake_mounts(tmp_path)
    monkeypatch.setattr(pool_mod, "_cmdline_pools", lambda mounts: {})
    monkeypatch.setattr(
        pool_mod, "_runtime_config",
        lambda mp: ("TESTPOOL", f"{a}=RW:{b}=NC"),
    )

    (pool,) = pool_mod.discover_pools(mounts)

    assert pool.mount == mountpoint.resolve()
    assert [str(br.path) for br in pool.branches] == [str(a.resolve()), str(b.resolve())]
    assert [br.mode for br in pool.branches] == ["RW", "NC"]


def test_discover_marks_readonly_filesystem_branch(tmp_path, monkeypatch):
    a, b = _dirs(tmp_path, "a", "b")
    mounts = MountTable([
        Mount(source="TESTPOOL", mountpoint=tmp_path / "pool", fstype="fuse.mergerfs"),
        Mount(source="/dev/sda1", mountpoint=a, fstype="ext4", options="ro,noatime"),
        Mount(source="/dev/sdb1", mountpoint=b, fstype="ext4", options="rw,relatime"),
    ])
    monkeypatch.setattr(pool_mod, "_cmdline_pools", lambda mounts: {})
    monkeypatch.setattr(pool_mod, "_runtime_config", lambda mp: ("TESTPOOL", f"{a}:{b}"))

    (pool,) = pool_mod.discover_pools(mounts)

    assert [br.readonly for br in pool.branches] == [True, False]


def test_discover_warns_and_drops_missing_and_non_dir(tmp_path, monkeypatch, caplog):
    (a,) = _dirs(tmp_path, "a")
    afile = tmp_path / "afile"
    afile.write_text("x")
    mounts, _ = _fake_mounts(tmp_path)
    missing = tmp_path / "missing"
    monkeypatch.setattr(pool_mod, "_cmdline_pools", lambda mounts: {})
    monkeypatch.setattr(
        pool_mod, "_runtime_config",
        lambda mp: ("TESTPOOL", f"{a}:{missing}=NC:{afile}"),
    )

    with caplog.at_level(logging.WARNING, logger="dimergio.pool"):
        (pool,) = pool_mod.discover_pools(mounts)

    assert [br.path for br in pool.branches] == [a.resolve()]
    assert str(missing) in caplog.text
    assert str(afile) in caplog.text


def test_cmdline_pools_prefilters_by_comm(tmp_path):
    a, b = _dirs(tmp_path, "a", "b")
    mountpoint = tmp_path / "pool"
    mountpoint.mkdir(exist_ok=True)
    root = tmp_path / "proc"
    # A mergerfs process: cmdline is read and parsed.
    real = root / "123"
    real.mkdir(parents=True)
    (real / "stat").write_bytes(b"123 (mergerfs) S 1 123 123 0 -1 4194304")
    (real / "cmdline").write_bytes(
        b"mergerfs\x00" + f"{a}:{b}=NC".encode() + b"\x00" + str(mountpoint).encode() + b"\x00"
    )
    # A non-mergerfs process whose cmdline mentions mergerfs: never read.
    fake = root / "124"
    fake.mkdir(parents=True)
    (fake / "stat").write_bytes(b"124 (llama-server) S 1 124 124 0 -1 4194304")
    (fake / "cmdline").write_bytes(
        b"llama-server\x00mergerfs\x00/x:/y\x00/mnt/elsewhere\x00"
    )

    pools = pool_mod._cmdline_pools(MountTable([]), proc_root=root)

    assert list(pools) == [str(mountpoint.resolve())]
    pool = pools[str(mountpoint.resolve())]
    assert [br.mode for br in pool.branches] == ["RW", "NC"]


def test_parse_cmdline_option_before_positionals(tmp_path):
    a, b = _dirs(tmp_path, "a", "b")
    mount = tmp_path / "pool"

    parsed = pool_mod._parse_cmdline([
        "mergerfs", "-f", "-o", "fsname=TESTPOOL,cache.attr=9",
        f"{a}:{b}=NC", str(mount),
    ])

    assert parsed == (mount, "TESTPOOL", f"{a}:{b}=NC")


def test_parse_cmdline_multi_positional_branches(tmp_path):
    a, b = _dirs(tmp_path, "a", "b")
    mount = tmp_path / "pool"

    parsed = pool_mod._parse_cmdline(["mergerfs", str(a), f"{b}=RO", str(mount)])

    assert parsed == (mount, mount.name, f"{a}:{b}=RO")


def test_parse_cmdline_mountpoint_option(tmp_path):
    (a,) = _dirs(tmp_path, "a")
    mount = tmp_path / "pool"

    parsed = pool_mod._parse_cmdline([
        "mergerfs", "-o", f"mountpoint={mount}", str(a),
    ])

    assert parsed == (mount, mount.name, str(a))


def _branch(path, mode="RW", readonly=False):
    return Branch(path=Path(path), device="", rotational=True, mode=mode, readonly=readonly)


def test_pool_labels_relative_to_common_prefix():
    from dimergio.model import Pool

    pool = Pool(mount=Path("/pool"), name="T", branches=[
        _branch("/mnt/@/r1_games"),
        _branch("/mnt/@/ssd_games"),
        _branch("/mnt/@/n128/games"),
        _branch("/mnt/@/n2/games"),
        _branch("/mnt/@/r1_ai"),
    ])

    assert pool.labels() == ["r1", "ssd", "n128/games", "n2/games", "r1_ai"]


def test_pool_labels_nested_branch_keeps_provenance():
    from dimergio.model import Pool

    pool = Pool(mount=Path("/mnt/ai"), name="AIM", branches=[
        _branch("/mnt/@/r1_ai"),
        _branch("/mnt/@/ssd_ai"),
        _branch("/mnt/@/n128/ai"),
        _branch("/mnt/@/n2tb_ai"),
    ])

    assert pool.labels() == ["r1_ai", "ssd_ai", "n128/ai", "n2tb_ai"]


def test_pool_labels_single_branch_uses_basename():
    from dimergio.model import Pool

    pool = Pool(mount=Path("/pool"), name="T", branches=[_branch("/mnt/@/ssd_games")])

    assert pool.labels() == ["ssd"]


def test_tier_table_columns_align():
    import io

    from rich.console import Console

    from dimergio.collector import _tier_table

    branches = [
        Branch(path=Path("/r1"), device="", rotational=True, speed_class="hdd"),
        Branch(path=Path("/ssd"), device="", rotational=False, speed_class="ssd"),
        Branch(path=Path("/n128/games"), device="", rotational=False, speed_class="nvme"),
    ]
    table = _tier_table(branches, ["r1", "ssd", "n128/games"], [0, 2400, 42], [0.0, 7.2, 18.1])

    buf = io.StringIO()
    Console(file=buf, width=100, force_terminal=False).print(table)
    header, reads, iowait = [line for line in buf.getvalue().splitlines() if line.strip()]

    # Right-aligned cells: each branch's cell ends in the same column on both rows.
    assert reads.index("(98%)") + len("(98%)") == iowait.index("(28%)") + len("(28%)")
    assert reads.index("(2%)") + len("(2%)") == iowait.index("(72%)") + len("(72%)")
    # Header labels sit over their own columns, in order.
    assert header.index("r1") < header.index("ssd") < header.index("n128/games")


def test_next_target_branch_cycles_all_modes_and_clears_at_source():
    from dimergio.collector import _next_target_branch

    branches = [_branch("/a"), _branch("/b", "RO"), _branch("/c", "NC"), _branch("/d")]

    assert _next_target_branch(branches, source_idx=0, current_idx=None) == 1
    assert _next_target_branch(branches, source_idx=0, current_idx=1) == 2
    assert _next_target_branch(branches, source_idx=0, current_idx=2) == 3
    assert _next_target_branch(branches, source_idx=0, current_idx=3) is None
    assert _next_target_branch(branches, source_idx=1, current_idx=None) == 2
    assert _next_target_branch([_branch("/a"), _branch("/b", "RO")], 0, None) == 1


def test_next_target_branch_skips_readonly_filesystems():
    from dimergio.collector import _next_target_branch

    branches = [_branch("/a"), _branch("/b", readonly=True), _branch("/c")]

    assert _next_target_branch(branches, source_idx=0, current_idx=None) == 2
    assert _next_target_branch(branches, source_idx=0, current_idx=2) is None
    assert _next_target_branch([_branch("/a"), _branch("/b", readonly=True)], 0, None) is None


def _move_pool(tmp_path, target_mode):
    a, b = _dirs(tmp_path, "a", "b")
    (tmp_path / "pool").mkdir(exist_ok=True)
    from dimergio.model import Pool

    pool = Pool(mount=tmp_path / "pool", name="TEST", branches=[
        _branch(a),
        _branch(b, target_mode),
    ])
    (a / "data.bin").write_bytes(b"x" * 8)
    return pool


def _plan(pool):
    from dimergio.model import FileAccumulator, MovePlan

    acc = FileAccumulator(path=pool.mount / "data.bin", branch_idx=0, total_reads=1)
    return MovePlan(file=acc, target_branch_idx=1)


def test_mover_allows_ro_target(tmp_path):
    from dimergio.mover import execute_move_plan

    pool = _move_pool(tmp_path, "RO")

    succeeded, failed, *_ = execute_move_plan([_plan(pool)], pool, dry_run=True)

    assert succeeded == 1
    assert failed == 0


def test_mover_refuses_readonly_filesystem_target(tmp_path):
    from dimergio.mover import execute_move_plan

    pool = _move_pool(tmp_path, "RW")
    pool.branches[1].readonly = True

    succeeded, failed, failed_list, operations, _ = execute_move_plan(
        [_plan(pool)], pool, dry_run=True)

    assert succeeded == 0
    assert failed == 1
    assert failed_list == ["data.bin"]
    assert operations[0]["ok"] is False


def test_mover_allows_nc_target(tmp_path):
    from dimergio.mover import execute_move_plan

    pool = _move_pool(tmp_path, "NC")

    succeeded, failed, *_ = execute_move_plan([_plan(pool)], pool, dry_run=True)

    assert succeeded == 1
    assert failed == 0


def test_find_pool_none_returns_none():
    assert pool_mod.find_pool(None) is None


def test_require_pool_none_exits_with_guidance(capsys):
    with pytest.raises(SystemExit) as exc:
        pool_mod.require_pool(None)

    assert exc.value.code == 1
    assert "--pool" in capsys.readouterr().out


def test_watch_parser_pool_defaults_none_outside_pool(tmp_path, monkeypatch):
    from dimergio.cli import build_parser

    monkeypatch.chdir(tmp_path)

    assert build_parser().parse_args(["watch"]).pool is None


def test_sanitize_cwd_recovers_from_deleted_cwd(tmp_path, monkeypatch):
    doomed = tmp_path / "doomed"
    doomed.mkdir()
    monkeypatch.chdir(doomed)
    monkeypatch.setenv("PWD", str(tmp_path))
    shutil.rmtree(doomed)

    sanitize_cwd()

    assert Path(os.getcwd()) == tmp_path.resolve()


def test_sanitize_cwd_noop_when_healthy(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    sanitize_cwd()

    assert Path(os.getcwd()) == tmp_path.resolve()


def test_find_pool_for_cwd_with_broken_cwd_returns_none(tmp_path, monkeypatch):
    doomed = tmp_path / "doomed2"
    doomed.mkdir()
    monkeypatch.chdir(doomed)
    shutil.rmtree(doomed)

    assert pool_mod.find_pool_for_cwd() is None


def test_tracked_maps_direct_branch_path(tmp_path):
    # A non-btrfs branch (subdirectory of its mount) reports paths under
    # the branch itself; tracked() must map them into pool space.
    n128_ai, = _dirs(tmp_path, "n128/ai")
    (n128_ai / "models").mkdir()
    target = n128_ai / "models" / "x.gguf"
    target.write_bytes(b"x")
    pool_mount = tmp_path / "pool"
    pool_mount.mkdir(exist_ok=True)
    pool = Pool(mount=pool_mount, name="T", branches=[_branch(n128_ai, "NC")])
    paths = PoolPaths(pool, MountTable([]), pool_mount)

    assert paths.tracked(target) == pool_mount / "models" / "x.gguf"
    assert paths.branch(pool_mount / "models" / "x.gguf") == 0


def test_branch_prefers_deepest_nested_branch(tmp_path):
    outer, inner = _dirs(tmp_path, "outer", "outer/inner")
    (inner / "data.bin").write_bytes(b"x")
    pool_mount = tmp_path / "pool"
    pool_mount.mkdir(exist_ok=True)
    pool = Pool(mount=pool_mount, name="T", branches=[_branch(outer), _branch(inner)])
    paths = PoolPaths(pool, MountTable([]), pool_mount)

    assert paths.canonical(inner / "data.bin") == pool_mount / "data.bin"
    assert paths.branch(pool_mount / "data.bin") == 1
