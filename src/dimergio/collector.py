from __future__ import annotations

import datetime
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .model import (
    FileAccumulator,
    PidStat,
    Pool,
    ReadEvent,
    effective_size_bytes,
    fmt_bytes,
    speed_color,
)
from .mmap import proc_comm
from .pool import (
    branch_holding,
    canonical_pool_path,
    io_domains,
    pool_rel,
    read_mounts,
    resolve_tracked,
    volume_mounts,
)
from .tui_keys import Keys, apply_nav, read_key, terminfo_keymap

logger = logging.getLogger(__name__)

TS    = r"(?P<ts>\d+\.\d+)"       # timestamp  1780199328.059849
PROC  = r"(?P<proc>\S+)"          # process    wineserver
PID   = r"(?P<pid>\d+)"           # pid        1603752
UID   = r"(?P<uid>\d+)"           # uid        1000
GID   = r"(?P<gid>\d+)"           # gid        1000
EVENT = r"(?P<event>\w+)"         # event      R, RC, W, O
PATH  = r"(?P<path>/.*)"          # path       /mnt/dev/HGST_r1/... (may contain spaces!)
S     = r"\s+"                    # whitespace separator

# fatrace: TIMESTAMP PROC(PID) [UID:GID]: EVENT  /PATH
_LINE_RE = re.compile(
    rf"^{TS}{S}{PROC}\({PID}\){S}\[{UID}:{GID}\]:{S}{EVENT}{S}{PATH}$"
)

FATRACE_STARTUP_GRACE = 1.0
FATRACE_STARTUP_POLL = 0.05
FATRACE_STDERR_TAIL = 20


def _cycle_sort_key(current: str, direction: int, keys: tuple[str, ...]) -> str:
    """Rotate the active sort column by `direction` (-1 left, +1 right)."""
    idx = keys.index(current)
    return keys[(idx + direction) % len(keys)]


def _read_diskstats() -> dict[str, int]:
    """Read /proc/diskstats once and return {device_name: io_ticks}.

    ``io_ticks`` is the 13th field (0-indexed column 12) in
    ``/proc/diskstats``.  Returns an empty dict if the file cannot be read.
    """
    result: dict[str, int] = {}
    try:
        with open("/proc/diskstats") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 14:
                    continue
                try:
                    result[parts[2]] = int(parts[12])
                except (ValueError, IndexError):
                    continue
    except OSError:
        pass
    return result


class IOWaitSampler:
    """Bills per-domain device busy time to the reads that arrived in that window.

    Branches are grouped into *IO domains*: all branches on the same set of
    physical block devices (one btrfs pool) share a domain. Each window's
    ``io_ticks`` delta across every device in a domain is summed, then at the
    tick that closes the window it is split across the read events recorded
    during that window, in proportion to each file's share of the count. A
    window with no reads drops its busy time, because no observed read
    explains it. Nothing is carried between windows.
    """

    MIN_INTERVAL_MS = 5

    def __init__(
        self,
        domains: list[list[str]],
        br2domain: list[int],
        interval_ms: int = 10,
        debug_log: Path | None = None,
        on_charge: "Callable[[dict[object, float]], None] | None" = None,
    ):
        self._domains = domains
        self._br2domain = br2domain
        self._interval_ms = interval_ms
        self._interval = interval_ms / 1000
        nd = len(domains)
        self._pending_ms: list[float] = [0.0] * nd
        self._counts: list[dict[object, int]] = [{} for _ in domains]
        self._prev_ticks: dict[str, int] = {}
        self._total_iowait_ms: float = 0.0
        self._on_charge = on_charge
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._debug_log = debug_log
        self._debug_fh = None
        if debug_log is not None:
            try:
                self._debug_fh = open(debug_log, "w", encoding="utf-8")
                self._debug_fh.write("timestamp domain devices pending_ms share_ms events\n")
                self._debug_fh.flush()
            except OSError as exc:
                logger.warning("Cannot open debug log %s: %s", debug_log, exc)
                self._debug_log = None

    @property
    def interval_ms(self) -> int:
        return self._interval_ms

    @property
    def total_iowait_sec(self) -> float:
        """Cumulative wall-clock device-busy time across all domains (seconds)."""
        return self._total_iowait_ms / 1000.0

    def set_interval_ms(self, ms: int) -> None:
        ms = max(self.MIN_INTERVAL_MS, ms)
        self._interval_ms = ms
        self._interval = ms / 1000

    def record_event(self, branch_idx: int, key: object, n: int = 1) -> None:
        """Count ``n`` reads for ``key`` in this branch's window."""
        domain_idx = self._br2domain[branch_idx]
        with self._lock:
            counts = self._counts[domain_idx]
            counts[key] = counts.get(key, 0) + n

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self._close_debug_log()

    def _close_debug_log(self) -> None:
        fh = self._debug_fh
        if fh is not None:
            self._debug_fh = None
            fh.close()

    def _run(self) -> None:
        initial = _read_diskstats()
        for devices in self._domains:
            for dev in devices:
                self._prev_ticks[dev] = initial.get(dev, 0)

        while not self._stop.is_set():
            self._stop.wait(self._interval)
            self._sample_once(_read_diskstats())

    def _sample_once(self, stats: dict[str, int]) -> None:
        """Close one window: bill its busy time to the reads that arrived in it."""
        timestamp = datetime.datetime.now().isoformat()
        charges: dict[object, float] = {}
        with self._lock:
            for domain_idx, devices in enumerate(self._domains):
                total_delta = 0
                for dev in devices:
                    curr = stats.get(dev)
                    if curr is None:
                        continue
                    prev = self._prev_ticks.get(dev, curr)
                    self._prev_ticks[dev] = curr
                    delta = curr - prev
                    if delta >= 0:
                        total_delta += delta

                pending_ms = self._pending_ms[domain_idx] + total_delta
                self._pending_ms[domain_idx] = 0.0
                self._total_iowait_ms += total_delta

                counts = self._counts[domain_idx]
                self._counts[domain_idx] = {}
                total = sum(counts.values())
                share_ms = pending_ms / total if total else 0.0
                for key, cnt in counts.items():
                    amount = cnt * share_ms / 1000.0
                    if amount > 0:
                        charges[key] = charges.get(key, 0.0) + amount

                if self._debug_fh is not None:
                    self._debug_fh.write(
                        f"{timestamp} {domain_idx} {','.join(devices)} "
                        f"{pending_ms:.1f} {share_ms:.3f} {total}\n"
                    )
                    self._debug_fh.flush()

        if charges and self._on_charge is not None:
            self._on_charge(charges)


FATRACE_COPY = Path(__file__).resolve().parent / "bin" / "fatrace"
FATRACE_SYSTEM = Path("/usr/sbin/fatrace")


def _fatrace_copy_is_stale() -> bool:
    """True when the copy no longer matches the system fatrace.

    `cp -p` carries size and modification date over, and no package update
    leaves both unchanged, so drift means the copy is outdated code about to
    run under file capabilities.
    """
    copy = FATRACE_COPY.stat()
    system = FATRACE_SYSTEM.stat()
    return (copy.st_size, copy.st_mtime_ns) != (system.st_size, system.st_mtime_ns)


