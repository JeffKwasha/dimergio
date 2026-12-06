from __future__ import annotations

import datetime
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Callable, cast

if TYPE_CHECKING:
    from rich.table import Table

from .model import (
    FileAccumulator,
    PidStat,
    Pool,
    ReadEvent,
    effective_size_bytes,
    fmt_bytes,
    fmt_si,
    speed_color,
)
from .mmap import proc_comm
from .pool import (
    MountTable,
    PoolPaths,
    io_domains,
    sanitize_cwd,
)
from .tui_keys import Keys, apply_nav, read_key, terminfo_keymap

logger = logging.getLogger(__name__)

TS    = r"(?P<ts>\d+\.\d+)"
PROC  = r"(?P<proc>\S+)"
PID   = r"(?P<pid>\d+)"
UID   = r"(?P<uid>\d+)"
GID   = r"(?P<gid>\d+)"
EVENT = r"(?P<event>\w+)"
PATH  = r"(?P<path>/.*)"
S     = r"\s+"

# fatrace: TIMESTAMP PROC(PID) [UID:GID]: EVENT  /PATH
_LINE_RE = re.compile(
    rf"^{TS}{S}{PROC}\({PID}\){S}\[{UID}:{GID}\]:{S}{EVENT}{S}{PATH}$"
)

FATRACE_STARTUP_GRACE = 1.0
FATRACE_STARTUP_POLL = 0.05
FATRACE_STDERR_TAIL = 20


def _cycle_sort_key(current: str, direction: int, keys: tuple[str, ...]) -> str:
    idx = keys.index(current)
    return keys[(idx + direction) % len(keys)]


