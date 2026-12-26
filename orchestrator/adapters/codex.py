"""Codex CLI adapter: always read-only, prompt on stdin, JSONL events on stdout.

agent_isolation="strict" replaces `--sandbox read-only`, which lets commands read everything the user can
read (including ~/.codex/auth.json), by a permission profile that only shows the worktree and Git
metadata. Both cannot be combined: `--sandbox` wins and the profile is silently ignored. `verify-isolation`
proves on the installed version that the profile is really applied, also when a session that was started
with other permissions is resumed.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Callable

from ..errors import ConfigError, PolicyError
from ..images import session_folder
from ..policy import Config, agent_env
from ..process import ProcessResult, run_process
from ..quota import PROTOCOL, TIMEOUT, ErrorInfo, classify
from ..schema import schema_path
from ..state import utcnow
from .base import (AgentRequest, AgentResult, account_id, checked, cli_output, completed_before_crash,
                   int_usage, parse_jsonl, require_flags)


class CodexAdapter:
    name = "codex"

    def __init__(self, config: Config, *, env: dict[str, str] | None = None, extra: list[str] | None = None):
        self.config = config
        self.env = agent_env() if env is None else env
        self.extra = extra or []

    def _package(self) -> Path:
        """Codex re-executes itself inside its sandbox, so its own files must be visible there."""
        found = shutil.which(self.config.codex_bin, path=self.env.get("PATH"))
        if not found:
            raise ConfigError(f"Komut bulunamadı: {self.config.codex_bin}")
        binary = Path(found).resolve()
        return binary.parent.parent if binary.suffix == ".js" else binary.parent

    def _home(self) -> Path:
        return Path(self.env.get("CODEX_HOME") or os.path.join(self.env.get("HOME", ""), ".codex"))

    def image_folder(self, session_id: str) -> Path | None:
        """Where the CLI stores the pictures of one conversation. For the controller only."""
        return session_folder(self._home(), session_id)

    def _permissions(self, request: AgentRequest) -> list[str]:
        if self.config.agent_isolation == "none":
            return ["--sandbox", "read-only"]
        if request.isolation is None:
            raise PolicyError("Codex çağrısı için yalıtım tanımlanmamış; yalıtımsız başlatılmaz.")
        visible = [request.cwd, request.isolation.git_dir, self._package(),
                   *(Path(p).expanduser().absolute() for p in self.config.agent_visible()),
                   *request.isolation.readable]
        table = ", ".join(f"{json.dumps(str(p), ensure_ascii=False)} = \"read\"" for p in dict.fromkeys(visible))
        return ["-c", 'default_permissions="orchestrator"',
                "-c", f'permissions.orchestrator={{filesystem={{":minimal" = "read", {table}}}}}']

    def argv(self, request: AgentRequest) -> list[str]:
        # Options must precede `resume`: that subcommand has neither --sandbox nor --cd, and without them
        # Codex reuses the directory and the permissions the session had before.
        args = [self.config.codex_bin, "exec", *self._permissions(request), "--json", "--color", "never",
                "--ignore-rules", "-c", 'approval_policy="never"', "-c", f'web_search="{self.config.codex_web_search}"',
                "-c", "features.multi_agent=false"]
        if self.config.image_paths:
            args += ["-c", "features.image_generation=true"]
        if not request.resume_session:
            args.append("--no-subagents")  # refused together with resume and fork
        if self.config.codex_ignore_user_config:
            args.append("--ignore-user-config")
        if self.config.codex_model:
            args += ["--model", self.config.codex_model]
        args += [*self.extra, "--output-schema", str(schema_path(request.schema)), "--cd", str(request.cwd)]
        if request.resume_session:
            args += ["fork" if request.fork else "resume", request.resume_session]
        # The option takes several values, so "=" keeps it from swallowing the "-" that follows.
        return [*args, *(f"--image={p}" for p in request.images), "-"]

    def preflight(self, resume: bool = False) -> dict:
        _, version = cli_output([self.config.codex_bin, "--version"])
        _, help_text = cli_output([self.config.codex_bin, "exec", "--help"])
        require_flags("codex", help_text, ["--sandbox", "read-only", "--json", "--color",
                                           "--no-subagents", "--ignore-rules", "--ignore-user-config",
                                           "--model", "--output-schema", "--cd"])
        if resume:
            for sub in ("resume", "fork"):
                _, text = cli_output([self.config.codex_bin, "exec", sub, "--help"])
                require_flags(f"codex exec {sub}", text, ["SESSION_ID", "--output-schema", "--json"])
        code, status = cli_output([self.config.codex_bin, "login", "status"])
        # The CLI does not print the account, and auth.json is not ours to read: one login per CODEX_HOME.
        return {"version": version.strip(), "subscription": code == 0 and "ChatGPT" in status,
                "account": account_id("codex", os.path.realpath(self._home()))}

    def run(self, request: AgentRequest, should_stop: Callable[[], bool]) -> AgentResult:
        def on_line(line: str) -> None:
            for event in parse_jsonl(line):
                if event.get("type") == "thread.started" and request.on_session:
                    request.on_session(str(event.get("thread_id")), None)

        done = run_process(self.argv(request), cwd=request.cwd, env=self.env, timeout=request.timeout,
                           log_base=request.log_base, stdin_text=request.prompt, should_stop=should_stop,
                           on_line=on_line, on_spawn=request.on_spawn)
        return self.parse(done, request)

    def recover(self, request: AgentRequest) -> AgentResult | None:
        return completed_before_crash(self, request)

    def parse(self, done: ProcessResult, request: AgentRequest) -> AgentResult:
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
