"""Validate experiment paths before reading files or creating output."""

import os
import re
import tempfile
from pathlib import Path

BASE = Path("artifacts/eval-candidates/2026-12")
REPO = Path(__file__).resolve().parents[4]


def component(name):
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", name):
        raise ValueError(f"Invalid experiment name: {name!r}")
    return name


def child(folder, name):
    path = folder / component(name)
    if path.is_symlink():
        raise ValueError(f"Unexpected symlink: {path}")
    return path


def descendant(root, relative):
    current = root
    for name in Path(relative).parts:
        current = child(current, name)
    return current


def artifact_path(value):
    path = Path(value)
    relative = path.absolute().relative_to(REPO / BASE)
    if not relative.parts:
        raise ValueError("Expected a path below the experiment directory")
    current = descendant(REPO, BASE / relative)
    return current.relative_to(REPO) if not path.is_absolute() else current


def output_path(value):
    """Also allow one new output under a private mktemp -d directory."""
    path = Path(value)
    folder = path.parent
    if folder.parent == Path(tempfile.gettempdir()) and folder.name.startswith("tmp."):
        info = folder.lstat()
        if (
            not folder.is_symlink()
            and folder.is_dir()
            and info.st_uid == os.getuid()
            and not info.st_mode & 0o077
        ):
            return child(folder, path.name)
        raise ValueError("Expected a private temporary directory")
    return artifact_path(value)