def _read_diskstats() -> dict[str, int]:
    """``io_ticks`` is field 13 (index 12) of /proc/diskstats; {} when unreadable."""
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
    """Bill each window's device busy time to the reads that arrived in it.

    Branches on the same block devices share an IO domain; the domain's
    io_ticks delta is split across the window's read events by count share.
    A window with no reads drops its busy time; nothing carries between windows.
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
        return self._total_iowait_ms / 1000.0

    def set_interval_ms(self, ms: int) -> None:
        ms = max(self.MIN_INTERVAL_MS, ms)
        self._interval_ms = ms
        self._interval = ms / 1000

    def record_event(self, branch_idx: int, key: object, n: int = 1) -> None:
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
    copy = FATRACE_COPY.stat()
    system = FATRACE_SYSTEM.stat()
    return (copy.st_size, copy.st_mtime_ns) != (system.st_size, system.st_mtime_ns)


def _fatrace_binary() -> str:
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


def _fd_read_char(fd: int) -> str | None:
    """One byte from a raw fd, decoded. Bypasses sys.stdin's text buffer:
    buffered read(1) can swallow a whole escape sequence into userspace
    while select() on the fd sees an empty kernel queue, truncating
    arrow keys to a lone ESC.
    """
    try:
        data = os.read(fd, 1)
    except OSError:
        return None
    return data.decode("utf-8", errors="replace") or None


def _fmt_secs(v: float) -> str:
    return f"{v:.1f}" if v < 1000 else fmt_si(v)


def _is_nand_branch(branch) -> bool:
    return branch.speed_class in ("ssd", "nvme")


def _nand_warning(plans, branches, enabled: bool) -> str | None:
    """PREVIEW warning text when any plan reads its source from NAND flash."""
    if not enabled:
        return None
    n = sum(1 for plan in plans if _is_nand_branch(branches[plan.file.branch_idx]))
    return f"⚠ {n} move(s) source from NAND flash" if n else None


def _help_lines() -> list[str]:
    """Help screen content: one line per display element and per key."""
    return [
        "[bold]Monitoring screen[/bold] — what's on it, top to bottom",
        "Header — session time, total reads/writes/files, sample interval, and ΔIO: cumulative device-busy seconds (io_ticks) sampled across all branch devices this session",
        "Tiers — branch index and color legend (blue=HDD, cyan=SSD, green=NVMe) with speed weight; M:nand shows the NAND warning toggle",
        "PROCESS — observed processes: fatrace READS, MMAP candidate read_bytes, billed IOWAIT; STATUS run/exited/cand/watch/denied; ▸ marks the focused table",
        "File table — tracked files; * marks the active sort column; FROM is the branch holding the file (… = migrated earlier), TO is the marked target",
        "Tier reads / iowait — per-branch read counts and billed device-busy seconds with session share",
        "Space required — bytes the current marks would place on each branch",
        "Status line — tracking state, helper-health warnings, and transient flashes (bottom)",
        "",
        "[bold]KEYS[/bold]",
        "↑/↓ — move the cursor in the focused list (PageUp/PageDown jump a page)",
        "←/→ — rotate the focused list's sort column (the * column is active)",
        "Tab — switch focus between the file list and the process list",
        "Home / End — focus the process list / the file list",
        "Space — cycle the highlighted file's target branch (read-only filesystems are skipped; cycling back to the source clears the mark)",
        "Enter — open PREVIEW of the marked moves (in PREVIEW: execute them)",
        "Esc — in PREVIEW: back to Monitoring",
        "- — clear the mark on the highlighted file",
        "c — clear session stats (press twice within 4s)",
        "s — show/hide exited processes in the PROCESS table",
        "m — mmap: scan for processes reading via mmap (invisible to fatrace) and focus PROCESS; Enter on a candidate toggles fault watching (cand → watch; denied = another user's process — the status line prints the exact sudo command)",
        "[ / ] — sampler interval −5ms / +5ms (faster/slower device-busy sampling)",
        "M — toggle the NAND-source warning (flashes when marking a file sourced from SSD/NVMe; PREVIEW warns too)",
        "? — this help (any key dismisses it)",
        "q — quit (press twice within 4s); Ctrl-C does the same",
        "",
        "[bold]PREVIEW[/bold] — Enter: execute · Esc: back · q: quit without moving",
    ]


def _tier_table(branches, labels, tier_reads, tier_iowait) -> "Table":
    """Reads/iowait per branch as a Rich table — one column per branch,
    so Rich's layout guarantees the columns align (no manual padding)."""
    from rich.table import Table
    from rich.text import Text

    total_r = sum(tier_reads) or 1
    total_io = sum(tier_iowait) or 1.0
    table = Table(show_header=True, header_style="bold", box=None, padding=(0, 1), expand=False)
    table.add_column("")
    for label, branch in zip(labels, branches):
        color = speed_color(branch.speed_class)
        table.add_column(Text.from_markup(f"[{color}]{label}[/{color}]"), justify="right")
    table.add_row(
        "[bold]Tier reads:[/bold]",
        *[f"{fmt_si(n)} ({n / total_r * 100:.0f}%)" for n in tier_reads],
    )
    table.add_row(
        "[bold]iowait:[/bold]",
        *[f"{_fmt_secs(v)}s ({v / total_io * 100:.0f}%)" for v in tier_iowait],
    )
    return table


def _next_target_branch(branches, source_idx: int, current_idx: int | None) -> int | None:
    """Next move-target branch after ``current_idx``, cycling all branches.

    Every mergerfs mode is an eligible manual target (Section 4.1 of
    SPEC): the mark is explicit user intent and dimergio writes directly
    to the branch, bypassing mergerfs policy. Branches on a read-only
    filesystem are skipped — nothing can land there. Returns None when
    cycling lands back on the source branch (the mark clears).
    """
    eligible = [i for i, b in enumerate(branches) if not b.readonly]
    if not eligible:
        return None
    cur = source_idx if current_idx is None else current_idx
    nxt = next((i for i in eligible if i > cur), eligible[0])
    return None if nxt == source_idx else nxt


