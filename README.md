# dimergio

## Purpose

Linux has some great options for IO caching... At the high end.
LVM2 cache is good, but if the drive dies you're in for some pain.
ZFS is also great... if you have plenty of memory...
Bcachefs is very promising, but not ready yet.

So if you want to turbo charge a pool of spinning rust with a bit of NAND what can you do?

For many mergerfs fills this gap... But there's no system for distributing files.

dimergio was written (poorly) to perform the analysis in realtime on a live system and
distribute files between mergerfs component filesystems in a bid to squeeze the most
user experience out of your precious NAND.

The motivating usecase is game data files which can easily consume 50GB per title and expect
random access to be nearly instant.  Devs assume everyone has their library on a Gen4 nvme.
But the majority of game data is rarely used, while a few files are indispensable.
So dimergio aims to watch and notice which files have the most bang for your bytes.
Keeping writable and rarely read files on a second disk can increase IOPS and throughput 
if file distribution is ideal, and keeping unchanging files on NAND preserves lifespan.

## Method

Watch file reads via `fatrace`, correlate with device I/O wait, and
migrate heavy-read files from slow → fast [mergerfs](https://github.com/trapexit/mergerfs)
branches. No write benchmarking, no hardware assumptions — all heuristics
from actual observation.

## Requirements

- **Linux** 6.1 or later (tested on 7.0)
- `fatrace` — file access tracing (full paths, UID filtering)
- `mergerfs` — FUSE pool with at least two branches
- Python **≥3.10** with `rich` library
- `clang`, `bpftool`, `pkg-config` and the libbpf/elf/zlib/zstd headers — only
  to build the optional mmap tracer

## Install

From the repository:

```bash
uv tool install git+https://github.com/JeffKwasha/dimergio
```

From a checkout:

```bash
uv tool install .
```

Dimergio's helper binaries — the fatrace capability copy and the optional
`dimergio-mmap` tracer — live in the package's `bin/`; an editable install
puts that inside the checkout (`src/dimergio/bin/`). Without an editable
install, `uv tool uninstall dimergio` deletes the whole tool environment and
an upgrade installs a fresh package tree, so the binaries go with it and
dimergio prints the setup commands again the next time they are missing. An
editable install keeps them in the checkout, where uninstall and upgrade
leave them alone; delete `src/dimergio/bin/` yourself if you want them gone.
A venv-level uninstall (`uv pip uninstall`, `pip uninstall`) removes only the
package's recorded files and likewise leaves `dimergio/bin/` behind.

After installing, one command prepares the privileged helpers:

```bash
dimergio setup
```

It copies the fatrace binary into the package's `bin/`, builds `dimergio-mmap`
from the packaged `bpf/` sources when they are present (`--rebuild` forces it),
and applies both capability sets with one `sudo sh -c '...'` call. In a
terminal sudo asks for your password once. With no terminal (a script or a
pipe) it uses `sudo -n` and prints that line instead of prompting. Re-running
it is safe. The binaries land in the package's
`bin/`; the tracer's build artifacts stay in the package's `bpf/`, so a
non-editable tool uninstall removes both with the package.

The optional mmap tracer is built from source. Skip it if you only need
fatrace reads; dimergio runs without it. The wheel ships the tracer's `bpf/`
sources but no binary, so build it from the package that is actually
imported — for a normal tool install that is the copy under the tool
environment, not your checkout:

```bash
make -C "<package>/bpf" install
```

`<package>` is the directory holding dimergio's `__init__.py`; dimergio names
the exact path when the tracer is missing. An editable install
(`uv tool install -e .`) keeps the package in the checkout, so
`make -C src/dimergio/bpf install` is the same command there.

`make install` builds the tracer and places it beside the fatrace copy —
nothing in `/usr/local/bin`, no sudo — then prints the `setcap` command to
run. Set `DIMERGIO_MMAP_BIN` to use a tracer that is somewhere else on disk.

For developers working on dimergio itself, install the checkout editable so
the package, its `bpf/` sources and its `bin/` stay in one place:

```bash
uv tool install -e .
```

### fatrace

fatrace is a runtime dependency, not something dimergio ships:
[martinpitt/fatrace](https://github.com/martinpitt/fatrace), GPL-3.0, in the
same class as mergerfs. Install the distro package — it is the source of the
capability copy and works directly when run as root:

```bash
sudo apt install fatrace
```

Then make the capability copy inside the installed package's `bin/` — off
every global PATH. dimergio prints these commands with your install's exact
path whenever a run needs the copy and does not have it:

```bash
mkdir -p <package>/bin
cp --reflink=auto -p /usr/sbin/fatrace <package>/bin/fatrace
chmod 0750 <package>/bin/fatrace
sudo setcap cap_sys_admin,cap_dac_read_search+ep <package>/bin/fatrace
```

Only `setcap` needs sudo. `cp --reflink=auto` shares blocks where source and
destination are on the same filesystem and copies otherwise (the file is
~31 KB), and `-p` carries the system binary's modification date over — the
staleness check compares size and date, so a copy without `-p` would be
refused as out of date the moment it is made. Before the TUI starts, dimergio
compares the copy with `/usr/sbin/fatrace`: when an apt upgrade has moved the
system binary on, size or date no longer match, and dimergio logs the
difference plus the re-install command above and exits.

A from-source build is an alternative to the copy, not an addition: put the
build on `PATH` (e.g. `~/.local/bin`) and do not create the copy — when a
copy exists it takes precedence. Pinning a commit also picks fatrace's fixes
ahead of its roughly yearly releases. The existing pin was built 2026-11-16
from upstream main `46fbb7e`, 19 commits past 0.19.1 — first built to check
fatrace's duplicate-`-t` timestamp semantics against the source rather than a
stale man page:

```bash
git clone https://github.com/martinpitt/fatrace
git -C fatrace checkout 46fbb7e   # the pin; update it deliberately
make -C fatrace
install -m 0750 fatrace/fatrace ~/.local/bin/fatrace
sudo setcap cap_sys_admin,cap_dac_read_search+ep ~/.local/bin/fatrace
```

Debug symbols are incidental, not a requirement: upstream's Makefile compiles
with `-g` and nothing strips the result, while Debian's packaging runs
`dh_strip`. dimergio never reads the symbols — `strip fatrace` before
installing if you want the smaller binary, and keep them only for gdb
backtraces of a crashing fatrace.

## Workflow

**1. Observe** — run your program through dimergio:

```bash
dimergio watch --pool /mnt/pool --data /mnt/pool/Data --pid 12345
```

dimergio spawns `fatrace -f RW -u -t -t`, samples `io_ticks` from
`/proc/diskstats` at 100Hz, and charges each read event its share of the
device-busy time from the previous sampling window.

The Rich TUI shows live process stats, file table, and tier summary on a
single Monitoring screen. Observation and selection happen together — sampling
runs continuously, so there is no separate monitor step. Press `Enter` to open
the PREVIEW panel (or `q` to quit).

**2. Select** — on the Monitoring screen, mark files for migration:

```
# FROM        TO     WRITES  IOWAIT    SIZE  FILE
1  r1    ──→  ssd        0  22.600  12.5MB  Data/textures/grass.dds
2  r1    ──→  ssd        0  19.500   438MB  Data/meshes/rock.nif
```

- Press `↑` / `↓` to highlight a file (cursor)
- Press `←` / `→` to rotate the sort column (IOW/MB → IOWAIT → READS; the active column is highlighted)
- Press `Space` to rotate the highlighted file's target branch forward
- Press `Tab` (or `Home` / `End`) to switch focus between the file list and the process list
- Press `-` to clear a mark, `c` to clear session stats
- Press `Enter` to preview the moves (ordered, color-coded by branch)
- Press `q` twice within 4s to quit (first press shows a warning; any other key cancels)
- Press `[` / `]` to speed up / slow down the iowait sampling rate (5ms steps)
- Press `?` for a full-screen help list of the display and every key (any key dismisses it)

**Watching mmap readers.** Programs that load files with `mmap` (llama.cpp
model loaders, many emulators, data loaders) never show up in fatrace — the
kernel's fanotify API does not report mmap accesses. dimergio detects them
with a small eBPF tracer (`dimergio-mmap`, a CO-RE `handle_mm_fault` kprobe
that counts file-backed page faults per PID and mapping address). Press `m` to
scan for
candidate PIDs; the scan also moves focus to the process list. `Enter` on a
process toggles watching its mmap faults; watched faults are folded into the
same per-file iowait/read ranking as fatrace reads. `Tab` or `End` returns
focus to the file list. You can start a PID under watch directly with
`--mmap-pid N` (repeatable).
Without the tracer, mmap detection degrades to a no-op: `m` still lists
candidates and `Enter` reports why it cannot watch them. When `--mmap-pid`
is given, the tracer must attach before the TUI starts: a load or attach
failure, usually a missing `setcap`, prints the tracer's reason and the
`dimergio setup` hint, then exits. Tracer failures after startup stay in
the TUI status line instead of flashing away.

**Other users' processes** (e.g. a `llama-server` running as a service user):
`/proc/<pid>/io` and `/proc/<pid>/maps` are readable only by their owner, so
the candidate scan cannot see such processes and their faults cannot be
resolved to files. The scan counts unreadable processes, lists the ones whose
world-readable cmdline names a watched path, and the process list marks them
`denied`; `Enter` on one explains instead of starting a watch that could
never resolve. The TUI says so persistently and names the root command as the
remedy (the printed command uses the absolute installed path — sudo's
`secure_path` may not contain it — and preserves your `HOME` so state
stays in your state directory; if your sudoers rejects `-E` with
"preserving the entire environment is not supported", the explicit
assignments in the printed command do the same job). Running dimergio
as root lifts both limits.
Under sudo the tracer can remain owned by the invoking user: root accepts a
0750 tracer owned by `SUDO_UID` (a direct root login still requires a
root-owned one).

Faults are matched to files by the start address of the mapping they happened
in, looked up in `/proc/<pid>/maps`. That indirection is what makes the pool
case work: a file mapped through mergerfs faults on its backing file, so the
kernel's inode does not match the FUSE inode userspace can see, but the mapping
address does. If a mapping is replaced or unmapped before dimergio can look it
up, the fault is dropped and the first such miss is reported once.

Files are ranked by **iowait cost per MB** (byte-weighted: file size rounded
up to the 128 KiB SSD block floor), so large slow files outrank tiny ones with
equal raw iowait. Files written during the run are excluded.

On `Enter` a **PREVIEW** panel lists every planned move, ordered by iowait
debt and color-coded by destination branch, with the total bytes to copy.
`Enter` applies the moves; `Esc` returns to Monitoring; `q` (twice) quits without applying.

**3. Migrate** — the source is resolved to the real file (a symlink is never
moved, and a path recorded through one is remapped to the file's branch),
copied to the target branch, verified by size, and the original is renamed
with a `_dimergio_` prefix. mergerfs now sees only the fast-branch copy.
Every move copies, so the reported byte total is what lands on the target.

After the operations complete, a color-coded operations list and the total
bytes copied (MB, or GB if over 10GB) are shown. The redundant renamed
originals are kept so you can test your program first; you're told how to
verify & free them later with `dimergio cleanup --pool <pool> -d` (or revert
with `dimergio undo`).

```
Executing 2 moves...
  1/2 ✓ Data/textures/grass.dds                    r1 → ssd
  2/2 ✓ Data/meshes/rock.nif                       r1 → ssd

Done: 2 moved, 0 failed.
Original files renamed with prefix '_dimergio_'.
```

**4. Verify** — restart your program and test. If everything works:

```bash
dimergio cleanup --pool /mnt/pool -d
```

Walks through unverified migrations and asks you to
confirm each one. Use `-a` to skip prompting or `-d` to change the day filter
(omitting the number means 0 days, so fresh moves are included).

```bash
dimergio undo --pool /mnt/pool
```

Stats are saved to `state_dir` when the TUI exits. They persist across sessions
and track read/write counts and iowait per file.

## Commands

```
dimergio <command> [options]

Commands:
  watch      Run fatrace, collect, analyze, and move files
  status     Show migration state
  cleanup    Verify old migrations and clean up originals
  undo       Undo migrations
```

### watch options

| Flag | Default | Description |
|---|---|---|
| `--pool PATH` | `/mnt/games` | Mergerfs pool mount point |
| `--data PATH` | pool root | Restrict tracking to files under this directory |
| `--pid N` | — | Auto-stop when PID N exits |
| `--process NAME` | — | Auto-stop when process NAME stops reading |
| `--sudo` | off | Opt-in: run fatrace via `sudo -n` (bring your own passwordless grant); default runs directly with file capabilities |
| `--iowait-interval N` | 10 | I/O wait sampling interval in ms |
| `--verify` | — | SHA256-verify each file after copy |
| `--no-interactive` | — | Headless mode (no TUI) |
| `--mmap-pid N` | — | Watch mmap page-fault reads of PID N (repeatable) |
| `--offline` | — | Skip collection and analyze saved stats or a log |
| `--from-log PATH` | — | Replay a captured fatrace log (with `--offline`) |
| `--verbose`, `-v` | — | Log raw fatrace lines to stderr |
| `--version` | — | Show version and exit |

## Performance

### Fatrace overhead

`fatrace` hooks the kernel's `fanotify` API — it receives a message per
file operation but does not poll or intercept I/O. CPU cost is negligible.
The primary bottleneck is parsing its output stream, which dimergio does
line-by-line in a dedicated thread.

### I/O wait sampling

`io_ticks` is read from `/proc/diskstats` at 100Hz (10ms) by default. The
sample interval is adjustable at runtime via `[` and `]` keys (5ms increments,
minimum 5ms = 200Hz max). Each sample is one read of `/proc/diskstats` for all
devices, and devices backing the same branch set are summed into one IO domain.

### Memory

dimergio accumulates one `FileAccumulator` object (~200 bytes) per unique
file path observed. A program touching 200,000 files uses ~40 MB of RAM.
No file contents are ever read into memory during collection.

### `--verify` overhead

The verify pipeline:
```
hash(src) → copy2 → hash(dst) → compare
```

- `hash(src)` pulls the source into the kernel page cache (first read
  from disk)
- `copy2` reads from the page cache (hot, no disk I/O) and writes to
  destination
- `hash(dst)` reads from the page cache (just written)

Result: **no extra disk I/O** beyond the copy itself. CPU cost is
SHA256 at ~1 GB/s/core. For a 50 GB migration, expect ~50 s of
additional CPU time (per-file sequential hashing).

### Ranking

All ranking is derived from the accumulator dict — O(*n* log *n*) sort
on candidate count.

## Configuration

If `~/.config/dimergio/config.json` is absent, dimergio uses these
defaults and writes nothing — reading config never creates the file:

```json
{
  "prefix": "_dimergio_",
  "state_dir": "~/.local/state/dimergio",
  "cleanup_days": 14,
  "default_pool": "/mnt/games",
  "iowait_interval_ms": 10,
  "symlink_depth": 3
}
```

| Key | Default | Description |
|---|---|---|
| `prefix` | `_dimergio_` | Prefix for renamed originals on the slow branch |
| `state_dir` | `$XDG_STATE_HOME/dimergio` | Where the state file and the per-pool stats YAML live |
| `cleanup_days` | `14` | Default age threshold for `dimergio cleanup`; `-d` overrides it |
| `default_pool` | `/mnt/games` | Pool used when `--pool` is omitted |
| `iowait_interval_ms` | `10` | Initial iowait sampling interval (`--iowait-interval` overrides) |
| `symlink_depth` | `3` | Directory depth walked at startup to label files by symlink name; `0` disables the walk |

Missing keys are filled from defaults — you only need to list overrides.

## State & Persistence

- **State file:** `state.<pool>.json` under `state_dir` (format v2), a
  list of every migration with source and target branch **paths**,
  timestamps, and verification status. Version-1 files (branch basenames)
  migrate on load when a basename matches exactly one current branch;
  anything else stays unresolved and is never acted on. A corrupt file is
  quarantined to `state.<pool>.corrupt.<timestamp>.json`, never
  overwritten; a future format version is refused rather than saved over.
- **Stats:** `<POOL>.yaml` under `state_dir`, written when a session ends
  cleanly and merged into the next session on load.
- Both use atomic writes (write to `.tmp`, then `rename`).
- A crash loses the current session's observations. Nothing is replayed from a
  partial write.

## Safety

- Originals are **renamed** (prefixed), **never deleted**, until you
  explicitly confirm via `dimergio cleanup`.
- Every copy is verified by **size** before the original is renamed.
- Copies preserve the original's mode, timestamps, and ownership
  (chown'd to the source uid/gid after copying), so a move made as
  root still lands owned by the original owner, as much like a move
  as the filesystem allows.
- Pass `--verify` for full SHA256 verification — stops the process and
  preserves both copies on mismatch.
- Non-verify errors (disk full, permission denied) skip the file and
  continue; the partial copy is cleaned up.
- Full undo is always available via `dimergio undo`. Undo restores the
  original before deleting the fast-branch copy; if the original is
  missing it reports that and leaves both the copy and its state entry
  intact — it never deletes the last remaining copy. Cleanup likewise
  marks an entry verified only after actually unlinking its original.

## Permissions

fatrace needs privilege. By default dimergio spawns it directly, so the
privilege is either root or file capabilities on the capability copy that
Install shows how to make next to the dimergio package:

```bash
sudo setcap cap_sys_admin,cap_dac_read_search+ep <package>/bin/fatrace
```

`cap_sys_admin` lets fanotify start. `cap_dac_read_search` lets modern fatrace
turn an event handle back into a path through `open_by_handle_at`. With only
the first, every event prints `(deleted)` and dimergio drops it, because the
parser needs a path.

On btrfs, mount each filesystem's top-level subvolume (subvolume id 5) as well
as the subvolumes you use. Since Linux 6.8 fanotify refuses a mark on a
subvolume mount (`Invalid cross-device link`), so fatrace prints that error for
every subvolume mount and watches the filesystem through the volume mount
instead; those errors are harmless, and events from all subvolumes still
arrive. With only subvolume mounts, no btrfs mark can be made and nothing is
traced.

The mmap tracer needs less: `sudo setcap cap_bpf,cap_perfmon+ep <package>/bin/dimergio-mmap`
(the path `make install` prints).
`cap_sys_admin` is unnecessary on 6.1 and later. Keep both binaries at mode
`0750` so the capability is not offered to every user on the machine, and
re-apply the capability after any copy, `chown`, or rebuild: the kernel strips
`security.capability` from a new inode by design. When root runs the tracer
via sudo it accepts a file owned by the invoking user (`SUDO_UID`) or root,
as long as it is not group/world-writable; a direct root login needs a
root-owned tracer.

Never put those capabilities on the distro binary: `/usr/sbin/fatrace` is mode
`0755`, and file capabilities live on the inode, so every account that can
execute it runs it with `cap_sys_admin` (near-root) and `cap_dac_read_search`
(system-wide file-access monitoring of everyone's files). That is the reason
for the `0750` rule — a capability binary must not be world-executable. A
package-owned file is a poor host for another reason: an apt upgrade replaces
the inode and the capability goes with it, so it must be re-applied after
every upgrade. That is why dimergio's copy lives in its own package
directory, off every PATH: mode `0750` there keeps the capability from being
offered to every user on the machine.

The watch path never prompts for a password, never runs `sudo -v`, and never
modifies sudoers itself. `dimergio setup` is the one exception: run in a
terminal, it lets sudo ask once for the two `setcap` calls. In the default
mode the spawn of fatrace is the
permission check: a capability copy whose size or date no longer matches
`/usr/sbin/fatrace` is refused before fatrace starts, and an unprivileged run
either kills fatrace at startup or leaves it alive with every fanotify mark
denied by `Operation not permitted` — tracing nothing — in which case dimergio
logs fatrace's own errors plus the copy-pasteable fix and exits without
starting the TUI.

`--sudo` is the opt-in variant for users who maintain their own passwordless
sudo rule for fatrace. It spawns `sudo -n fatrace` (non-interactive — an
interactive prompt while the TUI owns the tty can never be answered) and, if
sudo declines, logs the error plus the capability-copy procedure — the default
path — and exits. dimergio never prints a sudoers command for you to paste.

The **target branch** must be writable by your user (or by root if
using `--sudo`).

## Pool Discovery

dimergio discovers mergerfs pools from the `fuse.mergerfs` mounts in
`/proc/mounts`, reading each pool's live runtime config — the
`user.mergerfs.branches` xattr on `<mount>/.mergerfs`, which is already
glob-expanded with an explicit mode (`RW`/`RO`/`NC`) per branch and
reflects runtime branch changes. When the xattrs are unavailable it
falls back to scanning `/proc/*/cmdline` for mergerfs processes. Branch
specs parse mergerfs' grammar (`path[=MODE[,SIZE]]`, stripped only when
the suffix validates); a configured branch that does not currently exist
is warned about by name, never silently dropped. `NC` branches are
eligible manual move targets — manually managing no-create branches is
dimergio's job — while `RO` branches are never offered as targets.

Each branch is mapped to its block device via the longest-prefix mount
match in `/proc/mounts` (a branch that is a subdirectory of a mount
belongs to that mount) and checked for the `rotational` flag in
`/sys/block/*/queue/rotational`.

Branches are classified into speed tiers (nvme, ssd, hdd) based on
the rotational flag and device name prefix. Display labels are derived
from the last path component with common suffixes stripped and made
unique per pool; they are never used as identity — persistent state
stores branch paths.

Fatrace marks each btrfs filesystem through its top-level subvolume mount (not
FUSE), and the paths it reports arrive through that volume mount — for example
`/mnt/dev/HGST_r1/@/ai/models/x.gguf` — then get remapped to pool-relative via
the volume map. One resolver (`PoolPaths` in `pool.py`) does this for the live
TUI and for `--from-log`, so both track the same files. Symlinks are resolved
to the real file, and a file is tracked when it lives under the data path or
is reachable through a symlink there.

Branches that share a set of block devices (one btrfs pool) also share an
**IO domain**: their `io_ticks` are summed before the per-event share is
computed, because they contend for the same device queue.

## Architecture

```
fatrace -f RW -u -t -p <pid>
    │
    ▼
collector.feed_line()          ─── ReadEvent (timestamp, proc, pid, uid, event, path)
    │                                PidStat (process_name from /proc/<pid>/comm)
    │
    ├── collector.IOWaitSampler    ─── bills each window's busy time to the
    │                                  (file, pid) reads seen in that window
    │
    ├── collector._accumulate()    ─── FileAccumulator.total_reads++  (R events)
    │                                  FileAccumulator.write_count++   (W events)
    │
    ├── collector._charge()        ─── FileAccumulator.iowait_debt += billed seconds
    │
    ├── collector._update_pid_stats() ── PidStat.read_count++
    │                                    PidStat.write_count++ on W events
    │
    └── TUI (Monitoring mode) ────── Live observation + selection on one screen
                                    │
                                    ├── Enter ──── Open PREVIEW panel
                                    └── Esc/q ──── Quit

Monitoring mode ────────────────────── Branch marking + file selection
    │
    ├── ↑/↓ ────── Highlight row in the focused list
    ├── ←/→ ────── Re-sort the focused list
    ├── Tab ────── Switch focus (files ↔ processes)
    ├── Space ─── Rotate highlighted file's target branch
    ├── m ─────── Scan mmap candidates, focus processes
    ├── Enter ──── Preview → confirm → execute_move_plan()
    └── q ──────── Quit (press twice within 4s)
```

## Key Concepts

- **I/O debt** — per-file score: the device busy time billed to this
  file's reads, split by how many reads shared each window. Higher = more
  I/O impact. Default ranking metric.
- **Speed class** — auto-detected tier: `nvme`, `ssd`, or `hdd`.
- **Speed weight** — relative throughput: nvme=10, ssd=4, hdd=1.
- **Effective size** — file size rounded up to the 128 KiB SSD block floor;
  the denominator of the iowait-per-MB ranking.
- **Selection is manual** — you mark which files move where; nothing is
  selected automatically.
- **IO domain** — branches backed by the same block devices; their busy
  time is summed, so two branches on one btrfs pool cannot look independent.
- **Stats persistence** — `<POOL>.yaml` under `state_dir`, additive merge across sessions.

## Why not...

- **fio / hdparm / dd?** — Synthetic benchmarks don't measure real I/O
  patterns. dimergio measures actual reads during actual usage.
- **lsof / inotify?** — `fatrace` provides full file paths,
  per-UID filtering out of the box with less overhead than recursive
  inotify watches.
- **automatic balancing?** — The user always reviews and confirms
  migrations. dimergio is an assistant, not an autonomous balancer.

## License

BSD-3-Clause with an Anthropic exclusion. See [LICENSE](LICENSE).

## Attribution

Nothing authored by, generated with, or paid for by Anthropic can contribute to this repository.
