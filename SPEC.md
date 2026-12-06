# dimergio — Specification

## 1. Overview

dimergio watches a program's file reads through a mergerfs pool,
identifies files that contribute most to I/O wait, and migrates the ones you
mark to the branch you pick.

Requirements: Linux 6.1 or later (tested on 7.0), Python 3.10 or later,
`fatrace`, and `mergerfs`. Reads are observed via fatrace; I/O device
contention is correlated via kernel block-device stats. No write-based
benchmarking is performed. No assumptions are made about hardware latency.

## 2. Terminology

| Term | Definition |
|---|---|
| **pool** | A mergerfs mount (e.g. `/mnt/games`), composed of multiple **branches** |
| **branch** | A filesystem path that is a member of a mergerfs pool. Each branch has a **speed class** and a **speed weight**. |
| **speed class** | Auto-detected tier from `rotational` flag + device name prefix. One of: `nvme`, `ssd`, `hdd`. |
| **speed weight** | Relative throughput estimate used to project savings and move time. Defaults: hdd=1, ssd=4, nvme=10. |
| **branch stats** | Per-branch cumulative totals: reads, writes, iowait_sec. Computed on-demand from per-file data, not maintained separately. |
| **candidate** | A tracked file with observed reads and no writes, so it can be selected for a move. |
| **effective size** | File size rounded up to the 128 KiB SSD block floor, minimum one block. Denominates the iowait-per-MB ranking. |
| **iowait debt** | Per-file score: sum of the I/O wait billed to this file's reads. Higher = more I/O impact. Primary ranking metric. |
| **observation session** | The period during which fatrace is running and the TUI is active. Runs in interactive mode (Rich TUI) or passive mode (headless). |

## 3. Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                       dimergio CLI                           │
│  dimergio watch --pool /mnt/games --pid 12345                │
└─────────────────────────────────────────────────────────────┘
         │
         ├── __init__.py      Package version (0.1.1)
         ├── __main__.py      Entry point (python -m dimergio), logging config
         ├── pool.py          MountTable, branch-spec parsing, mergerfs discovery,
         │                    IO domains, and PoolPaths (the single pool-space
         │                    path-identity owner used by every command)
         ├── collector.py     fatrace subprocess, IOWaitSampler, Rich TUI (Monitoring + PREVIEW),
         │                    process tracking, branch marking, file selection
         ├── tui_keys.py      Key bindings, terminfo lookup, escape-sequence normalization
         ├── mmap.py          MmapWatcher: eBPF tracer plumbing for page-fault reads
         ├── setup.py         Helper install: fatrace copy, tracer build, one setcap call
         ├── model.py         Data classes (Pool, Branch, ReadEvent, FileAccumulator,
         │                    PidStat, Candidate, MovePlan, MoveEntry) and byte formatting
         ├── mover.py         Copy, verify, rename, execute_move_plan()
         ├── state.py         StateManager (MoveEntry tracking)
         ├── stats.py         YAML persistence of per-file stats under state_dir
         └── config.py        User configuration
```

### 3.1 Data Flow

```
resolve fatrace                   ─── the capability copy at <package>/bin/fatrace
    │                                first (default mode), compared with
    │                                /usr/sbin/fatrace by size and date — a
    │                                stale copy logs the re-install command and
    │                                exits — then PATH, then /usr/sbin; --sudo
    │                                (opt-in) spawns `sudo -n` with the user's
    │                                own grant instead; the watch path never
    │                                prompts, never runs sudo -v, never writes
    │                                sudoers
    ▼
fatrace -f RW -u -t -t           ─── spawned and verified still working before
    │                                the TUI starts: an early death, or a run
    │                                whose fanotify marks were denied with
    │                                EPERM (fatrace stays alive but traces
    │                                nothing), logs fatrace's own error output
    │                                and dimergio exits non-zero without
    │                                starting the TUI
    ▼
collector.feed_line()          ─── ReadEvent(timestamp, proc, pid, uid, event_type, file_path)
    │                                Also: PidStat.process_name (resolved from /proc/<pid>/comm)
    │
    ├── IOWaitSampler              ─── bills each window's domain busy time to
    │                                  the (file, pid) reads seen in that window
    │
    ├── collector._accumulate()    ─── FileAccumulator.total_reads++  (R events)
    │                                  FileAccumulator.write_count++   (W events)
    │
    ├── collector._charge()        ─── FileAccumulator.iowait_debt += billed seconds
    │                                  PidStat.total_iowait_sec += billed seconds
    │
    ├── collector._update_pid_stats() ── PidStat.read_count++
    │                                    PidStat.write_count++ on W events
    │
    └── TUI (Monitoring mode) ────── Live observation + selection on one screen
                                     │
                                     ├── Enter ──── Open PREVIEW panel
                                     └── Esc/q ──── Quit

Monitoring mode ────────────────────── Live observation + branch targeting
    │
    ├── ↑/↓ ────── Highlight file (cursor)
    ├── Space ──── Rotate highlighted file's target branch forward
    ├── - ──────── Clear mark
    ├── m ──────── Scan mmap candidates, focus the process list
    ├── Tab ────── Switch focus between file list and process list
    ├── Enter ──── Preview moves (PREVIEW panel) → confirm → execute_move_plan()
    ├── q ──────── Quit (press twice within 4s)
    ├── PageUp/Down ── Scroll focused list
    └── Home/End ──── Switch focus (Home: process list, End: file list)
