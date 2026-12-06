"""State v2: branch-path identity, migration, quarantine, destructive safety."""

import argparse
import json
import logging
from dataclasses import asdict
from typing import Any

import pytest

from dimergio import cli
from dimergio.model import Branch, FileAccumulator, MoveEntry, MovePlan, Pool
from dimergio.mover import execute_move_plan
from dimergio.state import StateManager, StateVersionError


def _pool(tmp_path, branch_names=("r1_ai", "ssd_ai")):
    branches = []
    for name in branch_names:
        path = tmp_path / name
        path.mkdir(parents=True, exist_ok=True)
        branches.append(Branch(path=path, device="dm-0", rotational=True))
    (tmp_path / "pool").mkdir(exist_ok=True)
    return Pool(mount=tmp_path / "pool", name="TEST", branches=branches)


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    directory = tmp_path / "state"
    directory.mkdir(exist_ok=True)
    monkeypatch.setattr("dimergio.state.load_config", lambda: {"state_dir": str(directory)})
    return directory


def _entry(**kw: Any):
    fields: dict[str, Any] = dict(
        pool_path="models/x.gguf",
        source_branch="r1_ai",
        target_branch="ssd_ai",
        original_basename="x.gguf",
        renamed_basename="_dimergio_x.gguf",
        moved_at="2026-01-01T00:00:00+00:00",
        file_size=8,
        verified_working=None,
    )
    fields.update(kw)
    return MoveEntry(**fields)


def _write_state(state_dir, data):
    path = state_dir / "state.test.json"
    path.write_text(json.dumps(data))
    return path


def test_v1_unique_basenames_migrate_to_paths(tmp_path, state_dir):
    pool = _pool(tmp_path)
    _write_state(state_dir, {"moved_files": [asdict(_entry())]})

    (loaded,) = StateManager(pool).all()

    assert loaded.source_branch == str(pool.branches[0].path)
    assert loaded.target_branch == str(pool.branches[1].path)


def test_v1_ambiguous_basename_stays_unresolved(tmp_path, state_dir):
    pool = _pool(tmp_path, ("n128/games", "n2/games"))
    _write_state(state_dir, {"moved_files": [asdict(_entry(source_branch="games", target_branch="games"))]})

    (loaded,) = StateManager(pool).all()

    assert loaded.source_branch == "games"
    assert loaded.target_branch == "games"


def test_v1_unknown_basename_stays_unresolved(tmp_path, state_dir):
    pool = _pool(tmp_path)
    _write_state(state_dir, {"moved_files": [asdict(_entry(source_branch="ghost"))]})

    (loaded,) = StateManager(pool).all()

    assert loaded.source_branch == "ghost"


def test_corrupt_state_is_quarantined_never_overwritten(tmp_path, state_dir, caplog):
    pool = _pool(tmp_path)
    path = _write_state(state_dir, {"moved_files": []})
    path.write_text("{not json")

    with caplog.at_level(logging.WARNING, logger="dimergio.state"):
        manager = StateManager(pool)

    assert manager.all() == []
    assert not path.exists()
    (quarantined,) = list(state_dir.glob("state.test.corrupt.*.json"))
    assert quarantined.read_text() == "{not json"
    assert "quarantined" in caplog.text


def test_future_version_is_refused_and_preserved(tmp_path, state_dir):
    pool = _pool(tmp_path)
    path = _write_state(state_dir, {"version": 3, "moved_files": []})
    before = path.read_text()

    with pytest.raises(StateVersionError):
        StateManager(pool)

    assert path.read_text() == before


def test_mark_verified_and_remove_by_entry_object(tmp_path, state_dir):
    pool = _pool(tmp_path)
    manager = StateManager(pool)
    first = _entry(pool_path="a.bin")
    second = _entry(pool_path="a.bin", file_size=9)
    manager.add(first)
    manager.add(second)

    manager.mark_verified(second, True)

    entries = StateManager(pool).all()
    assert entries[0].verified_working is None
    assert entries[1].verified_working is True

    manager.remove(second)
    assert [e.file_size for e in StateManager(pool).all()] == [8]


def _resolved_entry(pool):
    return _entry(
        source_branch=str(pool.branches[0].path),
        target_branch=str(pool.branches[1].path),
    )


def test_undo_missing_original_keeps_copy_and_state(tmp_path, state_dir):
    pool = _pool(tmp_path)
    manager = StateManager(pool)
    entry = _resolved_entry(pool)
    manager.add(entry)
    copy = pool.branches[1].path / "models" / "x.gguf"
    copy.parent.mkdir(parents=True)
    copy.write_bytes(b"x" * 8)

    cli._undo_one(pool, entry, manager)

    assert copy.exists()
    assert [e.pool_path for e in StateManager(pool).all()] == ["models/x.gguf"]


def test_undo_restores_original_and_removes_copy_and_entry(tmp_path, state_dir):
    pool = _pool(tmp_path)
    manager = StateManager(pool)
    entry = _resolved_entry(pool)
    manager.add(entry)
    src_dir = pool.branches[0].path / "models"
    src_dir.mkdir(parents=True)
    (src_dir / "_dimergio_x.gguf").write_bytes(b"x" * 8)
    copy = pool.branches[1].path / "models" / "x.gguf"
    copy.parent.mkdir(parents=True)
    copy.write_bytes(b"x" * 8)

    cli._undo_one(pool, entry, manager)

    assert (src_dir / "x.gguf").exists()
    assert not copy.exists()
    assert StateManager(pool).all() == []


def test_cleanup_missing_original_stays_pending(tmp_path, state_dir, monkeypatch, capsys):
    pool = _pool(tmp_path)
    manager = StateManager(pool)
    manager.add(_resolved_entry(pool))
    monkeypatch.setattr(cli, "require_pool", lambda _: pool)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    args = argparse.Namespace(pool=str(pool.mount), all=True, days=0)

    cli.cmd_cleanup(args)

    (loaded,) = StateManager(pool).all()
    assert loaded.verified_working is None
    assert "left pending" in capsys.readouterr().out


def test_mover_records_branch_paths(tmp_path, state_dir):
    pool = _pool(tmp_path)
    (pool.branches[0].path / "x.gguf").write_bytes(b"x" * 8)
    acc = FileAccumulator(path=pool.mount / "x.gguf", branch_idx=0, total_reads=1)
    plan = MovePlan(file=acc, target_branch_idx=1)

    succeeded, failed, *_ = execute_move_plan([plan], pool)

    assert (succeeded, failed) == (1, 0)
    (loaded,) = StateManager(pool).all()
    assert loaded.source_branch == str(pool.branches[0].path)
    assert loaded.target_branch == str(pool.branches[1].path)
    saved = json.loads((state_dir / "state.test.json").read_text())
    assert saved["version"] == 2