def _bottom_anchored(panel, console):
    """Pad with blank lines above ``panel`` so it rests at the bottom of
    the terminal when it doesn't fill the screen height."""
    from rich.console import Group
    from rich.text import Text

    with console.capture() as capture:
        console.print(panel)
    missing = console.size.height - capture.get().count("\n")
    if missing <= 0:
        return panel
    # "\n" * (missing - 1) renders exactly `missing` blank lines.
    return Group(Text("\n" * (missing - 1)), panel)


class Collector:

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
        self._mounts = MountTable.read()
        self._paths = PoolPaths(pool, self._mounts, self.data_path)
        self._symlink_map: dict[Path, str] = self._build_symlink_map()
        self._paths.extra_targets = self._symlink_map
        from .mmap import MmapWatcher

        self._mmap_notice: str | None = None
        self._mmap_unresolved = 0
        self._mmap_unreadable = 0
        self._fatrace_error: str | None = None
        self._fatrace_warning: str | None = None
        self._fatrace_stopped = False
        self._mmap_watcher = MmapWatcher(
            path_ok=lambda p: self._paths.tracked(p) is not None,
            use_sudo=use_sudo,
            interval_ms=iowait_interval_ms,
            on_failure=self._on_mmap_failure,
        )

    def _on_mmap_failure(self, reason: str) -> None:
        self._mmap_notice = f"mmap tracing failed: {reason}"

    def _root_watch_command(self, pid: int | None = None) -> str:
        """The exact sudo command that can read another user's /proc maps.

        Uses the resolved installed executable (sudo's secure_path may
        not contain the directory dimergio was found in) and preserves
        the invoking user's HOME/XDG_STATE_HOME so state stays in that
        user's state directory instead of root's.
        """
        exe = shutil.which("dimergio") or sys.argv[0]
        parts = ["sudo"]
        try:
            home = str(Path.home())
        except RuntimeError:
            home = ""
        if home:
            parts.append(f"HOME={home}")
        if xdg := os.environ.get("XDG_STATE_HOME"):
            parts.append(f"XDG_STATE_HOME={xdg}")
        parts += [exe, "watch"]
        if pid is not None:
            parts += ["--mmap-pid", str(pid)]
        parts += ["--pool", str(self.pool.mount)]
        if self.data_path != self.pool.mount:
            parts += ["--data", str(self.data_path)]
        return shlex.join(parts)

    def _build_symlink_map(self) -> dict[Path, str]:
        """Real file → shortest symlink relpath, indexed from pwd up to
        ``symlink_depth``; display only, and depth 0 disables the map.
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
                            target = self._paths.canonical(Path(os.path.realpath(e.path)))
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

    def _display_name_for(self, path: Path) -> str:
        target = self._paths.canonical(path)
        if target is not None:
            link = self._symlink_map.get(target)
            if link is not None:
                return link
        return self._paths.rel(path)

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
        use_sudo = self.use_sudo and os.geteuid() != 0
        fatrace = _sudo_fatrace_binary() if use_sudo else _fatrace_binary()
        cmd = [fatrace, "-f", "RW", "-u", "-t", "-t"]
        if use_sudo:
            # An interactive sudo prompt started while the TUI owns the tty
            # is unreachable and its termios restore kills the TUI's keyboard
            # input (the same hazard mmap.py documents).
            cmd = ["sudo", "-n"] + cmd
        return cmd

    def _drain_fatrace_stderr(self, proc) -> None:
        if proc.stderr is None:
            return
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                self._fatrace_stderr.append(line)
                if "Operation not permitted" in line and self._fatrace_warning is None:
                    self._fatrace_warning = f"fatrace denied a watch: {line}"
                    logger.warning("%s", self._fatrace_warning)
        except (OSError, ValueError):
            pass

    def _note_fatrace_exit(self, proc) -> None:
        if self._fatrace_stopped or self._fatrace_error is not None:
            return
        tail = self._fatrace_stderr[-1] if self._fatrace_stderr else "no output"
        self._fatrace_error = f"fatrace exited (code {proc.poll()}): {tail}"
        logger.warning("%s", self._fatrace_error)

    def start_fatrace(self, sampler: IOWaitSampler) -> None:
        """Spawn fatrace and its reader thread together so pause/resume can
        never leave a running fatrace with no reader.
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
                event = self.feed_line(line, sampler)
                if event is not None:
                    if self._verbose:
                        logger.info("  → event: br=%d pid=%d path=%s", event.branch_idx, event.pid, event.file_path)
                elif self._verbose:
                    logger.info("  → dropped")
            self._note_fatrace_exit(self._fatrace_proc)

        def stderr_drain() -> None:
            assert self._fatrace_proc is not None
            self._drain_fatrace_stderr(self._fatrace_proc)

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
        if self._fatrace_proc is None:
            return
        self._fatrace_stopped = True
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

    def _use_interactive(self) -> bool:
        return (
            not self.pid
            and not self.process_name
            and not self._no_interactive
            and sys.stdin.isatty()
        )

    def run(self) -> dict[Path, FileAccumulator]:
        if self._preloaded is not None:
            self._accumulators = dict(self._preloaded)
            use_interactive = self._use_interactive()
            if use_interactive:
                sampler = IOWaitSampler([], [], debug_log=self._debug_log)
                self._sampler = sampler
                sampler.start()
                self._run_interactive(sampler=sampler)
                sampler.stop()
            nfiles = len(self._accumulators)
            nreads = sum(a.total_reads for a in self._accumulators.values())
            logger.info("done (preloaded) — %d reads, %d files", nreads, nfiles)
            return self._accumulators

        domains, br2domain = io_domains(self.pool.branches, self._mounts)
        sampler = IOWaitSampler(
            domains,
            br2domain,
            self.iowait_interval_ms,
            debug_log=self._debug_log,
            on_charge=self._charge,
        )
        sampler.start()
        self._sampler = sampler
        # Startup can raise SystemExit before the try below; tear down what it started.
        try:
            self.start_fatrace(sampler)
        except SystemExit:
            self.stop_fatrace()
            sampler.stop()
            raise

        for pid in self.mmap_pids:
            if self._mmap_watcher.enable(pid, self._on_mmap):
                continue
            reason = self._mmap_watcher.last_error or "unknown reason"
            print(
                f"mmap tracing for pid {pid} could not start: {reason}",
                file=sys.stderr,
            )
            print("Fix the helper permissions with: dimergio setup", file=sys.stderr)
            self.stop_fatrace()
            sampler.stop()
            sys.exit(1)

        use_interactive = self._use_interactive()

        try:
            if use_interactive:
                self._run_interactive(sampler=sampler)
            else:
                self._run_passive()
        finally:
            self._stop_flag.set()
            self.stop_fatrace()
            sampler.stop()
            self._mmap_watcher.stop()

        nfiles = len(self._accumulators)
        nreads = sum(a.total_reads for a in self._accumulators.values())
        written = len(self._written_paths)
        logger.info("done — %d reads, %d files (%d written)", nreads, nfiles, written)

        return self._accumulators

    def _pid_stats_total_reads(self) -> int:
        return sum(s.read_count for s in self._pid_stats.values())

    def _run_passive(self) -> None:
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

    def _run_interactive(self, *, sampler: IOWaitSampler) -> None:
        # rich calls os.getcwd() at import time; a cwd on a mount that
        # died since startup must not crash the TUI here.
        sanitize_cwd(self.pool.mount)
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

        in_preview = False
        in_help = False
        file_scroll = 0
        file_selected = 0
        sort_key = KEYS.SORT[0]
        file_marks: dict[Path, int] = {}
        pending_plans: list = []
        quit_confirm_at: float | None = None
        clear_stats_at: float | None = None
        show_exited: bool = False
        focus = "files"
        proc_scroll = 0
        proc_selected = 0
        proc_sort = KEYS.PROC_SORT[0]
        flash_msg = ""
        flash_at: float | None = None

        branches = self.pool.branches
        branch_labels = self.pool.labels()

        def _head_table(mode_markup: str) -> Table:
            """Screen-mode name at top-left, dimergio at top-right."""
            head = Table(box=None, show_header=False, padding=(0, 0), expand=True)
            head.add_column("", ratio=1)
            head.add_column("", justify="right")
            head.add_row(
                Text.from_markup(f"{mode_markup} — {self.pool.mount}"),
                Text("dimergio"),
            )
            return head

        def _fmt_duration(secs: float) -> str:
            m, s = divmod(int(secs), 60)
            h, m = divmod(m, 60)
            if h:
                return f"{h}:{m:02d}:{s:02d}"
            return f"{m:02d}:{s:02d}"

        def _display_label(acc) -> str:
            return acc.display_name or self._display_name_for(acc.path)

        def _sort_value(acc, key: str) -> float:
            if key == "iowait_per_mb":
                return _iowait_per_mb(acc)
            if key == "reads":
                return float(acc.total_reads)
            return acc.iowait_debt  # "iowait"

        def _sorted_files(key: str | None = None):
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

        # State cannot change mid-session; collect migrated paths once.
        from .state import StateManager

        _moved_paths = {e.pool_path for e in StateManager(self.pool).all()}

        def _on_multiple_branches(acc) -> bool:
            return self._paths.rel(acc.path) in _moved_paths

        # Stat each path once per session; dimergio never rewrites or moves these files.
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
            return acc.iowait_debt / (_effective_size(acc) / 1_000_000)

        def _calc_select_stats() -> tuple[float, float, dict[int, int]]:
            marked = [
                acc for acc in _sorted_files()
                if (tidx := file_marks.get(acc.path)) is not None and tidx < len(branches)
            ]
            # Weight savings by physical size vs the marked set's average;
            # fatrace has no per-event bytes, so only the estimate rescales,
            # never which files are marked.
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

        def _visible_file_slice(sorted_f):
            max_vis = _visible_rows()
            scroll_end = min(len(sorted_f), file_scroll + max_vis)
            return max_vis, scroll_end, sorted_f[file_scroll:scroll_end]

        def _quit_confirm_status() -> Text | None:
            if quit_confirm_at is not None:
                return Text("Press q again within 4s to quit, any other key to cancel.", style="bold yellow")
            return None

        def _build_browse(now: float) -> Panel:
            nonlocal focus, proc_scroll, proc_selected, flash_msg, flash_at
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
                # Helper-health problems stay visible until they clear;
                # a quiet session must look broken, not merely idle.
                if self._fatrace_error is not None:
                    status_text = self._fatrace_error
                    status_style = "bold red"
                elif self._mmap_notice is not None:
                    status_text = self._mmap_notice
                    status_style = "bold yellow"
                elif self._fatrace_warning is not None:
                    status_text = self._fatrace_warning
                    status_style = "bold yellow"
                elif self.is_monitoring:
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
                "[bold]Tiers:[/bold]  " + "  ".join(
                    f"[{speed_color(b.speed_class)}]{i}:{branch_labels[i]}({b.speed_weight}x)[/{speed_color(b.speed_class)}]"
                    for i, b in enumerate(branches)
                )
                + f"   [dim]M:nand:[/dim]{'ON' if nand_warn else 'OFF'}"
            )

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
                        "denied": "[red]denied[/red]",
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
                    from_label = branch_labels[acc.branch_idx] + ("…" if _on_multiple_branches(acc) else "")
                    from_c = speed_color(br.speed_class)

                    tidx = file_marks.get(acc.path)
                    if tidx is not None and tidx < len(branches):
                        tgt = branches[tidx]
                        to_cell = f"[{speed_color(tgt.speed_class)}]{branch_labels[tidx]}[/{speed_color(tgt.speed_class)}]"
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

            tier_reads = [0] * len(branches)
            tier_iowait = [0.0] * len(branches)
            for acc in self._accumulators.values():
                idx = acc.branch_idx if acc.branch_idx < len(branches) else 0
                tier_reads[idx] += acc.total_reads
                tier_iowait[idx] += acc.iowait_debt
            tier_stats = _tier_table(branches, branch_labels, tier_reads, tier_iowait)

            est_saved, est_time, space_req = _calc_select_stats()
            space_parts = [
                f"[{speed_color(b.speed_class)}]{branch_labels[i]} {fmt_bytes(space_req.get(i, 0))}[/{speed_color(b.speed_class)}]"
                for i, b in enumerate(branches)
            ]
            space_line = Text.from_markup(
                f"[bold]est. iowait saved[/bold] {est_saved:.1f}s   "
                f"[bold]est. move time[/bold] {est_time:.1f}s   "
                f"[bold]space required[/bold]  {'  '.join(space_parts)}"
            )

            sub = KEYS.BROWSE_HINT

            body: list = [header, tiers_line]
            if proc_table is not None:
                body.append(proc_table)
            body += [file_table, tier_stats, space_line]
            return Panel(
                Group(_head_table("[bold green]Monitoring[/bold green]"), *body, status),
                subtitle=sub,
                border_style="dim",
            )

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
                    f"[{sc}]{branch_labels[acc.branch_idx]}[/{sc}]",
                    f"[{tc}]{branch_labels[plan.target_branch_idx]}[/{tc}]",
                    _display_label(acc),
                    fmt_bytes(sz),
                )

            header = Text.from_markup(
                f"[bold]{len(pending_plans)} move(s)[/bold]  total {fmt_bytes(total)}"
            )
            qc = _quit_confirm_status()
            status = qc if qc is not None else Text("Enter: execute   Esc: back to browse   q: quit", style="bold yellow")

            parts: list = [header, table]
            warning = _nand_warning(pending_plans, branches, nand_warn)
            if warning is not None:
                parts.append(Text.from_markup(f"[bold yellow]{warning}[/bold yellow]"))
            parts.append(status)
            return Panel(
                Group(_head_table("[bold yellow]PREVIEW[/bold yellow]"), *parts),
                subtitle=KEYS.PREVIEW_HINT,
                border_style="yellow",
            )

        def _build_help() -> Panel:
            return Panel(
                Group(
                    _head_table("[bold green]HELP[/bold green]"),
                    Text.from_markup("\n".join(_help_lines())),
                ),
                subtitle="any key: back",
                border_style="green",
            )

        def _nav_file(key: str) -> bool:
            nonlocal file_scroll, file_selected
            kind = KEYS.NAV.get(key)
            if kind is None:
                return False
            n = len(_sorted_files())
            max_vis = _visible_rows()
            file_scroll, file_selected = apply_nav(file_scroll, file_selected, n, max_vis, kind)
            return True

        def _proc_rows() -> list[tuple[int, str, int, int, str]]:
            """Rows as (pid, name, reads, mmap_bytes, status), sorted by the
            focused ``proc_sort`` column.
            """
            rows: list[tuple[int, str, int, int, str]] = []
            seen: set[int] = set()
            for c in self._mmap_watcher.candidates():
                seen.add(c.pid)
                stat = self._pid_stats.get(c.pid)
                reads = stat.read_count if stat else 0
                if self._mmap_watcher.is_watching(c.pid):
                    status = "watch"
                elif c.unreadable:
                    status = "denied"
                else:
                    status = "cand"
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
            nonlocal nand_warn, auto_detect_done, pending_plans, in_preview, in_help

            if in_help:
                # Any key dismisses help; the key is consumed, never acted on.
                in_help = False
                return False
            if key == KEYS.HELP:
                in_help = True
                return False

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
                    self._mmap_notice = f"mmap: {reason}"
                    _set_flash(f"mmap: {reason}")
                    return False
                self._mmap_watcher.scan()
                if self._mmap_watcher.scan_unreadable:
                    denied = sum(
                        1 for c in self._mmap_watcher.candidates() if c.unreadable
                    )
                    self._mmap_notice = (
                        f"mmap scan: {self._mmap_watcher.scan_unreadable} process(es) "
                        f"unreadable (different user), {denied} name the data path "
                        f"(PROCESS rows marked denied) — run: "
                        f"{self._root_watch_command()}"
                    )
                elif (self._mmap_notice or "").startswith("mmap scan:"):
                    self._mmap_notice = None
                _focus_procs()
                return False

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
                if not _proc_visible_rows():
                    focus = "files"
                else:
                    if _nav_proc(key):
                        return False
                    if key == KEYS.ENTER:
                        rows = _proc_visible_rows()
                        if rows and proc_selected < len(rows):
                            pid, name, _reads, _mmap_b, status = rows[proc_selected]
                            if status == "denied":
                                reason = (
                                    f"pid {pid} ({name}) belongs to another user: "
                                    f"/proc/{pid}/maps is unreadable without root"
                                )
                                self._mmap_notice = (
                                    f"{reason} — run: "
                                    f"{self._root_watch_command(pid)}"
                                )
                                _set_flash(reason)
                                return False
                            if self._mmap_watcher.is_watching(pid):
                                self._mmap_watcher.disable(pid)
                            elif not self._mmap_watcher.enable(pid, self._on_mmap):
                                reason = self._mmap_watcher.last_error or "unknown reason"
                                logger.warning("mmap tracing for pid %d could not start: %s", pid, reason)
                                self._mmap_notice = f"mmap tracing for pid {pid} could not start: {reason}"
                                _set_flash(f"mmap: {reason}")
                            else:
                                self._mmap_notice = None
                    return False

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
                    nxt = _next_target_branch(branches, acc.branch_idx, tidx)
                    if nxt is None:
                        file_marks.pop(acc.path, None)
                    else:
                        file_marks[acc.path] = nxt
                        if nand_warn and _is_nand_branch(branches[acc.branch_idx]):
                            _set_flash(
                                f"source branch {branch_labels[acc.branch_idx]} is NAND flash "
                                "— moving it reads the file back (M toggles this warning)"
                            )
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

        # Raw mode is already on: assemble escape sequences ourselves, as in
        # readchar.readkey(), but without its TCSAFLUSH dropping keystrokes.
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
        # Sequences come from this terminal's terminfo; normalize_key's
        # kitty-compatible dialect table is the fallback.
        _keymap = terminfo_keymap()

        def _read_raw_key() -> str | None:
            """One keystroke; escape sequences are assembled in
            tui_keys.read_key, which bounds the wait after a bare ESC.
            """
            import select

            def _read() -> str | None:
                return _fd_read_char(_fd)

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

        def _get_layout():
            if in_help:
                panel = _build_help()
            elif in_preview:
                panel = _build_preview()
            else:
                panel = _build_browse(time.time())
            return _bottom_anchored(panel, console)

        try:
            with Live(console=console, screen=True, refresh_per_second=4, get_renderable=_get_layout):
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
            pass
        finally:
            _stop_reader.set()
            # Wake the reader stuck in sys.stdin.read(1) so it sees the stop flag.
            try:
                os.write(_fd, b"\x00")
            except OSError:
                pass
            t.join(timeout=1)
            termios.tcsetattr(_fd, termios.TCSADRAIN, _old_term)

    def feed_line(self, line: str, sampler: IOWaitSampler | None = None) -> ReadEvent | None:
        """Ingest one fatrace line: tracked-path and branch resolution,
        write marking, accumulation, and (live only) sampler recording.
        The single ingestion path for the live reader and offline replay.
        """
        m = _LINE_RE.match(line)
        if not m:
            if self._verbose:
                logger.info("  parse: regex no match on: %s", line[:120])
            return None
        event_type = m.group("event")
        uid = int(m.group("uid"))
        path_str = m.group("path")

        if uid != self._my_uid and not self.use_sudo and os.geteuid() != 0:
            if self._verbose:
                logger.info("  parse: uid=%d != my_uid=%d path=%s", uid, self._my_uid, path_str[:80])
            return None

        file_path = self._paths.tracked(Path(path_str))
        if file_path is None:
            if self._verbose:
                logger.info("  parse: not in data_path and no volume remap: %s", path_str[:80])
            return None

        if "W" in event_type:
            self._written_paths.add(file_path)
            if self._verbose:
                logger.info("  parse: W in event=%s → marked written: %s", event_type, file_path)
            ts = float(m.group("ts"))
            pid = int(m.group("pid"))
            proc = m.group("proc")
            s = self._ensure_pid_stat(pid, proc, ts)
            s.write_count += 1
            s.last_seen = ts
            s.process_name = proc
            branch_idx = self._paths.branch(file_path)
            if branch_idx is not None:
                acc = self._get_acc(file_path, branch_idx, ts)
                acc.write_count += 1
                acc.last_seen = ts

        if event_type[0] != "R":
            return None

        ts = float(m.group("ts"))
        pid = int(m.group("pid"))
        proc = m.group("proc")

        branch_idx = self._paths.branch(file_path)
        if branch_idx is None:
            # Symlink/mergerfs artifact with no real branch location: drop, don't guess.
            if self._verbose:
                logger.info("  parse: no branch holds %s — dropped", file_path)
            return None
        event = ReadEvent(
            file_path=file_path,
            pid=pid,
            process_name=proc,
            uid=uid,
            gid=int(m.group("gid")),
            timestamp=ts,
            branch_idx=branch_idx,
        )
        self._accumulate(event, sampler)
        return event

    def _get_acc(self, path: Path, branch_idx: int, ts: float) -> FileAccumulator:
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

    def _accumulate(self, event: ReadEvent, sampler: IOWaitSampler | None = None) -> None:
        self._update_pid_stats(event)
        acc = self._get_acc(event.file_path, event.branch_idx, event.timestamp)
        acc.observe(event.timestamp)
        if sampler is not None:
            sampler.record_event(event.branch_idx, (event.file_path, event.pid))

    def _charge(self, charges: dict[object, float]) -> None:
        """Apply a closed window's bill, in seconds, to files and pids;
        runs on the sampler thread.
        """
        for key, seconds in charges.items():
            path, pid = cast("tuple[Path, int]", key)
            acc = self._accumulators.get(path)
            if acc is not None:
                acc.charge(seconds)
            stat = self._pid_stats.get(pid)
            if stat is not None:
                stat.total_iowait_sec += seconds

    def _on_mmap(self, pid: int, addr: int, count: int) -> None:
        """Merge an aggregated mmap page-fault window: each fault counts as
        one read event, closing the gap for reads fatrace cannot see.
        """
        if count <= 0 or self._sampler is None:
            return
        path = self._mmap_watcher.resolve_path(pid, addr)
        if path is None:
            if pid in self._mmap_watcher.maps_denied:
                first = self._mmap_unreadable == 0
                self._mmap_unreadable += count
                self._mmap_notice = (
                    f"mmap faults unresolved ({self._mmap_unreadable} faults): "
                    f"/proc/{pid}/maps unreadable (different user) — "
                    f"run: {self._root_watch_command(pid)}"
                )
                if first:
                    logger.warning("%s", self._mmap_notice)
            else:
                self._note_unresolved_mmap(pid)
            return
        norm = self._paths.tracked(path)
        if norm is None:
            return

        ts = time.time()
        branch_idx = self._paths.branch(norm)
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

    def _note_unresolved_mmap(self, pid: int) -> None:
        self._mmap_unresolved += 1
        reason = (
            f"mmap faults unresolved ({self._mmap_unresolved}): "
            f"no mapping matched the faulting address (pid {pid})"
        )
        if self._mmap_unresolved == 1:
            logger.warning("%s", reason)
        self._mmap_notice = reason
