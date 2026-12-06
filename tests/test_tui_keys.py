"""Key-handling tests for the interactive TUI.

The historical bug: the TUI hand-rolled a byte-by-byte escape-sequence
parser with tight timeouts, so a down-arrow's ``\x1b[B`` could be misread
as a lone ``\x1b`` (Esc) and kick the user back to MONITOR from SELECT.

The fix delegates key parsing to ``readchar.readkey()``, which returns
complete, unambiguous keystroke strings, and routes all scrolling through
the pure ``apply_nav`` helper. The MONITOR and SELECT screens were merged
into a single BROWSE screen with continuous sampling, and fatrace's process
and reader thread are now owned together by ``start_fatrace``/
``stop_fatrace`` (so a respawn can never leave a running fatrace with no
reader). These tests lock that behavior in without needing a real terminal.
"""

import shutil
import subprocess
import threading
from pathlib import Path
from unittest import mock

from dimergio.collector import Collector
from dimergio.tui_keys import (
    apply_nav,
    decode_terminfo_escapes,
    normalize_key,
    read_key,
    terminfo_keymap,
)


def _make_collector() -> Collector:
    """Build a Collector with a minimal in-memory pool (no real I/O)."""
    from dimergio.model import Branch, Pool

    branches = [
        Branch(path=__import__("pathlib").Path("/hdd"), device="", rotational=True),
        Branch(path=__import__("pathlib").Path("/ssd"), device="", rotational=False),
    ]
    pool = Pool(mount=__import__("pathlib").Path("/pool"), name="POOL", branches=branches)
    return Collector(pool=pool, data_path=__import__("pathlib").Path("/pool"))


def test_readchar_distinguishes_arrow_from_esc():
    """The core invariant that prevents the MONITOR/SELECT bounce bug.

    ``readchar`` reports a down-arrow as the full multi-byte sequence
    ``"\\x1b[B"`` and a lone Escape as ``"\\x1b"``. Because the two are
    different strings, the parser can never misread an arrow as Esc — the
    old hand-rolled parser's failure mode. (readkey() itself needs a real
    TTY, so we assert on the canonical sequences readchar publishes.)
    """
    from readchar import key

    assert key.DOWN == "\x1b[B"
    assert key.UP == "\x1b[A"
    assert key.ESC == "\x1b"
    assert key.DOWN != key.ESC
    assert key.UP != key.ESC
    # Longer than ESC, so a prefix-only match (the old bug) would be wrong.
    assert not key.DOWN.startswith(key.ESC) or len(key.DOWN) > len(key.ESC)


def test_readchar_enter_is_lf():
    # The handlers compare against key.ENTER, which is "\n" (LF).
    from readchar import key

    assert key.ENTER == "\n"


def test_normalize_key_canonical_forms_pass_through():
    """The canonical CSI arrow/home/end sequences are unchanged, so every
    dialect maps onto them and readchar's constants stay the source of truth."""

    assert normalize_key("\x1b[A") == "\x1b[A"
    assert normalize_key("\x1b[B") == "\x1b[B"
    assert normalize_key("\x1b[C") == "\x1b[C"
    assert normalize_key("\x1b[D") == "\x1b[D"
    assert normalize_key("\x1b[H") == "\x1b[H"
    assert normalize_key("\x1b[F") == "\x1b[F"


def test_normalize_key_application_cursor_mode():
    """Terminals running with application-cursor (DECCKM) send SS3 ``\x1bO*``;
    these must decode to the same keys as plain CSI arrows."""

    assert normalize_key("\x1bOA") == "\x1b[A"
    assert normalize_key("\x1bOB") == "\x1b[B"
    assert normalize_key("\x1bOC") == "\x1b[C"
    assert normalize_key("\x1bOD") == "\x1b[D"
    assert normalize_key("\x1bOH") == "\x1b[H"
    assert normalize_key("\x1bOF") == "\x1b[F"


def test_normalize_key_kitty_and_modified_arrows():
    """The kitty keyboard protocol (and xterm modifier encodings) prefix
    arrows with parameters; modifiers are stripped for navigation/sort."""

    assert normalize_key("\x1b[1;1A") == "\x1b[A"  # kitty plain up
    assert normalize_key("\x1b[1;2A") == "\x1b[A"  # kitty shift-up
    assert normalize_key("\x1b[1;5C") == "\x1b[C"  # kitty ctrl-right
    assert normalize_key("\x1b[1A") == "\x1b[A"    # DEC prefix form
    assert normalize_key("\x1b[1;5B") == "\x1b[B"  # xterm ctrl-down


