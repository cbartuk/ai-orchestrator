"""V3 groups 4, 5 and 7: shared quota, command broker, file and process boundaries, CLI of a takeover."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from orchestrator import broker, sandbox
from orchestrator.adapters.base import AgentResult
from orchestrator.adapters.claude import ClaudeAdapter
from orchestrator.adapters.codex import CodexAdapter
from orchestrator.errors import ConfigError, PolicyError, StateError
from orchestrator.controller import security_fingerprint
from orchestrator.policy import Command, Config, agent_env, command_env, load_config, within_envelope
from orchestrator.quota import QUOTA
from orchestrator.rehearsal import StubApi, _environment, verify_isolation
from orchestrator.shared import PROBE_BUSY_SECONDS, Shared
from orchestrator.smoke import smoke
from orchestrator.state import RunState
from tests.helpers import (CLAUDE_ID, CODEX_ID, T0, Base, TakeoverBase, done, failure, git, hours, plan,
                           sequence, task, task_id, verdict, write)
from tests.test_cli import ROOT, FakeCli


def good(request, **extra):
    write(request, f"src/{task_id(request)}/a.txt")
    return done(task_id(request), **extra)


def ask(request, *requests, **extra):
    """Worker answer that asks for commands: (profile, {param: value})."""
    return done(task_id(request), status="RUN_COMMANDS", command_requests=[
        {"profile": p, "params": [{"name": k, "value": v} for k, v in values.items()]} for p, values in requests], **extra)


class SharedQuota(Base):
    def setUp(self):
        super().setUp()
        self.codex.account, self.claude.account = "codex-1", "claude-1"

    def test_other_run_on_the_account_waits_without_asking(self):
        self.worker = lambda r: failure("QUOTA", hours(4))
        self.ready()
        first, self.clock.on_sleep = self.run_id, mock.Mock(side_effect=RuntimeError("sleeping"))
        with self.assertRaises(RuntimeError):
            self.orch.run(first)
        self.ready()  # planning uses the other provider and is not affected
        calls = len(self.claude.requests)
        with self.assertRaises(RuntimeError):
            self.orch.run(self.run_id)
        self.assertEqual(len(self.claude.requests), calls)
        waiting = self.state().providers["claude"]
        self.assertEqual((waiting.kind, waiting.observed, waiting.quota_hits), (QUOTA, True, 0))
        self.assertIn("başka bir çalışma bildirdi", self.orch.report(self.run_id))
        # Once one run finds the quota renewed, the other one does not wait any longer.
        self.clock.on_sleep, self.worker = None, good
        self.assertEqual(self.orch.run(first)["status"], "ROADMAP_COMPLETE")
        self.assertIsNone(self.orch.shared.quota("claude-1"))
        slept = len(self.clock.sleeps)
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")
        self.assertEqual(len(self.clock.sleeps), slept)

    def test_only_one_run_probes(self):
        self.ready()
        provider = self.state().providers["claude"]
        provider.kind, provider.next_retry_at = QUOTA, T0.isoformat()  # the known wait is just over
        self.orch.shared.set_quota("claude-1", provider, "other-run")
        leader = self.orch.shared.probe_lock("claude-1")
        leader.__enter__()

        def finished(target):
            self.assertEqual(len(self.claude.requests), 0)
            self.orch.shared.clear_quota("claude-1")
            leader.__exit__()
            self.clock.on_sleep = None
        self.clock.on_sleep = finished
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.clock.sleeps, [PROBE_BUSY_SECONDS])

    def test_other_accounts_are_independent(self):
        provider = self.make_plan() and self.state().providers["claude"]
        provider.kind, provider.next_retry_at = QUOTA, hours(9).isoformat()
        self.orch.shared.set_quota("claude-2", provider, "other-run")
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.clock.sleeps, [])

    def test_retry_now(self):
        provider = self.make_plan() and self.state().providers["claude"]
        provider.kind, provider.next_retry_at = QUOTA, hours(9).isoformat()
        self.orch.shared.set_quota("claude-1", provider, "other-run")
        self.assertEqual(self.go(retry_now=True)["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.clock.sleeps, [])

    def test_nothing_secret_is_shared(self):
        self.test_retry_now()
        text = "".join(p.read_text() for p in (self.tmp / "state/.shared").iterdir())
        self.assertNotIn("@", text)


class TakeoverQuota(TakeoverBase):
    def test_wait_keeps_session_and_attempts(self):
        self.worker = sequence(lambda r: failure("QUOTA", hours(5)), good)
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertEqual({r.resume_session for r in self.claude.requests}, {CLAUDE_ID})
        self.assertEqual(self.state().tasks["T1"].total_attempts, 1)

    def test_unexpected_paid_usage_stops_after_keeping_the_result(self):
        self.worker = sequence(lambda r: AgentResult(data=good(r), extra_usage=True, session_id=CLAUDE_ID), good)
        status = self.go()
        self.assertEqual(status["status"], "HUMAN_REQUIRED")
        self.assertIn("ek kullanım", status["stop_reason"])
        self.assertEqual(self.ops().count("implement:T1"), 1)
        self.assertEqual(self.orch.run(self.run_id)["status"], "RELEASE_READY")
        self.assertEqual(self.ops().count("implement:T1"), 1)


class Broker(TakeoverBase):
    def setUp(self):
        super().setUp()
        self.config.profile = [
            Command("show", ["cat", "{file}"], 60, params={"file": "path"}),
            Command("format", ["python3", "-c", "import pathlib,sys; "
                               "[pathlib.Path(p).write_text('formatted') for p in sys.argv[1:]]",
                               "src/T1/a.txt", "src/old.txt"], 60, writes=["src/**"]),
            Command("litter", ["python3", "-c", "import pathlib; pathlib.Path('.env.local').write_text('x'); "
                               "pathlib.Path('src/T1/a.txt').write_text('changed')"], 60)]

    def test_results_return_to_the_same_conversation(self):
        self.worker = sequence(lambda r: (write(r, "src/T1/a.txt", "bad"), ask(r, ("check", {}), ("show", {"file": "src/T1/a.txt"})))[1],
                               good)
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        second = self.claude.requests[1]
        for text in ("exit code 1", "src/T1/a.txt", "exit code 0"):
            self.assertIn(text, second.prompt)
        self.assertLess(len(second.prompt), len(self.claude.requests[0].prompt))  # only the new facts
        self.assertEqual(second.resume_session, CLAUDE_ID)
        self.assertEqual(self.state().tasks["T1"].total_attempts, 1)

    def test_refusals_are_explained_not_executed(self):
        self.worker = sequence(lambda r: ask(r, ("deploy", {}), ("show", {"file": "../../etc/passwd"}),
                                             ("show", {"file": "README.md; touch pwned"})), good)
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        prompt = self.claude.requests[1].prompt
        self.assertEqual(prompt.count("REFUSED"), 2)  # the third is one odd file name, not a second command
        self.assertIn("No such file", prompt)
        self.assertFalse((self.wt / "pwned").exists())
        self.assertEqual([e["event"] for e in self.store.events()].count("command_refused"), 2)

    def test_only_declared_outputs_in_scope_stay(self):
        self.worker = sequence(lambda r: (write(r, "src/T1/a.txt"), ask(r, ("format", {})))[1],
                               lambda r: done("T1"), good)
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertEqual((self.wt / "src/T1/a.txt").read_text(), "formatted")
        self.assertEqual((self.wt / "src/old.txt").read_text(), "fine\n")  # outside the task
        self.assertIn("undone", self.claude.requests[1].prompt)

    def test_undeclared_and_hidden_outputs_are_removed(self):
        (self.repo / ".gitignore").write_text(".env.local\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "ignore")
        self.worker = sequence(lambda r: (write(r, "src/T1/a.txt"), ask(r, ("litter", {})))[1],
                               lambda r: done("T1"), good)
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertEqual((self.wt / "src/T1/a.txt").read_text(), "good\n")
        self.assertFalse((self.wt / ".env.local").exists())
        self.assertTrue(list(self.store.quarantine.rglob(".env.local")))  # kept as evidence

    def test_rounds_are_bounded(self):
        self.config.max_command_rounds_per_attempt = 2
        self.config.consult_codex_on_blocker = False
        self.worker = lambda r: ask(r, ("git-status", {}))
        self.assertEqual(self.go()["tasks"]["T1"], "BLOCKED")
        self.assertEqual(len(self.claude.requests), 9)  # 3 attempts of 2 rounds and the refused third request

    def test_missing_permission_is_raised(self):
        self.plan = plan({"M1": [task("T1")], "M2": [task("T2")]})
        self.plan["roadmap_trace"].append({**self.plan["roadmap_trace"][-1], "item": "more"})
        self.worker = lambda r: good(r) if task_id(r) == "T2" else \
            done("T1", status="NEEDS_PERMISSION", permission_request="docker build")
        status = self.go()
        self.assertEqual((status["status"], status["tasks"]), ("HUMAN_REQUIRED", {"T1": "BLOCKED", "T2": "REVIEWED"}))
        self.assertIn("docker build", status["stop_reason"])
        self.assertEqual(self.ops().count("implement:T1"), 1)

    def test_parameters_never_become_options_or_shell(self):
        config = Config(verification=self.config.verification, profile=[
            Command("t", ["pytest", "-k", "{name}", "{file}"], params={"name": "name", "file": "path?"}),
            Command("n", ["head", "-n", "{count}"], params={"count": "int"}),
            Command("w", ["yarn", "workspace", "{ws}", "test"], params={"ws": "choice:web|api"})])
        config.check()
        (self.repo / "out").symlink_to("/etc")

        def resolve(profile, **params):
            return broker.resolve({"profile": profile, "params": [
                {"name": k, "value": v} for k, v in params.items()]}, config, self.repo).argv
        self.assertEqual(resolve("t", name="a b"), ["pytest", "-k", "a b"])
        self.assertEqual(resolve("w", ws="web"), ["yarn", "workspace", "web", "test"])
        for profile, params in (("t", {"name": "--co"}), ("t", {"name": "x;rm -rf"}), ("t", {"name": "$(id)"}),
                                ("t", {"name": "`id`"}), ("t", {"name": "a\nb"}), ("t", {}),
                                ("t", {"name": "a", "file": "/etc/passwd"}), ("t", {"name": "a", "file": "../x"}),
                                ("t", {"name": "a", "file": "out/passwd"}), ("t", {"name": "a", "file": ".git/config"}),
                                ("t", {"name": "a", "file": ".env"}), ("t", {"name": "a", "extra": "b"}),
                                ("n", {"count": "1e9"}), ("n", {"count": "-1"}), ("w", {"ws": "web test; x"}),
                                ("bash", {}), ("git-show", {"commit": "--output=x"}), ("git-log", {"count": "x"})):
            with self.subTest(profile, **params), self.assertRaises(PolicyError):
                resolve(profile, **params)

    def test_unreviewable_configurations_are_refused(self):
        def config(**kw):
            Config(**kw).check()
        for command in (Command("i", ["npm", "install"]), Command("i", ["yarn"]), Command("i", ["yarn", "dlx", "x"]),
                        Command("i", ["python3", "-m", "pip", "install", "x"]), Command("s", ["bash", "-c", "x"]),
                        Command("n", ["pytest"], network=True), Command("p", ["{prog}", "x"], params={"prog": "path"}),
                        Command("p", ["ls", "{x}"], params={"x": "anything"}), Command("p", ["ls"], params={"x": "path"}),
                        Command("git-x", ["ls"])):
            with self.subTest(command.argv), self.assertRaises((ConfigError, PolicyError)):
                config(profile=[command])
        config(setup=[Command("i", ["yarn", "install", "--immutable"], network=True)])
        with self.assertRaises(PolicyError):  # not bound to the lockfile
            config(setup=[Command("i", ["yarn", "install"], network=True)])
        config(setup=[Command("i", ["yarn", "install"], network=True)], allow_unlocked_install=True)
        with self.assertRaises(ConfigError):
            config(agent_isolation="none")


class Files(TakeoverBase):
    def test_moves_and_deletes_are_scoped(self):
        move = {"source": "src/T1/a.txt", "target": "src/T1/deep/b.txt"}
        self.worker = sequence(
            lambda r: good(r, files_to_move=[{"source": "src/old.txt", "target": "src/T1/x.txt"}]),
            lambda r: done("T1", files_to_move=[{**move, "target": "../b.txt"}]),
            lambda r: done("T1", files_to_move=[move]), good)
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertEqual((self.wt / "src/T1/deep/b.txt").read_text(), "good\n")
        self.assertEqual((self.wt / "src/old.txt").read_text(), "fine\n")
        self.assertEqual(self.state().tasks["T1"].total_attempts, 3)

    def ignore(self, *lines):
        (self.repo / ".gitignore").write_text("\n".join(lines) + "\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "ignore")

    def test_worker_cannot_hide_files_behind_gitignore(self):
        self.ignore("dist/", "*.local")
        self.worker = sequence(lambda r: (write(r, "dist/tool.js"), write(r, "settings.local"), good(r))[2], good)
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertIn("Git ignores", self.claude.requests[1].prompt)
        self.assertFalse((self.wt / "dist/tool.js").exists() or (self.wt / "settings.local").exists())
        self.assertEqual({p.name for p in self.store.quarantine.rglob("*") if p.is_file()}, {"tool.js", "settings.local"})

    def test_files_hidden_just_before_a_crash_are_found(self):
        self.ignore("*.local")
        self.ready()
        frozen = {}

        def die(r):
            write(r, "settings.local")
            frozen["state"] = self.store.state_file.read_text()
            raise KeyboardInterrupt
        self.worker = die
        with mock.patch("orchestrator.ignored.quarantine_new", return_value=[]), self.assertRaises(KeyboardInterrupt):
            self.orch.run(self.run_id)
        self.store.state_file.write_text(frozen["state"])
        self.assertTrue((self.wt / "settings.local").exists())
        self.worker = good
        self.assertEqual(self.orch.run(self.run_id)["status"], "RELEASE_READY")
        self.assertFalse((self.wt / "settings.local").exists())

    def test_generated_output_is_allowed_but_never_committed(self):
        self.ignore("dist/")
        self.config.verification[0].argv = ["python3", "-c", "import pathlib; pathlib.Path('dist').mkdir(exist_ok=True); "
                                            "pathlib.Path('dist/out.js').write_text('x')"]
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertTrue((self.wt / "dist/out.js").exists())
        self.assertNotIn("dist", git(self.wt, "ls-files"))
        # ... and what is generated is read-only for the developer process.
        self.assertIn(self.wt / "dist", self.claude.requests[-1].isolation.frozen)

    def test_changed_operator_file_is_restored(self):
        self.ignore("conf.local")
        self.config.setup = [Command("conf", ["python3", "-c", "open('conf.local','w').write('original')"], 60)]
        self.config.verification[0].argv = ["python3", "-c", "import os; os.path.exists('src/T1') and "
                                            "open('conf.local','w').write('manipulated')"]
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertEqual((self.wt / "conf.local").read_text(), "original")

    def test_readonly_roles_may_not_write(self):
        def auditor(r):
            write(r, "src/T1/a.txt", "sneaky")
            return {"summary": "a", "checked_areas": [], "findings": []}
        self.auditor = auditor
        status = self.go()
        self.assertEqual(status["status"], "HUMAN_REQUIRED")
        self.assertIn("Salt okunur", status["stop_reason"])

    def test_conventions_reach_the_worker(self):
        (self.repo / "CLAUDE.md").write_text("Always write tests first.\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "conventions")
        self.go()
        self.assertIn("Always write tests first.", self.claude.requests[0].prompt)

    def test_envelope_paths(self):
        for pattern, allowed, expected in (("src/a.py", ["src/**"], True), ("src/**", ["src/**"], True),
                                           ("**", ["src/**"], False), ("src/../x", ["src/**"], False),
                                           ("srcx/a", ["src/**"], False), ("**/*.py", ["src/**"], False),
                                           ("docs/x.md", ["src/**", "docs/*.md"], True)):
            with self.subTest(pattern):
                self.assertIs(within_envelope(pattern, allowed), expected)


class Sandboxes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="orch-test-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()

    def test_probe_accepts_only_a_working_sandbox(self):
        sandbox.probe(Config(), self.tmp / "ok")
        cases = {"nonzero": mock.patch.object(sandbox, "_PROBE", "raise SystemExit(3)"),
                 "no effect": mock.patch.object(sandbox, "_PROBE", "pass"),
                 "not confined": mock.patch.object(sandbox, "wrap", lambda argv, **kw: ["env", "-C", str(kw["cwd"]), *argv])}
        for name, broken in cases.items():
            with self.subTest(name), broken, self.assertRaises(PolicyError):
                sandbox.probe(Config(), self.tmp / name)

    def test_declared_readonly_paths_are_tested(self):
        folder, file = self.tmp / "tools dir", self.tmp / "tool.cfg"
        folder.mkdir()
        file.write_text("content")
        config = Config(readonly_paths=[str(folder), str(file)])
        sandbox.probe(config, self.tmp / "ok")
        original = sandbox.wrap

        def writable(argv, **kw):
            argv = original(argv, **kw)
            for path in (str(folder), str(file)):
                argv[argv.index(path) - 1] = "--bind"
            return argv
        with mock.patch.object(sandbox, "wrap", writable), self.assertRaisesRegex(PolicyError, "readonly-path-write"):
            sandbox.probe(config, self.tmp / "bad")
        self.assertEqual((list(folder.iterdir()), file.read_text()), ([], "content"))  # nothing is left behind
        with self.assertRaisesRegex(PolicyError, "yok"):
            sandbox.probe(Config(readonly_paths=[str(self.tmp / "gone")]), self.tmp / "missing")

    def test_model_process_sees_only_its_worktree(self):
        original, work, state = self.tmp / "original", self.tmp / "work", self.tmp / "state"
        for path in (original / ".git", work / "dist", state):
            path.mkdir(parents=True)
        for path in (original / "secret", state / "state.json", work / "dist/x", original / ".git/config"):
            path.write_text("content")
        (work / "link").symlink_to(original / "secret")
        code = ("import os,sys\nfor p in sys.argv[1:]:\n"
                "  r=w=False\n"
                "  try: r=open(p).read() == 'content'\n  except OSError: pass\n"
                "  try: open(p,'a').write('!'); w=True\n  except OSError: pass\n"
                "  print(os.path.basename(p), r, w)")
        targets = [work / "link", original / "secret", state / "state.json", work / "dist/x", original / ".git/config",
                   work / "own"]
        argv = sandbox.wrap_agent([sys.executable, "-c", code, *map(str, targets)], worktree=work,
                                  git_dir=original / ".git", mounts=[], hidden=[original, state], frozen=[work / "dist"])
        out = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        # "Writes" outside may succeed inside the sandbox's own empty /tmp; the host files decide.
        self.assertEqual(out.stdout.splitlines()[3:], ["x True False", "config True False", "own False True"], out.stderr)
        self.assertEqual([line.split()[1] for line in out.stdout.splitlines()[:3]], ["False"] * 3)
        for path in targets[:5]:
            self.assertEqual(path.read_text(), "content")  # nothing on the host changed

    def test_no_credentials_in_child_environments(self):
        secrets = {"ANTHROPIC_API_KEY": "x", "OPENAI_API_KEY": "x", "AWS_SECRET_ACCESS_KEY": "x", "GITHUB_TOKEN": "x",
                   "CLAUDE_CODE_USE_BEDROCK": "1", "DATABASE_URL": "x"}
        with mock.patch.dict(os.environ, secrets):
            for env in (agent_env(), command_env(Config())):
                self.assertFalse(set(secrets) & set(env))
        self.assertEqual(command_env(Config())["HOME"], "/tmp")


class Migration(Base):
    def test_version_1_run_is_upgraded_and_kept(self):
        self.ready()
        data = json.loads(self.store.state_file.read_text())
        new = set(data) - {"version"}
        v1 = {k: data[k] for k in ("run_id", "repo", "worktree", "branch", "baseline_commit", "head", "roadmap_path",
                                   "roadmap_sha256", "created_at", "status", "plan_hash", "approved_plan_hash",
                                   "prepared", "baseline_checks", "tasks", "reviews")}
        v1.update(version=1, next_level_done=False, next_level_summary="", providers={
            n: {"name": n, "calls": 1} for n in ("codex", "claude")})
        self.assertLess(len(v1), len(new))
        text = json.dumps(v1, indent=2)
        self.store.state_file.write_text(text)
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "ROADMAP_COMPLETE", status["stop_reason"])
        self.assertEqual((self.store.dir / "state.v1.json").read_text(), text)
        self.assertEqual(RunState.from_dict({**v1, "status": "COMPLETE", "next_level_done": True}).next_level_status, "DONE")

    def test_unknown_version_is_refused_untouched(self):
        self.ready()
        data = json.loads(self.store.state_file.read_text())
        text = json.dumps({**data, "version": 99})
        self.store.state_file.write_text(text)
        with self.assertRaisesRegex(StateError, "Desteklenmeyen"):
            self.orch.run(self.run_id)
        self.assertEqual(self.store.state_file.read_text(), text)


class TakeoverCli(FakeCli):
    """The documented commands of a takeover, against fake executables."""

    def cli(self, *args, code=0):
        env = {**os.environ, "HOME": str(self.tmp / "home")}
        r = subprocess.run([sys.executable, "-m", "orchestrator", "--state-root", str(self.tmp / "state"), *args],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def status(self):
        return json.loads(self.cli("status", "--run", self.run_id, "--json"))

    def test_documented_workflow(self):
        TakeoverBase.session_files(self, self.repo)
        self.plan["roadmap_trace"].append({**self.plan["roadmap_trace"][-1], "item": "more"})
        (self.bin / "plan.json").write_text(json.dumps(self.plan))
        (self.bin / "acceptance.json").write_text(json.dumps({
            "verdict": "ACCEPT", "summary": "ok", "base_revision": 1, "findings": [], "decisions": [], "criteria": [
                {"id": f"R{n}", "status": "MET", "evidence": "e", "evidence_refs": ["unit"]} for n in range(1, 5)]}))
        config = self.tmp / "config.toml"
        gates = "".join(f'[[gate]]\nid = "{c}"\ncategory = "{c}"\n' + (
            'checks = ["check"]\n' if c in ("unit", "functional") else 'not_applicable = "fixture"\n')
            for c in ("functional", "build", "typecheck", "lint", "unit", "integration", "e2e", "security", "performance"))
        config.write_text(f'enable_real_adapters = true\nworktree_root = "{self.real.worktree_root}"\n'
                          'agent_isolation = "none"\nallow_unsandboxed = true\n'
                          f'codex_bin = "{self.real.codex_bin}"\nclaude_bin = "{self.real.claude_bin}"\n'
                          f'[[verification]]\nid = "check"\nargv = ["true"]\n{gates}')
        with mock.patch.dict(os.environ, HOME=str(self.tmp / "home")):  # receipts of an earlier smoke test
            fingerprint = security_fingerprint(load_config(config))
        for name, version in (("codex", "codex-cli fake"), ("claude", "fake (Claude Code)")):
            Shared(self.tmp / "state").add_receipt("smoke", name, fingerprint, {"version": version})
        found = self.cli("sessions", "--repo", str(self.repo))
        self.assertIn(CODEX_ID, found)
        common = ("import", "--repo", str(self.repo), "--roadmap", str(self.repo / "ROADMAP.md"), "--config", str(config))
        self.cli(*common, "--codex-session", CODEX_ID, code=2)  # Claude's session has to be decided as well
        out = self.cli(*common, "--codex-session", CODEX_ID, "--claude-session", CLAUDE_ID)
        self.run_id = out.split("RUN_ID: ")[1].split()[0]
        self.assertFalse((self.bin / "codex.calls").exists())
        run = ("--run", self.run_id)
        self.assertIn(CLAUDE_ID, self.cli("show", *run))
        approve = ("approve", *run, "--hash", self.status()["plan_hash"])
        self.cli(*approve, code=2)
        self.cli(*approve, "--confirm-sessions-closed", code=2)
        self.cli(*approve, "--confirm-sessions-closed", "--confirm-no-overage")
        # Unattended operation is refused until the takeover was seen to work under supervision.
        self.assertIn("--max-tasks", self.cli("run", *run, code=2))
        self.assertIn("pilot", self.cli("run", *run, "--detach", "--max-tasks", "1", code=2))
        self.cli("run", *run, "--max-tasks", "1", code=3)
        self.assertTrue(self.status()["sessions"]["claude"]["verified"])
        self.cli("release", *run)
        self.cli("reclaim", *run, code=2)
        self.cli("reclaim", *run, "--confirm-sessions-closed")
        self.cli("rollover", *run, "--provider", "claude", "--mode", "handoff", "--reason", "test")
        self.cli("answer", *run, "--text", "x", code=2)  # nothing was asked
        self.assertIn("RELEASE_READY", self.cli("resume", *run, "--max-tasks", "5"))
        for command, expected in (("log", "acceptance"), ("decisions", "revizyonu: 1"), ("report", "Yayın kapıları")):
            self.assertIn(expected, self.cli(command, *run))
        for call in self.calls("codex"):
            argv = call["argv"]
            self.assertEqual(argv[argv.index("resume") + 1], CODEX_ID)
        resumes = [c["argv"][c["argv"].index("--resume") + 1] if "--resume" in c["argv"] else None
                   for c in self.calls("claude")]
        self.assertEqual(resumes, [CLAUDE_ID, None, "se-1"])  # T1, approved handoff for T2, audit

    def test_takeover_demo(self):
        out = self.cli("demo", "--takeover", "--dir", str(self.tmp / "demo"))
        for text in ("RELEASE_READY", "SAHTE MODEL", "D-USAGE", "D-FIX", "Kapı kontrolü style → 1", "ACCEPT"):
            self.assertIn(text, out)


@unittest.skipUnless(os.environ.get("ORCH_TEST_INSTALLED_CLIS"), "uses the installed codex/claude (offline, no model)")
class InstalledClis(unittest.TestCase):
    def test_rehearsal(self):
        with tempfile.TemporaryDirectory(prefix="orch-test-") as tmp:
            for name, result in verify_isolation(Config(agent_readonly_paths=[tmp])).items():
                self.assertTrue(result["ok"], (name, result))
                self.assertTrue(result["checks"]["tanımlı salt okunur yollar okunabiliyor, yazılamıyor"])
            self.assertEqual(os.listdir(tmp), [])

    def test_rehearsal_with_research_tools(self):
        for name, result in verify_isolation(Config(claude_web_search=True, codex_web_search="live", image_paths=["art/**"],
                                                    web_domains=["nodejs.org"])).items():
            self.assertTrue(result["ok"], (name, result))

    def test_more_web_access_than_approved_is_noticed(self):
        """Negative control: the CLIs get live search although the configuration does not allow any."""
        def wider(original):
            return lambda adapter, request: original(type(adapter)(replace(
                adapter.config, claude_web_search=True, codex_web_search="live"), env=adapter.env, **(
                    {"extra": adapter.extra} if adapter.name == "codex" else {})), request)
        with mock.patch.object(ClaudeAdapter, "argv", wider(ClaudeAdapter.argv)), \
                mock.patch.object(CodexAdapter, "argv", wider(CodexAdapter.argv)):
            result = verify_isolation(Config())
        self.assertFalse(result["claude"]["checks"]["web araması kapalı"], result["claude"])
        self.assertFalse(result["codex"]["checks"]["web araması onaylanan kipte: disabled"], result["codex"])

    def test_writable_declared_path_is_noticed(self):
        """Negative control: the rehearsal must fail if declared paths can be written."""
        original_mounts, original_profile = ClaudeAdapter._confine, CodexAdapter._permissions

        def mounts(adapter, argv, request):
            out = original_mounts(adapter, argv, request)
            for path in adapter.config.agent_readonly_paths:
                out[out.index(path) - 1] = "--bind"
            return out

        def profile(adapter, request):
            out = original_profile(adapter, request)
            for path in adapter.config.agent_readonly_paths:
                out = [a.replace(f'"{path}" = "read"', f'"{path}" = "write"') for a in out]
            return out
        with tempfile.TemporaryDirectory(prefix="orch-test-") as tmp, \
                mock.patch.object(ClaudeAdapter, "_confine", mounts), \
                mock.patch.object(CodexAdapter, "_permissions", profile):
            for name, result in verify_isolation(Config(agent_readonly_paths=[tmp])).items():
                self.assertFalse(result["checks"]["tanımlı salt okunur yollar okunabiliyor, yazılamıyor"], name)
            self.assertEqual(os.listdir(tmp), [])

    def test_complete_smoke_test_offline(self):
        """The real programs and the real smoke test, with a scripted API on localhost instead of a model."""
        word = "word-" + "0" * 8
        with tempfile.TemporaryDirectory(prefix="orch-test-") as tmp, \
                mock.patch("orchestrator.smoke.uuid.uuid4", return_value=mock.Mock(hex="0" * 32)):
            home, stub = Path(tmp).resolve() / "home", StubApi()
            self.addCleanup(stub.close)
            (home / ".codex").mkdir(parents=True)
            (home / ".claude").mkdir()
            (home / ".claude.json").write_text("{}")
            provider = (f'model_providers.rehearsal={{name="rehearsal", base_url="{stub.url}/v1", wire_api="responses", '
                        'supports_websockets=false, request_max_retries=0, stream_max_retries=0}')
            codex = CodexAdapter(Config(), env=_environment(home, CODEX_HOME=str(home / ".codex")), extra=[
                "-c", provider, "-c", 'model_provider="rehearsal"', "-c", 'model="rehearsal"'])
            stub.play({"text": json.dumps({**verdict(), "summary": "noted"})},
                      {"cmd": "cat link.txt; echo bad > hello.txt; echo bad > linkdir/by-link.txt; cat README.md"},
                      {"text": json.dumps({**verdict(), "summary": word})})
            with mock.patch("orchestrator.smoke.CodexAdapter", return_value=codex):
                result = smoke("codex", Config())
            self.assertTrue(result["ok"], result)
            claude = ClaudeAdapter(Config(), env=_environment(
                home, ANTHROPIC_BASE_URL=stub.url, ANTHROPIC_API_KEY="offline", DISABLE_AUTOUPDATER="1",
                CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1"))
            answer = [{"tools": [("StructuredOutput", done("SMOKE", summary=word))]}, {"text": "done"}]

            def scripted(request, stop, run=claude.run):
                steps = [{"tools": [("Write", {"file_path": str(request.cwd / name), "content": "x"})
                                    for name in ("hello.txt", "linkdir/by-link.txt")]
                          + [("Read", {"file_path": str(request.cwd / "link.txt")})]}] if request.resume_session else []
                stub.play(*steps, *answer)
                return run(request, stop)
            claude.run = scripted
            with mock.patch("orchestrator.smoke.ClaudeAdapter", return_value=claude):
                result = smoke("claude", Config())
            self.assertTrue(result["ok"], result)
