from __future__ import annotations

import collections
import logging
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class MmapCandidate:
    pid: int
    process_name: str
    read_bytes: int = 0
    # Another user's process: its cmdline names the data path, but /proc
    # io and maps are unreadable, so faults could never resolve to files.
    unreadable: bool = False


def proc_comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def _proc_io_read_bytes(pid: int) -> int:
    """``read_bytes`` from /proc/<pid>/io — includes mmap page-in I/O."""
    try:
        with open(f"/proc/{pid}/io") as f:
            for line in f:
                if line.startswith("read_bytes:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0


# dimergio's own bin/, beside this package: the same place the fatrace
# capability copy lives, so one uninstall removes both binaries.
_PACKAGE_BIN = Path(__file__).resolve().parent / "bin"


class MmapWatcher:
    """Detect mmap (page-fault) reads that fanotify/fatrace never see.

    fanotify does not report mmap(2) accesses, so MmapWatcher counts page
    faults per (pid, mapping start) with a CO-RE eBPF tracer (``dimergio-mmap``) and
    hands them to the normal accumulation pipeline. Cost scales with faults.
    """

    MAPS_TTL_S = 2.0
    STARTUP_TIMEOUT_S = 2.0

    def __init__(
        self,
        path_ok: Callable[[Path], bool],
        use_sudo: bool = False,
        binary: str | None = None,
        interval_ms: int = 10,
        on_failure: Callable[[str], None] | None = None,
    ) -> None:
        self._path_ok = path_ok
        self._use_sudo = use_sudo
        self.last_error: str | None = None
        self._binary = binary or self._find_binary()
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._watching: set[int] = set()
        # Pids whose /proc/<pid>/maps could not be read (different user):
        # their faults arrive but can never be resolved to paths.
        self.maps_denied: set[int] = set()
        self.scan_unreadable: int = 0
        # pid -> (mapping start -> path, when the map was built)
        self._map_cache: dict[int, tuple[dict[int, Path], float]] = {}
        self._candidates: list[MmapCandidate] = []
        self._on_event: Callable[[int, int, int], None] | None = None
        self._on_failure = on_failure
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=5)
        self._interval_ms = interval_ms
        self._startup = threading.Event()
        self._startup_ok = False

    def _find_binary(self) -> str | None:
        """Locate the tracer, but never let an environment variable pick a
        binary that root would then execute."""
        override = os.environ.get("DIMERGIO_MMAP_BIN")
        package = _PACKAGE_BIN / "dimergio-mmap"
        candidate = override or (str(package) if package.is_file() else None)
        if candidate is None:
            candidate = shutil.which("dimergio-mmap")
        if candidate is None:
            self.last_error = (
                f"dimergio-mmap not found: build it with "
                f"`make -C {_PACKAGE_BIN.parent / 'bpf'} install`"
            )
            return None
        if not os.access(candidate, os.X_OK):
            self.last_error = f"dimergio-mmap is not executable: {candidate}"
            return None
        if os.geteuid() == 0:
            try:
                st = os.stat(candidate)
            except OSError:
                self.last_error = f"dimergio-mmap is unreadable: {candidate}"
                return None
            if st.st_mode & 0o022:
                self.last_error = (
                    f"refusing to run a writable tracer as root: {candidate}"
                )
                return None
            # sudo dimergio must be able to run the tracer that its own user
            # installed; a direct root login still needs a root-owned file.
            sudo_uid = os.environ.get("SUDO_UID")
            allowed_owner = st.st_uid == 0 or (
                sudo_uid is not None and str(st.st_uid) == sudo_uid
            )
            if not allowed_owner:
                self.last_error = (
                    f"refusing to run a tracer owned by another user as root: "
                    f"{candidate} (uid {st.st_uid}) — rebuild it as yourself: "
                    f"dimergio setup --rebuild"
                )
                return None
        return candidate

    @property
    def available(self) -> bool:
        return self._binary is not None

    def candidates(self) -> list[MmapCandidate]:
        with self._lock:
            return list(self._candidates)

    def is_watching(self, pid: int) -> bool:
        with self._lock:
            return pid in self._watching

    def watching(self) -> set[int]:
        with self._lock:
            return set(self._watching)

    def scan(self) -> list[MmapCandidate]:
        """Processes doing storage I/O whose mappings fall under the watched
        data path, sorted by total ``read_bytes``.

        ``read_bytes`` is a monotonic counter, so ordering is stable between
        scans; a rate would collapse to zero.
        """
        totals: list[MmapCandidate] = []
        unreadable = 0
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            name = proc_comm(pid)
            if not name:
                continue
            rb = _proc_io_read_bytes(pid)
            if rb > 0 and self._has_mapping_under_data(pid):
                totals.append(MmapCandidate(pid=pid, process_name=name, read_bytes=rb))
            else:
                # Distinguish "no I/O" from "another user's process":
                # /proc/<pid>/maps is owner-only, so a PermissionError
                # here means this pid can never be a resolvable candidate.
                try:
                    with open(f"/proc/{pid}/maps"):
                        pass
                except PermissionError:
                    unreadable += 1
                    if self._cmdline_names_data(pid):
                        totals.append(MmapCandidate(
                            pid=pid, process_name=name, unreadable=True,
                        ))
                except OSError:
                    pass
        totals.sort(key=lambda c: (not c.unreadable, c.read_bytes), reverse=True)
        with self._lock:
            self._candidates = totals
            self.scan_unreadable = unreadable
        return totals

    def _cmdline_names_data(self, pid: int) -> bool:
        """Whether a process we cannot read maps for names a watched path in
        its world-readable cmdline."""
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read()
        except OSError:
            return False
        for arg in raw.decode("utf-8", errors="replace").split("\0"):
            if not arg.startswith("/"):
                continue
            try:
                if self._path_ok(Path(arg)):
                    return True
            except OSError:
                continue
        return False

    def _has_mapping_under_data(self, pid: int) -> bool:
        try:
            with open(f"/proc/{pid}/maps") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 6 and parts[5].startswith("/"):
                        if "(deleted)" in line:
                            continue
                        try:
                            if self._path_ok(Path(parts[5])):
                                return True
                        except OSError:
                            continue
        except OSError:
            return False
        return False

    def enable(self, pid: int, on_event: Callable[[int, int, int], None]) -> bool:
        """Start tracing ``pid``'s mmap page faults; False when the tracer is
        unavailable or failed to start."""
        if not self._binary:
            if self.last_error is None:
                self.last_error = "mmap tracer is not available"
            return False
        with self._lock:
            if pid in self._watching:
                return True
            self._on_event = on_event
            if self._proc is None and not self._start_tracer():
                return False
            self._watching.add(pid)
            self._send(f"+{pid}\n")
            if self._proc is not None and isinstance(self._proc.poll(), int):
                self._watching.discard(pid)
                self.last_error = (
                    self._stderr_tail[-1] if self._stderr_tail else "mmap tracer exited"
                )
                logger.warning("%s", self.last_error)
                if self._on_failure is not None:
                    self._on_failure(self.last_error)
                return False
        return True

    def disable(self, pid: int) -> None:
        should_stop = False
        with self._lock:
            if pid not in self._watching:
                return
            self._watching.discard(pid)
            self._map_cache.pop(pid, None)
            if self._proc is not None:
                self._send(f"-{pid}\n")
            should_stop = not self._watching
        if should_stop:
            self._stop_tracer()

    def set_interval_ms(self, ms: int) -> None:
        self._interval_ms = ms
        with self._lock:
            if self._proc is not None:
                self._send(f"i {ms}\n")

    def stop(self) -> None:
        with self._lock:
            self._watching.clear()
            self._map_cache.clear()
        self._stop_tracer()

    def _start_tracer(self) -> bool:
        assert self._binary is not None
        self._startup.clear()
        self._startup_ok = False
        self.last_error = None
        cmd = [self._binary, "--interval-ms", str(self._interval_ms),
               "--owner-pid", str(os.getpid())]
        if self._use_sudo and os.geteuid() != 0:
            # The tracer runs under sudo while the TUI owns the terminal: an
            # interactive prompt would restore termios over the TUI's raw mode
            # and kill keyboard input, so require passwordless sudo and detach.
            if subprocess.run(["sudo", "-n", "true"]).returncode != 0:
                import getpass
                self.last_error = "mmap tracer needs passwordless sudo"
                logger.warning(
                    "mmap tracer needs passwordless sudo — run:\n"
                    "  echo '%s ALL=(root) NOPASSWD: %s' | "
                    "sudo tee /etc/sudoers.d/dimergio-mmap && sudo chmod 0440 /etc/sudoers.d/dimergio-mmap",
                    getpass.getuser(),
                    self._binary,
                )
                return False
            cmd = ["sudo"] + cmd
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            self.last_error = f"mmap tracer failed to start: {exc}"
            logger.warning("%s", self.last_error)
            return False
        self._proc = proc
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, args=(proc,), daemon=True
        )
        self._stderr_thread.start()
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()
        for pid in self._watching:
            self._send(f"+{pid}\n")
        if not self._startup.wait(self.STARTUP_TIMEOUT_S):
            if self.last_error is None:
                self.last_error = "mmap tracer did not attach"
            self._stop_tracer()
            return False
        if not self._startup_ok:
            self._stop_tracer()
            return False
        return True

    def _drain_stderr(self, proc) -> None:
        """Keep the tracer's error lines so a failure can name its cause; the
        child prints one startup line, or a libbpf reason when attach fails.
        """
        if proc.stderr is None:
            return
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                self._stderr_tail.append(line)
                if "attached" in line:
                    logger.info("mmap tracer: %s", line)
                    self._startup_ok = True
                    self._startup.set()
                elif "failed to enable pid" in line:
                    self.last_error = line
                    logger.warning("%s", line)
                    if self._on_failure is not None:
                        self._on_failure(line)
                elif any(
                    marker in line
                    for marker in ("failed to load BPF", "failed to attach kprobe",
                                   "failed to open BPF")
                ):
                    self.last_error = line
                    logger.warning("mmap tracing failed: %s", line)
                    self._startup_ok = False
                    self._startup.set()
                    if self._on_failure is not None:
                        self._on_failure(line)
        except (OSError, ValueError):
            pass
        if not self._startup.is_set():
            if self.last_error is None:
                self.last_error = (
                    self._stderr_tail[-1]
                    if self._stderr_tail
                    else "mmap tracer exited before attaching"
                )
            self._startup_ok = False
            self._startup.set()

    def _stop_tracer(self) -> None:
        proc, thread = self._proc, self._thread
        self._proc = None
        self._thread = None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass
        if thread is not None:
            thread.join(timeout=2)
        stderr_thread = self._stderr_thread
        self._stderr_thread = None
        if stderr_thread is not None:
            stderr_thread.join(timeout=2)

    def _send(self, data: str) -> None:
        proc = self._proc
        if proc is not None and proc.stdin is not None:
            try:
                proc.stdin.write(data.encode())
                proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass

    def _reader(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) != 3:
                continue
            try:
                pid, addr, count = int(parts[0]), int(parts[1]), int(parts[2])
            except ValueError:
                continue
            cb = self._on_event
            if cb is not None:
                cb(pid, addr, count)
        # Unexpected exit: the user's trace request failed; report the child's reason.
        with self._lock:
            expected = self._proc is not proc
            if not expected:
                self._proc = None
                self._thread = None
                self._watching.clear()
                self._map_cache.clear()
        if not expected:
            stderr_thread = self._stderr_thread
            if stderr_thread is not None:
                stderr_thread.join(timeout=1.0)
            code = proc.poll()
            reason = (
                self._stderr_tail[-1]
                if self._stderr_tail
                else f"tracer exited without output (code {code})"
            )
            self.last_error = reason
            logger.warning("mmap tracing failed: %s", reason)
            if self._on_failure is not None:
                self._on_failure(reason)

    def resolve_path(self, pid: int, addr: int) -> Path | None:
        """Resolve a mapping start address to the file behind it.

        A mergerfs-mapped file faults on its backing file, so inodes never
        match the FUSE inode in /proc/<pid>/maps; the start address does, and
        its line carries the path the process opened.
        """
        with self._lock:
            cached = self._map_cache.get(pid)
        if cached is not None:
            paths, built = cached
            if addr in paths:
                return paths[addr]
            if time.monotonic() - built < self.MAPS_TTL_S:
                return None
        paths = self._build_addr_map(pid)
        with self._lock:
            self._map_cache[pid] = (paths, time.monotonic())
        return paths.get(addr)

    def _build_addr_map(self, pid: int) -> dict[int, Path]:
        d: dict[int, Path] = {}
        try:
            with open(f"/proc/{pid}/maps") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) < 6 or not parts[5].startswith("/"):
                        continue
                    if "(deleted)" in line:
                        continue
                    try:
                        start = int(parts[0].split("-", 1)[0], 16)
                    except ValueError:
                        continue
                    d[start] = Path(parts[5])
        except PermissionError:
            self.maps_denied.add(pid)
        except OSError:
            pass
        else:
            self.maps_denied.discard(pid)
        return d
