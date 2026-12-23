"""Changes that Git does not show: ignored files.

Generated output (node_modules, build caches; see allowed_generated) may appear and change freely and is
never committed. Any other ignored file is unexpected: a worker could hide a modified .env or local
configuration there and influence later checks. Such files are moved to the run's quarantine, not deleted.
"""
from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

from .gitops import Git
from .policy import Config, matches

MAX_COPY = 5 * 1024 * 1024


def unexplained(git: Git, config: Config) -> list[str]:
    globs = config.generated_globs()
    return [p for p in git.ignored() if not any(matches(p, g) for g in globs)]


def generated(git: Git, config: Config) -> list[str]:
    globs = config.generated_globs()
    return [p for p in git.ignored() if any(matches(p, g) for g in globs)]


def _fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    if path.is_symlink():
        digest.update(b"link" + os.fsencode(os.readlink(path)))
    elif path.is_dir():
        for item in sorted(path.rglob("*")):
            digest.update(os.fsencode(item.relative_to(path)))
            if item.is_symlink() or item.is_file():
                digest.update(_fingerprint(item).encode())
    else:
        with open(path, "rb") as handle:
            digest = hashlib.file_digest(handle, "sha256")
    return digest.hexdigest()


def _saved(quarantine: Path, path: str) -> Path:
    return quarantine / "baseline" / hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()


def quarantine_new(git: Git, before: list[str], quarantine: Path, label: str) -> list[str]:
    """The worker has no command tools, so every ignored file that appears during its call was written by
    hand, even inside an otherwise allowed output directory."""
    known, moved = set(before), []
    for path in git.ignored():
        if path not in known:
            target = quarantine / label / path
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.move(git.path / path, target)
            moved.append(path)
    return moved


def baseline(git: Git, config: Config, quarantine: Path) -> dict[str, str]:
    """Remember what the operator's own setup commands left behind, so later changes are noticed."""
    out = {}
    for path in unexplained(git, config):
        source = git.path / path
        out[path] = _fingerprint(source)
        if source.is_file() and not source.is_symlink() and source.stat().st_size <= MAX_COPY:
            target = _saved(quarantine, path)
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copy2(source, target)
    return out


def enforce(git: Git, config: Config, known: dict[str, str], quarantine: Path, label: str) -> list[str]:
    """Move unexpected ignored files away, restore changed ones and say what happened."""
    problems = []
    current = {p: _fingerprint(git.path / p) for p in unexplained(git, config)}
    for path, value in current.items():
        if known.get(path) == value:
            continue
        target = quarantine / label / path
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.move(git.path / path, target)
        problems.append(f"{path} ({'değiştirilmiş' if path in known else 'beklenmeyen'} ignore edilen dosya)")
    for path in known:
        if current.get(path) != known[path]:
            if path not in current:
                problems.append(f"{path} (silinmiş ignore edilen dosya)")
            if (saved := _saved(quarantine, path)).exists():
                (git.path / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(saved, git.path / path)
    return problems