def test_normalize_key_alternate_home_end_page():
    """xterm alternate (application-keypad) Home/End and the page keys decode
    to the canonical sequences."""

    assert normalize_key("\x1b[1~") == "\x1b[H"
    assert normalize_key("\x1b[7~") == "\x1b[H"
    assert normalize_key("\x1b[4~") == "\x1b[F"
    assert normalize_key("\x1b[8~") == "\x1b[F"
    assert normalize_key("\x1b[5~") == "\x1b[5~"
    assert normalize_key("\x1b[6~") == "\x1b[6~"
    assert normalize_key("\x1b[5;2~") == "\x1b[5~"


def test_normalize_key_csi_u_codes():
    """The kitty CSI-u protocol encodes plain keys as ``\x1b[<code>u``."""

    assert normalize_key("\x1b[27u") == "\x1b"
    assert normalize_key("\x1b[13u") == "\n"
    assert normalize_key("\x1b[9u") == "\t"
    assert normalize_key("\x1b[32u") == " "
    assert normalize_key("\x1b[1u") == "\x1b[H"
    assert normalize_key("\x1b[4u") == "\x1b[F"
    assert normalize_key("\x1b[27;5u") == "\x1b"


def test_normalize_key_ordinary_keys_unchanged():
    """Letters, Tab, Enter and lone Esc must pass through untouched."""

    assert normalize_key("q") == "q"
    assert normalize_key("\t") == "\t"
    assert normalize_key("\n") == "\n"
    assert normalize_key("\x1b") == "\x1b"
    assert normalize_key(" ") == " "


_FAKE_INFOCMP = "\n".join([
    "\tkcub1=\\EOD,",
    "\tkcud1=\\EOB,",
    "\tkcuf1=\\EOC,",
    "\tkcuu1=\\EOA,",
    "\tkend=\\EOF,",
    "\tkhome=\\EOH,",
    "\tknp=\\E[6~,",
    "\tkpp=\\E[5~,",
    "\tka1=\\EOP,",   # F1-style app-keypad: ignored (not a navigation cap)
])


def _fake_run(args, **_kwargs):
    return subprocess.CompletedProcess(args, 0, stdout=_FAKE_INFOCMP, stderr="")


def test_decode_terminfo_escapes():

    assert decode_terminfo_escapes(r"\E[D") == "\x1b[D"
    assert decode_terminfo_escapes(r"\E[1~") == "\x1b[1~"
    assert decode_terminfo_escapes(r"^I") == "\t"
    assert decode_terminfo_escapes(r"\s") == " "
    assert decode_terminfo_escapes(r"\E\023") == "\x1b\x13"


def test_terminfo_keymap_uses_infocmp_for_current_term():
    """Broad compatibility: key sequences come from the *current* $TERM's
    terminfo entry, not from a fixed table."""
    import os

    with mock.patch.object(os.environ, "get", return_value="xterm-256color"), \
            mock.patch.object(shutil, "which", return_value="/usr/bin/infocmp"), \
            mock.patch.object(subprocess, "run", side_effect=_fake_run):
        keymap = terminfo_keymap()
    assert keymap == {
        "\x1bOD": "\x1b[D", "\x1bOB": "\x1b[B", "\x1bOC": "\x1b[C",
        "\x1bOA": "\x1b[A", "\x1bOF": "\x1b[F", "\x1bOH": "\x1b[H",
        "\x1b[6~": "\x1b[6~", "\x1b[5~": "\x1b[5~",
    }


def test_terminfo_keymap_falls_back_to_none():
    """No TERM, missing infocmp, or an unknown terminal must yield None so the
    kitty-compatible dialect normalizer is used instead."""
    import os

    with mock.patch.object(os.environ, "get", return_value=""):
        assert terminfo_keymap() is None
    with mock.patch.object(os.environ, "get", return_value="xterm-256color"), \
            mock.patch.object(shutil, "which", return_value=None):
        assert terminfo_keymap() is None
    with mock.patch.object(os.environ, "get", return_value="weirdterm"), \
            mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "")), \
            mock.patch.object(shutil, "which", return_value="/usr/bin/infocmp"):
        assert terminfo_keymap() is None


