from __future__ import annotations

import os
import shutil
import subprocess
from typing import Callable

_CSI_U_KEYS = {
    "1": "\x1b[H",   # Home
    "4": "\x1b[F",   # End
    "5": "\x1b[5~",  # PageUp
    "6": "\x1b[6~",  # PageDown
    "9": "\t",       # Tab
    "13": "\n",      # Enter
    "27": "\x1b",    # Esc
    "32": " ",       # Space
}


def _csiu_to_key(code: str) -> str:
    """Map a kitty CSI-u key code (e.g. ``27`` from ``\x1b[27;5u``) to the
    canonical readchar key. Unknown codes pass through as ``\x1b[<code>u``."""
    base = code.split(";", 1)[0]
    return _CSI_U_KEYS.get(base, "\x1b[" + base + "u")


def normalize_key(seq: str) -> str:
    """Normalize a terminal escape-sequence dialect to the canonical readchar
    key: plain CSI, SS3 application-cursor, xterm alternate Home/End, modified
    arrows, kitty CSI-u; modifiers stripped so Shift/Ctrl+arrow still works.
    """
    if len(seq) < 3 or not seq.startswith("\x1b"):
        return seq
    if seq.startswith("\x1bO"):
        # SS3/application-cursor mode: ESC O <letter> → ESC [ <letter>.
        return "\x1b[" + seq[2:]
    if not seq.startswith("\x1b["):
        return seq
    body = seq[2:]
    if body.endswith("u"):
        # Kitty CSI-u: ESC [ <code> [; <modifier>] u.
        return _csiu_to_key(body[:-1])
    final = body[-1]
    if final in "ABCDHF":
        return "\x1b[" + final
    if final == "~":
        # ESC [ <num> [; <mod>] ~  (PageUp/Down, alternate Home/End).
        nums = [p for p in body[:-1].split(";") if p.isdigit()]
        num = nums[0] if nums else ""
        if num in ("1", "7"):
            return "\x1b[H"
        if num in ("4", "8"):
            return "\x1b[F"
        if num in ("5",):
            return "\x1b[5~"
        if num in ("6",):
            return "\x1b[6~"
    return seq


# terminfo capability name → canonical key.
_TERMINFO_KEY_CAPS = {
    "kcub1": "\x1b[D",   # cursor left
    "kcuf1": "\x1b[C",   # cursor right
    "kcuu1": "\x1b[A",   # cursor up
    "kcud1": "\x1b[B",   # cursor down
    "khome": "\x1b[H",   # home
    "kend":  "\x1b[F",   # end
    "kpp":   "\x1b[5~",  # page up
    "knp":   "\x1b[6~",  # page down
}