```

## 4. Pool Discovery (pool.py)

### 4.1 Find mergerfs pools

Discovery hierarchy, authoritative source first:

1. Enumerate `fuse.mergerfs` mounts from the `MountTable` (deduped by
   mountpoint). For each, read the live runtime config:
   `user.mergerfs.branches`, `user.mergerfs.fsname`, and
   `user.mergerfs.mountpoint` from `<mountpoint>/.mergerfs`. This value is
   mergerfs' effective configuration — glob-expanded, realpath'd, with an
   explicit mode per branch — and reflects runtime branch changes that the
   startup command line cannot show.
2. Fallback when the xattrs are unavailable (older mergerfs, unreadable
   mount): scan `/proc/*/cmdline` for mergerfs processes. Option arguments
   (`-o` values, flags such as `-f`) are skipped; of the remaining
   positional tokens the last is the mountpoint and everything before it,
   joined by `:`, is the branch spec. `fsname=` comes from the options.

`Pool.mount` is stored resolved (symlinks canonicalized), so a symlinked
pool path still matches.

The inherited cwd is sanitized at startup and again before the TUI
imports rich: a shell cwd on a FUSE mount whose daemon died makes
`os.getcwd()` raise `ENOTCONN`, which rich hits at import time — long
after discovery succeeded, since discovery uses absolute paths only.
Sanitizing falls back to `$PWD`, then the pool mount, then `/`.
`find_pool_for_cwd` likewise treats a dead cwd as "no pool for cwd"
instead of crashing.

#### Branch spec grammar

The spec is a colon-separated list of tokens. Each token is
`path[=MODE[,SIZE]]` (mergerfs 2.41.1): split on the **last** `=`; the
suffix is stripped only when it validates as a mode (`RW`, `RO`, `NC`,
exact) optionally followed by `,SIZE` (digits with an optional
`B/K/M/G/T` suffix, parsed and discarded — dimergio does not use
per-branch minfreespace). A token whose suffix does not validate is a
literal path, so directory names containing `=` survive.

Modes: `RW` participates in all mergerfs policies; `RO` is excluded from
create/action policies; `NC` (no-create) is excluded from create
policies only. Both exclusions are *policy-level*, not physical:
dimergio writes directly to branch paths, bypassing mergerfs policies,
and a Space mark is explicit user intent — so `NC` and `RO` branches are
both eligible manual move targets (Section 8.1). A branch whose
underlying filesystem is itself mounted read-only is different — that is
a physical fact, not a policy: nothing can land there, so such branches
are skipped as targets and refused by the mover (Sections 4.2, 8.1).

Each path portion is glob-expanded; every match must be a directory
(non-directories are warned about and skipped, matching mergerfs) and is
realpath'd. A token with no glob matches is treated as a literal path.

A configured branch that does not currently exist is **warned about by
name and dropped** for the current session; it is never dropped silently.
(Retaining missing branches as first-class data is a future milestone —
see Section 14.)

### 4.2 Map branches to block devices

One `MountTable` owns all host-mount facts, read once from `/proc/mounts` per
session. Octal escapes in sources and mountpoints are decoded, and duplicate
mountpoints (stacked mounts) collapse to the last entry.

For each branch path (e.g. `/mnt/@/nvme_games`):

1. Find the branch's mount by **longest mountpoint prefix**, not equality: a
   branch that is a subdirectory of a mount (e.g. `/mnt/@/n128/ai` inside the
   `/mnt/@/n128` ext4 mount) belongs to that mount.
2. Take the mount source and resolve it. The kernel device name is its basename,
   so `/dev/dm-11` gives `dm-11`, `/dev/nvme0n1p1` gives `nvme0n1p1`, and a
   `/dev/mapper/...` or `/dev/disk/by-uuid/...` symlink gives whatever it points
   at.
3. Read `rotational` from `/sys/block/<device>/queue/rotational`. A partition
   has no queue of its own, so its parent disk supplies the flag.
4. Store `branch → {device, rotational, speed_class, speed_weight, mode,
   readonly}`, where `readonly` is true when the containing mount's
   options carry the `ro` token (exact token match — `errors=remount-ro`
   does not count), falling back to the `ST_RDONLY` statvfs flag when no
   mount contains the branch.

A source that is not a `/dev` path (NFS, a loopback string) yields no device,
and the branch keeps the conservative hdd tier.

### 4.3 Speed class auto-detection

The rotational flag decides hdd versus flash. The device name only separates
NVMe from other flash, because both report rotational=0. An md array stays
conservative: the flag describes the array, not the disks under it.

| rotational | device prefix | speed class | weight |
|---|---|---|---|
| 1 | any | `hdd` | 1 |
| 0 | `nvme` | `nvme` | 10 |
| 0 | anything else | `ssd` | 4 |
| any | `md` | `hdd` | 1 |

Weights are fixed defaults (`SPEED_WEIGHTS` in `model.py`). A branch whose
device cannot be resolved stays `hdd`, which under-claims rather than
promising speed it cannot prove.

### 4.4 Branch labels

Labels are display-only — never identity (Section 9 persists branch
paths). `Pool.labels()` computes them once, in branch order, from each
branch's path **relative to the branches' common prefix** (the parent
of the common prefix when a branch equals it, so a single branch labels
by basename), with common suffixes stripped from the final component
(`_games`, `_nvme`, `_ssd`, `_r1`, `_r2`). Common-prefix labels keep
provenance: a branch nested under another directory reads as
`n128/ai`, not a bare `ai`:

| Branch path | Label |
|---|---|
| `/mnt/@/ssd_games` | `ssd` |
| `/mnt/@/r1_games` | `r1` |
| `/mnt/@/r1_ai` | `r1_ai` |
| `/mnt/@/n128/ai` | `n128/ai` |

When two branches still produce the same label (identical relative
paths), later ones get a `#2`, `#3`, … suffix in branch order.

### 4.5 Volume path remapping

fatrace reports the backing file's path, never the mergerfs path. On btrfs the
kernel marks the whole filesystem through the mount whose root is the
superblock root — the top-level subvolume mount, e.g.
`/mnt/dev/HGST_r1/@/ai/Data/...`. Marks on subvolume mounts
(`/mnt/@/r1_ai`) are refused with `Invalid cross-device link` (EXDEV) since
Linux 6.8, because a subvolume carries a different fsid from its superblock
root; the filesystem mark made through the volume mount still delivers events
for every subvolume.

The collector builds a volume map from `/proc/mounts` (branch subvolume →
parent volume mount) and remaps each volume path to the pool-relative path
(`Data/...`), so tracking is identical across branches and mount layouts. A
btrfs pool therefore needs each filesystem's top-level subvolume mounted; with
only subvolume mounts, no btrfs mark is possible and fatrace traces nothing.

A branch that is a subdirectory of a subvolume mount maps through the
subvolume prefix plus the subdirectory offset. A branch on a non-btrfs
filesystem has no volume mapping; its paths arrive under the branch itself
and are mapped into pool space by `PoolPaths` (Section 4.6).

### 4.6 Pool path identity (`PoolPaths`)

One `PoolPaths` instance owns every pool-space path question for a pool,
built from the pool, the `MountTable`, and the session's data path:

- `canonical(path)` — resolve symlinks, then map the real path into pool
  space (a path under the pool mount stays; a path under a branch maps to
  its pool equivalent, deepest branch first); `None` outside the pool.
- `tracked(path)` — map an observed path to its tracked canonical path:
  paths under the data path are canonicalized as-is; volume paths are
  remapped (Section 4.5); paths arriving directly under a branch are
  canonicalized too. Remapped/canonicalized paths outside the data path
  are accepted only when they are symlink targets indexed from the data
  path (`extra_targets`).
- `branch(path)` — the branch actually holding a pool-space path, by
  existence on the branch (deepest branch wins for nested branches);
  `None` when no branch does.
- `rel(path)` — the pool-relative string for display.

All comparisons resolve both sides first — one equality notion — and
each method caches per session. There are no other path-identity
functions in `pool.py`.

## 5. Data Collection (collector.py)

### 5.1 Subprocess: fatrace

The binary resolves in this order: the capability copy at
`<package>/bin/fatrace` (default mode; compared with `/usr/sbin/fatrace` by
size and date first — a mismatch exits before the TUI), then
`PATH`, then `/usr/sbin/fatrace`. With `--sudo` the command is prefixed
`sudo -n`.

Startup rejects a dead run and the unprivileged degraded run: a fatrace that
stays alive with its marks denied by `Operation not permitted` would trace
nothing, so its errors are logged with the copy procedure and dimergio exits
before the TUI. Per-mount refusals that still leave watches in place are not
fatal — on btrfs, EXDEV for subvolume mounts is expected (Section 4.5).

```
<fatrace> -f RW -u -t -t
```

| Flag | Purpose |
|---|---|
| `-f RW` | Read and write events (write tracking for move eligibility) |
| `-u` | Include `[uid:gid]` for user filtering |
| `-t -t` | Epoch-seconds timestamp prefix. One `-t` prints `HH:MM:SS.micro`, two print seconds since the epoch, which is what the parser reads. |

There is no per-PID filter on the fatrace command. Scope comes from the UID
filter plus the tracked-path rule, and `--pid` / `--process` only decide when to
stop observing.

Note: `-c` (only current mount) is NOT used — FUSE/mergerfs mounts report a
zero fsid, so fanotify refuses a file-handle mark on them. Instead fatrace runs
its default all-mounts mode: each btrfs filesystem is marked through its
top-level subvolume mount, and per-subvolume marks are refused with EXDEV on
Linux 6.8+, which is benign because the filesystem mark covers every subvolume.
Paths are remapped to pool-relative via the volume map (Section 4.5).

Output format (per line):

```
TIMESTAMP PROCESS(PID)[UID:GID]: EVENT /path

Examples:
  1748573021.456789 myapp(12345)[1000:1000]: R /mnt/@/ssd_games/Data/file.ba2
  1748573021.456789 myapp(12345)[1000:1000]: W /mnt/@/r1_games/Data/save.dat
```

Note the space between `)` and `[` in the fatrace output: `cmd(pid) [uid:gid]`.

### 5.2 Regex parsing

A compiled regex with named groups parses each fatrace line:

```python
TS = r"(?P<ts>\d+\.\d+)"
PROC = r"(?P<comm>[^(]+)"
PID = r"(?P<pid>\d+)"
UID = r"(?P<uid>\d+)"
GID = r"(?P<gid>\d+)"
EVENT = r"(?P<event>\w)"
PATH = r"(?P<path>.*)"
S = r"\s+"

FATRACE_RE = re.compile(
    rf"^{TS}\s+{PROC}\({PID}\)\s*\[{UID}:{GID}\]:\s*{EVENT}\s+{PATH}$"
)
```

Key details:
- `\s+` between event code and path (variable padding in fatrace output)
- `.*` for PATH — paths can contain spaces (e.g. `EVERSPACE™ 2/Data/...`)
- Event `R` = read, `W` = write, `O` = open, `C` = close, `D` = delete, `+` = create
- Write events (`W`) mark files in `_written_paths` and increment `write_count`

### 5.3 UID filter

When `--sudo` is NOT used: skip lines where uid ≠ current user's uid.
When `--sudo` IS used: skip UID check (fatrace runs as root).

### 5.4 I/O Wait Sampler (background thread)

Every **10ms** (100Hz default), read `io_ticks` for every device that backs a
branch from `/proc/diskstats`. The interval is adjustable at runtime with `[`
and `]` (5ms steps, minimum 5ms = 200Hz) and starts from the configured
`iowait_interval_ms`.

**IO domains.** Branches backed by the same set of block devices form one
domain. Two branches on the same multi-device btrfs pool contend for the same
device queue, so their busy time must not be attributed separately. A branch's
device set comes from its mount source plus the btrfs device list in
`/sys/fs/btrfs`.

The sampler bills at the tick that closes each window:

```
busy_ms   = sum(io_ticks[t] - io_ticks[t-1] for each device in the domain)
counts    = {(path, pid): reads recorded since the last tick}
total     = sum(counts.values())
per_read  = busy_ms / total if total else 0
charge[(path, pid)] += reads * per_read        # seconds reach the accumulator
counts    = {}                                 # nothing carries over
```

`io_ticks` is wall-clock time the device spent doing I/O, so summing it across
a domain's devices is the queue's busy time, not a percentage. Counters that go
backwards (device replaced, hotplug) are ignored rather than charged negative.

**Attribution.** A read is billed the busy time of its own window, in
proportion to its share of the reads that arrived in that window. A window with
one read bills that read the whole window. A window with no reads bills nobody,
because no observed read explains that busy time. Because the bill arrives at
the tick, the read itself is counted immediately and its `iowait_debt` grows a
moment later. The running total (`total_iowait_sec`) counts all device busy
time regardless of billing and feeds the `ΔIO` display.

### 5.5 Event Capture

`Collector.feed_line` is the single ingestion path for fatrace lines —
the live reader thread and offline `--from-log` replay both call it, so
both track identical files. On each line:

1. Parse: timestamp, proc, pid, uid, event_type, path
2. **UID filter**: skip if uid ≠ current user (unless `--sudo`)
3. **Tracked-path resolution** (`PoolPaths.tracked`): a path under
   `data_path` is canonicalized as-is; otherwise a raw btrfs volume path is
   remapped to pool space and accepted only when the real file lives under
   `data_path` or is the target of a symlink indexed there. Paths outside that
   scope are dropped.
4. **Write detection**: if event is `W`, add path to `_written_paths` and increment `write_count`
5. **Branch resolution** (`PoolPaths.branch`): the branch that actually holds
   the file, or a drop when no branch does. A read is never charged to a
   guessed branch.
6. **Accumulate**: count the read on the FileAccumulator for this path;
   PID tracking updates `PidStat` (read/write counts, process_name from
   `/proc/<pid>/comm`)
7. **Record**: when a sampler is present (live only),
   `sampler.record_event(branch_idx, (path, pid))` for billing at the next tick
8. **Return** ReadEvent for TUI consumption (live) — offline replay
   consumes only the accumulated state

### 5.6 FileAccumulator

```python
@dataclass
class FileAccumulator:
    path: Path               # always the real file, in pool space
    branch_idx: int          # which mergerfs branch (identifies the device)
    total_reads: int = 0
    write_count: int = 0     # W events on this file
    first_seen: float = 0.0   # epoch seconds
    last_seen: float = 0.0
    iowait_debt: float = 0.0  # sum of iowait_sec at each read event
    target_branch_idx: int | None = None   # SELECT-mode intent
    display_name: str = ""   # symlink path for display only

    def observe(self, ts: float) -> None:
        self.observe_n(ts, 1)

    def observe_n(self, ts: float, n: int) -> None:
        self.total_reads += n
        if not self.first_seen:
            self.first_seen = ts
        self.last_seen = ts

    def charge(self, seconds: float) -> None:
        self.iowait_debt += seconds
```

### 5.7 PidStat

```python
@dataclass
class PidStat:
    pid: int
    process_name: str          # resolved from /proc/<pid>/comm (cached)
    read_count: int = 0
    write_count: int = 0
    iowait_sec: float = 0.0    # sum of iowait for reads by this PID
```

Process name resolution: read `/proc/<pid>/comm`, cache in PidStat.
Fallback: use fatrace `comm` field (may be abbreviated for long names).

### 5.8 Auto-quit (passive mode only)

When `--pid PID` or `--process NAME` is given, the collector runs in passive
mode (`_run_passive`) and auto-quits when the known target process exits.
Interactive mode has no auto-quit; the user quits manually (press `q` twice
within 4s). Stats are persisted on quit regardless.

On stop:
1. TERM the fatrace subprocess
2. Read any remaining buffered output
3. Proceed to analysis/selection

## 6. Ranking and Selection (collector.py)

### 6.1 Input

The accumulated `dict[Path, FileAccumulator]`, keyed by canonical pool-space path.

### 6.2 Per-file enrichment

- **File size**: one `os.stat(acc.path).st_size` per path per session, cached.
- **Branch**: `acc.branch_idx`, resolved when the read was tracked.
- **Writes**: `acc.write_count` (W events seen for this file).
- **Effective size**: `effective_size_bytes(size)`, the size rounded up to the
  128 KiB SSD block floor with a minimum of one block.
- **iowait per MB**: `iowait_debt / (effective_size / 1_000_000)`.

### 6.3 Ranking and eligibility

Files with `write_count > 0` are excluded from the list: they were written during
observation and must not be moved. Everything else is listed, sorted descending
by the active column. The columns are `iowait_per_mb` (default), `iowait` and
`reads`; `←` / `→` rotates the active column for the focused panel.

Byte-weighting via the effective size is what lets a large, slow file outrank a
tiny one with equal raw iowait.

### 6.4 Branch summary

Per-branch totals (reads, writes, iowait) are summed on demand from the
accumulators for the tier line. No branch-level counters are maintained
separately, so the summary cannot drift from the file table.

### 6.5 Selection

The user marks a target branch per file: `Space` rotates the highlighted file's
target forward through the branch list, and `-` clears it. Nothing is selected
automatically; a file moves only because the user marked it. `Enter` turns the
marks into one `MovePlan` per file and opens PREVIEW.

### 6.6 Projection

For the marked set the TUI shows estimated savings and the space each target
needs:

```
avg_eff  = mean(effective_size) over marked files        # 1 when none marked
weight   = effective_size / avg_eff
saved   += iowait_debt * (1 - src_weight / tgt_weight) * weight
time    += size / (tgt_weight * 100_000_000)
space[t] += size
```

The projection is display only. It rescales estimated savings by physical size
and never changes which files are marked. The observation session ends with the
real numbers from `execute_move_plan()`, so the projection is not persisted.

## 7. TUI Interface (collector.py, Rich TUI)

### 7.1 Display

A full-screen Rich TUI using `Live(screen=True, get_renderable=)` at 4 Hz.
Keyboard input on a separate daemon thread via `readchar`, isolated from Rich I/O.

A single merged **Monitoring** screen replaces the old MONITOR/SELECT split. fatrace
sampling runs continuously for the whole session, so there is no separate
"monitor mode" to switch into and no fatrace respawn (and thus no reader-thread
desync). The screen shows the live process table when monitoring is active, the
navigable file table with FROM/TO target columns, tier stats, and the marking
estimate. `Enter` opens the **PREVIEW** panel.

### 7.2 Monitoring mode (live observation + selection)

Shows live-updating file table, process stats, and tier summary:

```
╭─ Monitoring — <pool> ─────────────────────────────────────────────────────────────────────────dimergio ╮
│ 0:05:32  reads 4,812  writes 17  files 87  marked 0  sample 10ms(100Hz)                                 │
│ Tiers:  0:nvme(10x)  1:ssd(4x)  2:r1(1x)   M:nand:ON                                                     │
│ PROCESS              READS     MMAP  IOWAIT  STATUS                                                       │
│ llama-server            0    6.8GB   2.012  watch                                                         │
│ everspace2.exe        3,923        -  12.348  run                                                          │
│ wineserver              877        -   2.104  run                                                          │
│ signal-desktop           12        -   0.032  exited                                                       │
├──────────────────────────────────────────────────────────────────────────────────────────────────────────┤
│ # READS   IOWAIT    FROM     TO     FILE                                                                 │
│ 1 4,521  22.600    ssd   ──→  nvme   Data/textures/grass.dds                                            │
│ 2 3,892  19.500    r1    ──→  ssd    Data/meshes/rock.nif                                               │
│ 3 2,891  14.500    r1    ──→  ssd    Data/main.ba2                                                       │
│ 4 2,100   8.200    ssd   ──→  nvme   Data/sounds/music.pak                                              │
│ 5 1,800   7.100    r1    ──→  ssd    Data/shaders/compiled.glsl                                          │
├──────────────────────────────────────────────────────────────────────────────────────────────────────────┤
│                    nvme         ssd           r1                                                        │
│                    nvme         ssd           r1                                                        │
│  Tier reads:     0 (0%)  2.4K (50%)   2.4K (50%)                                                        │
│  iowait:      0.0s (0%)  7.2s (28%)  18.1s (72%)                                                        │
│ est. iowait saved 25.3s   est. move time 2.1s   space required  nvme 2.1GB  ssd 566MB                  │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────╯
```

Observation and selection happen on one screen. Press `q` twice within 4s to quit.
Press `Enter` to open the PREVIEW panel and review the planned moves. While
monitoring is active the process table is shown; for preloaded/saved sessions it
is omitted.

### 7.3 PREVIEW panel

Pressing `Enter` (with ≥1 marked file) opens a PREVIEW panel. Moves are listed
in iowait-debt order, with FROM/TO columns color-coded by speed class and a
per-file size plus a total. `Enter` confirms and calls `execute_move_plan()`;
`Esc` returns to Monitoring; `q` (twice within 4s) quits without executing.

File selection with branch targeting. Each file gets a FROM (current) and TO (target) column.
Color-coded by speed class: blue=HDD, cyan=SSD, green=NVMe.

```
╭─ PREVIEW — <pool> ────────────────────────────────────────────────────────────────────────────dimergio ╮
│ 5 move(s)  total 3.2GB                                                                                      │
│ # FROM        TO     FILE                                                                 SIZE             │
│ 1  ssd   ──→  nvme   Data/textures/grass.dds                                       12.5MB              │
│ 2  r1    ──→  ssd    Data/meshes/rock.nif                                          438MB               │
│ 3  r1    ──→  ssd    Data/main.ba2                                               2.1GB                │
│ 4  ssd   ──→  nvme   Data/sounds/music.pak                                       128MB                │
│ 5  r1    ──→  ssd    Data/shaders/compiled.glsl                                    64MB                │
├──────────────────────────────────────────────────────────────────────────────────────────────────────────┤
│                    nvme         ssd           r1                                                        │
│                    nvme         ssd           r1                                                        │
│  Tier reads:     0 (0%)  2.4K (50%)   2.4K (50%)                                                        │
│  iowait:      0.0s (0%)  7.2s (28%)  18.1s (72%)                                                        │
╰──────────────────────────────────────────────────────────────────────────────────────────────────────────╯
```

FROM shows `...` if file exists on multiple branches (prefixed). Files with writes > 0
are shown in dim text (shift+# skips them).

### 7.4 User actions (Monitoring mode)

Navigation is consistent across the whole TUI: **`Enter`** always advances one step
(opens PREVIEW), **`Esc`** in PREVIEW returns to Monitoring, **`q`** always quits the
program (press twice within 4s; the first press shows a warning, any other key
cancels).

- **↑ / ↓**: Move the highlight cursor to a file
- **← / →**: Rotate the active sort column (IOW/MB → IOWAIT → READS, wraps). The active column is highlighted in the table header.
- **Space**: Rotate the highlighted file's target branch forward (cycles through branches)
- **Tab**: Switch focus between the file list and the process list (`Home` /
  `End` are aliases). Arrow keys move within the focused list and `←` / `→`
  re-sort it.
- **m**: Scan for mmap-reading candidates and focus the process list.
- **`-`**: Clear mark on selected file
- **`Enter`**: Open PREVIEW panel (ordered, branch-color-coded list + total bytes)
- **`q`**: Quit (press twice within 4s to confirm)
- **PageUp/PageDown**: Scroll the focused list by visible rows
- **Home / End**: Switch focus — `Home` to the process list, `End` back to the file list (they no longer scroll within a list)
- **`[`**: Decrease sample interval by 5ms (faster, min 5ms)
- **`]`**: Increase sample interval by 5ms (slower)
- **`s`**: Toggle showing exited processes in the process table
- **`M`**: Toggle NAND-source warning
- **`m`**: Scan for mmap-reading candidate PIDs and focus the process list
- **`?`**: Show the help screen (any key dismisses it)

### 7.4.0.1 mmap read detection

fanotify (and therefore fatrace) does not report accesses that happen through
`mmap`, so a llama.cpp model load or an emulator loading assets leaves no trace
in dimergio. A CO-RE eBPF tracer (`dimergio-mmap`, a kprobe on
`handle_mm_fault`) counts page faults per `(pid, mapping start)` and streams
aggregated windows (`<pid> <vm_start> <count>`) over stdin/stdout to the
collector, which maps the address back to a path via `/proc/<pid>/maps`
(cached per pid) and folds each fault into the normal accumulation pipeline
(per-file reads + iowait share, sampler event counts, PID stats).

The hook sits at `handle_mm_fault`, not `filemap_fault`: a read fault tries
`vm_ops->map_pages()` first and `filemap_map_pages()` serves a page-cache hit
without calling `filemap_fault()`, so a deeper hook misses every re-read of an
already cached file. The in-kernel filter keeps only watched PIDs, file-backed
mappings (`vm_file` set) and non-write faults (`FAULT_FLAG_WRITE` clear).

Startup follows the fatrace rule: with `--mmap-pid`, the tracer must print its
`attached` line within a short grace window before the TUI starts. A load or
attach failure, typically a missing capability, exits non-zero with the
tracer's reason and the `dimergio setup` hint instead of opening a TUI whose
mmap columns stay empty. Enabling a PID later from the TUI keeps the
non-fatal notice.

The tracer is built from the package's `bpf/` directory (C sources and
Makefile, shipped as package data; no binary is packaged) and `make install`
puts it in that package's `bin/` beside the fatrace copy — one
dimergio-owned location, removed with an uninstall, nothing under
`/usr/local/bin`. An editable install's `bpf/` is the checkout's, so
`make -C src/dimergio/bpf install` and `make -C <package>/bpf install` are
the same command there. Lookup order: `DIMERGIO_MMAP_BIN`, the package copy,
then `PATH`. Build products are not tracked in git.

Privileges: the tracer needs `cap_bpf` and `cap_perfmon`, not `cap_sys_admin`
(5.8 and later semantics). fatrace needs `cap_sys_admin` for `fanotify_init`
and `cap_dac_read_search` for `open_by_handle_at`. Both binaries should be mode
`0750` when they carry capabilities, and the capability must be re-applied
after any copy, `chown`, or rebuild, because the kernel strips
`security.capability` from a new inode.

Attribution: a fault is keyed by the start address of the mapping it happened
in, not by inode. Inodes are per-filesystem, and a file mapped through the
mergerfs mount faults on its backing file, so the kernel's inode never matches
the FUSE inode userspace can see. The mapping start address does match, and its
line in `/proc/<pid>/maps` carries the path the process opened. The collector
looks the address up in that file, caches the result per pid for two seconds,
and re-reads it when an address misses. A mapping that is replaced or unmapped
before it can be resolved is dropped. Unresolved faults are counted and the
count stays visible in the TUI status line, as do tracer failures — neither
is a four-second flash that scrolls away behind the TUI.

Cross-user processes: `/proc/<pid>/io` and `/proc/<pid>/maps` are only
readable by the process owner (or root), so a service running as another user
(e.g. `llama-server` as `lemonade`) is invisible to the candidate scan and
its faults cannot be resolved to paths. The scan counts such unreadable
processes and also lists those whose world-readable cmdline names a path
under the data path, marked `denied`; `Enter` on one explains instead of
starting a watch whose faults could never resolve. The TUI says so
persistently, with the root command as the remedy. Tracing them requires
running dimergio as root (`sudo dimergio watch`), which also lifts the
fatrace UID filter. Under sudo the tracer may stay owned by the invoking
user: root accepts a 0750 tracer owned by `SUDO_UID`, while a direct root
login requires a root-owned one. The tracer's own capabilities do not help
unprivileged: resolving faults reads `/proc` from the dimergio process, not
from the tracer, and only `CAP_SYS_PTRACE` (root) passes that check. The
printed remedy command uses the resolved installed executable path (sudo's
`secure_path` may not contain the directory dimergio was found in) and
preserves the invoking user's `HOME`/`XDG_STATE_HOME`, so configuration
and state stay in that user's state directory instead of root's. Explicit
assignments are used rather than `sudo -E`, which sudoers may refuse
outright ("preserving the entire environment is not supported").

Helper health is persistent, not transient: if fatrace dies mid-session or
reports denied watches after startup, and if the mmap tracer exits or fails
to enable a PID, the reason stays in the TUI status line (and the log) until
it clears — a session with no reads because a helper lost its privileges
must look broken, not merely quiet.

- Press **`m`** to scan `/proc/<pid>/io` `read_bytes` for processes whose file
  mappings fall under the watched data path. Candidates are sorted by that
  monotonic counter (stable across scans), not by a rate. `m` also switches
  focus to the process list.
- With the process list focused, **↑/↓** moves the cursor and **`Enter`**
  toggles mmap watching for the highlighted process. Status column values:
  `run` (fatrace reads), `exited`, `cand` (mmap candidate), `denied` (another
  user's process whose maps cannot be read), `watch` (currently traced). The
  MMAP column shows the candidate's total `read_bytes`.
- Start PIDs from the command line with `--mmap-pid <pid>` (repeatable), e.g.
  `dimergio watch --mmap-pid $(pgrep llama-server)`.
- The tracer is a single statically linked x86-64 binary that works on any
  kernel with BTF (CO-RE). When it is absent, `m` still lists candidates and
  `Enter` explains why it cannot watch them; mmap detection is then a no-op and
  the tool works on fatrace reads alone. The tracer starts at the configured
  `iowait_interval_ms`, and `[` / `]` move both intervals together.

The file list is ranked by **iowait cost per physical MB** (the default sort
column), not raw iowait seconds. Each file's size is rounded up to the SSD
block size (`SSD_BLOCK_BYTES = 128 KiB`, the assumed minimum physical read
cost) to derive an effective size; `iowait_per_mb = iowait_debt / effective_MB`.
This byte-weights the ranking so a large, slow file outranks a tiny one with
equal raw iowait. Files written during the observation run are excluded from
the list and can never be marked.

### 7.4.0.2 Help screen

`?` opens a full-screen help panel covering the TUI until **any** key is
pressed (the dismissing key is consumed, never acted on). It carries a
one-line description of each Monitoring display element — header (including
ΔIO, the cumulative device-busy seconds sampled this session), Tiers
legend, PROCESS table, file table, tier totals, space-required line, and
status line — and a one-line description of every key, including the
non-obvious ones: `m` (mmap candidate scan and watch toggling, with the
`denied` cross-user state), `M` (NAND-source warning toggle), and `?`
itself. The screen text is built from `_help_lines()` in `collector.py`
so it stays testable without a terminal. There is no separate
Sort/Focus line: the focused table carries `▸`, the active sort column
carries `*`, and the cursor row is reverse-video.

### 7.4.1 PREVIEW panel

Pressing `Enter` in Monitoring (with ≥1 marked file) opens a PREVIEW panel. Moves are
listed in iowait-debt order, with FROM/TO columns color-coded by speed class and a
per-file size plus a total. `Enter` confirms and calls `execute_move_plan()`;
`Esc` returns to Monitoring; `q` (twice within 4s) quits without executing.

### 7.4.2 Post-move summary and redundant-originals note

After `execute_move_plan()` returns, `cmd_watch` prints a color-coded operations
table and the total bytes copied — shown in **MB**, or **GB** when over 10GB. No
free-originals prompt is shown; the redundant renamed originals (`_dimergio_`
prefix) are kept so the user can test their program first. `_note_free_originals`
reports how many redundant originals were left behind and names the command to
verify & free them later: `dimergio cleanup --pool <mount> -d` (or `dimergio
undo` to revert). The note appears whenever at least one redundant original was
left behind, including for empty files where zero bytes were copied.

### 7.5 Scrolling

Visible rows clamped to 8-25 based on terminal height. Scroll position tracked
via `_file_scroll` offset. Arrow keys and PageUp/PageDown scroll the focused
list; the process list uses the same `tui_keys.apply_nav` helper with an 8-row
window.

### 7.6 NAND source warning

Marking a file whose source branch is NAND (SSD or NVMe) while
`nand_warn` is ON flashes a warning naming the source branch, and the
PREVIEW panel carries a warning line when any plan reads from NAND.
Toggle with `M`; the current state shows in the Tiers line as
`M:nand:ON/OFF`. The inequality `ssd`/`nvme` speed class is the test;
HDD-sourced marks never warn.

### 7.7 Rich markup and highlighting

- `Table.add_row(..., style="reverse")` for selected row
- Rich markup like `[bold]`, `[dim]`, `[reverse]` for inline styling
- `style` kwarg on individual cells for per-column coloring
- Color-coded FROM/TO columns by speed class

## 8. Migration (mover.py)

### 8.1 MovePlan execution

The TUI returns a list of `MovePlan` objects (file path + target branch + is_rename_only).
`execute_move_plan()` processes each plan and returns
`(succeeded, failed, failed_list, operations, total_bytes)`, where `operations` is a
per-file record (`pool_path`, `src`, `dst`, `bytes`, `ok`) and `total_bytes` counts
only copied (non-rename) bytes:

```
For each MovePlan:
  1. Reject a plan whose `branch_idx` or `target_branch_idx` no longer resolves
  2. Reject a plan whose target branch sits on a read-only filesystem
     (`branch.readonly`, Section 4.2) — nothing can land there. Any
     mergerfs mode may otherwise be a target (Section 4.1).
  3. Source = pool.branches[branch_idx], target = pool.branches[target_branch_idx]
  4. Resolve the real source file and its canonical pool-space relative path
  5. COPY + VERIFY + RENAME + RECORD (bytes = file size)
```

Every move copies. There is no rename-only fast path: a plan whose real file is
already on the target branch is still copied, so the reported byte total is
always what landed on the target.

### 8.2 Path resolution at move time

A move never touches a symlink. `PoolPaths.canonical` resolves the tracked
path to the real file, and the relative path is recomputed from that real
location, so a plan recorded through a symlink or a raw btrfs volume path still
moves the file itself. When the canonical path escapes the pool, or the source
file no longer exists, the plan fails with a message that says to re-run
`watch`, and no partial copy is left behind.

### 8.3 Copy and rename pipeline

```
1. COPY  → shutil.copy2(src_path, dst_path) on branch
2. VERIFY → os.stat(src) vs os.stat(dst): size must match
3. VERIFY (optional) → SHA256 source, SHA256 destination, compare (--verify flag)
4. RENAME → os.rename(src, src.with_name(f"{prefix}{src.name}"))
5. RECORD → state.add(MoveEntry)
```

### 8.4 Directory creation

On the target branch: `os.makedirs(target_dir, exist_ok=True)`
Copy permission bits + ownership from the source directory (`shutil.copymode`,
`shutil.copystat` on the directory, plus a chown to the source directory's
uid/gid — always effective as root, best-effort unprivileged).

### 8.5 Copy

`shutil.copy2(src_path, dst_path)` preserves:
- Permission bits
- Last access/modification times
- Extended attributes
- Ownership: after copying, the destination is chown'd to the source
  file's uid/gid (`_chown_like`), so a move made as root still lands
  owned by the original owner — the copy is as much like a move as the
  filesystem allows. Unprivileged chown failures (a group the caller is
  not in) are ignored; the copy keeps the caller's ownership then.

### 8.6 Verification

```python
src_stat = os.stat(src_path)
dst_stat = os.stat(dst_path)
assert src_stat.st_size == dst_stat.st_size
# Optional: pass --verify for full SHA256 verification
```

### 8.7 Rename

```python
parent = src_path.parent
renamed = parent / f"{prefix}{src_path.name}"
os.rename(src_path, renamed)
```

Default prefix: `_dimergio_`. Configurable in config.

Result: mergerfs sees only the fast-branch copy (the slow-branch original
has a different name).

### 8.8 Rollback on failure

If COPY fails (disk full, permission error, I/O error):
- Print error, skip this file, continue to next
- Record as `failed` in state
- The user can retry later

If VERIFY fails (size mismatch):
- Delete the copy from fast branch
- Print error, continue
- Original is untouched

If SHA256 verification fails (--verify):
- Print error with both paths
- Stop the migration; both copies are preserved for investigation
- Original is untouched

If RENAME fails (shouldn't happen on same FS):
- Delete the copy, report error, continue

### 8.9 Progress output

```
Moving 38 files...
 1/38 ✓ Data/textures/grass.dds                 12.5MB   → ssd_branch
 2/38 ✓ Data/meshes/rock.nif                   438.0MB   → ssd_branch
 3/38 ✓ Data/main.ba2                            2.1GB   → ssd_branch
 …
 37/38 ✓ Data/terrain/chunk_05.bin              891.0MB   → ssd_branch
 38/38 ✗ Data/terrain/chunk_06.bin              891.0MB   → FAILED (disk full)

Done: 37 moved, 1 failed. 5.2GB copied to ssd_branch.
Original files renamed with prefix _dimergio_.

Restart your program and test. If everything works, run:
  dimergio cleanup --pool /mnt/pool -d
to verify & delete the originals.
```

## 9. State Management (state.py)

### 9.1 State directory

`config.state_dir`, default `$XDG_STATE_HOME/dimergio` (usually
`~/.local/state/dimergio`). It holds the state file, the per-pool stats YAML,
and nothing else.

```
~/.local/state/dimergio/
├── state.pool.json
└── POOL.yaml        # accumulated stats, written on clean exit
```

### 9.2 State file format (v2)

Branches are identified by **absolute branch path**, never by basename
(Section 4.4 labels are display-only):

```json
{
  "version": 2,
  "updated": "2026-05-30T14:30:00Z",
  "moved_files": [
    {
      "pool_path": "Data/textures/grass.dds",
      "source_branch": "/mnt/slow",
      "target_branch": "/mnt/fast",
      "original_basename": "grass.dds",
      "renamed_basename": "_dimergio_grass.dds",
      "moved_at": "2026-05-30T14:30:00Z",
      "file_size": 12500000,
      "verified_working": null
    }
  ]
}
```

`verified_working`:
- `null` = not yet checked
- `true` = user confirmed program works
- `false` = user reported problem (trigger undo)

Load rules:

- **v1** (no `version` field; branch fields are basenames): migrate each
  entry only when its basename matches exactly one current branch, by
  rewriting it to that branch's absolute path. Zero or multiple matches
  keep the raw string as an *unresolved* entry — preserved verbatim on
  save, never acted on.
- **v2**: branch fields that are not absolute paths are unresolved.
- **Corrupt** (unreadable or invalid JSON): the file is quarantined to
  `state.<pool>.corrupt.<timestamp>.json` with a loud warning and loading
  starts empty. The bad file is never overwritten.
- **`version` > 2**: loading raises `StateVersionError` and the command
  exits without saving — a newer dimergio may know fields this one would
  drop.

An entry is *resolved* when both branch strings exactly equal the path
of a current pool branch. `status` prints unresolved branches;
`cleanup` and `undo` report and skip unresolved entries. Removal and
verification address entries by object, so two migrations of the same
file cannot collide.

### 9.3 Crash behavior

There is no crash checkpoint. Accumulated stats reach disk when the session
ends cleanly (the TUI quits, or a passive run finishes), so a kill or a crash
loses that session's observations. Use the same pool and `--data` path on the
next run to keep collecting.

### 9.4 Undo and cleanup safety

Undo restores before it deletes, per entry:

1. If the renamed original exists on the source branch, rename it back:
   `_dimergio_grass.dds` → `grass.dds`.
2. Only then delete the copy on the target branch and remove the entry.
3. If the renamed original is **missing**, report it and stop: the copy
   and the state entry are both left intact. Undo never deletes the last
   remaining copy of a file.

Cleanup marks an entry verified only after its renamed original was
actually unlinked; an already-missing original is reported and the entry
stays pending.

### 9.5 Stats identity

`<POOL>.yaml` keys are pool-relative paths. On load, each file's branch
is resolved through `PoolPaths.branch` — never assumed to be branch 0 —
and a file no branch holds is skipped with a warning, since it cannot be
moved anyway. Merging never falls back to basenames: an accumulator
outside the pool is skipped with a warning. Saves are atomic
(write `.tmp`, then rename), like the state file.

## 10. CLI Reference (cli.py)

```
usage: dimergio <command> [options]

Commands:
  watch      Run fatrace, collect, analyze, and move files
  status     Show migration state
  cleanup    Verify old migrations and clean up originals
  undo       Undo migrations
  setup      Install the helper binaries and grant their capabilities
```

`dimergio setup` is the helper lifecycle command. It copies
`/usr/sbin/fatrace` into the package's `bin/` (preserving its date so the
staleness check passes), builds `dimergio-mmap` from the package's `bpf/`
sources when they are present (`--rebuild` forces it), and applies both
capability sets in one `sudo sh -c '...'` call. In a terminal sudo prompts
once; with no terminal it uses `sudo -n` and prints that line instead. It is
idempotent.
Binaries go to the package's `bin/` and tracer build artifacts stay in the
package's `bpf/`, so a non-editable tool uninstall removes both with the
package.

### 10.1 `dimergio watch`

```
dimergio watch [options]

Options:
  --pool PATH           Mergerfs pool mount point [default: /mnt/games]
  --data PATH           Restrict to reads under this path (default: CWD inside pool, else pool root)
  --process NAME        Auto-quit when this process exits (matches /proc/<pid>/cmdline)
  --pid N               Auto-quit when this PID exits
  --mmap-pid N          Watch mmap page-fault reads of this PID (repeatable)
  --sudo                Opt-in: run fatrace via `sudo -n` with your own
                        passwordless grant [default: off]. By default fatrace
                        runs directly from the capability copy, which needs
                        cap_sys_admin (fanotify) and cap_dac_read_search
                        (open_by_handle_at, without it every event resolves to
                        "(deleted)" and is dropped)
  --iowait-interval N   I/O wait sampling interval in ms [default: 10]
  --verify              SHA256-verify each file after copy
  --no-interactive      Disable interactive PID monitor (headless mode)
  --offline             Skip collection; analyze saved stats or --from-log instead
  --from-log PATH       Replay a captured fatrace log (requires --offline)
  --debug-log [PATH]    Write sampler debug output (default /tmp/dimergio_<pool>.log)
  --verbose, -v         Log raw fatrace lines + parsing decisions to stderr
  --version             Show version and exit
```

`--from-log` runs the same tracked-path resolver as a live session, so a replayed
log attributes reads to the same files a live watch would.

### 10.2 `dimergio status`

```
dimergio status [--pool PATH]
```

Shows all migrations with status (verified/pending/problem), moved date, and file size.

### 10.3 `dimergio cleanup`

```
dimergio cleanup [--pool PATH] [-a|--all] [-d|--days [N]]
```

Walks through unverified migrations and asks you to confirm each one.
`-d` narrows to migrations at least N days old; omitting N means 0 days, so
fresh moves are included. `-a` accepts every eligible migration without
prompting.

### 10.4 `dimergio undo`

```
dimergio undo [--pool PATH] [--all]
```

Undo migrations. Without `--all`, shows a numbered list and lets you pick.

## 11. Configuration (config.py)

```
~/.config/dimergio/config.json
```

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

Optional: when absent, the defaults above are used and no file is written
(reading config never creates it). Unknown keys are ignored and missing
keys are filled from these defaults.

`symlink_depth` is the directory depth walked once at startup from the data
path to build the display-name map, so a file can be labelled by the symlink a
user actually opens. `0` disables the walk, which also disables symlink naming.

## 12. Python 3.10+ Usage

- `match/case` for CLI dispatch and fatrace line parsing (3.10)
- `Path` from `pathlib` for all path manipulation
- `timezone.utc` for timestamps
- `@dataclass(slots=True)` for model objects (3.10)
- `|` union types in annotations (3.10)
- `Rich` for TUI: `Live`, `Table`, `Panel`, `Console`, `Prompt`, `Confirm`
- `threading.Thread(daemon=True)` for keyboard reader and iowait sampler
- `termios`/`tty` for raw keyboard input (isolated from Rich I/O)
- `pyyaml` for stats persistence (`<POOL>.yaml` under `state_dir`)

## 13. Non-goals

- No daemon or persistent service
- No web UI or API
- No support for non-Linux systems
- No automatic migration without user confirmation
- No support for mergerfs pools the tool did not discover at startup
- No file integrity verification beyond size comparison (optional SHA256 with --verify)
- No byte-range tracking (fatrace does not output byte counts)
- No actions during monitoring — TUI is read-only during observation

## 14. Future milestones

- **Branch existence as first-class data.** Mergerfs retains configured
  branches that do not currently exist (they may become usable when the
  underlying filesystem mounts). Discovery should retain them too, with
  existence captured on the branch, instead of warning and dropping them
  as Section 4.1 does today.
- **TUI extraction and glow-up.** The browse/preview state machine lives
  in a closure inside the collector. Extracting it into its own module
  with an explicit state object — and revisiting its presentation — is a
  dedicated milestone, deliberately not folded into the pool-identity
  rectification.