def test_nav_up_down_clamped():
    assert apply_nav(0, 0, 10, 5, "down") == (0, 1)
    assert apply_nav(0, 0, 10, 5, "up") == (0, 0)  # clamp at top
    assert apply_nav(0, 9, 10, 5, "down") == (5, 9)  # clamp at bottom + scroll


def test_nav_scroll_follows_selection():
    assert apply_nav(0, 4, 10, 5, "down") == (1, 5)
    assert apply_nav(0, 5, 10, 5, "down") == (2, 6)
    assert apply_nav(1, 1, 10, 5, "up") == (0, 0)


def test_nav_page_home_end():
    assert apply_nav(0, 0, 10, 5, "page_down") == (5, 9)
    assert apply_nav(5, 9, 10, 5, "page_up") == (0, 0)
    # Home/End switch focus now, so apply_nav must ignore them.
    assert apply_nav(0, 0, 10, 5, "end") == (0, 0)
    assert apply_nav(5, 9, 10, 5, "home") == (5, 9)


def test_nav_unknown_key_leaves_state_unchanged():
    assert apply_nav(3, 3, 10, 5, "not-a-key") == (3, 3)


def test_nav_empty_list_is_safe():
    assert apply_nav(0, 0, 0, 5, "down") == (0, 0)
    assert apply_nav(0, 0, 0, 5, "page_down") == (0, 0)


def test_nav_kind_mapping_is_complete():
    """Every navigation verb apply_nav knows is bound in the Keys map."""
    from dimergio.tui_keys import Keys

    nav_kind = Keys().NAV
    for kind in ("up", "down", "page_up", "page_down"):
        assert any(v == kind for v in nav_kind.values())


def test_keys_is_single_source_of_truth():
    """Bindings live only on Keys; handlers/legend must not hardcode keys.

    Guards the DRY refactor: the interactive handlers reference ``KEYS.*`` and
    the on-screen hints come from ``Keys`` rather than duplicated literals.
    """
    import inspect

    from dimergio.collector import Collector
    from dimergio.tui_keys import Keys

    keys = Keys()
    assert keys.SORT[0] == "iowait_per_mb"
    assert keys.ENTER and keys.ESC and keys.SPACE
    assert keys.FOCUS_TOGGLE == "\t"
    assert keys.PROC_SORT == ("mmap", "reads", "iowait")

    src = inspect.getsource(Collector._run_interactive)
    assert "_SHIFT_MAP" not in src
    assert "_SORT_KEYS" not in src
    assert "_NAV_KIND" not in src
    assert "KEYS.ENTER" in src
    assert "KEYS.NAV" in src
    assert "KEYS.FOCUS_TOGGLE" in src
    assert "KEYS.PROC_SORT" in src
    assert "KEYS.BROWSE_HINT" in src
    assert "KEYS.PREVIEW_HINT" in src


def test_no_digit_mark_keys():
    """0-9 / Shift+0-9 mark shortcuts are removed — SPACE on the selected row
    is the only way to cycle a file's target branch."""
    import inspect

    from dimergio.collector import Collector, Keys

    assert not hasattr(Keys(), "SHIFT_DIGIT")
    src = inspect.getsource(Collector._run_interactive)
    assert "SHIFT_DIGIT" not in src
    assert "key.isdigit()" not in src
    assert "KEYS.SPACE" in src


def test_tab_toggles_focus_and_left_right_sort_focused_panel():
    """TAB switches files↔procs; Left/Right re-sort the *focused* panel, so
    the procs panel gets its own sort cycle while files keep theirs."""
    import inspect

    from dimergio.collector import Collector

    src = inspect.getsource(Collector._run_interactive)
    assert "KEYS.FOCUS_TOGGLE" in src
    assert "proc_sort = _cycle_sort_key" in src
    assert "KEYS.PROC_SORT" in src


def test_empty_procs_list_falls_through_to_files():
    """Focus on an empty process list must not swallow arrows — it falls back
    to the file list so navigation/sort never feel dead."""
    import inspect

    from dimergio.collector import Collector

    src = inspect.getsource(Collector._run_interactive)
    assert "if not _proc_visible_rows():" in src
    assert 'focus = "files"' in src
    assert 'focus == "procs"' in src


