"""Provider-neutral contract. The runner knows only this module, so a provider can be replaced."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Protocol

from ..errors import ConfigError
from ..policy import agent_env
from ..process import ProcessResult, recover_output
from ..quota import PROTOCOL, ErrorInfo
from ..schema import SchemaError, load_schema, validate


@dataclass
class Isolation:
    """What a confined model process may see besides its working directory."""
    git_dir: Path
    hidden: list[Path] = field(default_factory=list)     # original checkout, controller state
    frozen: list[Path] = field(default_factory=list)     # generated output, protected files: visible, read-only
    readable: list[Path] = field(default_factory=list)   # outside the worktree, read-only: screenshots


@dataclass
class AgentRequest:
    op: str                       # plan | review | decision | next_level | implement | audit | acceptance
    prompt: str
    cwd: Path
    schema: str
    timeout: float
    log_base: Path
    resume_session: str | None = None
    fork: bool = False            # continue resume_session in a copy with a new id (operator-approved)
    read_only: bool = False
    isolation: Isolation | None = None
    images: list[Path] = field(default_factory=list)      # attached if the provider supports it
    # Called while the process runs, as soon as the provider names its session: (id, cwd or None).
    # Raising aborts the call.
    on_session: Callable[[str, str | None], None] | None = None
    on_spawn: Callable[[dict], None] | None = None
    on_compaction: Callable[[], None] | None = None


@dataclass
class AgentResult:
    data: dict | None = None
    error: ErrorInfo | None = None
    session_id: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
    denials: list[str] = field(default_factory=list)
    # Set when the provider said this call was already served from paid extra usage.
    extra_usage_until: datetime | None = None
    extra_usage: bool = False
    hidden_files: list[str] = field(default_factory=list)   # ignored files the worker wrote; quarantined


class Adapter(Protocol):
    name: str

    def run(self, request: AgentRequest, should_stop: Callable[[], bool]) -> AgentResult: ...


def completed_before_crash(adapter: Any, request: AgentRequest) -> AgentResult | None:
    """Result of a call that finished although the controller died before reading it."""
    output = recover_output(request.log_base)
    if output is None:
        return None
    result = adapter.parse(ProcessResult(0, *output, 0.0), request)
    return result if result.error is None else None


def parse_jsonl(text: str) -> list[dict]:
    """Objects from a JSON-lines stream; stray non-JSON lines are ignored."""
    out: list[dict] = []
    for line in text.splitlines():
        if not line.lstrip().startswith(("{", "[")):
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        out += [v for v in (value if isinstance(value, list) else [value]) if isinstance(v, dict)]
    return out


def checked(data: Any, schema: str) -> tuple[dict | None, ErrorInfo | None]:
    try:
        validate(data, load_schema(schema))
    except SchemaError as exc:
        return None, ErrorInfo(PROTOCOL, f"Şemaya uymayan çıktı: {exc}")
    return data, None


def int_usage(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if type(v) is int and k.endswith("_tokens")}


def account_id(provider: str, *parts: object) -> str:
    """Fingerprint that distinguishes accounts without revealing them."""
    raw = "\0".join(str(p) for p in parts)
    return f"{provider}-{hashlib.sha256(raw.encode()).hexdigest()[:16]}"


def cli_output(argv: list[str]) -> tuple[int, str]:
    """For --version / --help / status only: these never call a model."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=agent_env(),
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigError(f"{argv[0]} çalıştırılamadı: {exc}") from exc
    return done.returncode, done.stdout + done.stderr


def require_flags(name: str, help_text: str, flags: list[str]) -> None:
    missing = [f for f in flags if not re.search(rf"(?<![\w-]){re.escape(f)}(?![\w-])", help_text)]
    if missing:
        raise ConfigError(f"Kurulu {name} sürümü gerekli parametreleri desteklemiyor: {missing}")
