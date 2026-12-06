from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# Normalization floor for iowait-per-MB cost comparison, not a physical constant.
SSD_BLOCK_BYTES = 128 * 1024

SPEED_COLORS = {"hdd": "blue", "ssd": "cyan", "nvme": "green"}


def speed_color(speed_class: str) -> str:
    return SPEED_COLORS.get(speed_class, "white")


def effective_size_bytes(sz: int) -> int:
    return max(SSD_BLOCK_BYTES, ((sz + SSD_BLOCK_BYTES - 1) // SSD_BLOCK_BYTES) * SSD_BLOCK_BYTES)


def fmt_bytes(b: int) -> str:
    if b >= 1 << 30:
        return f"{b / (1<<30):.1f}GB"
    if b >= 1 << 20:
        return f"{b / (1<<20):.0f}MB"
    if b >= 1 << 10:
        return f"{b / (1<<10):.0f}KB"
    return f"{b}B"


def fmt_si(value: float) -> str:
    """Compact SI count for aligned display: 999 -> '999', 2400 -> '2.4K'."""
    v = float(value)
    for unit in ("", "K", "M", "B", "T"):
        if abs(v) < 1000 or unit == "T":
            return f"{v:.0f}" if not unit else f"{v:.1f}{unit}"
        v /= 1000
    return f"{v:.1f}T"  # unreachable; the loop always returns at T


SPEED_WEIGHTS = {"nvme": 10, "ssd": 4, "hdd": 1}


def speed_class_for(device: str, rotational: bool) -> str:
    """Tier for a branch's backing device.

    The rotational flag is trustworthy; names only separate NVMe from other
    flash (both report rotational=0). md arrays stay conservative.
    """
    if device.startswith("md"):
        return "hdd"
    if rotational:
        return "hdd"
    return "nvme" if device.startswith("nvme") else "ssd"


@dataclass(slots=True)
class Branch:
    path: Path
    device: str           # kernel device name, e.g. "dm-3" or "nvme0n1p1"
    rotational: bool      # True = HDD, False = SSD/NVMe
    mode: str = "RW"      # mergerfs branch mode: RW | RO | NC
    readonly: bool = False  # underlying filesystem mounted read-only
    total_bytes: int = 0
    free_bytes: int = 0
    speed_class: str = "hdd"
    speed_weight: int = 1


def _relative_label(rel: Path) -> str:
    name = rel.name
    for suffix in ("_games", "_nvme", "_ssd", "_r1", "_r2"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
            break
    stripped = name if name else rel.name
    return stripped if rel.parent == Path(".") else f"{rel.parent}/{stripped}"


@dataclass(slots=True)
class Pool:
    mount: Path
    name: str
    branches: list[Branch] = field(default_factory=list)

    def labels(self) -> list[str]:
        """Unique display labels in branch order; never identity.

        Derived from each branch path relative to the branches' common
        prefix (its parent when a branch equals the prefix), so a branch
        nested under a shared directory keeps its provenance:
        ``/mnt/@/n128/ai`` labels as ``n128/ai``, not ``ai``.
        """
        if not self.branches:
            return []
        paths = [b.path for b in self.branches]
        try:
            common = Path(os.path.commonpath(paths))
        except ValueError:
            common = paths[0].parent
        base = common.parent if any(p == common for p in paths) else common

        seen: dict[str, int] = {}
        labels: list[str] = []
        for path in paths:
            try:
                rel = path.relative_to(base)
            except ValueError:
                rel = Path(path.name)
            label = _relative_label(rel)
            count = seen.get(label, 0) + 1
            seen[label] = count
            labels.append(label if count == 1 else f"{label}#{count}")
        return labels


@dataclass(slots=True)
class ReadEvent:
    file_path: Path
    pid: int
    process_name: str
    uid: int
    gid: int
    timestamp: float
    branch_idx: int


@dataclass(slots=True)
class FileAccumulator:
    path: Path
    branch_idx: int
    total_reads: int = 0
    write_count: int = 0
    first_seen: float = 0.0
    last_seen: float = 0.0
    iowait_debt: float = 0.0
    target_branch_idx: int | None = None
    # Display label (symlink rel path when one points here); ``path`` stays real.
    display_name: str = ""

    def observe(self, ts: float) -> None:
        self.observe_n(ts, 1)

    def observe_n(self, ts: float, n: int) -> None:
        self.total_reads += n
        if not self.first_seen:
            self.first_seen = ts
        self.last_seen = ts

    def charge(self, seconds: float) -> None:
        self.iowait_debt += seconds


@dataclass(slots=True)
class PidStat:
    pid: int
    process_name: str
    read_count: int = 0
    write_count: int = 0
    first_seen: float = 0.0
    last_seen: float = 0.0
    total_iowait_sec: float = 0.0
    tracked: bool = False
    exited: bool = False


@dataclass(slots=True)
class MoveEntry:
    pool_path: str
    source_branch: str
    target_branch: str
    original_basename: str
    renamed_basename: str
    moved_at: str           # ISO-8601
    file_size: int
    verified_working: bool | None = None


@dataclass(slots=True)
class MovePlan:
    file: FileAccumulator
    target_branch_idx: int
