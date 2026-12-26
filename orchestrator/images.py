"""Hands over pictures that the architect generated with the native image tool of its CLI.

The tool stores them in CODEX_HOME, next to the login and the conversations. The developer never sees that place: the
controller opens only the picture directory of one known session, decodes every new PNG completely and copies the
accepted ones into the run directory, which both models may read. `image-import` brings them into the project.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from ._image import MAX_BYTES, png

IMPORT = "image-import"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.png")
_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{7,63}")


def session_folder(codex_home: Path, session_id: str) -> Path | None:
    return codex_home / "generated_images" / session_id if _SESSION.fullmatch(session_id) else None


def collect(folder: Path, target: Path, since: float) -> list[tuple[str, str]]:
    """Copy pictures made after `since` that are not in target yet: (name, description or "REFUSED: ...")."""
    out: list[tuple[str, str]] = []
    try:
        base = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return out  # nothing was generated in this session
    try:
        for name in sorted(os.listdir(base)):
            info = os.stat(name, dir_fd=base, follow_symlinks=False)
            if info.st_mtime < since or (target / name).exists():
                continue
            try:
                if not _NAME.fullmatch(name) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("not an ordinary PNG file")
                with open(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=base), "rb") as handle:
                    data = handle.read(MAX_BYTES + 1)
                about = png(data)
            except (OSError, ValueError) as exc:
                out.append((name, f"REFUSED: {exc}"))
                continue
            part = target / f".{name}.part"
            part.unlink(missing_ok=True)
            with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
                handle.write(data)
            os.replace(part, target / name)
            out.append((name, about))
    finally:
        os.close(base)
    return out
