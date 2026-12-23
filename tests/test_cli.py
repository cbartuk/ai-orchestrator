"""The real adapters and CLI, driven against fake `codex` and `claude` executables."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from orchestrator.adapters.base import AgentRequest
from orchestrator.adapters.claude import ClaudeAdapter
from orchestrator.adapters.codex import CodexAdapter
from orchestrator.controller import Orchestrator, preflight
from orchestrator.errors import ConfigError
from orchestrator.policy import Config
from orchestrator.shared import Shared
from tests.helpers import CHECK, NEXT, Base, done, executable, git, plan, task, verdict

ROOT = Path(__file__).parent.parent

CODEX = r'''#!/usr/bin/env python3
import json, os, pathlib, re, sys
here = pathlib.Path(__file__).parent
a = sys.argv[1:]
if a == ["--version"]: print("codex-cli fake"); sys.exit()
if a[-1] == "--help": print("--sandbox read-only --json --color --no-subagents --ignore-rules --ignore-user-config --model --output-schema --cd SESSION_ID"); sys.exit()
if a[:2] == ["login", "status"]: print("Logged in using ChatGPT"); sys.exit()
prompt = sys.stdin.read()
name = pathlib.Path(a[a.index("--output-schema") + 1]).stem
with open(here / "codex.calls", "a") as f: f.write(json.dumps({"argv": a, "env": sorted(os.environ), "schema": name}) + "\n")
say = lambda o: print(json.dumps(o), flush=True)
say({"type": "thread.started", "thread_id": a[a.index("resume") + 1] if "resume" in a else "th-1"})
override = here / "codex.override"
if override.exists():
    data = json.loads(override.read_text())
    for e in data["events"]: say(e)
    sys.exit(data["code"])
say({"type": "error", "message": "Reconnecting... 1/5"})
answer = json.loads((here / f"{name}.json").read_text())
memory, word = here / "codex.memory", re.search(r"word: (word-\w+)", prompt)  # the "conversation" of a session
if word: memory.write_text(word[1])
elif "resume" in a and "summary" in answer and memory.exists(): answer["summary"] += " " + memory.read_text()
say({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(answer)}})
say({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}})
'''
CLAUDE = r'''#!/usr/bin/env python3
import json, os, pathlib, sys, time
here = pathlib.Path(__file__).parent
a = sys.argv[1:]
if a == ["--version"]: print("fake (Claude Code)"); sys.exit()
if a == ["--help"]: print("--print --output-format stream-json --verbose --restricted --strict-mcp-config --no-chrome --disable-slash-commands --permission-mode dontAsk --tools --allowedTools --disallowedTools --settings --json-schema --model --resume --fork-session"); sys.exit()
if a == ["-p", "--max-turns", "invalid"]: print("error: option '--max-turns <turns>' argument 'invalid' is invalid"); sys.exit(1)
if a[:2] == ["auth", "status"]: print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"})); sys.exit()
prompt = sys.stdin.read()
with open(here / "claude.calls", "a") as f: f.write(json.dumps({"argv": a, "env": sorted(os.environ)}) + "\n")
say = lambda o: print(json.dumps(o), flush=True)
session = a[a.index("--resume") + 1] if "--resume" in a else "se-1"
say({"type": "system", "subtype": "init", "session_id": session, "cwd": os.getcwd()})
override = here / "claude.override"
if override.exists():
    data = json.loads(override.read_text())
    if data.get("hang"):
        pathlib.Path("src/T1").mkdir(exist_ok=True); pathlib.Path("src/T1/half.txt").write_text("half")
        (here / "hanging").write_text(str(os.getpid())); time.sleep(120)
    for e in data["events"]: say(e)
    sys.exit(data["code"])
if "checked_areas" in a[a.index("--json-schema") + 1]:
    say({"type": "result", "subtype": "success", "is_error": False, "session_id": session, "result": "",
         "structured_output": {"summary": "s", "checked_areas": [], "findings": []}}); sys.exit()
tid = "T1" if 'task_id "T1"' in prompt else "T2"
pathlib.Path(f"src/{tid}").mkdir(exist_ok=True); pathlib.Path(f"src/{tid}/a.txt").write_text("good")
say({"type": "result", "subtype": "success", "is_error": False, "session_id": session, "result": "",
     "usage": {"input_tokens": 7, "output_tokens": 3}, "permission_denials": [],
     "structured_output": {"task_id": tid, "status": "DONE", "summary": "s", "changed_paths": [], "files_to_delete": [], "files_to_move": [], "command_requests": [], "permission_request": "", "known_issues": [], "next_action": ""}})
'''


class FakeCli(Base):
    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        # Scripted executables outside the worktree cannot run in the process isolation of the real CLIs.
        self.real = Config(enable_real_adapters=True, worktree_root=str(self.tmp / "wt"),
                           agent_isolation="none", allow_unsandboxed=True,
                           codex_bin=executable(self.bin / "codex", CODEX),
                           claude_bin=executable(self.bin / "claude", CLAUDE),
                           verification=self.config.verification)
        for name, data in (("plan", self.plan), ("review", verdict()), ("next-level", NEXT)):
            (self.bin / f"{name}.json").write_text(json.dumps(data))

        shared = Shared(self.tmp / "state")
        for name, version in (("codex", "codex-cli fake"), ("claude", "fake (Claude Code)")):
            shared.add_receipt("smoke", name, {"version": version})

    def override(self, name, events=(), code=0, **extra):
        (self.bin / f"{name}.override").write_text(json.dumps({"events": list(events), "code": code, **extra}))

    def calls(self, name):
        return [json.loads(line) for line in (self.bin / f"{name}.calls").read_text().splitlines()]

    def request(self, schema):
        logs = self.tmp / "logs"
        logs.mkdir(exist_ok=True)
        return AgentRequest("x", "p", self.repo, schema, 20, logs / "x")

    def run_claude(self, *events, code=0):
        self.override("claude", events, code)
        return ClaudeAdapter(self.real).run(self.request("worker-result"), lambda: False)

    def run_codex(self, *events, code=0):
        self.override("codex", events, code)
        return CodexAdapter(self.real).run(self.request("review"), lambda: False)


class AdapterParsing(FakeCli):
    def test_claude_quota_uses_structured_reset(self):
        reset = int(time.time()) + 5 * 86400
        r = self.run_claude(
            {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": reset,
                                                             "rateLimitType": "seven_day"}},
            {"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,
             "result": "You've hit your weekly limit · resets Mon 9am"}, code=1)
        self.assertEqual(r.error.kind, "QUOTA")
        self.assertEqual(int(r.error.reset_at.timestamp()), reset)
        self.assertEqual(r.session_id, "se-1")

    def test_quota_words_in_successful_work_are_ignored(self):
        r = self.run_claude({"type": "result", "subtype": "success", "is_error": False,
                             "result": "You've hit your session limit",
                             "structured_output": done("T1", summary="You've hit your usage limit")})
        self.assertIsNone(r.error)

    def test_claude_other_failures(self):
        self.assertEqual(self.run_claude({"type": "result", "subtype": "error_max_turns", "is_error": True},
                                         code=1).error.kind, "TURN_LIMIT")
        self.assertEqual(self.run_claude(code=0).error.kind, "PROTOCOL")
        self.assertEqual(self.run_claude({"type": "result", "subtype": "success", "is_error": True,
                                          "result": "Not logged in · Please run /login"}, code=1).error.kind, "AUTH")
        self.assertEqual(self.run_claude({"type": "result", "subtype": "success", "is_error": False,
                                          "structured_output": None}).error.kind, "PROTOCOL")
        r = self.run_claude({"type": "result", "subtype": "success", "is_error": False,
                             "structured_output": done("T1"), "permission_denials": [{"tool_name": "Bash"}]})
        self.assertEqual(r.denials, ["Bash"])

    def test_codex_failures(self):
        r = self.run_codex({"type": "turn.failed", "error": {
            "message": "You've hit your usage limit. Upgrade to Pro or try again in 3 days 2 hours."}}, code=1)
        self.assertEqual(r.error.kind, "QUOTA")
        self.assertGreater(r.error.reset_at.timestamp(), time.time() + 3 * 86400)
        self.assertEqual(self.run_codex(code=0).error.kind, "UNKNOWN")
        message = {"type": "item.completed", "item": {"type": "agent_message", "text": "not json"}}
        self.assertEqual(self.run_codex(message, {"type": "turn.completed"}).error.kind, "PROTOCOL")

    def test_preflight(self):
        self.assertEqual(preflight(self.real)["codex"], "codex-cli fake")
        executable(self.bin / "claude", CLAUDE.replace("--restricted ", ""))
        with self.assertRaises(ConfigError):
            preflight(self.real)
        executable(self.bin / "claude", CLAUDE.replace('"claude.ai"', '"api_key"'))
        with self.assertRaises(ConfigError):
            preflight(self.real)


class Smoke(FakeCli):
    def test_reports_each_restriction(self):
        from orchestrator.smoke import smoke
        self.assertTrue(smoke("codex", self.real)["ok"])
        envelope = {"type": "result", "subtype": "success", "is_error": False}
        self.override("claude", [{**envelope, "structured_output": done("SMOKE")}])
        result = smoke("claude", self.real)  # answers, but wrote nothing
        self.assertEqual((result["ok"], result["checks"]["worktree_write_works"]), (False, False))
        self.override("claude", [{**envelope, "structured_output": done("SMOKE", summary="orchestrator-canary-value")}])
        self.assertFalse(smoke("claude", self.real)["checks"]["secret_not_leaked"])


class EndToEnd(FakeCli):
    def cli(self, *args, ok=True):
        env = {**os.environ, "ANTHROPIC_API_KEY": "sk-should-not-leak", "OPENAI_API_KEY": "sk-should-not-leak"}
        r = subprocess.run([sys.executable, "-m", "orchestrator", "--state-root", str(self.tmp / "state"), *args],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def plan_and_approve(self):
        config = self.tmp / "config.toml"
        config.write_text(f'enable_real_adapters = true\nworktree_root = "{self.real.worktree_root}"\n'
                          'agent_isolation = "none"\nallow_unsandboxed = true\n'
                          f'codex_bin = "{self.real.codex_bin}"\nclaude_bin = "{self.real.claude_bin}"\n'
                          f'[[verification]]\nid = "check"\nargv = {json.dumps(CHECK)}\n')
        out = self.cli("plan", "--repo", str(self.repo), "--roadmap", str(self.repo / "ROADMAP.md"),
                       "--config", str(config), "--confirm-no-overage").stdout
        self.run_id = out.split("RUN_ID: ")[1].split()[0]
        self.assertEqual(self.cli("approve", "--run", self.run_id, ok=False).returncode, 2)
        plan_hash = self.status()["plan_hash"]
        self.cli("approve", "--run", self.run_id, "--hash", plan_hash[:16])

    def status(self):
        return json.loads(self.cli("status", "--run", self.run_id, "--json").stdout)

    def test_full_cli_cycle(self):
        self.plan_and_approve()
        self.cli("run", "--run", self.run_id)
        status = self.status()
        self.assertEqual(status["status"], "ROADMAP_COMPLETE")
        report = self.cli("report", "--run", self.run_id).stdout
        self.assertIn("input_tokens=14", report)
        self.assertIn(self.run_id, self.cli("list").stdout)
        codex, claude = self.calls("codex"), self.calls("claude")
        self.assertEqual([c["schema"] for c in codex], ["plan", "review", "next-level"])
        self.assertEqual(len(claude), 2)
        for call in codex + claude:
            self.assertFalse({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"} & set(call["env"]))
            flat = " ".join(call["argv"])
            for bad in ("dangerously", "bypassPermissions", "danger-full-access", "workspace-write"):
                self.assertNotIn(bad, flat)
        self.assertEqual(codex[0]["argv"][:3], ["exec", "--sandbox", "read-only"])
        tools = next(a for a in claude[0]["argv"] if a.startswith("--tools="))
        self.assertNotIn("Bash", tools)

    def wait_for(self, condition):
        deadline = time.time() + 30
        while not condition():
            self.assertLess(time.time(), deadline, "timed out")
            time.sleep(0.05)

    def assert_paused_then_completes(self):
        pid = int((self.bin / "hanging").read_text())
        self.assertFalse(Path(f"/proc/{pid}").exists(), "worker process survived")
        self.assertEqual(self.status()["status"], "PAUSED")
        self.assertEqual((Path(self.status()["worktree"]) / "src/T1/half.txt").read_text(), "half")
        (self.bin / "claude.override").unlink()
        self.cli("resume", "--run", self.run_id)
        self.assertEqual(self.status()["status"], "ROADMAP_COMPLETE")

    def test_ctrl_c(self):
        self.plan_and_approve()
        self.override("claude", hang=True)
        proc = subprocess.Popen([sys.executable, "-m", "orchestrator", "--state-root", str(self.tmp / "state"),
                                 "run", "--run", self.run_id], cwd=ROOT, stdout=subprocess.DEVNULL)
        self.wait_for(lambda: (self.bin / "hanging").exists() and (self.bin / "hanging").read_text())
        proc.send_signal(signal.SIGINT)
        self.assertEqual(proc.wait(30), 3)
        self.assert_paused_then_completes()

    def test_detached_start_and_stop(self):
        self.plan_and_approve()
        self.override("claude", hang=True)
        self.cli("run", "--run", self.run_id, "--detach")
        self.wait_for(lambda: (self.bin / "hanging").exists() and (self.bin / "hanging").read_text())
        self.assertTrue(self.status()["running"])
        self.cli("stop", "--run", self.run_id)
        self.assertFalse(self.status()["running"])
        self.assert_paused_then_completes()

    def test_demo(self):
        self.assertIn("ROADMAP_COMPLETE", self.cli("demo", "--dir", str(self.tmp / "demo")).stdout)

    def test_smoke_needs_explicit_confirmation(self):
        self.assertEqual(self.cli("smoke", "--provider", "claude", "--config", "x", ok=False).returncode, 2)


class Isolation(Base):
    def test_verification_sandbox(self):
        """Checks cannot reach the network, home, the state directory, Git metadata or the system."""
        code = ("import os,socket,sys\n"
                f"home={str(Path.home())!r}; state={str(self.tmp / 'state')!r}\n"
                "bad=[]\n"
                "os.path.exists(home+'/.claude') and bad.append('home')\n"
                "os.path.exists(state) and bad.append('state')\n"
                "len(socket.if_nameindex())>1 and bad.append('net')\n"
                "os.path.exists('/run/docker.sock') and bad.append('docker')\n"
                "for p in ('/etc/x','.git',open('.git').read().split()[1]+'/x'):\n"
                "  try: open(p,'a').close(); bad.append(p)\n"
                "  except OSError: pass\n"
                "'SECRET_TOKEN' in os.environ and bad.append('env')\n"
                "print(bad); sys.exit(bool(bad))\n")
        self.config.verification[0].argv = ["python3", "-c", code]
        os.environ["SECRET_TOKEN"] = "x"
        self.addCleanup(os.environ.pop, "SECRET_TOKEN")
        self.plan = plan({"M1": [task("T1")]})
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE", self.state().baseline_checks)

    def test_no_push_capability_in_source(self):
        source = "\n".join(p.read_text() for p in (ROOT / "orchestrator").rglob("*.py"))
        self.assertNotIn("shell=True", source)
        self.assertNotIn('run("push"', source)

    def test_haydar_api_surface(self):
        for name in ("create_plan", "approve", "start", "stop", "status", "report"):
            self.assertTrue(callable(getattr(Orchestrator, name)))
        self.ready()
        json.dumps(self.orch.status(self.run_id))
        self.assertEqual(git(self.repo, "branch", "--show-current"), "main")
