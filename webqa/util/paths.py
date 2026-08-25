"""Path helpers shared by the analyzer, evidence store and reports."""

from __future__ import annotations

from pathlib import Path


def relative_to_root(path: Path, root: Path) -> str:
    """Return *path* relative to *root* with POSIX separators.

    Falls back to the absolute POSIX path when the file lives outside the
    project, so a source reference is never silently wrong.
    """
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def safe_slug(value: str, max_length: int = 60) -> str:
    """Turn arbitrary text into a filesystem-safe slug."""
    allowed = []
    for char in value.strip().lower():
        if char.isalnum():
            allowed.append(char)
        elif char in {" ", "-", "_", "/", "."}:
            allowed.append("-")
    slug = "".join(allowed)
    while "--" in slug:
        slug = slug.replace("--", "-")
    slug = slug.strip("-.") or "item"
    return slug[:max_length]


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path
