from __future__ import annotations

import glob
import logging
import os
import re
import sys
from collections.abc import Container
from dataclasses import dataclass
from pathlib import Path

from .model import SPEED_WEIGHTS, Branch, Pool, speed_class_for
from .state import StateManager

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Mount:
    source: str
    mountpoint: Path
    fstype: str
    subvol: str = ""


_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")


class MountTable:
    """All host-mount facts from /proc/mounts, read once per session.

    Mountpoints are matched by longest prefix: a path inside a mount —
    including a branch that is a subdirectory of its mount — belongs to
    that mount. Duplicate mountpoints (stacked mounts) collapse to the
    last entry.
    """

    def __init__(self, mounts: list[Mount]):
        by_mountpoint = {m.mountpoint: m for m in mounts}
        self._mounts = list(by_mountpoint.values())
        self._resolved = [(m.mountpoint.resolve(), m) for m in self._mounts]

    @classmethod
    def read(cls, proc_mounts: Path = Path("/proc/mounts")) -> MountTable:
        mounts: list[Mount] = []
        with open(proc_mounts) as f:
            for line in f:
                parts = line.split()
                if len(parts) < 4:
                    continue
                subvol = ""
                for opt in parts[3].split(","):
                    if opt.startswith("subvol="):
                        subvol = opt[len("subvol="):]
                        break
                mounts.append(Mount(
                    source=cls._unescape(parts[0]),
                    mountpoint=Path(cls._unescape(parts[1])),
                    fstype=parts[2],
                    subvol=subvol,
                ))
        return cls(mounts)

    @staticmethod
    def _unescape(text: str) -> str:
        return _OCTAL_ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), text)

    def mount_for(self, path: Path) -> Mount | None:
        resolved = path.resolve()
        best: Mount | None = None
        best_depth = -1
        for mountpoint, mount in self._resolved:
            if _rel(resolved, mountpoint) is not None and len(mountpoint.parts) > best_depth:
                best, best_depth = mount, len(mountpoint.parts)
        return best

    def device_for(self, path: Path) -> str | None:
        mount = self.mount_for(path)
        return _device_name(mount.source) if mount else None

    def volume_roots(self, branches: list[Branch]) -> list[tuple[Path, Path]]:
        """(volume root, subvolume-relative prefix) per btrfs branch.

        fatrace reports through the volume mount (the filesystem's
        top-level subvolume); a branch inside a subvolume mount maps
        through the subvolume prefix plus its offset inside the mount.
        """
        result: list[tuple[Path, Path]] = []
        for branch in branches:
            branch_mount = self.mount_for(branch.path)
            if branch_mount is None or not branch_mount.subvol:
                continue
            vol = next(
                (m for m in self._mounts if m.source == branch_mount.source and m.subvol in ("", "/")),
                None,
            )
            if vol is None:
                continue
            sub_rel = Path(branch_mount.subvol).relative_to("/")
            inner = _rel(branch.path.resolve(), branch_mount.mountpoint.resolve()) or Path(".")
            result.append((vol.mountpoint, sub_rel / inner))
        return result

    def mergerfs_mountpoints(self) -> list[Mount]:
        return [m for m in self._mounts if m.fstype == "fuse.mergerfs"]


def _is_under(path: Path, root: Path) -> bool:
    return _rel(path, root) is not None


def _rel(path: Path, root: Path) -> Path | None:
    try:
        return path.relative_to(root)
    except ValueError:
        return None


def _device_name(device_path: str, dev_root: Path = Path("/dev")) -> str | None:
    """Kernel device name for a mount source; by-uuid/dm symlinks resolve first."""
    if not _is_under(Path(device_path), dev_root):
        return None
    try:
        resolved = Path(device_path).resolve()
    except OSError:
        resolved = Path(device_path)
    return resolved.name or None


def _rotational(device: str, sys: Path = Path("/sys")) -> bool:
    """Whether the device spins. Partitions keep their queue on the parent disk."""
    queue = sys / "block" / device / "queue" / "rotational"
    if not queue.exists():
        try:
            parent = (sys / "class" / "block" / device).resolve().parent.name
        except OSError:
            parent = ""
        if parent and parent != "block":
            queue = sys / "block" / parent / "queue" / "rotational"
    try:
        return queue.read_text().strip() == "1"
    except OSError:
        return True


