from __future__ import annotations

import logging
from pathlib import Path

import yaml

from .config import load as load_config
from .model import FileAccumulator, Pool
from .pool import MountTable, PoolPaths

logger = logging.getLogger(__name__)


def _stats_path(pool: Pool) -> Path:
    state_dir = Path(load_config()["state_dir"]).expanduser()
    return state_dir / f"{pool.name}.yaml"


def load_stats(pool: Pool) -> dict[str, dict]:
    path = _stats_path(pool)
    try:
        data = yaml.safe_load(path.read_text())
        if data is None:
            return {}
        return data.get("files", {})
    except (OSError, yaml.YAMLError) as e:
        logger.info("no stats file at %s: %s", path, e)
        return {}


def load_accumulators(pool: Pool) -> dict[Path, FileAccumulator]:
    raw = load_stats(pool)
    paths = PoolPaths(pool, MountTable.read(), pool.mount)
    result: dict[Path, FileAccumulator] = {}
    for rel_str, entry in raw.items():
        full_path = pool.mount / rel_str
        branch_idx = paths.branch(full_path)
        if branch_idx is None:
            logger.warning("stats: %s is not on any branch — skipping", full_path)
            continue
        acc = FileAccumulator(
            path=full_path,
            branch_idx=branch_idx,
            total_reads=entry.get("reads", 0),
            write_count=entry.get("writes", 0),
            iowait_debt=entry.get("iowait_debt", 0.0),
        )
        result[full_path] = acc
    return result


def merge_stats(
    existing: dict[str, dict],
    accumulators: dict[Path, FileAccumulator],
    pool: Pool,
) -> dict[str, dict]:
    result = dict(existing)
    for acc in accumulators.values():
        try:
            rel = str(acc.path.relative_to(pool.mount))
        except ValueError:
            logger.warning("stats: %s is outside the pool — skipping", acc.path)
            continue
        if rel in result:
            old = result[rel]
            old["reads"] = old.get("reads", 0) + acc.total_reads
            old["writes"] = old.get("writes", 0) + acc.write_count
            old["iowait_debt"] = old.get("iowait_debt", 0.0) + acc.iowait_debt
        else:
            result[rel] = {
                "reads": acc.total_reads,
                "writes": acc.write_count,
                "iowait_debt": acc.iowait_debt,
            }
    return result


def save_stats(pool: Pool, stats: dict[str, dict]) -> bool:
    path = _stats_path(pool)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"files": stats}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(yaml.dump(data, default_flow_style=False, sort_keys=True))
        tmp.replace(path)
        logger.info("saved stats to %s (%d files)", path, len(stats))
        return True
    except OSError as e:
        logger.warning("failed to save stats to %s: %s", path, e)
        return False
