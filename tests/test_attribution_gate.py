"""The attribution gate: the vendor and its product never appear; names may.

The gate is scripts/check-attribution.sh, driven by .githooks/* locally and
.github/workflows/attribution.yml in CI. Fixtures assemble the blocked
strings from fragments so this file itself stays clean under the gate's own
content rule; a person named NAME is the allowed case.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GATE = REPO / "scripts" / "check-attribution.sh"
HOOKS = ("pre-commit", "commit-msg", "pre-push")

NAME = "cl" "aude"  # a person — allowed everywhere
DOMAIN = "anthr" "opic"  # the company — blocked everywhere
TOOL = "cl" "aude" " c" "ode"  # today's product label — blocked
FOOTER = "generated " "with"  # generator-credit structure — blocked
NEW_TOOL = "B" "ob"  # a renamed interface — only the footer catches it
ZERO = "0" * 40
IDENT = ("Jeff K", "33035538+JeffKwasha@users.noreply.github.com")


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
    )


def _rev(repo: Path, ref: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", ref],
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def _gate(
    repo: Path, *args: str, env: dict[str, str] | None = None, script: Path = GATE
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(script), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
    )


def _commit(repo: Path, message: str, env: dict[str, str] | None = None) -> None:
    _git(repo, "commit", "--allow-empty", "-m", message, env=env)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.name", IDENT[0])
    _git(path, "config", "user.email", IDENT[1])
    (path / "file.txt").write_text("ok\n")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "base")
    return path


def test_clean_commit_passes(repo: Path):
    assert _gate(repo, "commit", "HEAD").returncode == 0
    assert _gate(repo, "staged").returncode == 0
    assert _gate(repo, "tree").returncode == 0


def test_blocked_author_fails_before_the_object_exists(repo: Path):
    result = _gate(repo, "staged", env={"GIT_AUTHOR_NAME": TOOL})
    assert result.returncode != 0
    assert "blocked" in result.stderr


def test_blocked_committer_fails(repo: Path):
    result = _gate(repo, "staged", env={"GIT_COMMITTER_EMAIL": f"x@{DOMAIN}.com"})
    assert result.returncode != 0


def test_blocked_email_fails(repo: Path):
    result = _gate(repo, "staged", env={"GIT_AUTHOR_EMAIL": f"x@{DOMAIN}.com"})
    assert result.returncode != 0


def test_blocked_message_fails(repo: Path):
    _commit(repo, f"docs: a note about {TOOL}")
    result = _gate(repo, "commit", "HEAD")
    assert result.returncode != 0
    assert "message" in result.stderr


def test_only_the_vendor_is_banned_from_footers(repo: Path):
    # Other tools' footers are allowed and must stay allowed.
    _commit(repo, f"changes {FOOTER} Qwen, opencode, or deepseek")
    assert _gate(repo, "commit", "HEAD").returncode == 0
    # A footer naming this vendor fails even without the product label.
    _commit(repo, f"changes {FOOTER} {NAME}")
    assert _gate(repo, "commit", "HEAD").returncode != 0


def test_renamed_interface_is_caught_by_its_vendor_email(repo: Path):
    # The label may be fresh; the vendor's email domain is not.
    result = _gate(
        repo,
        "staged",
        env={"GIT_AUTHOR_NAME": NEW_TOOL, "GIT_AUTHOR_EMAIL": f"x@{DOMAIN}.com"},
    )
    assert result.returncode != 0
    assert DOMAIN in result.stderr


def test_a_person_named_claude_is_allowed(repo: Path):
    env = {"GIT_AUTHOR_NAME": f"{NAME} Smith", "GIT_AUTHOR_EMAIL": f"{NAME}@example.org"}
    result = _gate(repo, "staged", env=env)
    assert result.returncode == 0, result.stderr
    _commit(repo, f"thanks to {NAME} for the review", env=env)
    (repo / "notes.txt").write_text(f"reviewed by {NAME}\n")
    _git(repo, "add", ".")
    _commit(repo, "record the reviewer", env=env)
    assert _gate(repo, "commit", "HEAD").returncode == 0


def test_blocked_content_fails(repo: Path):
    (repo / "sneaky.txt").write_text(f"written by {TOOL}\n")
    _git(repo, "add", ".")
    _commit(repo, "innocent subject")
    result = _gate(repo, "commit", "HEAD")
    assert result.returncode != 0
    assert "sneaky.txt" in result.stderr


def test_blocked_string_in_a_pr_title_fails(repo: Path):
    result = _gate(repo, "text", "PR title", f"feat: by {DOMAIN}")
    assert result.returncode != 0


def test_fragments_are_not_flagged(repo: Path):
    (repo / "frag.txt").write_text(f'"{NAME[:2]}" "{NAME[2:]}"\n')
    _git(repo, "add", ".")
    _commit(repo, "split strings are fine")
    assert _gate(repo, "commit", "HEAD").returncode == 0


def test_range_mode_checks_every_commit(repo: Path):
    _commit(repo, f"bad {DOMAIN}")
    assert _gate(repo, "range", "HEAD~1", "HEAD").returncode != 0
    assert _gate(repo, "range", "HEAD~1", "HEAD~1").returncode == 0


def test_push_mode_reads_the_push_list(repo: Path):
    good = _rev(repo, "HEAD")
    _commit(repo, f"bad {DOMAIN}")
    bad = _rev(repo, "HEAD")

    def push(ref_line: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(GATE), "push"],
            cwd=repo,
            input=ref_line,
            capture_output=True,
            text=True,
        )

    rejected = push(f"refs/heads/x {bad} refs/heads/x {good}\n")
    assert rejected.returncode != 0
    assert "message" in rejected.stderr
    accepted = push(f"refs/heads/x {good} refs/heads/x {good}\n")
    assert accepted.returncode == 0
    deletion = push(f"refs/heads/x {ZERO} refs/heads/x {good}\n")
    assert deletion.returncode == 0


def test_the_running_script_is_the_only_exempt_file(repo: Path):
    scripts = repo / "scripts"
    scripts.mkdir()
    copy = scripts / "check-attribution.sh"
    shutil.copy(GATE, copy)
    copy.chmod(0o755)
    _git(repo, "add", ".")
    _commit(repo, "install the gate itself")
    # The copy carries the blocklist in its own body and passes its own rule.
    assert _gate(repo, "commit", "HEAD", script=copy).returncode == 0
    # Any other checker sees the same tree as a violation: no hardcoded path
    # allowlist exists.
    assert _gate(repo, "commit", "HEAD").returncode != 0


def test_self_exemption_survives_a_symlinked_checkout(tmp_path: Path):
    real = tmp_path / "real"
    real.mkdir()
    _git(real, "init", "-q")
    _git(real, "config", "user.name", IDENT[0])
    _git(real, "config", "user.email", IDENT[1])
    scripts = real / "scripts"
    scripts.mkdir()
    copy = scripts / "check-attribution.sh"
    shutil.copy(GATE, copy)
    copy.chmod(0o755)
    _git(real, "add", ".")
    _git(real, "commit", "-q", "-m", "install the gate itself")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    # Reached through the symlink, the script's own path spells differently
    # than git's toplevel — the exemption must follow the physical file.
    result = subprocess.run(
        [str(link / "scripts" / "check-attribution.sh"), "commit", "HEAD"],
        cwd=link,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_hooks_are_committed_and_executable():
    for name in HOOKS:
        hook = REPO / ".githooks" / name
        assert hook.is_file(), f"missing .githooks/{name}"
        assert os.access(hook, os.X_OK), f".githooks/{name} not executable"


def test_hooks_path_is_configured_in_this_clone():
    out = subprocess.run(
        ["git", "-C", str(REPO), "config", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
    )
    assert out.stdout.strip() == ".githooks", (
        "run: git config core.hooksPath .githooks"
    )


def test_ci_workflow_runs_the_same_program():
    workflow = REPO / ".github" / "workflows" / "attribution.yml"
    assert workflow.is_file(), "missing CI gate"
    text = workflow.read_text()
    assert "check-attribution.sh" in text
    assert "pull_request" in text
    assert "PR title" in text
