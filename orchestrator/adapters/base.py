"""Provider-neutral contract. The runner knows only this module, so a provider can be replaced."""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Protocol

from ..errors import ConfigError
from ..policy import agent_env
from ..quota import PROTOCOL, ErrorInfo
from ..schema import SchemaError, load_schema, validate


@dataclass
class AgentRequest:
    op: str                       # plan | review | decision | next_level | implement
    prompt: str
    cwd: Path
    schema: str
    timeout: float
    log_base: Path
    resume_session: str | None = None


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


class Adapter(Protocol):
    name: str

    def run(self, request: AgentRequest, should_stop: Callable[[], bool]) -> AgentResult: ...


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
