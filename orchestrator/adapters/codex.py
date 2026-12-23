"""Codex CLI adapter: always read-only, prompt on stdin, JSONL events on stdout."""
from __future__ import annotations

import json
from typing import Callable

from ..policy import Config, agent_env
from ..process import run_process
from ..quota import PROTOCOL, TIMEOUT, ErrorInfo, classify
from ..schema import schema_path
from ..state import utcnow
from .base import (AgentRequest, AgentResult, checked, cli_output, int_usage, parse_jsonl,
                   require_flags)


class CodexAdapter:
    name = "codex"

    def __init__(self, config: Config):
        self.config = config

    def argv(self, request: AgentRequest) -> list[str]:
        args = [self.config.codex_bin, "exec", "--sandbox", "read-only", "--json", "--color", "never",
                "--no-subagents", "--ignore-rules"]
        if self.config.codex_ignore_user_config:
            args.append("--ignore-user-config")
        if self.config.codex_model:
            args += ["--model", self.config.codex_model]
        return [*args, "--output-schema", str(schema_path(request.schema)),
                "--cd", str(request.cwd), "-"]

    def preflight(self) -> dict:
        _, version = cli_output([self.config.codex_bin, "--version"])
        _, help_text = cli_output([self.config.codex_bin, "exec", "--help"])
        require_flags("codex", help_text, ["--sandbox", "read-only", "--json", "--color",
                                           "--no-subagents", "--ignore-rules", "--ignore-user-config",
                                           "--model", "--output-schema", "--cd"])
        code, status = cli_output([self.config.codex_bin, "login", "status"])
        return {"version": version.strip(), "subscription": code == 0 and "ChatGPT" in status}

    def run(self, request: AgentRequest, should_stop: Callable[[], bool]) -> AgentResult:
        done = run_process(self.argv(request), cwd=request.cwd, env=agent_env(),
                           timeout=request.timeout, log_base=request.log_base,
                           stdin_text=request.prompt, should_stop=should_stop)
        result = AgentResult()
        final, completed, errors = None, False, []
        for event in parse_jsonl(done.stdout):
            kind = event.get("type")
            if kind == "thread.started":
                result.session_id = event.get("thread_id")
            elif kind == "turn.completed":
                completed, result.usage = True, int_usage(event.get("usage"))
            elif kind == "turn.failed":
                error = event.get("error")
                errors.append(str(error.get("message") if isinstance(error, dict) else error))
            elif kind == "error":
                errors.append(str(event.get("message")))
            elif kind == "item.completed":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    final = item.get("text")
        if done.timed_out:
            result.error = ErrorInfo(TIMEOUT, f"Codex {request.timeout:.0f} sn içinde bitmedi")
        elif done.output_overflow:
            result.error = ErrorInfo(PROTOCOL, "Codex çıktısı çok büyük")
        elif done.returncode or not completed:
            # `error` events alone can be recovered reconnects, hence only looked at on failure.
            text = "\n".join(dict.fromkeys(errors)) or done.stderr.strip()[-2000:]
            result.error = classify("codex", text or f"Çıkış kodu {done.returncode}", utcnow())
        else:
            try:
                data = json.loads(final or "")
            except (json.JSONDecodeError, TypeError):
                result.error = ErrorInfo(PROTOCOL, "Codex son yanıtı geçerli JSON değil")
            else:
                result.data, result.error = checked(data, request.schema)
        return result