def branch_devices(branch_path: Path, mounts: MountTable) -> list[str]:
    """Every device backing the mount; a multi-device btrfs pool reports all members."""
    device = mounts.device_for(branch_path)
    if device is None:
        return []

    try:
        fsid_dirs = list(Path("/sys/fs/btrfs").iterdir())
    except OSError:
        return [device]
    for fsid_dir in fsid_dirs:
        devices_dir = fsid_dir / "devices"
        if not devices_dir.is_dir():
            continue
        if (devices_dir / device).exists():
            return sorted(d.name for d in devices_dir.iterdir() if d.is_dir())
    return [device]


def io_domains(branches: list[Branch], mounts: MountTable) -> tuple[list[list[str]], list[int]]:
    """Group branches by the set of block devices that back them.

    Branches sharing a btrfs pool contend for one device queue. Returns
    (domain device lists, branch-to-domain index).
    """
    by_devices: dict[tuple[str, ...], int] = {}
    domains: list[list[str]] = []
    branch_to_domain: list[int] = []

    for branch in branches:
        devices = branch_devices(branch.path, mounts)
        key = tuple(devices)
        idx = by_devices.get(key)
        if idx is None:
            idx = len(domains)
            domains.append(devices)
            by_devices[key] = idx
        branch_to_domain.append(idx)

    return domains, branch_to_domain


def volume_mounts(pool: Pool, mounts: MountTable) -> list[tuple[Path, Path]]:
    """Correlate each branch's subvolume with its parent btrfs volume mount.

    fatrace reports through the volume mount, the pool through the subvolume
    mount; returns [(vol_root, subvol_rel)].
    """
    return mounts.volume_roots(pool.branches)


def remap_volume_path(path: Path, mounts: list[tuple[Path, Path]], pool_mount: Path) -> Path | None:
    for vol_root, subvol_rel in mounts:
        rel = _rel(subvol_rel, Path("/"))
        if rel is None:
            continue
        prefix = vol_root / rel
        pool_rel_path = _rel(path, prefix)
        if pool_rel_path is not None:
            return pool_mount / pool_rel_path
    return None


def canonical_pool_path(pool: Pool, path: Path, cache: dict[Path, Path | None] | None = None) -> Path | None:
    """Real file's pool-space location: symlinks resolved, branch paths mapped
    back to the pool equivalent, None when the path escapes the pool.
    """
    if cache is not None and path in cache:
        return cache[path]

    try:
        real = path.resolve()
    except OSError:
        real = path

    result: Path | None = None
    if _is_under(real, pool.mount):
        result = real
    else:
        for branch in pool.branches:
            rel = _rel(real, branch.path)
            if rel is not None:
                result = pool.mount / rel
                break

    if cache is not None:
        cache[path] = result
    return result


def resolve_tracked(
    pool: Pool,
    path: Path,
    data_path: Path,
    mounts: list[tuple[Path, Path]] = (),
    extra_targets: Container[Path] = (),
) -> Path | None:
    """Map an observed path to its tracked pool-space canonical path.

    Paths under ``data_path`` are tracked whatever they resolve to; paths
    reported elsewhere are remapped from the volume mount and accepted only
    when they land under ``data_path`` or in ``extra_targets``.
    """
    if _is_under(path, data_path):
        return canonical_pool_path(pool, path)

    source = remap_volume_path(path, mounts, pool.mount) if mounts else None
    if source is None:
        if not _is_under(path, pool.mount):
            return None
        source = path

    canonical = canonical_pool_path(pool, source)
    if canonical is None:
        return None
    if _is_under(canonical, data_path) or canonical in extra_targets:
        return canonical
    return None


def branch_holding(pool: Pool, path: Path, cache: dict[Path, int | None] | None = None) -> int | None:
    """Branch index holding ``path``, or None when no branch really does.

    Symlink/mergerfs artifact paths have no real location; callers drop them
    rather than blaming the wrong device.
    """
    if cache is not None and path in cache:
        return cache[path]

    idx: int | None = None
    rel = _rel(path, pool.mount)
    if rel is not None:
        for i, branch in enumerate(pool.branches):
            if (branch.path / rel).exists():
                idx = i
                break

    if cache is not None:
        cache[path] = idx
    return idx


