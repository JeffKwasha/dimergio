from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .config import load as load_config
from .model import MoveEntry, Pool

logger = logging.getLogger(__name__)

STATE_VERSION = 2


class StateVersionError(RuntimeError):
    """The state file was written by a newer dimergio; refusing to save over it."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class StateManager:
    """Migration journal for one pool, stored as versioned JSON.

    v2 entries identify branches by absolute path. Version-1 files
    (branch basenames) migrate on load only when a basename matches
    exactly one current branch; anything else stays unresolved and is
    preserved verbatim. A corrupt file is quarantined, never overwritten.
    """

    def __init__(self, pool: Pool):
        cfg = load_config()
        state_dir = Path(cfg["state_dir"]).expanduser()
        state_dir.mkdir(parents=True, exist_ok=True)
        self._pool = pool
        self._path = state_dir / f"state.{pool.name.lower()}.json"
        self._entries: list[MoveEntry] = []
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text())
        except (OSError, json.JSONDecodeError) as e:
            self._quarantine(e)
            return

        version = data.get("version", 1)
        if version > STATE_VERSION:
            raise StateVersionError(
                f"state file {self._path} is version {version}; "
                f"this dimergio understands up to {STATE_VERSION} — refusing to load or save"
            )
        entries = [MoveEntry(**e) for e in data.get("moved_files", [])]
        if version < STATE_VERSION:
            for entry in entries:
                entry.source_branch = self._migrate_branch(entry.source_branch)
                entry.target_branch = self._migrate_branch(entry.target_branch)
                self._entries.append(entry)
        else:
            self._entries = entries

    def _quarantine(self, error: Exception) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        quarantine = self._path.with_name(f"{self._path.stem}.corrupt.{stamp}.json")
        try:
            self._path.rename(quarantine)
        except OSError as rename_error:
            raise StateVersionError(
                f"state file {self._path} is corrupt ({error}) and could not be "
                f"quarantined ({rename_error}) — refusing to overwrite it"
            ) from rename_error
        logger.warning(
            "state file %s is corrupt (%s); quarantined to %s, starting empty",
            self._path, error, quarantine,
        )

    def _migrate_branch(self, value: str) -> str:
        if Path(value).is_absolute():
            return value
        matches = [b for b in self._pool.branches if b.path.name == value]
        return str(matches[0].path) if len(matches) == 1 else value

    def save(self) -> None:
        data = dict(
            version=STATE_VERSION,
            updated=_now(),
            moved_files=[asdict(e) for e in self._entries],
        )
        tmp = self._path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        tmp.replace(self._path)

    def add(self, entry: MoveEntry) -> None:
        self._entries.append(entry)
        self.save()

    def all(self) -> list[MoveEntry]:
        return list(self._entries)

    def unverified(self, older_than_days: int = 14) -> list[MoveEntry]:
        return [
            e for e in self._entries
            if e.verified_working is None
            and self._age_days(e.moved_at) >= older_than_days
        ]

    def _index_of(self, entry: MoveEntry) -> int | None:
        for i, e in enumerate(self._entries):
            if e is entry:
                return i
        for i, e in enumerate(self._entries):
            if e == entry:
                return i
        return None

    def mark_verified(self, entry: MoveEntry, ok: bool) -> None:
        idx = self._index_of(entry)
        if idx is None:
            return
        self._entries[idx].verified_working = ok
        self.save()

    def remove(self, entry: MoveEntry) -> None:
        idx = self._index_of(entry)
        if idx is None:
            return
        del self._entries[idx]
        self.save()

    @staticmethod
    def _age_days(iso_date: str) -> int:
        try:
            dt = datetime.fromisoformat(iso_date)
            return (datetime.now(tz=dt.tzinfo or timezone.utc) - dt).days
        except (ValueError, TypeError):
            return 0
