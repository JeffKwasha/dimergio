"""Stats persistence: branch identity is resolved, never guessed."""

import logging

import yaml

from dimergio import stats
from dimergio.model import Branch, FileAccumulator, Pool


def _pool(tmp_path):
    branches = []
    for name in ("a", "b"):
        path = tmp_path / name
        path.mkdir(parents=True, exist_ok=True)
        branches.append(Branch(path=path, device="dm-0", rotational=True))
    (tmp_path / "pool").mkdir(exist_ok=True)
    return Pool(mount=tmp_path / "pool", name="TEST", branches=branches)


def _write_stats(tmp_path, files):
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    (state_dir / "TEST.yaml").write_text(yaml.dump({"files": files}))
    return state_dir


def test_load_accumulators_resolves_real_branch(tmp_path, monkeypatch):
    pool = _pool(tmp_path)
    (pool.branches[1].path / "data.bin").write_bytes(b"x")
    state_dir = _write_stats(tmp_path, {
        "data.bin": {"reads": 5, "writes": 1, "iowait_debt": 0.5},
        "ghost.bin": {"reads": 2, "writes": 0, "iowait_debt": 0.0},
    })
    monkeypatch.setattr(stats, "load_config", lambda: {"state_dir": str(state_dir)})

    accs = stats.load_accumulators(pool)

    assert list(accs) == [pool.mount / "data.bin"]
    acc = accs[pool.mount / "data.bin"]
    assert acc.branch_idx == 1
    assert acc.total_reads == 5


def test_merge_stats_accumulates_by_pool_relative_path(tmp_path):
    pool = _pool(tmp_path)
    existing = {"data.bin": {"reads": 5, "writes": 1, "iowait_debt": 0.5}}
    acc = FileAccumulator(path=pool.mount / "data.bin", branch_idx=1, total_reads=2, write_count=0, iowait_debt=0.25)

    merged = stats.merge_stats(existing, {acc.path: acc}, pool)

    assert merged == {"data.bin": {"reads": 7, "writes": 1, "iowait_debt": 0.75}}


def test_merge_stats_skips_out_of_pool_accumulator(tmp_path, caplog):
    pool = _pool(tmp_path)
    outside = FileAccumulator(path=tmp_path / "elsewhere" / "outside.bin", branch_idx=0, total_reads=3)

    with caplog.at_level(logging.WARNING, logger="dimergio.stats"):
        merged = stats.merge_stats({}, {outside.path: outside}, pool)

    assert merged == {}
    assert "outside.bin" in caplog.text


def test_save_stats_is_atomic(tmp_path, monkeypatch):
    pool = _pool(tmp_path)
    state_dir = tmp_path / "state"
    monkeypatch.setattr(stats, "load_config", lambda: {"state_dir": str(state_dir)})

    assert stats.save_stats(pool, {"data.bin": {"reads": 1, "writes": 0, "iowait_debt": 0.0}})

    assert (state_dir / "TEST.yaml").exists()
    assert not (state_dir / "TEST.tmp").exists()
    assert yaml.safe_load((state_dir / "TEST.yaml").read_text()) == {
        "files": {"data.bin": {"reads": 1, "writes": 0, "iowait_debt": 0.0}}
    }