def _fatrace_binary() -> str:
    """Resolve fatrace for a direct run: the capability copy first.

    The copy carries the file capabilities a direct spawn needs, so it wins
    over PATH. Its privilege depends on it being current, so a stale copy is
    refused with the re-install procedure instead of running outdated code
    under elevated privilege.
    """
    if not FATRACE_COPY.is_file():
        return shutil.which("fatrace") or str(FATRACE_SYSTEM)
    if FATRACE_SYSTEM.is_file() and _fatrace_copy_is_stale():
        _print_copy_command(
            sys.stderr,
            f"dimergio's fatrace copy is out of date — {FATRACE_SYSTEM} has "
            "changed (an apt upgrade?). Re-install it:",
        )
        sys.exit(1)
    return str(FATRACE_COPY)


def _sudo_fatrace_binary() -> str:
    """fatrace for --sudo: PATH then distro, never the capability copy.

    A user's sudo grant names their own fatrace path; the copy would only
    ever be refused by sudo.
    """
    return shutil.which("fatrace") or str(FATRACE_SYSTEM)


_PRIVILEGE_LEAD = (
    "dimergio needs the capability copy to run fatrace unprivileged — "
    "make it once in your own terminal:"
)


def _print_copy_command(file, lead: str) -> None:
    copy = FATRACE_COPY
    print(
        f"\n{lead}\n"
        f"  mkdir -p {copy.parent}\n"
        f"  cp --reflink=auto -p {FATRACE_SYSTEM} {copy}\n"
        f"  chmod 0750 {copy}\n"
        f"  sudo setcap cap_sys_admin,cap_dac_read_search+ep {copy}\n",
        file=file,
    )


