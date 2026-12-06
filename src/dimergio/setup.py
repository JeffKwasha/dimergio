from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

FATRACE_SYSTEM = Path("/usr/sbin/fatrace")


def package_bin() -> Path:
    return Path(__file__).resolve().parent / "bin"


def package_bpf() -> Path:
    return Path(__file__).resolve().parent / "bpf"


def fatrace_current(copy: Path, system: Path) -> bool:
    return (copy.stat().st_size, copy.stat().st_mtime_ns) == (
        system.stat().st_size,
        system.stat().st_mtime_ns,
    )


def install_fatrace(bin_dir: Path, system: Path = FATRACE_SYSTEM) -> Path | None:
    copy = bin_dir / "fatrace"
    if not system.is_file():
        print(f"fatrace not found at {system} — install the distro package first", file=sys.stderr)
        return None
    if copy.is_file() and fatrace_current(copy, system):
        print(f"fatrace copy is current: {copy}")
        return copy
    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(system, copy)
        copy.chmod(0o750)
    except OSError as exc:
        print(f"could not install the fatrace copy: {exc}", file=sys.stderr)
        return None
    print(f"copied fatrace to {copy}")
    return copy


def install_mmap(bin_dir: Path, bpf_dir: Path, rebuild: bool = False) -> Path | None:
    tracer = bin_dir / "dimergio-mmap"
    if tracer.is_file() and not rebuild:
        print(f"mmap tracer is installed: {tracer}")
        return tracer
    makefile = bpf_dir / "Makefile"
    if not makefile.is_file():
        print(f"tracer sources not found at {makefile}; skipping the mmap tracer", file=sys.stderr)
        return None
    try:
        result = subprocess.run(["make", "-C", str(bpf_dir), "install"])
    except OSError as exc:
        print(f"could not run make: {exc}", file=sys.stderr)
        return None
    if result.returncode != 0 or not tracer.is_file():
        print("tracer build failed; it needs clang, bpftool and the libbpf/elf/zlib/zstd headers",
              file=sys.stderr)
        return None
    return tracer


def caps_shell(fatrace: Path, tracer: Path | None) -> str:
    parts = [f"setcap cap_sys_admin,cap_dac_read_search+ep {shlex.quote(str(fatrace))}"]
    if tracer is not None:
        parts.append(f"setcap cap_bpf,cap_perfmon+ep {shlex.quote(str(tracer))}")
    return " && ".join(parts)


def apply_caps(fatrace: Path, tracer: Path | None, interactive: bool = False) -> bool:
    shell = caps_shell(fatrace, tracer)
    if os.geteuid() == 0:
        try:
            if subprocess.run(["sh", "-c", shell]).returncode == 0:
                print("capabilities applied")
                return True
        except OSError as exc:
            print(f"could not run setcap: {exc}", file=sys.stderr)
            return False
        return False
    if interactive:
        try:
            if subprocess.run(["sudo", "sh", "-c", shell]).returncode == 0:
                print("capabilities applied")
                return True
        except OSError as exc:
            print(f"could not run sudo: {exc}", file=sys.stderr)
        print("capabilities not applied. Run:")
        print(f"  sudo sh -c {shlex.quote(shell)}")
        return False
    try:
        result = subprocess.run(["sudo", "-n", "sh", "-c", shell], capture_output=True, text=True)
    except OSError as exc:
        print(f"could not run sudo: {exc}", file=sys.stderr)
        print(f"  sudo sh -c {shlex.quote(shell)}")
        return False
    if result.returncode == 0:
        print("capabilities applied")
        return True
    print("capabilities not applied (sudo is not cached). Run:")
    print(f"  sudo sh -c {shlex.quote(shell)}")
    return False


def run_setup(rebuild: bool = False, interactive: bool | None = None) -> int:
    is_interactive = sys.stdin.isatty() if interactive is None else interactive
    bin_dir = package_bin()
    bpf_dir = package_bpf()
    fatrace = install_fatrace(bin_dir)
    tracer = install_mmap(bin_dir, bpf_dir, rebuild=rebuild)
    if fatrace is None:
        return 1
    if (bpf_dir / "Makefile").is_file() and tracer is None:
        return 1
    if not apply_caps(fatrace, tracer, interactive=is_interactive):
        return 1
    print(f"helpers live in {bin_dir}; a non-editable tool uninstall removes them with the package")
    return 0