def pool_rel(path: Path, mount: Path) -> str:
    rel = _rel(path, mount)
    return str(rel) if rel is not None else path.name


@dataclass(frozen=True, slots=True)
class BranchSpec:
    path: Path
    mode: str = "RW"


_MODE_SUFFIX_RE = re.compile(r"^(RW|RO|NC)(?:,[0-9]+[BbKkMmGgTt]?)?$")


def parse_branch_spec(spec: str) -> list[BranchSpec]:
    """Parse a mergerfs branch spec into (path, mode) pairs.

    Tokens are colon-separated; each token's last ``=`` introduces an
    optional ``MODE[,SIZE]`` suffix, stripped only when it validates.
    Path portions are glob-expanded and realpath'd; non-directories are
    skipped with a warning (as mergerfs does). A glob with no matches
    yields its literal path.
    """
    specs: list[BranchSpec] = []
    seen: set[Path] = set()
    for token in spec.split(":"):
        if not token:
            continue
        path_part, sep, suffix = token.rpartition("=")
        match = _MODE_SUFFIX_RE.match(suffix) if sep else None
        mode = match.group(1) if match else "RW"
        pattern = path_part if match else token
        for matched in sorted(glob.glob(pattern)) or [pattern]:
            path = Path(matched)
            resolved = path.resolve() if path.exists() else path
            if resolved in seen:
                continue
            if resolved.exists() and not resolved.is_dir():
                logger.warning("branch %s is not a directory — skipping", resolved)
                continue
            seen.add(resolved)
            specs.append(BranchSpec(path=resolved, mode=mode))
    return specs


def _runtime_config(mountpoint: Path) -> tuple[str, str] | None:
    """(fsname, branch spec) from a live pool's .mergerfs xattrs, or None."""
    pseudo = mountpoint / ".mergerfs"
    try:
        branches = os.getxattr(pseudo, "user.mergerfs.branches")
    except OSError:
        return None
    try:
        name = os.getxattr(pseudo, "user.mergerfs.fsname").decode("utf-8", errors="replace")
    except OSError:
        name = ""
    return (name or mountpoint.name, branches.decode("utf-8", errors="replace"))


def _build_pool(mountpoint: Path, name: str, specs: list[BranchSpec], mounts: MountTable) -> Pool | None:
    branches: list[Branch] = []
    for spec in specs:
        bp = spec.path
        if not bp.exists():
            logger.warning("pool %s: branch %s does not exist — skipping", mountpoint, bp)
            continue
        dev = mounts.device_for(bp)
        rotational = _rotational(dev) if dev else True
        speed_class = speed_class_for(dev or "", rotational)

        try:
            sv = os.statvfs(bp)
            total = sv.f_frsize * sv.f_blocks
            free = sv.f_frsize * sv.f_bavail
        except OSError:
            total = 0
            free = 0

        branches.append(Branch(
            path=bp,
            device=dev or "",
            rotational=rotational,
            mode=spec.mode,
            total_bytes=total,
            free_bytes=free,
            speed_class=speed_class,
            speed_weight=SPEED_WEIGHTS[speed_class],
        ))

    if not branches:
        logger.error("pool %s: no usable branches", mountpoint)
        return None
    return Pool(mount=mountpoint, name=name.upper(), branches=branches)


def _parse_cmdline(args: list[str]) -> tuple[Path, str, str] | None:
    """(mountpoint, fsname, branch spec) from a mergerfs argv, or None.

    Option arguments (`-o` values, flags) may precede the positionals;
    of the positional tokens the last is the mountpoint and everything
    before it, joined by `:`, is the branch spec. `-o mountpoint=` /
    `-o branches=` override the positional forms.
    """
    positionals: list[str] = []
    opts: dict[str, str] = {}
    i = 1
    while i < len(args):
        tok = args[i]
        if tok == "-o" and i + 1 < len(args):
            value = args[i + 1]
            i += 2
        elif tok.startswith("-o") and len(tok) > 2:
            value = tok[2:].lstrip("=")
            i += 1
        elif tok.startswith("-"):
            i += 1
            continue
        else:
            positionals.append(tok)
            i += 1
            continue
        for part in value.split(","):
            if "=" in part:
                key, _, val = part.partition("=")
                opts[key] = val

    mountpoint = opts.get("mountpoint")
    if mountpoint:
        spec_tokens = positionals
    elif len(positionals) >= 2:
        mountpoint = positionals[-1]
        spec_tokens = positionals[:-1]
    else:
        return None

    spec = opts.get("branches") or ":".join(spec_tokens)
    if not mountpoint or not spec:
        return None
    return Path(mountpoint), opts.get("fsname") or Path(mountpoint).name, spec


