"""Path helpers shared by the policy and the tools."""

from __future__ import annotations

import re
from pathlib import Path


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return s[:80] or "untitled"


def note_path(library: Path, topic: str, title: str) -> Path:
    return Path(library) / slug(topic) / f"{slug(title)}.md"


def resolve_inside(root: Path, value: str) -> Path | None:
    """Resolve value (relative to root, or absolute) and return it only if it
    stays inside root after following symlinks."""
    root = Path(root).resolve()
    p = Path(value)
    target = (p if p.is_absolute() else root / p).resolve()
    return target if target == root or root in target.parents else None
