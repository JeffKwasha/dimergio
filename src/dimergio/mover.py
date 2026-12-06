from __future__ import annotations

import hashlib
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

from .model import MoveEntry, MovePlan, Pool, fmt_bytes
from .pool import MountTable, PoolPaths
from .state import StateManager


class VerifyError(OSError):
    """SHA256 verification of a copied file failed."""


def _chown_like(src: Path, dst: Path) -> None:
    """Best-effort ownership clone: dst takes src's uid/gid.

    As root this always lands; unprivileged it succeeds for the
    caller's own uid and any group they belong to, and is ignored
    otherwise. Mode and timestamps already arrive via copy2.
    """
    st = src.stat()
    try:
        os.chown(dst, st.st_uid, st.st_gid)
    except PermissionError:
        pass


def _resolve_source(pool: Pool, src_branch, rel: Path, paths: PoolPaths) -> tuple[Path, Path]:
    """Return (real source path, canonical rel path) for a move.

    Offline/preloaded data may hold symlink paths, but a symlink itself is
    never moved: resolve it to the real file and take that canonical rel path.
    """
    src_path = src_branch.path / rel
    if not src_path.is_symlink() and src_path.exists():
        return src_path, rel
    canonical = paths.canonical(src_path)
    if canonical is None:
        return src_path, rel
    return src_path.resolve(), canonical.relative_to(pool.mount)


def execute_move_plan(
    plans: list[MovePlan],
    pool: Pool,
    prefix: str = "_dimergio_",
    verify: bool = False,
    dry_run: bool = False,
) -> tuple[int, int, list[str], list[dict], int]:
    state = StateManager(pool)
    labels = pool.labels()
    paths = PoolPaths(pool, MountTable.read(), pool.mount)
    total = len(plans)
    succeeded = 0
    failed: list[str] = []
    operations: list[dict] = []
    total_bytes = 0

    print(f"\nExecuting {total} moves...\n")

    for i, plan in enumerate(plans, 1):
        rel = plan.file.path.relative_to(pool.mount)
        label = plan.file.display_name or plan.file.path.name
        if plan.file.branch_idx is None or plan.file.branch_idx < 0 or plan.file.branch_idx >= len(pool.branches):
            print(f"  {i}/{total} \u2717 {label:<50s}  unresolvable source branch (path recorded via a symlink/ghost path — re-run watch to re-track)")
            failed.append(str(rel))
            continue
        if plan.target_branch_idx is None or plan.target_branch_idx < 0 or plan.target_branch_idx >= len(pool.branches):
            print(f"  {i}/{total} \u2717 {label:<50s}  invalid target branch index")
            failed.append(str(rel))
            continue
        src_branch = pool.branches[plan.file.branch_idx]
        dst_branch = pool.branches[plan.target_branch_idx]
        src_label = labels[plan.file.branch_idx]
        dst_label = labels[plan.target_branch_idx]

        if dst_branch.readonly:
            print(f"  {i}/{total} ✗ {label:<50s}  target branch {dst_branch.path} is on a read-only filesystem")
            failed.append(str(rel))
            operations.append({"pool_path": str(rel), "src_idx": plan.file.branch_idx, "dst_idx": plan.target_branch_idx, "bytes": 0, "ok": False})
            continue

        # Resolve symlinks to the real file; live sessions track canonical paths.
        src_path, canonical_rel = _resolve_source(pool, src_branch, rel, paths)
        dst_path = dst_branch.path / canonical_rel

        if not src_path.exists():
            print(f"  {i}/{total} \u2717 {label:<50s}  source not found: {src_path} (stale or recorded via a symlink — re-run watch to re-track)")
            failed.append(str(rel))
            operations.append({"pool_path": str(rel), "src_idx": plan.file.branch_idx, "dst_idx": plan.target_branch_idx, "bytes": 0, "ok": False})
            continue

        if dry_run:
            print(f"  {i}/{total} dry-run {label:<50s}  {src_label} \u2192 {dst_label}")
            succeeded += 1
            continue

        try:
            entry = _copy_and_rename(src_path, dst_path, prefix, state, str(rel), src_branch.path, dst_branch.path, verify)

            copied = entry.file_size
            total_bytes += copied
            operations.append({"pool_path": str(rel), "src_idx": plan.file.branch_idx, "dst_idx": plan.target_branch_idx, "bytes": copied, "ok": True})
            print(f"  {i}/{total} \u2713 {label:<50s}  {src_label} \u2192 {dst_label}  {fmt_bytes(copied)}")
            succeeded += 1

        except OSError as e:
            if dst_path.exists():
                dst_path.unlink(missing_ok=True)
            print(f"  {i}/{total} \u2717 {label:<50s}  {e}")
            failed.append(str(rel))
            operations.append({"pool_path": str(rel), "src_idx": plan.file.branch_idx, "dst_idx": plan.target_branch_idx, "bytes": 0, "ok": False})

    print()
    if succeeded:
        print(f"Done: {succeeded} moved, {len(failed)} failed.")
        if not dry_run:
            print(f"Original files renamed with prefix '{prefix}'.")
            print()
            print("Restart your program and test. If everything works, run:")
            print(f"  dimergio cleanup --pool {pool.mount} -d")
    else:
        print("No files were moved.")

    return succeeded, len(failed), failed, operations, total_bytes



def _copy_and_rename(
    src_path: Path,
    dst_path: Path,
    prefix: str,
    state: StateManager,
    pool_path: str,
    src_branch: Path,
    dst_branch: Path,
    verify: bool,
) -> MoveEntry:
    if not dst_path.parent.exists():
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copymode(src_path.parent, dst_path.parent)
            shutil.copystat(src_path.parent, dst_path.parent)
        except OSError:
            pass
        _chown_like(src_path.parent, dst_path.parent)

    shutil.copy2(src_path, dst_path)
    _chown_like(src_path, dst_path)

    src_stat = src_path.stat()
    dst_stat = dst_path.stat()
    if dst_stat.st_size != src_stat.st_size:
        raise OSError(f"size mismatch: {dst_stat.st_size} != {src_stat.st_size}")

    if verify:
        src_hash = _hash_file(src_path)
        dst_hash = _hash_file(dst_path)
        if src_hash != dst_hash:
            raise VerifyError(f"SHA256 mismatch: {src_path} != {dst_path}")

    renamed_name = f"{prefix}{src_path.name}"
    renamed_path = src_path.parent / renamed_name
    if renamed_path.exists():
        raise OSError(f"renamed target already exists: {renamed_path}")
    src_path.rename(renamed_path)

    entry = MoveEntry(
        pool_path=pool_path,
        source_branch=str(src_branch),
        target_branch=str(dst_branch),
        original_basename=src_path.name,
        renamed_basename=renamed_name,
        moved_at=datetime.now(tz=timezone.utc).isoformat(),
        file_size=dst_stat.st_size,
    )
    state.add(entry)
    return entry


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()
