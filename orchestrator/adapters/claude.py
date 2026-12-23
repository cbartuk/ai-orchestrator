"""Claude Code CLI adapter: non-interactive worker with file tools only (no Bash, no web)."""
from __future__ import annotations

import json
from typing import Callable

from ..errors import ConfigError
from ..policy import PROTECTED_NAMES, SECRET_GLOBS, Config, agent_env
from ..process import run_process
from ..quota import PROTOCOL, TIMEOUT, TURN_LIMIT, ErrorInfo, _from_epoch, classify
from ..schema import load_schema
from ..state import utcnow
from .base import (AgentRequest, AgentResult, checked, cli_output, int_usage, parse_jsonl,
                   require_flags)

READ_TOOLS = ["Read", "Glob", "Grep"]
WRITE_TOOLS = ["Edit", "Write"]
DENIED_TOOLS = ["Bash", "WebFetch", "WebSearch", "Task", "Agent", "NotebookEdit"]


class ClaudeAdapter:
    name = "claude"

    def __init__(self, config: Config):
        self.config = config

    def argv(self, request: AgentRequest) -> list[str]:
        tools = ",".join(READ_TOOLS + WRITE_TOOLS)
        deny = [f"Read(**/{g})" for g in SECRET_GLOBS] + [f"Edit(**/{g})" for g in SECRET_GLOBS]
        for name in PROTECTED_NAMES:
            deny += [f"Edit(**/{name})", f"Edit(**/{name}/**)"]
        # stream-json carries the same result envelope as json, plus rate_limit_event with
        # a machine-readable reset time, and the session id even if the call is killed.
        args = [self.config.claude_bin, "-p", "--output-format", "stream-json", "--verbose",
                "--restricted", "--strict-mcp-config", "--no-chrome", "--disable-slash-commands",
                "--permission-mode", "dontAsk", f"--tools={tools}", f"--allowedTools={tools}",
                f"--disallowedTools={','.join(DENIED_TOOLS)}",
                "--settings", json.dumps({"permissions": {"deny": deny}}),
                "--max-turns", str(self.config.claude_max_turns_per_call),
                "--json-schema", json.dumps(load_schema(request.schema))]
        if self.config.claude_model:
            args += ["--model", self.config.claude_model]
        if request.resume_session:
            args += ["--resume", request.resume_session]
        return args

    def preflight(self) -> dict:
        binary = self.config.claude_bin
        _, version = cli_output([binary, "--version"])
        _, help_text = cli_output([binary, "--help"])
        require_flags("claude", help_text, [
            "--print", "--output-format", "stream-json", "--verbose", "--restricted",
            "--strict-mcp-config", "--no-chrome", "--disable-slash-commands", "--permission-mode",
            "dontAsk", "--tools", "--allowedTools", "--disallowedTools", "--settings",
            "--json-schema", "--model", "--resume"])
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
                and auth.get("authMethod") == "claude.ai" and auth.get("apiProvider") == "firstParty"}

    def run(self, request: AgentRequest, should_stop: Callable[[], bool]) -> AgentResult:
        done = run_process(self.argv(request), cwd=request.cwd, env=agent_env(),
                           timeout=request.timeout, log_base=request.log_base,
                           stdin_text=request.prompt, should_stop=should_stop)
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
