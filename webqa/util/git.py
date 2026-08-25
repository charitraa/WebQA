"""Read-only Git integration.

WebQA records repository state so test results can be tied to a commit. It
never writes to the repository: no commits, no branch changes, no history
rewriting. Every command here is read-only.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from webqa.analyzer.models import GitInfo
from webqa.util.logging import get_logger

log = get_logger("git")

_TIMEOUT = 10


def _run(args: list[str], cwd: Path) -> str | None:
    """Run a read-only git command, returning ``None`` on any failure."""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("git %s failed: %s", " ".join(args), exc)
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def is_repo(root: Path) -> bool:
    return _run(["rev-parse", "--is-inside-work-tree"], root) == "true"


def collect(root: Path, recent_count: int = 5) -> GitInfo:
    """Gather branch, commit, dirty state and recent history."""
    if not is_repo(root):
        return GitInfo(is_repo=False)

    branch = _run(["rev-parse", "--abbrev-ref", "HEAD"], root)
    commit = _run(["rev-parse", "HEAD"], root)
    status = _run(["status", "--porcelain"], root)
    changed = []
    if status:
        for line in status.splitlines():
            if len(line) > 3:
                changed.append(line[3:].strip())

    recent_raw = _run(["log", f"-{recent_count}", "--pretty=format:%h %s"], root)
    recent = recent_raw.splitlines() if recent_raw else []

    return GitInfo(
        is_repo=True,
        branch=branch or None,
        commit=commit or None,
        dirty=bool(changed),
        changed_files=changed[:200],
        recent_commits=recent,
    )


def short_commit(root: Path) -> str | None:
    return _run(["rev-parse", "--short", "HEAD"], root)


def file_last_commit(root: Path, rel_path: str) -> str | None:
    """The last commit that touched a file, for bug attribution."""
    return _run(["log", "-1", "--pretty=format:%h %s", "--", rel_path], root)


def diff_names(root: Path, ref: str = "HEAD") -> list[str]:
    output = _run(["diff", "--name-only", ref], root)
    return output.splitlines() if output else []


def file_diff(root: Path, rel_path: str, ref: str = "HEAD") -> str | None:
    """The working-tree diff for one file, used as debugging context."""
    return _run(["diff", ref, "--", rel_path], root)
