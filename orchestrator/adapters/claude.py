"""Claude Code CLI adapter: non-interactive worker with file tools only (no Bash; web pages only from the sites in
web_domains, web search only with claude_web_search).

Commands are not run by Claude but requested in the structured result and executed by the controller's
command broker. agent_isolation="strict" additionally puts the whole process into bubblewrap.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Callable

from ..errors import ConfigError, PolicyError, StateError
from ..policy import PROTECTED_NAMES, SECRET_GLOBS, Config, agent_env
from ..process import ProcessResult, run_process
from ..quota import PROTOCOL, TIMEOUT, TURN_LIMIT, ErrorInfo, _from_epoch, classify
from ..sandbox import wrap_agent
from ..schema import load_schema
from ..state import utcnow
from .base import (AgentRequest, AgentResult, account_id, checked, cli_output, completed_before_crash,
                   int_usage, parse_jsonl, require_flags)

READ_TOOLS = ["Read", "Glob", "Grep"]
WRITE_TOOLS = ["Edit", "Write"]
DENIED_TOOLS = ["Bash", "WebFetch", "WebSearch", "Task", "Agent", "NotebookEdit"]
# Provider state of other projects; the worker never needs it.
_PRIVATE_DIRS = ["projects", "file-history", "paste-cache", "plans", "tasks", "todos"]


class ClaudeAdapter:
    name = "claude"

    def __init__(self, config: Config, *, env: dict[str, str] | None = None):
        self.config = config
        self.env = agent_env() if env is None else env

    # --- provider state --------------------------------------------------------------------

    def _config_dir(self) -> Path:
        return Path(self.env.get("CLAUDE_CONFIG_DIR") or os.path.join(self.env.get("HOME", ""), ".claude"))

    def project_dir(self, cwd: Path) -> Path:
        """Documented location: the working directory with non-alphanumeric characters replaced by '-'."""
        return self._config_dir() / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))

    def find_session(self, session_id: str) -> Path | None:
        """Directory of the transcript, by file name only; its content is never read."""
        hits = list((self._config_dir() / "projects").glob(f"*/{session_id}.jsonl"))
        if len(hits) > 1:
            raise StateError(f"Claude oturumu {session_id} birden fazla projede var; hangisi olduğu belirsiz.")
        return hits[0].parent if hits else None

    def _confine(self, argv: list[str], request: AgentRequest) -> list[str]:
        found = shutil.which(argv[0], path=self.env.get("PATH"))
        if not found:
            raise ConfigError(f"Komut bulunamadı: {argv[0]}")
        binary, state = Path(found).resolve(), self._config_dir().resolve()
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        mounts: list[tuple[str, Path]] = [("ro-bind", binary), ("bind", state)]
        login = Path(self.env.get("HOME", "")) / ".claude.json"
        if login.exists() and not self.env.get("CLAUDE_CONFIG_DIR"):
            mounts.append(("bind", login))
        mounts += [("tmpfs", state / name) for name in _PRIVATE_DIRS if (state / name).is_dir()]
        if (state / "history.jsonl").exists():
            mounts.append(("empty", state / "history.jsonl"))
        visible = [self.project_dir(request.cwd)]
        if request.resume_session:
            home = self.find_session(request.resume_session)
            if home is None:
                raise StateError(f"Claude oturumu bu hesapta bulunamadı: {request.resume_session}")
            visible.append(home)
        for path in dict.fromkeys(p.absolute() for p in visible):
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            mounts.append(("bind", path.resolve()))
        iso = request.isolation
        mounts += [("ro-bind", p) for p in self._readable(request)]
        return wrap_agent([str(binary), *argv[1:]], worktree=request.cwd, git_dir=iso.git_dir, mounts=mounts,
                          hidden=iso.hidden, frozen=iso.frozen)

    def _readable(self, request: AgentRequest) -> list[Path]:
        extra = request.isolation.readable if request.isolation else []
        return [*(Path(p).expanduser().absolute() for p in self.config.agent_visible()), *extra]

    # --- invocation ------------------------------------------------------------------------

    def argv(self, request: AgentRequest) -> list[str]:
        names = READ_TOOLS + ([] if request.read_only else WRITE_TOOLS)
        web = [f"WebFetch(domain:{d})" for d in self.config.web_domains]
        search = ["WebSearch"] if self.config.claude_web_search else []
        online = (["WebFetch"] if web else []) + search
        tools, allowed = ",".join(names + online), ",".join(names + web + search)
        denied = [t for t in DENIED_TOOLS if t not in online]
        extra = [str(p) for p in self._readable(request)]
        deny = [f"Read(**/{g})" for g in SECRET_GLOBS] + [f"Edit(**/{g})" for g in SECRET_GLOBS]
        for name in PROTECTED_NAMES:
            deny += [f"Edit(**/{name})", f"Edit(**/{name}/**)"]
        for path in request.isolation.frozen if request.isolation else []:
            deny.append(f"Edit(**/{path.relative_to(request.cwd)}/**)")
        # Absolute rules ("//"), so that a protected top-level name does not match the same name elsewhere.
        deny += [f"Edit(/{request.cwd}/{p})" for p in [*self.config.protected_paths, *self.config.host_generated]]
        # stream-json carries the same result envelope as json, plus rate_limit_event with
        # a machine-readable reset time, and the session id even if the call is killed.
        args = [self.config.claude_bin, "-p", "--output-format", "stream-json", "--verbose",
                "--restricted", "--strict-mcp-config", "--no-chrome", "--disable-slash-commands",
                "--permission-mode", "dontAsk", f"--tools={tools}", f"--allowedTools={allowed}",
                f"--disallowedTools={','.join(denied)}", *(["--add-dir", *extra] if extra else []),
                "--settings", json.dumps({"permissions": {"deny": deny}}),
                "--max-turns", str(self.config.claude_max_turns_per_call),
                "--json-schema", json.dumps(load_schema(request.schema))]
        if self.config.claude_model:
            args += ["--model", self.config.claude_model]
        if request.resume_session:
            args += ["--resume", request.resume_session]
            if request.fork:
                args.append("--fork-session")
        return args

    def preflight(self, resume: bool = False) -> dict:
        binary = self.config.claude_bin
        _, version = cli_output([binary, "--version"])
        _, help_text = cli_output([binary, "--help"])
        require_flags("claude", help_text, [
            "--print", "--output-format", "stream-json", "--verbose", "--restricted",
            "--strict-mcp-config", "--no-chrome", "--disable-slash-commands", "--permission-mode",
            "dontAsk", "--tools", "--allowedTools", "--disallowedTools", "--settings", "--add-dir",
            "--json-schema", "--model", "--resume", *(["--fork-session"] if resume else [])])
        # --max-turns is documented but hidden from --help. An invalid value is rejected while
        # parsing arguments, i.e. before any model call, and tells us whether it is known.
        code, text = cli_output([binary, "-p", "--max-turns", "invalid"])
        if code == 0 or "unknown option" in text or "--max-turns" not in text:
            raise ConfigError("Kurulu claude sürümü --max-turns parametresini desteklemiyor")
        code, raw = cli_output([binary, "auth", "status", "--json"])
        try:
            auth = json.loads(raw)
        except json.JSONDecodeError:
            auth = {}
        return {"version": version.strip(),
                "subscription": code == 0 and auth.get("loggedIn") is True
                and auth.get("authMethod") == "claude.ai" and auth.get("apiProvider") == "firstParty",
                "account": account_id("claude", auth.get("email"), auth.get("orgId"),
                                      "" if auth.get("email") else self._config_dir().resolve())}

    def run(self, request: AgentRequest, should_stop: Callable[[], bool]) -> AgentResult:
        argv, env = self.argv(request), self.env
        if self.config.agent_isolation == "strict":
            if request.isolation is None:
                raise PolicyError("Claude çağrısı için yalıtım tanımlanmamış; yalıtımsız başlatılmaz.")
            argv, env = self._confine(argv, request), {**env, "TMPDIR": "/tmp"}

        def on_line(line: str) -> None:
            for event in parse_jsonl(line):
                if event.get("type") == "system" and event.get("subtype") == "init" and request.on_session:
                    request.on_session(str(event.get("session_id")), event.get("cwd"))
                elif event.get("type") == "system" and event.get("subtype") == "compact_boundary" \
                        and request.on_compaction:
                    request.on_compaction()

        done = run_process(argv, cwd=request.cwd, env=env, timeout=request.timeout, log_base=request.log_base,
                           stdin_text=request.prompt, should_stop=should_stop, on_line=on_line,
                           on_spawn=request.on_spawn)
        return self.parse(done, request)

    def recover(self, request: AgentRequest) -> AgentResult | None:
        return completed_before_crash(self, request)

    def parse(self, done: ProcessResult, request: AgentRequest) -> AgentResult:
        result = AgentResult()
        envelope, limit = None, {}
        for event in parse_jsonl(done.stdout):
            if isinstance(event.get("session_id"), str):
                result.session_id = event["session_id"]
            if event.get("type") == "result":
                envelope = event
            elif event.get("type") == "rate_limit_event" and isinstance(event.get("rate_limit_info"), dict):
                limit = event["rate_limit_info"]
        if limit.get("isUsingOverage") is True:
            result.extra_usage = True
            result.extra_usage_until = _from_epoch(limit.get("resetsAt"))
        if done.timed_out:
            result.error = ErrorInfo(TIMEOUT, f"Claude {request.timeout:.0f} sn içinde bitmedi")
            return result
        if done.output_overflow:
            result.error = ErrorInfo(PROTOCOL, "Claude çıktısı çok büyük")
            return result
        if envelope is None:
            text = done.stderr.strip()[-2000:] or done.stdout.strip()[-2000:]
            result.error = classify("claude", text, utcnow()) if done.returncode else \
                ErrorInfo(PROTOCOL, "Claude sonuç zarfı bulunamadı")
            return result
        result.usage = int_usage(envelope.get("usage"))
        for denial in envelope.get("permission_denials") or []:
            if isinstance(denial, dict):
                result.denials.append(str(denial.get("tool_name", "?")))
        if envelope.get("subtype") == "error_max_turns":
            result.error = ErrorInfo(TURN_LIMIT, "Çağrı başına tur sınırına ulaşıldı")
        elif envelope.get("is_error") or done.returncode or envelope.get("subtype") != "success":
            errors = envelope.get("errors")
            text = "\n".join(str(p) for p in [
                envelope.get("result") or "", *(errors if isinstance(errors, list) else []),
                f"HTTP {envelope['api_error_status']}" if envelope.get("api_error_status") else "",
                done.stderr.strip()[-1000:]] if p)
            if envelope.get("subtype") == "error_max_structured_output_retries":
                result.error = ErrorInfo(PROTOCOL, "Claude şemaya uygun yanıt üretemedi")
            else:
                result.error = classify(
                    "claude", text or f"Çıkış kodu {done.returncode}", utcnow(),
                    structured_quota=limit.get("status") == "rejected",
                    reset_epoch=limit.get("resetsAt"))
        else:
            result.data, result.error = checked(envelope.get("structured_output"), request.schema)
        return result