def test_start_stop_fatrace_manages_proc_and_thread():
    """Regression test for the old MONITOR↔SELECT desync bug.

    Previously ESC-in-select respawned fatrace but spun up no reader thread,
    so accumulation silently froze. Now ``start_fatrace`` always creates both
    proc and thread together, and ``stop_fatrace`` tears both down.
    """
    collector = _make_collector()

    # Fake proc whose stdout blocks until stopped, keeping the reader alive.
    stop = threading.Event()
    fake_stdout = mock.MagicMock()

    def _blocking_lines():
        while not stop.is_set():
            yield b"fake fatrace line\n"

    fake_stdout.__iter__.return_value = _blocking_lines()
    fake_proc = mock.MagicMock()
    fake_proc.stdout = fake_stdout
    fake_proc.stderr = iter(())
    fake_proc.poll.return_value = None
    # terminate() ends the stdout stream, unwinding the reader loop.
    fake_proc.terminate.side_effect = stop.set

    sampler = mock.MagicMock()

    with mock.patch.object(subprocess, "Popen", return_value=fake_proc):
        collector.start_fatrace(sampler)
        first_proc = collector._fatrace_proc
        first_thread = collector._fatrace_thread
        assert first_proc is not None
        assert first_thread is not None
        assert first_thread.is_alive()
        collector.start_fatrace(sampler)
        assert collector._fatrace_proc is first_proc

        collector.stop_fatrace()
        assert collector._fatrace_proc is None
        assert collector._fatrace_thread is None
        assert not first_thread.is_alive()


def test_stop_fatrace_is_safe_when_not_running():
    collector = _make_collector()
    collector.stop_fatrace()
    assert collector._fatrace_proc is None


def test_run_interactive_no_separate_monitor_select_dispatch():
    """The merged screen must not retain the old monitor/select split.

    Confirm the implementation no longer references a ``mode``/``monitoring``
    split and routes everything through one browse handler plus a preview
    handler. We check the source text so a regression (re-adding the split)
    is caught even without a TTY.
    """
    import inspect

    from dimergio.collector import Collector

    src = inspect.getsource(Collector._run_interactive)
    assert "_handle_monitor_key" not in src
    assert "_handle_select_key" not in src
    assert "_handle_browse_key" in src
    assert "_handle_preview_key" in src
    assert 'mode == "monitor"' not in src
    assert 'mode == "select"' not in src




def test_run_interactive_refuses_pipe():
    """Without a TTY on stdin, refuse and never build a Live display."""
    c = _make_collector()
    sampler = mock.MagicMock()

    with mock.patch("sys.stdin") as stdin, mock.patch("rich.live.Live") as live:
        stdin.isatty.return_value = False
        c._run_interactive(sampler=sampler)

    live.assert_not_called()


def test_run_interactive_restores_termios_on_exit():
    """The reader thread toggles raw/no-echo; exit must restore termios.

    Source-level guard: saved attributes are captured before the Live loop
    and handed back to ``termios.tcsetattr`` in the ``finally`` so the
    terminal is never left with ECHO off (invisible cursor/text) after quit.
    """
    import inspect

    from dimergio.collector import Collector

    src = inspect.getsource(Collector._run_interactive)
    assert "termios.tcgetattr" in src
    assert "termios.tcsetattr" in src
    assert 'sys.stdin.isatty' in src


def test_browse_enter_can_flip_in_preview():
    """ENTER must actually switch to preview/review mode.

    Regression: ``_handle_browse_key`` assigned ``in_preview = True`` without
    a ``nonlocal in_preview`` declaration, so the assignment created a local
    and the outer flag never flipped — ENTER appeared to do nothing.
    """
    import ast
    import inspect
    import textwrap

    from dimergio.collector import Collector

    src = textwrap.dedent(inspect.getsource(Collector._run_interactive))
    tree = ast.parse(src)
    handler = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_handle_browse_key"
    )
    nonlocals = {name for n in handler.body if isinstance(n, ast.Nonlocal) for name in n.names}
    assigns_in_preview = any(
        isinstance(n, ast.Name) and n.id == "in_preview" and isinstance(n.ctx, ast.Store)
        for n in ast.walk(handler)
    )
    assert assigns_in_preview, "browse handler should be able to enter preview"
    assert "in_preview" in nonlocals, "in_preview must be nonlocal or the flag never flips"