def decode_terminfo_escapes(val: str) -> str:
    """Decode infocmp's escaped capability string (``\\E[D``, ``^X``, ``\\s``,
    octal ``\\023``, ``\\\\``) into the literal byte string."""
    out: list[str] = []
    i = 0
    while i < len(val):
        c = val[i]
        if c == "\\" and i + 1 < len(val):
            n = val[i + 1]
            if n in "01234567":
                j = i + 1
                while j < len(val) and j < i + 4 and val[j] in "01234567":
                    j += 1
                out.append(chr(int(val[i + 1 : j], 8)))
                i = j
                continue
            simple = {"E": "\x1b", "s": " ", "\\": "\\", "n": "\n",
                      "t": "\t", "r": "\r", "b": "\b", "f": "\f", "0": "\x00"}
            if n in simple:
                out.append(simple[n])
                i += 2
                continue
        if c == "^" and i + 1 < len(val):
            out.append(chr(ord(val[i + 1]) & 0x1F))
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def terminfo_keymap() -> dict[str, str] | None:
    """Resolve this terminal's key sequences from its terminfo entry via
    ``infocmp``, returning ``{raw_sequence: canonical_key}`` or ``None``
    (no ``TERM``, no ``infocmp``, unknown terminal), in which case the caller
    falls back to the built-in kitty-compatible ``normalize_key`` table.
    """
    term = os.environ.get("TERM", "")
    if not term or shutil.which("infocmp") is None:
        return None
    try:
        out = subprocess.run(
            ["infocmp", "-1", term],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    keymap: dict[str, str] = {}
    for line in out.stdout.splitlines():
        line = line.strip().rstrip(",")
        name, sep, val = line.partition("=")
        if not sep or name not in _TERMINFO_KEY_CAPS:
            continue
        seq = decode_terminfo_escapes(val)
        if seq:
            keymap[seq] = _TERMINFO_KEY_CAPS[name]
    return keymap or None


def read_key(
    read: Callable[[], str | None],
    wait: Callable[[], bool],
    keymap: dict[str, str] | None = None,
) -> str | None:
    """Assemble one keystroke from raw bytes without a blocking read after
    ESC: a lone ESC is the Esc key, and waiting for a follow-up byte forever
    would swallow it into a phantom sequence, so ``wait`` bounds the escape
    timeout.
    """
    ch = read()
    if not ch:
        return None
    if ch != "\x1b":
        return ch
    if not wait():
        return ch

    ch2 = read()
    if ch2 is None:
        return ch
    if ch2 not in "\x4f\x5b":
        return ch + ch2

    seq = ch + ch2
    if ch2 == "\x4f":
        # SS3/application-cursor mode: ESC O <final>.
        if wait():
            nxt = read()
            if nxt:
                seq += nxt
    else:
        while wait():
            c = read()
            if not c:
                break
            seq += c
            if c not in "0123456789;":
                break

    if keymap and seq in keymap:
        return keymap[seq]
    return normalize_key(seq)


class Keys:
    """Single source of truth for every interactive keybinding: constants,
    lookup maps, and help hints live here so handlers and the rendered legend
    cannot drift apart. Built once per session (needs readchar, lazy import).
    """

    def __init__(self) -> None:
        from readchar import key as k

        self.QUIT = ("q", "Q")
        self.ENTER = k.ENTER
        self.ESC = k.ESC
        self.SPACE = k.SPACE
        self.SORT_LEFT = k.LEFT
        self.SORT_RIGHT = k.RIGHT
        self.CLEAR_MARK = "-"
        self.CLEAR_STATS = "c"
        self.SHOW_EXITED = "s"
        self.SAMPLE_DOWN = "["
        self.SAMPLE_UP = "]"
        self.NAND = "M"
        self.MMAP = "m"
        self.HELP = "?"

        self.FOCUS_TOGGLE = k.TAB
        self.FOCUS_PROCS = k.HOME
        self.FOCUS_FILES = k.END

        self.NAV = {
            k.UP: "up",
            k.DOWN: "down",
            k.PAGE_UP: "page_up",
            k.PAGE_DOWN: "page_down",
        }

        self.SORT = ("iowait_per_mb", "iowait", "reads")
        self.PROC_SORT = ("mmap", "reads", "iowait")

        self.BROWSE_HINT = (
            "↑↓:scroll  ←/→:sort  Tab:files/procs  Space:mark  "
            "Enter:review  -:clear  c:clear stats  s:show-exited  "
            "m:mmap []:sample  M:nand  ?:help  q:quit"
        )
        self.PREVIEW_HINT = "Enter: execute  Esc: back  q: quit"


def apply_nav(scroll: int, selected: int, n: int, max_vis: int, key: str) -> tuple[int, int]:
    """Pure list navigation: new (scroll, selected) for ``n`` rows in a
    ``max_vis`` window and a navigation verb from ``Keys.NAV``.

    Unknown keys leave state unchanged.
    """
    if n <= 0:
        return 0, 0
    if key == "up":
        selected = max(0, selected - 1)
        if selected < scroll:
            scroll = selected
    elif key == "down":
        selected = min(n - 1, selected + 1)
        if selected >= scroll + max_vis:
            scroll = selected - max_vis + 1
    elif key == "page_up":
        scroll = max(0, scroll - max_vis)
        selected = scroll
    elif key == "page_down":
        scroll = min(max(0, n - max_vis), scroll + max_vis)
        selected = min(n - 1, scroll + max_vis - 1)
    return scroll, selected