class Collector:
    """Runs fatrace, accumulates read events with I/O wait correlation."""

    def __init__(
        self,
        pool: Pool,
        data_path: Path | None = None,
        process_name: str | None = None,
        pid: int | None = None,
        use_sudo: bool = False,
        iowait_interval_ms: int = 10,
        no_interactive: bool = False,
        verbose: bool = False,
        preloaded: dict[Path, FileAccumulator] | None = None,
        debug_log: Path | None = None,
        mmap_pids: list[int] | None = None,
        symlink_depth: int = 3,
    ):
        self.pool = pool
        self.data_path = data_path or pool.mount
        self.process_name = process_name
        self.pid = pid
        self.use_sudo = use_sudo
        self.iowait_interval_ms = iowait_interval_ms
        self._accumulators: dict[Path, FileAccumulator] = {}
        self._pid_stats: dict[int, PidStat] = {}
        self._my_uid = os.getuid()
        self._stop_flag = threading.Event()
        self._branch_for_path: dict[Path, int | None] = {}
        self._no_interactive = no_interactive
        self._written_paths: set[Path] = set()
        self._verbose = verbose
        self._debug_log = debug_log
        self.force_move = False
        self.move_plans: list = []
        self._preloaded = preloaded
        self._fatrace_proc: subprocess.Popen | None = None
        self._fatrace_thread: threading.Thread | None = None
        self._fatrace_stderr: deque[str] = deque(maxlen=FATRACE_STDERR_TAIL)
        self._fatrace_stderr_thread: threading.Thread | None = None
        self.mmap_pids = mmap_pids or []
        self._sampler: IOWaitSampler | None = None
        self.symlink_depth = symlink_depth
        self._volume_mounts = volume_mounts(pool, read_mounts())
        # Canonicalized-path cache (per session; paths do not change location
        # while we run) and the one-time symlink reverse map (shortest wins).
        self._resolved_paths: dict[Path, Path | None] = {}
        self._symlink_map: dict[Path, str] = self._build_symlink_map()
        from .mmap import MmapWatcher

        self._mmap_notice: str | None = None
        self._mmap_unresolved = 0
        self._mmap_watcher = MmapWatcher(
            path_ok=lambda p: self._resolve_tracked_path(p) is not None,
            use_sudo=use_sudo,
            interval_ms=iowait_interval_ms,
            on_failure=self._on_mmap_failure,
        )

    def _on_mmap_failure(self, reason: str) -> None:
        """A tracer the user asked for has stopped; the TUI shows it next frame."""
        self._mmap_notice = f"mmap tracing failed: {reason}"

    def _build_symlink_map(self) -> dict[Path, str]:
        """One-time reverse map: real file → shortest symlink relpath (from pwd).

        Walks ``data_path`` (the pwd anchor) up to ``symlink_depth`` levels and
        indexes every symlink by its resolved target. On collision the shorter
        relpath wins (longer ones are forgotten). Used only for display; the
        real path is always kept for moves. Depth 0 disables the map.
        """
        result: dict[Path, str] = {}
        if self.symlink_depth <= 0 or not self.data_path.exists():
            return result

        def shorter(a: str, b: str) -> bool:
            return (a.count("/"), a) < (b.count("/"), b)

        stack: list[tuple[Path, int]] = [(self.data_path, 0)]
        while stack:
            d, level = stack.pop()
            if level >= self.symlink_depth:
                continue
            try:
                it = os.scandir(d)
            except OSError:
                continue
            with it:
                for e in it:
                    try:
                        if e.is_symlink():
                            target = self._canonicalize(Path(os.path.realpath(e.path)))
                            if target is None or target.is_dir():
                                continue
                            rel = Path(e.path).relative_to(self.data_path)
                            rel_s = str(rel)
                            cur = result.get(target)
                            if cur is None or shorter(rel_s, cur):
                                result[target] = rel_s
                        elif e.is_dir():
                            stack.append((Path(e.path), level + 1))
                    except OSError:
                        continue
        return result

    def _canonicalize(self, path: Path) -> Path | None:
        """Pool-space location of the real file behind ``path``, cached."""
        return canonical_pool_path(self.pool, path, self._resolved_paths)

    def _display_name_for(self, path: Path) -> str:
        """Symlink path for ``path`` when one is indexed, else the rel path."""
        target = self._canonicalize(path)
        if target is not None:
            link = self._symlink_map.get(target)
            if link is not None:
                return link
        return pool_rel(path, self.pool.mount)

    def _ensure_pid_stat(self, pid: int, process_name: str, ts: float) -> PidStat:
        try:
            return self._pid_stats[pid]
        except KeyError:
            s = PidStat(pid=pid, process_name=process_name, first_seen=ts)
            self._pid_stats[pid] = s
            return s

    def _update_pid_stats(self, event: ReadEvent) -> None:
        s = self._ensure_pid_stat(event.pid, event.process_name, event.timestamp)
        s.read_count += 1
        s.last_seen = event.timestamp
        s.process_name = event.process_name

    def _is_process_alive(self, name: str) -> bool:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                cmdline = Path(f"/proc/{entry}/cmdline").read_bytes()
                if name in cmdline.decode("utf-8", errors="replace"):
                    return True
            except OSError:
                continue
        return False

    def _auto_detect_tracked(self) -> None:
        ranked = sorted(
            self._pid_stats.values(),
            key=lambda s: s.read_count,
            reverse=True,
        )
        total = sum(s.read_count for s in ranked)
        if total == 0:
            return
        cum = 0
        for s in ranked:
            cum += s.read_count
            s.tracked = cum / total <= 0.80 or len([x for x in ranked if x.tracked]) == 0

    def _build_fatrace_cmd(self) -> list[str]:
        """Construct the fatrace command line (single source of truth)."""
        use_sudo = self.use_sudo and os.geteuid() != 0
        fatrace = _sudo_fatrace_binary() if use_sudo else _fatrace_binary()
        cmd = [fatrace, "-f", "RW", "-u", "-t", "-t"]
        if use_sudo:
            # An interactive sudo prompt started while the TUI owns the tty
            # is unreachable and its termios restore kills the TUI's keyboard
            # input (the same hazard mmap.py documents).
            cmd = ["sudo", "-n"] + cmd
        return cmd

    def start_fatrace(self, sampler: IOWaitSampler) -> None:
        """Spawn fatrace and its reader thread together.

        Owning both here means pause/resume can never leave a running
        fatrace with no reader (the old MONITOR↔SELECT desync bug).
        """
        if self._fatrace_proc is not None:
            return
        cmd = self._build_fatrace_cmd()
        self._fatrace_stderr.clear()

        def reader() -> None:
            assert self._fatrace_proc is not None and self._fatrace_proc.stdout is not None
            for raw in self._fatrace_proc.stdout:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if self._verbose:
                    logger.info("fatrace: %s", line)
                event = self._parse_line(line)
                if event is not None:
                    if self._verbose:
                        logger.info("  → event: br=%d pid=%d path=%s", event.branch_idx, event.pid, event.file_path)
                    sampler.record_event(event.branch_idx, (event.file_path, event.pid))
                    self._accumulate(event, sampler)
                elif self._verbose:
                    logger.info("  → dropped")

        def stderr_drain() -> None:
            assert self._fatrace_proc is not None and self._fatrace_proc.stderr is not None
            for raw in self._fatrace_proc.stderr:
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    self._fatrace_stderr.append(line)

        try:
            self._fatrace_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self.pool.mount),
            )
        except OSError as exc:
            print(f"dimergio could not start fatrace: {exc}", file=sys.stderr)
            sys.exit(1)
        assert self._fatrace_proc.stdout is not None
        self._fatrace_thread = threading.Thread(target=reader, daemon=True)
        self._fatrace_thread.start()
        self._fatrace_stderr_thread = threading.Thread(target=stderr_drain, daemon=True)
        self._fatrace_stderr_thread.start()

        deadline = time.monotonic() + FATRACE_STARTUP_GRACE
        code = self._fatrace_proc.poll()
        while code is None and time.monotonic() < deadline:
            time.sleep(FATRACE_STARTUP_POLL)
            code = self._fatrace_proc.poll()
        if code is None:
            # A degraded fatrace stays alive: with every watch denied it
            # traces nothing while the TUI would sit forever quiet.
            if self._fatrace_stderr_thread is not None:
                self._fatrace_stderr_thread.join(timeout=0.2)
            if any("Operation not permitted" in line for line in self._fatrace_stderr):
                tail = "\n".join(self._fatrace_stderr)
                print(
                    "fatrace started but could not watch anything "
                    f"(missing privilege):\n{tail}",
                    file=sys.stderr,
                )
                _print_copy_command(sys.stderr, _PRIVILEGE_LEAD)
                sys.exit(1)
            return
        if self._fatrace_stderr_thread is not None:
            self._fatrace_stderr_thread.join(timeout=0.2)
        tail = "\n".join(self._fatrace_stderr)
        detail = f":\n{tail}" if tail else " (no error output; killed by signal?)"
        print(
            f"fatrace exited during startup with exit code {code}{detail}",
            file=sys.stderr,
        )
        # sudo authors its refusals with a "sudo:" prefix; an unprivileged
        # direct spawn dies in fanotify. Both mean the capability copy is the
        # fix — other deaths (bad option, crash) need no procedure.
        if any("sudo:" in line for line in self._fatrace_stderr):
            _print_copy_command(
                sys.stderr,
                "sudo declined to run fatrace. The default mode needs no "
                "grant — make the capability copy instead and drop --sudo:",
            )
        elif any("fanotify" in line for line in self._fatrace_stderr):
            _print_copy_command(sys.stderr, _PRIVILEGE_LEAD)
        sys.exit(1)

    def stop_fatrace(self) -> None:
        """Terminate fatrace and join its reader and stderr threads cleanly."""
        if self._fatrace_proc is None:
            return
        self._fatrace_proc.terminate()
        try:
            self._fatrace_proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._fatrace_proc.kill()
        if self._fatrace_thread is not None:
            self._fatrace_thread.join(timeout=2)
        if self._fatrace_stderr_thread is not None:
            self._fatrace_stderr_thread.join(timeout=2)
        self._fatrace_proc = None
        self._fatrace_thread = None
        self._fatrace_stderr_thread = None

    @property
    def is_monitoring(self) -> bool:
        return self._fatrace_proc is not None

    def run(self) -> dict[Path, FileAccumulator]:
        if self._preloaded is not None:
            self._accumulators = dict(self._preloaded)
            use_interactive = (
                not self.pid
                and not self.process_name
                and not self._no_interactive
                and sys.stdin.isatty()
            )
            if use_interactive:
                sampler = IOWaitSampler([], [], debug_log=self._debug_log)
                self._sampler = sampler
                sampler.start()
                self._run_interactive(sampler=sampler, start_in_select=True)
                sampler.stop()
            nfiles = len(self._accumulators)
            nreads = sum(a.total_reads for a in self._accumulators.values())
            logger.info("done (preloaded) — %d reads, %d files", nreads, nfiles)
            return self._accumulators

        domains, br2domain = io_domains(self.pool.branches, read_mounts())
        sampler = IOWaitSampler(
            domains,
            br2domain,
            self.iowait_interval_ms,
            debug_log=self._debug_log,
            on_charge=self._charge,
        )
        sampler.start()
        self._sampler = sampler
        # Startup aborts with SystemExit before the try below; tear down what
        # already started (the sampler thread and any fatrace threads).
        try:
            self.start_fatrace(sampler)
        except SystemExit:
            self.stop_fatrace()
            sampler.stop()
            raise

        for pid in self.mmap_pids:
            if not self._mmap_watcher.enable(pid, self._on_mmap):
                reason = self._mmap_watcher.last_error or "unknown reason"
                logger.warning("mmap tracing for pid %d could not start: %s", pid, reason)
                self._mmap_notice = f"mmap pid {pid}: {reason}"

        use_interactive = (
            not self.pid
            and not self.process_name
            and not self._no_interactive
            and sys.stdin.isatty()
        )

        try:
            if use_interactive:
                self._run_interactive(sampler=sampler)
            else:
                self._run_passive(self._fatrace_proc, self._fatrace_thread, sampler)
        finally:
            self._stop_flag.set()
            self.stop_fatrace()
            sampler.stop()
            self._mmap_watcher.stop()

        elapsed = self._pid_stats_total_reads()
        nfiles = len(self._accumulators)
        nreads = sum(a.total_reads for a in self._accumulators.values())
        written = len(self._written_paths)
        logger.info("done — %d reads, %d files (%d written)", nreads, nfiles, written)

        return self._accumulators

    def _pid_stats_total_reads(self) -> int:
        return sum(s.read_count for s in self._pid_stats.values())

    def _run_passive(self, proc, read_thread, sampler) -> None:
        start_time = time.time()
        self._stop_flag.clear()

        while not self._stop_flag.is_set():
            if self.pid is not None and not Path(f"/proc/{self.pid}").exists():
                logger.info("PID %d exited", self.pid)
                break
            if self.process_name is not None:
                if not self._is_process_alive(self.process_name):
                    logger.info("process '%s' exited", self.process_name)
                    break
            self._stop_flag.wait(1.0)

    def _run_interactive(self, *, sampler: IOWaitSampler, start_in_select: bool = False) -> None:
        from rich.box import SIMPLE as _SIMPLE_BOX
        from rich.console import Console, Group
        from rich.live import Live
        from rich.panel import Panel
        from rich.table import Table
        from rich.text import Text

        console = Console(force_terminal=True)

        if not sys.stdin.isatty():
            console.print("PIPE not supported")
            return

        KEYS = Keys()

        self._stop_flag.clear()
        start_time = time.time()
        auto_detect_done = False
        auto_detect_at = start_time + 3
        re_eval_at = start_time + 30
        nand_warn = True

        # Single merged "browse" screen replaces the old MONITOR/SELECT split.
        # Sampling runs continuously for the whole session; there is no
        # separate monitor mode to switch into, so no fatrace respawn (and
        # thus no reader-thread desync) can occur.
        in_preview = False  # merged screen always starts in browse
        file_scroll = 0
        file_selected = 0
        # Sort columns cycled with Left/Right. Default orders by iowait cost
        # per physical MB (byte-weighted), per the design.
        sort_key = KEYS.SORT[0]
        file_marks: dict[Path, int] = {}
        pending_plans: list = []
        quit_confirm_at: float | None = None
        clear_stats_at: float | None = None
        show_exited: bool = False
        # Focus ("files" | "procs") + process-list cursor. TAB switches focus;
        # Home/End are aliases. Arrow keys navigate the focused list and
        # Left/Right re-sort whichever panel is focused.
        focus = "files"
        proc_scroll = 0
        proc_selected = 0
        # Sort column for the process panel (cycled by Left/Right when focused).
        proc_sort = KEYS.PROC_SORT[0]
        # Transient status message (e.g. mmap tracer missing), shown briefly.
        flash_msg = ""
        flash_at: float | None = None

        branches = self.pool.branches

        def _fmt_duration(secs: float) -> str:
            m, s = divmod(int(secs), 60)
            h, m = divmod(m, 60)
            if h:
                return f"{h}:{m:02d}:{s:02d}"
            return f"{m:02d}:{s:02d}"

        def _display_label(acc) -> str:
            """Symlink name when one is indexed, else the pool-relative path."""
            return acc.display_name or self._display_name_for(acc.path)

        def _sort_value(acc, key: str) -> float:
            if key == "iowait_per_mb":
                return _iowait_per_mb(acc)
            if key == "reads":
                return float(acc.total_reads)
            return acc.iowait_debt  # "iowait"

        def _sorted_files(key: str | None = None):
            # Files written during our run are ineligible for moves, so they
            # are excluded from the ranked/selectable list.
            candidates = [a for a in self._accumulators.values() if a.write_count == 0]
            return sorted(
                candidates,
                key=lambda a: _sort_value(a, key or sort_key),
                reverse=True,
            )

        def _visible_rows() -> int:
            h = console.size.height
            reserved = 18
            return max(8, min(25, h - reserved))

        _multi_branch_cache: dict[Path, bool] = {}

        def _on_multiple_branches(acc) -> bool:
            # Memoized per session: a file's multi-branch status does not
            # change while dimergio runs, so we avoid rebuilding a
            # PoolContext on every 4 Hz render frame.
            cached = _multi_branch_cache.get(acc.path)
            if cached is not None:
                return cached
            from .pool import PoolContext
            state = PoolContext(self.pool).state
            rel = pool_rel(acc.path, self.pool.mount)
            result = any(e.pool_path == rel for e in state.all())
            _multi_branch_cache[acc.path] = result
            return result

        # File sizes are read-only for our purposes, so stat each path once
        # (the first time it is needed) and cache it for the whole session.
        # This avoids per-frame syscalls and is safe because we never move or
        # rewrite files we observed being written during the run.
        _size_cache: dict[Path, int] = {}

        def _file_size(acc) -> int:
            sz = _size_cache.get(acc.path)
            if sz is None:
                try:
                    sz = acc.path.stat().st_size
                except OSError:
                    sz = 0
                _size_cache[acc.path] = sz
            return sz

        def _effective_size(acc) -> int:
            return effective_size_bytes(_file_size(acc))

        def _iowait_per_mb(acc) -> float:
            """iowait debt normalized by effective physical size (seconds/MB)."""
            return acc.iowait_debt / (_effective_size(acc) / 1_000_000)

        def _calc_select_stats() -> tuple[float, float, dict[int, int]]:
            marked = [
                acc for acc in _sorted_files()
                if (tidx := file_marks.get(acc.path)) is not None and tidx < len(branches)
            ]
            # Weight estimated savings by physical size relative to the
            # marked set's average, so a large slow file counts more than a
            # tiny one with equal raw iowait. fatrace reports no per-event
            # bytes, so this only rescales the estimate; it never changes
            # which files are marked.
            avg_eff = (sum(_effective_size(a) for a in marked) / len(marked)) if marked else 1

            total_saved = 0.0
            total_time = 0.0
            space: dict[int, int] = {}
            for acc in marked:
                tidx = file_marks[acc.path]
                src_w = branches[acc.branch_idx].speed_weight
                tgt_w = branches[tidx].speed_weight
                weight = _effective_size(acc) / avg_eff
                total_saved += acc.iowait_debt * (1 - src_w / tgt_w) * weight
                sz = _file_size(acc)
                total_time += sz / (tgt_w * 100_000_000)
                space[tidx] = space.get(tidx, 0) + sz
            return total_saved, total_time, space

        def _branch_legend() -> Text:
            parts = []
            for i, b in enumerate(branches):
                c = speed_color(b.speed_class)
                parts.append(f"[{c}]{i}:{b.short_label}({b.speed_weight}x)[/{c}]")
            return Text.from_markup("  ".join(parts))

        # ─── Shared layout helpers ─────────────────────────────────────
        def _visible_file_slice(sorted_f):
            max_vis = _visible_rows()
            scroll_end = min(len(sorted_f), file_scroll + max_vis)
            return max_vis, scroll_end, sorted_f[file_scroll:scroll_end]

        def _quit_confirm_status() -> Text | None:
            if quit_confirm_at is not None:
                return Text("Press q again within 4s to quit, any other key to cancel.", style="bold yellow")
            return None

        # ─── BROWSE layout (merged monitor + select) ─────────────────
        def _build_browse(now: float) -> Panel:
            nonlocal focus, proc_scroll, proc_selected, flash_msg, flash_at
            if self._mmap_notice is not None:
                _set_flash(self._mmap_notice)
                self._mmap_notice = None
            _SORT_LABEL = {"reads": "READS", "iowait": "IOWAIT", "iowait_per_mb": "IOW/MB"}
            _PROC_SORT_LABEL = {"mmap": "MMAP", "reads": "READS", "iowait": "IOWAIT"}
            elapsed = _fmt_duration(now - start_time)
            n_reads = self._pid_stats_total_reads()
            n_files = len(self._accumulators)
            n_writes = len(self._written_paths)
            n_marked = len(file_marks)

            if flash_msg and (flash_at is None or now - flash_at <= 4):
                status = Text(flash_msg, style="bold yellow")
            else:
                status_text = ""
                status_style = "dim"
                if self.is_monitoring:
                    if not self._pid_stats:
                        if now - start_time > 3:
                            status_text = "No reads detected — fatrace may need --sudo"
                            status_style = "bold yellow"
                        else:
                            status_text = "Waiting for fatrace... (launch app in another terminal)"
                    elif not auto_detect_done:
                        status_text = "Detecting active PIDs..."
                    else:
                        tracked = [s for s in self._pid_stats.values() if s.tracked]
                        if tracked and all(s.exited for s in tracked):
                            status_text = "All tracked PIDs exited — keep watching or press Enter to review."
                        else:
                            names = ", ".join(f"{s.process_name}({s.pid})" for s in tracked[:5])
                            if names:
                                status_text = f"tracking: {names}"
                else:
                    status_text = "Reviewing preloaded data (no live monitoring)."
                    status_style = "bold cyan"

                if clear_stats_at is not None:
                    status_text = "Press c again within 4s to clear session stats, any other key to cancel."
                    status_style = "bold yellow"
                qc = _quit_confirm_status()
                if qc is not None:
                    status = qc
                else:
                    status = Text(status_text, style=status_style) if status_text else ""

            hz = 1000 / sampler.interval_ms
            header = Text.from_markup(
                f"[bold]since[/bold] {elapsed}  "
                f"[bold]reads[/bold] {n_reads:,}  "
                f"[bold]writes[/bold] {n_writes}  "
                f"[bold]files[/bold] {n_files}  "
                f"[bold]marked[/bold] {n_marked}  "
                f"[bold]sample[/bold] {sampler.interval_ms}ms({hz:.0f}Hz)  "
                f"[bold cyan]ΔIO: {sampler.total_iowait_sec:.1f}s[/bold cyan]"
            )

            tiers_line = Text.from_markup(
                f"[bold]Tiers:[/bold]  " + "  ".join(
                    f"[{speed_color(b.speed_class)}]{i}:{b.short_label}({b.speed_weight}x)[/{speed_color(b.speed_class)}]"
                    for i, b in enumerate(branches)
                )
                + f"   [dim]M:nand:[/dim]{'ON' if nand_warn else 'OFF'}"
            )

            # Live process table (only meaningful while monitoring).
            proc_table: Table | None = None
            if self.is_monitoring:
                proc_table = Table(show_header=True, header_style="bold", box=_SIMPLE_BOX, expand=True, pad_edge=False)
                proc_focus = "▸" if focus == "procs" else " "
                proc_table.add_column(f"{proc_focus}PROCESS", width=18, no_wrap=True)
                for col_key in ("reads", "mmap", "iowait"):
                    col_name = _PROC_SORT_LABEL[col_key]
                    proc_table.add_column(
                        f"*{col_name}" if proc_sort == col_key else f" {col_name}",
                        justify="right", width=10, no_wrap=True,
                    )
                proc_table.add_column("STATUS", width=7, no_wrap=True)
                rows = _proc_visible_rows()
                if proc_selected >= len(rows):
                    proc_selected = max(0, len(rows) - 1)
                if not rows:
                    proc_table.add_row("No reads collected yet.", "", "", "", "", style="dim")
                else:
                    _STYLE = {
                        "run": "[green]run[/green]",
                        "exited": "[red]exited[/red]",
                        "cand": "[cyan]cand[/cyan]",
                        "watch": "[bold yellow]watch[/bold yellow]",
                    }
                    max_proc_vis = 8
                    for i in range(proc_scroll, min(len(rows), proc_scroll + max_proc_vis)):
                        pid, name, reads, mmap_b, st = rows[i]
                        stat = self._pid_stats.get(pid)
                        row_style = "reverse" if (focus == "procs" and i == proc_selected) else ""
                        proc_table.add_row(
                            name[:18],
                            f"{reads:,}" if reads else "-",
                            fmt_bytes(mmap_b) if mmap_b else "-",
                            f"{stat.total_iowait_sec:.3f}" if stat else "-",
                            _STYLE[st],
                            style=row_style,
                        )

            # File table with FROM/TO marking columns + cursor highlight.
            sorted_f = _sorted_files()
            max_vis, scroll_end, visible_files = _visible_file_slice(sorted_f)

            file_table = Table(show_header=True, header_style="", box=_SIMPLE_BOX, expand=True, pad_edge=False)
            file_focus = "▸" if focus == "files" else " "
            file_table.add_column(f"{file_focus}#", justify="right", width=4, no_wrap=True)
            for col_key in ("reads", "iowait", "iowait_per_mb"):
                col_name = _SORT_LABEL[col_key]
                file_table.add_column(
                    f"*{col_name}" if sort_key == col_key else f" {col_name}",
                    justify="right", width=10, no_wrap=True,
                )
            file_table.add_column("FROM", width=8, no_wrap=True)
            file_table.add_column("TO", width=8, no_wrap=True)
            file_table.add_column("SIZE", justify="right", width=10, no_wrap=True)
            file_table.add_column("FILE", no_wrap=True, ratio=1)

            if not sorted_f:
                file_table.add_row("", "", "", "", "", "", "", "No files tracked yet.", style="dim")
            else:
                for rank, acc in enumerate(visible_files, file_scroll + 1):
                    br = branches[acc.branch_idx] if acc.branch_idx < len(branches) else branches[0]
                    from_label = br.short_label + ("…" if _on_multiple_branches(acc) else "")
                    from_c = speed_color(br.speed_class)

                    tidx = file_marks.get(acc.path)
                    if tidx is not None and tidx < len(branches):
                        tgt = branches[tidx]
                        to_cell = f"[{speed_color(tgt.speed_class)}]{tgt.short_label}[/{speed_color(tgt.speed_class)}]"
                    else:
                        to_cell = "[dim]-[/dim]"

                    row_style = "reverse" if (focus == "files" and rank - 1 == file_selected) else ""
                    file_table.add_row(
                        str(rank),
                        f"{acc.total_reads:,}",
                        f"{acc.iowait_debt:.3f}",
                        f"{_iowait_per_mb(acc):.4f}",
                        f"[{from_c}]{from_label}[/{from_c}]",
                        to_cell,
                        fmt_bytes(_file_size(acc)),
                        _display_label(acc),
                        style=row_style,
                    )

            # Tier reads / iowait summary.
            tier_reads = [0] * len(branches)
            tier_iowait = [0.0] * len(branches)
            for acc in self._accumulators.values():
                idx = acc.branch_idx if acc.branch_idx < len(branches) else 0
                tier_reads[idx] += acc.total_reads
                tier_iowait[idx] += acc.iowait_debt
            total_r = sum(tier_reads) or 1
            total_io = sum(tier_iowait) or 1.0
            reads_parts = [
                f"[{speed_color(b.speed_class)}]{b.short_label} {tier_reads[i]:,} ({tier_reads[i] / total_r * 100:.0f}%)[/{speed_color(b.speed_class)}]"
                for i, b in enumerate(branches)
            ]
            iowait_parts = [
                f"[{speed_color(b.speed_class)}]{b.short_label} {tier_iowait[i]:.1f}s ({tier_iowait[i] / total_io * 100:.0f}%)[/{speed_color(b.speed_class)}]"
                for i, b in enumerate(branches)
            ]
            tier_stats = Text.from_markup(
                f"[bold]Tier reads:[/bold]  {'  '.join(reads_parts)}\n"
                f"[bold]     iowait:[/bold]  {'  '.join(iowait_parts)}"
            )

            est_saved, est_time, space_req = _calc_select_stats()
            space_parts = [
                f"[{speed_color(b.speed_class)}]{b.short_label} {fmt_bytes(space_req.get(i, 0))}[/{speed_color(b.speed_class)}]"
                for i, b in enumerate(branches)
            ]
            space_line = Text.from_markup(
                f"[bold]est. iowait saved[/bold] {est_saved:.1f}s   "
                f"[bold]est. move time[/bold] {est_time:.1f}s   "
                f"[bold]space required[/bold]  {'  '.join(space_parts)}"
            )

            sub = KEYS.BROWSE_HINT

            sort_line = Text.from_markup(
                f"[bold]Sort:[/bold] [reverse]{_SORT_LABEL[sort_key] if focus == 'files' else _PROC_SORT_LABEL[proc_sort]}[/reverse] ▼   "
                f"[dim]Focus:[/dim] [reverse]{'procs' if focus == 'procs' else 'files'}[/reverse]"
            )
            body: list = [header, sort_line, tiers_line]
            if proc_table is not None:
                body.append(proc_table)
            body += [file_table, tier_stats, space_line]
            return Panel(
                Group(*body, status),
                title=f"dimergio — {self.pool.mount}  [bold green]BROWSE[/bold green]",
                subtitle=sub,
                border_style="dim",
            )

        # ─── PREVIEW layout ─────────────────────────────────────────────
        def _build_preview() -> Panel:
            total = 0
            table = Table(show_header=True, header_style="bold", box=_SIMPLE_BOX, expand=True, pad_edge=False)
            table.add_column("#", justify="right", width=4, no_wrap=True)
            table.add_column("FROM", width=8, no_wrap=True)
            table.add_column("TO", width=8, no_wrap=True)
            table.add_column("FILE", no_wrap=True, ratio=1)
            table.add_column("SIZE", justify="right", width=10, no_wrap=True)

            for i, plan in enumerate(pending_plans, 1):
                acc = plan.file
                src = branches[acc.branch_idx] if acc.branch_idx < len(branches) else branches[0]
                tgt = branches[plan.target_branch_idx]
                sz = _file_size(acc)
                total += sz
                sc = speed_color(src.speed_class)
                tc = speed_color(tgt.speed_class)
                table.add_row(
                    str(i),
                    f"[{sc}]{src.short_label}[/{sc}]",
                    f"[{tc}]{tgt.short_label}[/{tc}]",
                    _display_label(acc),
                    fmt_bytes(sz),
                )

            header = Text.from_markup(
                f"[bold]{len(pending_plans)} move(s)[/bold]  total {fmt_bytes(total)}"
            )
            qc = _quit_confirm_status()
            status = qc if qc is not None else Text("Enter: execute   Esc: back to browse   q: quit", style="bold yellow")

            return Panel(
                Group(header, table),
                title=f"dimergio — {self.pool.mount}  [bold yellow]PREVIEW[/bold yellow]",
                subtitle=KEYS.PREVIEW_HINT,
                border_style="yellow",
            )

        # ─── Key handling ───────────────────────────────────────────────
        # All keys are parsed by readchar into complete strings (see the
        # reader thread below), so handlers only ever see whole keystrokes
        # — never a half-read escape sequence. Every binding is defined once
        # on the KEYS object, so handlers and the on-screen legend
        # can never drift apart.

        def _nav_file(key: str) -> bool:
            """Scroll the file list. Single navigation path for all modes."""
            nonlocal file_scroll, file_selected
            kind = KEYS.NAV.get(key)
            if kind is None:
                return False
            n = len(_sorted_files())
            max_vis = _visible_rows()
            file_scroll, file_selected = apply_nav(file_scroll, file_selected, n, max_vis, kind)
            return True

        def _proc_rows() -> list[tuple[int, str, int, int, str]]:
            """Ordered process rows: (pid, name, reads, mmap_bytes, status).

            Rows are sorted by the currently focused process column (``proc_sort``):
            mmap bytes, fatrace read count, or total iowait.
            """
            rows: list[tuple[int, str, int, int, str]] = []
            seen: set[int] = set()
            for c in self._mmap_watcher.candidates():
                seen.add(c.pid)
                stat = self._pid_stats.get(c.pid)
                reads = stat.read_count if stat else 0
                status = "watch" if self._mmap_watcher.is_watching(c.pid) else "cand"
                rows.append((c.pid, c.process_name, reads, c.read_bytes, status))
            for s in self._pid_stats.values():
                if s.pid in seen:
                    continue
                status = "run" if not s.exited else "exited"
                rows.append((s.pid, s.process_name, s.read_count, 0, status))
            if proc_sort == "mmap":
                rows.sort(key=lambda r: r[3], reverse=True)
            elif proc_sort == "reads":
                rows.sort(key=lambda r: r[2], reverse=True)
            elif proc_sort == "iowait":
                def _io_key(r):
                    s = self._pid_stats.get(r[0])
                    return s.total_iowait_sec if s else 0.0
                rows.sort(key=_io_key, reverse=True)
            return rows

        def _proc_visible_rows() -> list[tuple[int, str, int, int, str]]:
            """Filtered (by show_exited) process rows used by render + handler."""
            return [r for r in _proc_rows() if show_exited or r[4] != "exited"]

        def _nav_proc(key: str) -> bool:
            """Scroll the process list; returns True when key was a nav key."""
            nonlocal proc_scroll, proc_selected
            kind = KEYS.NAV.get(key)
            if kind is None:
                return False
            rows = _proc_visible_rows()
            proc_scroll, proc_selected = apply_nav(proc_scroll, proc_selected, len(rows), 8, kind)
            return True

        def _set_flash(msg: str) -> None:
            nonlocal flash_msg, flash_at
            flash_msg = msg
            flash_at = time.time()

        def _handle_key(key: str) -> bool:
            nonlocal file_scroll, file_selected, quit_confirm_at, clear_stats_at
            nonlocal nand_warn, auto_detect_done, pending_plans, in_preview

            if key in KEYS.QUIT or key == "\x03":
                now = time.time()
                if quit_confirm_at is not None and now - quit_confirm_at <= 4:
                    self._stop_flag.set()
                    return True
                quit_confirm_at = now
                return False
            if quit_confirm_at is not None:
                quit_confirm_at = None

            if clear_stats_at is not None and key != KEYS.CLEAR_STATS:
                clear_stats_at = None

            return _handle_browse_key(key) if not in_preview else _handle_preview_key(key)

        def _handle_browse_key(key: str) -> bool:
            nonlocal file_scroll, file_selected, clear_stats_at, nand_warn, pending_plans
            nonlocal show_exited, sort_key, proc_sort, in_preview, focus, proc_scroll, proc_selected

            # Focus switching — TAB toggles between the file and process lists
            # (Home/End kept as aliases). Offline review has no process table,
            # so refuse to focus it there.
            def _focus_procs() -> bool:
                if not self.is_monitoring:
                    _set_flash("process list only while watching — offline review has no live processes")
                    return False
                nonlocal focus, proc_scroll, proc_selected
                focus = "procs"
                proc_scroll = 0
                proc_selected = 0
                return True

            def _focus_files() -> bool:
                nonlocal focus
                focus = "files"
                return True

            if key == KEYS.FOCUS_TOGGLE or key == KEYS.FOCUS_PROCS:
                if focus == "files":
                    _focus_procs()
                else:
                    _focus_files()
                return False
            if key == KEYS.FOCUS_FILES:
                _focus_files()
                return False

            # Keys that act globally regardless of focus.
            if key == KEYS.SHOW_EXITED:
                show_exited = not show_exited
                return False
            if key == KEYS.SAMPLE_DOWN:
                sampler.set_interval_ms(sampler.interval_ms - 5)
                self._mmap_watcher.set_interval_ms(sampler.interval_ms)
                return False
            if key == KEYS.SAMPLE_UP:
                sampler.set_interval_ms(sampler.interval_ms + 5)
                self._mmap_watcher.set_interval_ms(sampler.interval_ms)
                return False
            if key == KEYS.NAND:
                nand_warn = not nand_warn
                return False
            if key == KEYS.MMAP:
                if not self._mmap_watcher.available:
                    reason = self._mmap_watcher.last_error or "tracer not available"
                    _set_flash(f"mmap: {reason}")
                    return False
                self._mmap_watcher.scan()
                _focus_procs()
                return False

            # Left/Right re-sort the focused panel.
            if key == KEYS.SORT_LEFT:
                if focus == "procs":
                    proc_sort = _cycle_sort_key(proc_sort, 1, KEYS.PROC_SORT)
                else:
                    sort_key = _cycle_sort_key(sort_key, 1, KEYS.SORT)
                return False
            if key == KEYS.SORT_RIGHT:
                if focus == "procs":
                    proc_sort = _cycle_sort_key(proc_sort, -1, KEYS.PROC_SORT)
                else:
                    sort_key = _cycle_sort_key(sort_key, -1, KEYS.SORT)
                return False

            if focus == "procs":
                # Empty process list: fall through to the file list so arrows
                # never feel dead (and flip focus back to files).
                if not _proc_visible_rows():
                    focus = "files"
                else:
                    if _nav_proc(key):
                        return False
                    if key == KEYS.ENTER:
                        rows = _proc_visible_rows()
                        if rows and proc_selected < len(rows):
                            pid = rows[proc_selected][0]
                            if self._mmap_watcher.is_watching(pid):
                                self._mmap_watcher.disable(pid)
                            elif not self._mmap_watcher.enable(pid, self._on_mmap):
                                reason = self._mmap_watcher.last_error or "unknown reason"
                                logger.warning("mmap tracing for pid %d could not start: %s", pid, reason)
                                _set_flash(f"mmap: {reason}")
                    return False

            # ── file focus ────────────────────────────────────────────
            sorted_f = _sorted_files()

            if key == KEYS.CLEAR_STATS:
                now = time.time()
                if clear_stats_at is not None and now - clear_stats_at <= 4:
                    self._accumulators.clear()
                    clear_stats_at = None
                else:
                    clear_stats_at = now
                return False
            if _nav_file(key):
                return False
            if key == KEYS.SPACE:
                if file_selected < len(sorted_f):
                    acc = sorted_f[file_selected]
                    tidx = file_marks.get(acc.path)
                    nxt = (acc.branch_idx + 1) % len(branches) if tidx is None else (tidx + 1) % len(branches)
                    if nxt == acc.branch_idx:
                        file_marks.pop(acc.path, None)
                    else:
                        file_marks[acc.path] = nxt
            elif key == KEYS.CLEAR_MARK:
                if file_selected < len(sorted_f):
                    file_marks.pop(sorted_f[file_selected].path, None)
            elif key == KEYS.ENTER:
                if not file_marks:
                    return False
                pending_plans = []
                for acc in sorted_f:
                    tidx = file_marks.get(acc.path)
                    if tidx is None or tidx >= len(branches):
                        continue
                    from .model import MovePlan
                    pending_plans.append(MovePlan(
                        file=acc,
                        target_branch_idx=tidx,
                    ))
                in_preview = True
            return False

        def _handle_preview_key(key: str) -> bool:
            nonlocal in_preview, pending_plans
            if key == KEYS.ENTER:
                self.move_plans = pending_plans
                return True
            elif key == KEYS.ESC:
                in_preview = False
                return False
            return False

        # ─── Keyboard reader thread ─────────────────────────────────────
        # The terminal is already in raw mode. We read bytes directly with
        # sys.stdin.read(1) and assemble escape sequences ourselves, mirroring
        # readchar.readkey() but avoiding its TCSAFLUSH which drops buffered
        # keystrokes.
        import queue

        import termios

        _fd = sys.stdin.fileno()
        _old_term = termios.tcgetattr(_fd)
        _raw_term = list(_old_term)
        _raw_term[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG | termios.IEXTEN)
        _raw_term[0] &= ~termios.IXON
        _raw_term[6][termios.VMIN] = 1
        _raw_term[6][termios.VTIME] = 0
        termios.tcsetattr(_fd, termios.TCSADRAIN, _raw_term)

        _key_q: "queue.Queue[str | None]" = queue.Queue()
        _stop_reader = threading.Event()
        # Broad compatibility: the actual sequences come from this terminal's
        # terminfo entry. When that can't be resolved, normalize_key's
        # kitty-compatible dialect table is the fallback.
        _keymap = terminfo_keymap()

        def _read_raw_key() -> str | None:
            """Read a single keystroke from the raw terminal.

            Escape sequences are assembled in tui_keys.read_key, which waits a
            bounded time after a bare ESC so the Esc key still arrives as Esc.
            """
            import select

            def _read() -> str | None:
                try:
                    ch = sys.stdin.read(1)
                except (OSError, ValueError):
                    return None
                return ch or None

            def _wait() -> bool:
                try:
                    return bool(select.select([sys.stdin], [], [], 0.05)[0])
                except (OSError, ValueError):
                    return False

            return read_key(_read, _wait, _keymap)

        def _key_reader() -> None:
            while not _stop_reader.is_set():
                key = _read_raw_key()
                if key is not None:
                    _key_q.put(key)

        t = threading.Thread(target=_key_reader, daemon=True)
        t.start()

        def _get_layout() -> Panel:
            return _build_preview() if in_preview else _build_browse(time.time())

        try:
            with Live(console=console, screen=True, refresh_per_second=4, get_renderable=_get_layout) as live:
                while not self._stop_flag.is_set():
                    now = time.time()

                    try:
                         key = _key_q.get(timeout=0.1)
                    except queue.Empty:
                        key = None
                    if self._verbose and key is not None:
                        logger.info("key: %r", key)
                    if key and _handle_key(key):
                        break

                    if self.is_monitoring:
                        if not auto_detect_done and now >= auto_detect_at and self._pid_stats:
                            self._auto_detect_tracked()
                            auto_detect_done = True
                        if auto_detect_done and now >= re_eval_at:
                            self._auto_detect_tracked()
                            re_eval_at = now + 30
        except KeyboardInterrupt:
            # User interrupted — exit cleanly; finally restores the terminal.
            pass
        finally:
            _stop_reader.set()
            # Unblock the reader thread (stuck in sys.stdin.read(1)) so it
            # sees the stop flag and exits.
            try:
                os.write(_fd, b"\x00")
            except OSError:
                pass
            t.join(timeout=1)
            termios.tcsetattr(_fd, termios.TCSADRAIN, _old_term)

    def _resolve_tracked_path(self, path: Path) -> Path | None:
        """Tracked pool-space path for an observed frame, or None when out of scope."""
        return resolve_tracked(
            self.pool,
            path,
            self.data_path,
            self._volume_mounts,
            extra_targets=self._symlink_map,
        )

    def _parse_line(self, line: str) -> ReadEvent | None:
        m = _LINE_RE.match(line)
        if not m:
            if self._verbose:
                logger.info("  parse: regex no match on: %s", line[:120])
            return None
        event_type = m.group("event")
        uid = int(m.group("uid"))
        path_str = m.group("path")

        if not self.use_sudo and uid != self._my_uid:
            if self._verbose:
                logger.info("  parse: uid=%d != my_uid=%d path=%s", uid, self._my_uid, path_str[:80])
            return None

        file_path = self._resolve_tracked_path(Path(path_str))
        if file_path is None:
            if self._verbose:
                logger.info("  parse: not in data_path and no volume remap: %s", path_str[:80])
            return None

        # Mark files that have ever been written — they're ineligible for move
        if "W" in event_type:
            self._written_paths.add(file_path)
            if self._verbose:
                logger.info("  parse: W in event=%s → marked written: %s", event_type, file_path)
            # Track write count for this PID
            ts = float(m.group("ts"))
            pid = int(m.group("pid"))
            proc = m.group("proc")
            s = self._ensure_pid_stat(pid, proc, ts)
            s.write_count += 1
            s.last_seen = ts
            s.process_name = proc
            # Track write count for this file
            branch_idx = self._resolve_branch(file_path)
            if branch_idx is not None:
                acc = self._get_acc(file_path, branch_idx, ts)
                acc.write_count += 1
                acc.last_seen = ts

        if event_type[0] != "R":
            return None

        ts = float(m.group("ts"))
        pid = int(m.group("pid"))
        proc = m.group("proc")

        branch_idx = self._resolve_branch(file_path)
        if branch_idx is None:
            # Path only exists through a symlink/mergerfs artifact — it has no
            # real location on any branch, so it cannot be relocated. Drop it
            # rather than attributing the read to a guessed branch.
            if self._verbose:
                logger.info("  parse: no branch holds %s — dropped", file_path)
            return None
        return ReadEvent(
            file_path=file_path,
            pid=pid,
            process_name=proc,
            uid=uid,
            gid=int(m.group("gid")),
            timestamp=ts,
            branch_idx=branch_idx,
        )

    def _get_acc(self, path: Path, branch_idx: int, ts: float) -> FileAccumulator:
        """Accumulator for ``path``, created on first sight."""
        try:
            return self._accumulators[path]
        except KeyError:
            acc = FileAccumulator(
                path=path,
                branch_idx=branch_idx,
                first_seen=ts,
                display_name=self._display_name_for(path),
            )
            self._accumulators[path] = acc
            return acc

    def _accumulate(self, event: ReadEvent, sampler: IOWaitSampler) -> None:
        self._update_pid_stats(event)
        acc = self._get_acc(event.file_path, event.branch_idx, event.timestamp)
        acc.observe(event.timestamp)
        sampler.record_event(event.branch_idx, (event.file_path, event.pid))

    def _charge(self, charges: dict[object, float]) -> None:
        """Apply a closed window's bill, in seconds, to files and pids.

        Runs on the sampler thread. Keys are ``(pool path, pid)`` because the
        accumulator itself is not hashable.
        """
        for key, seconds in charges.items():
            path, pid = key
            acc = self._accumulators.get(path)
            if acc is not None:
                acc.charge(seconds)
            stat = self._pid_stats.get(pid)
            if stat is not None:
                stat.total_iowait_sec += seconds

    def _on_mmap(self, pid: int, addr: int, count: int) -> None:
        """Merge an aggregated mmap page-fault window from the eBPF tracer.

        Each fault counts as one read event for iowait fairness and per-file
        accumulation, closing the gap for reads fanotify/fatrace cannot see.
        """
        if count <= 0 or self._sampler is None:
            return
        path = self._mmap_watcher.resolve_path(pid, addr)
        if path is None:
            self._note_unresolved_mmap()
            return
        norm = self._resolve_tracked_path(path)
        if norm is None:
            return

        ts = time.time()
        branch_idx = self._resolve_branch(norm)
        if branch_idx is None:
            if self._verbose:
                logger.info("  mmap: no branch holds %s — dropped", norm)
            return

        comm = proc_comm(pid)
        s = self._ensure_pid_stat(pid, comm, ts)
        s.read_count += count
        s.last_seen = ts
        if s.write_count == 0:
            s.process_name = comm or s.process_name

        acc = self._get_acc(norm, branch_idx, ts)
        acc.observe_n(ts, count)
        self._sampler.record_event(branch_idx, (norm, pid), count)

    def _note_unresolved_mmap(self) -> None:
        """Say so, once, when faults arrive that userspace cannot name."""
        self._mmap_unresolved += 1
        if self._mmap_unresolved != 1:
            return
        reason = "mmap faults seen but no mapping matched the faulting address"
        logger.warning("%s", reason)
        self._mmap_notice = reason

    def _resolve_branch(self, path: Path) -> int | None:
        """Index of the branch holding ``path``, cached, or None when none does."""
        return branch_holding(self.pool, path, self._branch_for_path)