def _reader(chunks, waits):
    data = list(chunks)
    gates = list(waits)

    def read():
        return data.pop(0) if data else None

    def wait():
        return gates.pop(0) if gates else False

    return read, wait


def test_read_key_bare_escape_returns_escape():
    read, wait = _reader(["\x1b"], [False])
    keymap = {"\x1bOA": "\x1b[A"}

    assert read_key(read, wait, keymap) == "\x1b"


def test_read_key_escape_then_other_key_does_not_swallow_it():
    read, wait = _reader(["\x1b", "q"], [True])

    assert read_key(read, wait, None) == "\x1bq"


def test_read_key_plain_key():
    read, wait = _reader(["q"], [])

    assert read_key(read, wait, None) == "q"


def test_read_key_assembles_escape_sequence_from_fd():
    """Regression: reading keys via buffered sys.stdin while select()ing
    on its fd truncates arrows to a lone ESC — the rest of the sequence
    sits in Python's text buffer where select cannot see it. Reading
    bytes straight from the fd keeps read and wait consistent."""
    import os

    from dimergio.collector import _fd_read_char

    r, w = os.pipe()
    try:
        os.write(w, b"\x1b[A")
        assert read_key(lambda: _fd_read_char(r), lambda: True) == "\x1b[A"
        os.write(w, b"\x1bOD")
        assert read_key(lambda: _fd_read_char(r), lambda: True) == "\x1b[D"
    finally:
        os.close(r)
        os.close(w)


def test_read_key_csi_arrow_from_terminfo():
    read, wait = _reader(["\x1b", "[", "A"], [True, True, False])
    keymap = {"\x1b[A": "\x1b[A"}

    assert read_key(read, wait, keymap) == "\x1b[A"


def test_read_key_ss3_arrow_from_terminfo():
    read, wait = _reader(["\x1b", "O", "D"], [True, True])
    keymap = {"\x1bOD": "\x1b[D"}

    assert read_key(read, wait, keymap) == "\x1b[D"


def test_read_key_kitty_modified_arrow_without_keymap():
    read, wait = _reader(["\x1b", "[", "1", ";", "5", "C"], [True, True, True, True, True, False])

    assert read_key(read, wait, None) == "\x1b[C"


def test_read_key_timeout_mid_sequence_falls_back_to_dialect_table():
    read, wait = _reader(["\x1b", "[", "A"], [True, False])

    assert read_key(read, wait, None) == "\x1b["


def test_help_lines_cover_display_and_every_key():
    from dimergio.collector import _help_lines
    from dimergio.tui_keys import Keys

    assert Keys().HELP == "?"
    joined = "\n".join(_help_lines())
    for needle in ("Monitoring screen", "ΔIO", "mmap", "NAND", "denied", "Space", "Enter", "Esc", "Tab", "?", "PageUp"):
        assert needle in joined, needle


def test_bottom_anchored_pads_above_short_panel():
    import io

    from rich.console import Console
    from rich.panel import Panel
    from rich.text import Text

    from dimergio.collector import _bottom_anchored

    buf = io.StringIO()
    console = Console(file=buf, width=40, height=12, force_terminal=False)
    console.print(_bottom_anchored(Panel(Text("x")), console))
    lines = buf.getvalue().splitlines()

    assert len(lines) == 12
    assert lines[0].strip() == ""
    assert lines[-1].startswith("╰")


def test_nand_warning_counts_only_nand_sources():
    from types import SimpleNamespace

    from dimergio.collector import _nand_warning
    from dimergio.model import Branch

    branches = [
        Branch(path=Path("/hdd"), device="", rotational=True, speed_class="hdd"),
        Branch(path=Path("/ssd"), device="", rotational=False, speed_class="ssd"),
        Branch(path=Path("/nvme"), device="", rotational=False, speed_class="nvme"),
    ]
    plans = [
        SimpleNamespace(file=SimpleNamespace(branch_idx=0)),
        SimpleNamespace(file=SimpleNamespace(branch_idx=1)),
        SimpleNamespace(file=SimpleNamespace(branch_idx=2)),
    ]

    warning = _nand_warning(plans, branches, enabled=True)
    assert warning is not None and "2 move(s)" in warning
    assert _nand_warning(plans, branches, enabled=False) is None
    assert _nand_warning(plans[:1], branches, enabled=True) is None