def _cmdline_pools(mounts: MountTable, proc_root: Path = Path("/proc")) -> dict[str, Pool]:
    pools: dict[str, Pool] = {}
    specs_by_mount: dict[str, str] = {}
    for proc_dir in sorted(proc_root.iterdir(), key=lambda p: int(p.name) if p.name.isdigit() else -1):
        if not proc_dir.name.isdigit():
            continue
        try:
            cmdline = (proc_dir / "cmdline").read_bytes()
        except OSError:
            continue
        args = [a.decode("utf-8", errors="replace") for a in cmdline.split(b"\x00") if a]
        if not args or "mergerfs" not in Path(args[0]).name:
            continue
        parsed = _parse_cmdline(args)
        if parsed is None:
            continue
        mount_path, name, spec = parsed
        key = str(mount_path.resolve())
        if key in specs_by_mount:
            if specs_by_mount[key] != spec:
                logger.warning("conflicting mergerfs branch specs for %s — keeping the first", mount_path)
            continue
        pool = _build_pool(mount_path.resolve(), name, parse_branch_spec(spec), mounts)
        if pool is not None:
            pools[key] = pool
            specs_by_mount[key] = spec
    return pools


def discover_pools(mounts: MountTable | None = None) -> list[Pool]:
    """All mergerfs pools: live runtime config first, cmdline scan as fallback."""
    mounts = mounts or MountTable.read()
    pools: dict[str, Pool] = {}

    for mount in mounts.mergerfs_mountpoints():
        config = _runtime_config(mount.mountpoint)
        if config is None:
            continue
        name, spec = config
        pool = _build_pool(mount.mountpoint.resolve(), name, parse_branch_spec(spec), mounts)
        if pool is not None:
            pools[str(pool.mount)] = pool

    for key, pool in _cmdline_pools(mounts).items():
        pools.setdefault(key, pool)

    return list(pools.values())


def find_pool(mount_point: str | Path) -> Pool | None:
    target = Path(mount_point).resolve()
    for pool in discover_pools():
        if pool.mount == target:
            return pool
    return None


def find_pool_for_cwd() -> Pool | None:
    cwd = Path.cwd().resolve()
    for pool in discover_pools():
        try:
            cwd.relative_to(pool.mount)
            return pool
        except ValueError:
            pass
        for branch in pool.branches:
            try:
                cwd.relative_to(branch.path.resolve())
                return pool
            except ValueError:
                continue
    return None


class PoolContext:
    """A resolved mergerfs pool plus its derived state and branch lookups.

    The single source of pool identity: every command and helper goes through
    it so the pool name used for state files cannot diverge. Accepts a
    ``Pool`` or a mount path/string (resolved via :func:`find_pool`).
    """

    def __init__(self, pool_or_mount: "Pool | str | Path"):
        if isinstance(pool_or_mount, Pool):
            self.pool = pool_or_mount
        else:
            resolved = find_pool(pool_or_mount)
            if resolved is None:
                print(f"Error: no mergerfs pool found at '{pool_or_mount}'")
                sys.exit(1)
            self.pool = resolved

        self._state: "StateManager | None" = None

    @property
    def name(self) -> str:
        return self.pool.name

    @property
    def mount(self) -> Path:
        return self.pool.mount

    @property
    def branches(self) -> list["Branch"]:
        return self.pool.branches

    @property
    def state(self) -> "StateManager":
        if self._state is None:
            self._state = StateManager(self.pool.name)
        return self._state

    def branch_path(self, label: str) -> Path | None:
        # v1 state entries store branch basenames; v2 stores paths (step 8).
        for b in self.pool.branches:
            if b.path.name == label or str(b.path) == label:
                return b.path
        return None
