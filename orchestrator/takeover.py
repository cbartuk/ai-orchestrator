"""Read-only discovery and import checks for existing Codex and Claude Code conversations.

Only names, dates and the working directory of a session are looked at, never messages. The storage format
belongs to the CLIs and may change: whatever cannot be read is reported as "unknown", and the first real
call decides (it fails closed if the id does not exist).
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .errors import ConfigError
from .gitops import Git
from .state import iso

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
DOCUMENT_KINDS = ("existing_plan", "decision_record")
MAX_DOCUMENT = 400_000
_UNRESOLVED = re.compile(r"\b(TBD|TBC|UNRESOLVED|OPEN QUESTION|UNDECIDED|KARAR BEKL|KARAR VER[İI]LMED|AÇIK SORU|"
                         r"NETLEŞT[İI]R|BEL[İI]RS[İI]Z)", re.I)


def _codex_home(env: dict[str, str]) -> Path:
    return Path(env.get("CODEX_HOME") or Path(env.get("HOME", "/nonexistent")) / ".codex")


def _claude_projects(env: dict[str, str]) -> Path:
    return Path(env.get("CLAUDE_CONFIG_DIR") or Path(env.get("HOME", "/nonexistent")) / ".claude") / "projects"


def _modified(path: Path) -> str:
    return iso(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc))


def _codex_cwd(path: Path) -> str | None:
    """Working directory from the first record of a rollout file, if the format is the known one."""
    try:
        with open(path, "rb") as handle:
            first = json.loads(handle.readline(4 << 20))
        cwd = first["payload"]["cwd"] if first["type"] == "session_meta" else None
        return cwd if isinstance(cwd, str) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _claude_cwd(folder: Path) -> str:
    return folder.name  # an encoded path: enough to compare, not to decode


def encode(cwd: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def discover(repo: Path, env: dict[str, str]) -> list[dict]:
    """Sessions that were started in this repository or one of its worktrees, newest first."""
    git = Git(Path(repo).expanduser().resolve())
    git = Git(git.toplevel())
    places = [Path(line.removeprefix("worktree ")) for line in git.run("worktree", "list", "--porcelain").splitlines()
              if line.startswith("worktree ")]
    out = []
    for place in places:
        for path in _claude_projects(env).glob(f"{encode(place)}/*.jsonl"):
            if UUID.fullmatch(path.stem):
                out.append({"provider": "claude", "id": path.stem, "cwd": str(place), "modified": _modified(path)})
    for path in (_codex_home(env) / "sessions").rglob("rollout-*.jsonl"):
        found = UUID.findall(path.stem)
        cwd = _codex_cwd(path) if found else None
        if cwd and any(Path(cwd) == p or p in Path(cwd).parents for p in places):
            out.append({"provider": "codex", "id": found[-1], "cwd": cwd, "modified": _modified(path)})
    return sorted(out, key=lambda s: s["modified"], reverse=True)


def check_session(provider: str, session_id: str, original: Path, env: dict[str, str]) -> str:
    """How well the explicit id is confirmed to belong to the project; raises if it belongs elsewhere."""
    if not UUID.fullmatch(session_id):
        raise ConfigError(f"{provider}: tam oturum kimliği (UUID) verin, {session_id!r} geçersiz. "
                          "Adaylar için: python -m orchestrator sessions --repo ...")
    if provider == "claude":
        folders = [p.parent.name for p in _claude_projects(env).glob(f"*/{session_id}.jsonl")]
        if not folders:
            return "yerel kayıt bulunamadı; ilk çağrıda doğrulanacak"
        if folders != [encode(original)]:
            raise ConfigError(f"Claude oturumu {session_id} başka bir projeye ait ({', '.join(folders)}), "
                              f"beklenen dizin: {original}")
    else:
        files = list((_codex_home(env) / "sessions").rglob(f"rollout-*-{session_id}.jsonl"))
        if not files:
            return "yerel kayıt bulunamadı; ilk çağrıda doğrulanacak"
        cwd = _codex_cwd(files[0])
        if cwd is None:
            return "yerel kayıt var, biçimi tanınmadı; ilk çağrıda doğrulanacak"
        if Path(cwd) != original:
            raise ConfigError(f"Codex oturumu {session_id} başka bir dizine ait ({cwd}), beklenen dizin: {original}")
    return "yerel kayıt bu projeyle eşleşiyor"


def read_documents(documents: list[tuple[str, Path]]) -> list[tuple[dict, str]]:
    out = []
    for number, (kind, path) in enumerate(documents, 1):
        path = Path(path).expanduser().resolve()
        if kind not in DOCUMENT_KINDS or not path.is_file():
            raise ConfigError(f"Belge bulunamadı: {path}")
        if path.stat().st_size > MAX_DOCUMENT:
            raise ConfigError(f"Belge çok büyük ({path.stat().st_size} bayt): {path}. Kısa bir özet verin.")
        text = path.read_text(encoding="utf-8")
        out.append(({"kind": kind, "path": str(path), "sha256": hashlib.sha256(text.encode()).hexdigest(),
                     "copy": f"{number:02d}-{re.sub(r'[^A-Za-z0-9.]+', '-', path.name)[-60:]}"}, text))
    return out


def unresolved(texts: list[tuple[str, str]]) -> list[str]:
    """Lines that look like open decisions. A hint for the operator, not a semantic judgement."""
    out = [f"{name}: {line.strip()[:200]}" for name, text in texts for line in text.splitlines()
           if _UNRESOLVED.search(line)]
    return out[:30]


def credentials_in_git_config(git: Git) -> bool:
    """Git metadata is visible to Codex, so it must not contain secrets."""
    raw = git.run("config", "--local", "--list", check=False)
    return bool(re.search(r"^(remote|url)\..*=\w+://[^/\s@]*:[^/\s@]+@|^http\..*extraheader=.*authorization", raw, re.M | re.I))
