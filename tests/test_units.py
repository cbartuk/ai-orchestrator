import json
import os
import random
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from orchestrator import quota
from orchestrator.adapters.base import load_schema
from orchestrator.errors import ConfigError, Interrupted, LockError, PolicyError, StateError
from orchestrator.plan import plan_problems
from orchestrator.policy import (Command, Config, agent_env, check_command, load_config, matches,
                                 path_violation)
from orchestrator.process import redact, run_process
from orchestrator.quota import ErrorInfo, classify, parse_reset, schedule_wait
from orchestrator.schema import SchemaError, validate
from orchestrator.state import ProviderState, RunState, RunStore, parse_iso
from tests.helpers import T0, plan, task

IST = ZoneInfo("Europe/Istanbul")  # T0 is 23:00 on Wed 23 Dec there


class QuotaParsing(unittest.TestCase):
    def reset(self, text, now=T0):
        return parse_reset(text, now, IST)

    def test_formats(self):
        utc = lambda *a: datetime(*a, tzinfo=timezone.utc)
        for text, expected in [
            ("You've hit your session limit · resets 3:45am (Europe/Istanbul)", utc(2026, 12, 24, 0, 45)),
            ("You've hit your session limit · resets 11pm (UTC)", utc(2026, 12, 23, 23, 0)),
            ("You've hit your weekly limit · resets Dec 27, 3pm (Europe/Istanbul)", utc(2026, 12, 27, 12, 0)),
            ("You've hit your weekly limit · resets Jan 2 at 3pm", utc(2027, 1, 2, 12, 0)),
            ("You've hit your weekly limit · resets Mon 9am", utc(2026, 12, 28, 6, 0)),
            ("You've hit your usage limit. Try again at 1:30 AM.", utc(2026, 12, 23, 22, 30)),
            ("hit your usage limit ... or try again at Dec 29th, 2026 4:05 PM.", utc(2026, 12, 29, 13, 5)),
            ("Try again in 2 days 3 hours 5 minutes.", T0 + timedelta(days=2, hours=3, minutes=5)),
            ("Claude AI usage limit reached|1798070400", datetime.fromtimestamp(1798070400, timezone.utc)),
        ]:
            with self.subTest(text):
                self.assertEqual(self.reset(text), expected)

    def test_ambiguous_or_just_passed_times_are_not_guessed(self):
        for text in ("limit reached", "resets 7", "resets 25:99", "resets 3pm (Mars/Base)", "resets Feb 31, 3pm",
                     "resets 10:55pm", "Try again in 2 moons"):
            with self.subTest(text):
                self.assertIsNone(self.reset(text))


class Classification(unittest.TestCase):
    def test_kinds(self):
        for provider, text, kind in [
            ("claude", "You've hit your session limit · resets 3am", quota.QUOTA),
            ("claude", "You\u2019ve hit your weekly limit", quota.QUOTA),
            ("claude", "You've hit your Opus limit", quota.QUOTA),
            ("claude", "You've hit your monthly spend limit", quota.BILLING),
            ("claude", "You've hit your org's monthly usage limit", quota.BILLING),
            ("claude", "Credit balance is too low", quota.BILLING),
            ("claude", "Server is temporarily limiting requests (not your usage limit)", quota.TRANSIENT),
            ("claude", "Request rejected (429)", quota.TRANSIENT),
            ("claude", "API Error: Repeated 529 Overloaded errors", quota.TRANSIENT),
            ("claude", "Not logged in · Please run /login", quota.AUTH),
            ("claude", "API Error: 401 Invalid authentication credentials", quota.AUTH),
            ("codex", "You've hit your usage limit. Purchase more credits or try again at 3:10 PM.", quota.QUOTA),
            ("codex", "Your workspace is out of credits", quota.BILLING),
            ("codex", "Quota exceeded. Check your plan and billing details.", quota.BILLING),
            ("codex", "stream disconnected before completion", quota.TRANSIENT),
            ("codex", "The model `x` does not exist", quota.CONFIG),
            ("codex", "something odd", quota.UNKNOWN),
        ]:
            with self.subTest(text):
                self.assertEqual(classify(provider, text, T0).kind, kind)

    def test_structured_reset_is_preferred_and_sanity_checked(self):
        epoch = (T0 + timedelta(days=5)).timestamp()
        text = "You've hit your weekly limit · resets 3am"
        info = classify("claude", text, T0, structured_quota=True, reset_epoch=epoch)
        self.assertEqual(info.reset_at, T0 + timedelta(days=5))
        far = classify("claude", "You've hit your limit", T0, reset_epoch=(T0 + timedelta(days=400)).timestamp())
        self.assertIsNone(far.reset_at)


class WaitSchedule(unittest.TestCase):
    def test_reset_time_is_respected(self):
        p = ProviderState("codex")
        retry = schedule_wait(p, ErrorInfo("QUOTA", "m", T0 + timedelta(days=6)), "x", T0, Config(), random.Random(0))
        self.assertGreater(retry, T0 + timedelta(days=6))
        self.assertLess(retry, T0 + timedelta(days=6, minutes=3))
        self.assertFalse(quota.available(p, T0 + timedelta(days=5)))
        self.assertTrue(quota.available(p, parse_iso(p.next_retry_at)))

    def test_backoff_grows_to_cap(self):
        p, now, delays = ProviderState("codex"), T0, []
        for _ in range(8):
            retry = schedule_wait(p, ErrorInfo("QUOTA", "m"), "x", now, Config(), random.Random(0))
            delays.append((retry - now).total_seconds())
            now = retry
        self.assertGreaterEqual(delays[0], 1800)
        self.assertEqual(delays, sorted(delays))
        self.assertEqual(delays[-1], 21600)


class Policy(unittest.TestCase):
    def test_unsafe_commands_rejected(self):
        for argv in (["git", "push"], ["sudo", "make"], ["bash", "-c", "x"], ["sh", "-ec", "x"],
                     ["npm", "publish"], ["npm", "run", "deploy:prod"], ["/usr/bin/curl", "x"], [], "ls", [""],
                     ["env", "git", "status"], ["docker", "ps"]):
            with self.subTest(argv), self.assertRaises(PolicyError):
                check_command(Command("c", argv))
        for cwd in ("/etc", "../x"):
            with self.assertRaises(PolicyError):
                check_command(Command("c", ["make"], cwd=cwd))
        check_command(Command("c", ["cargo", "build", "--release"]))
        check_command(Command("c", ["npm", "run", "test"]))

    def test_config_fails_closed(self):
        for data in ({"allow_remote_push": True}, {"allow_deploy": True}, {"require_human_plan_approval": False},
                     {"typo": 1}, {"worker_timeout_seconds": "9"}, {"worker_timeout_seconds": 0},
                     {"allow_dependency_changes": 1}, {"sandbox_mode": "none"},
                     {"verification": [{"id": "a", "argv": ["x"], "network": True}]},
                     {"verification": [{"id": "a", "argv": ["x"]}, {"id": "a", "argv": ["y"]}]}):
            with self.subTest(data), self.assertRaises((ConfigError, PolicyError)):
                Config.from_dict(data)

    def test_example_config_loads_and_keeps_models_disabled(self):
        config = load_config(Path(__file__).parent.parent / "examples" / "config.toml")
        self.assertFalse(config.enable_real_adapters)
        self.assertTrue(config.verification)
        self.assertEqual(Config.from_dict(json.loads(json.dumps(config.to_dict()))), config)

    def test_globs(self):
        for path, pattern, expected in [("src/a/b.py", "src/**", True), ("src/a/b.py", "src/*.py", False),
                                        ("src/b.py", "src/*.py", True), ("a/b/t.py", "**/t.py", True),
                                        ("t.py", "**/t.py", True), ("src/a.py", "src", True),
                                        ("srcx/a.py", "src", False), ("x[1].py", "x[1].py", True)]:
            with self.subTest(path=path, pattern=pattern):
                self.assertIs(matches(path, pattern), expected)

    def test_protected_paths(self):
        config = Config()
        for path in ("CLAUDE.md", "sub/AGENTS.md", ".claude/settings.json", ".github/workflows/x.yml", ".env",
                     "a/.env.local", "package.json", "requirements-dev.txt", "../x", "k.pem"):
            with self.subTest(path):
                self.assertIsNotNone(path_violation(path, ["**"], config))
        self.assertIsNone(path_violation("src/a.py", ["src/**"], config))
        self.assertIsNone(path_violation("package.json", ["**"], Config(allow_dependency_changes=True)))

    def test_api_keys_never_reach_agents(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x", "OPENAI_API_KEY": "x", "ANTHROPIC_BASE_URL": "x",
                                          "CLAUDE_CODE_USE_BEDROCK": "1", "CODEX_API_KEY": "x"}):
            self.assertFalse([k for k in agent_env() if "KEY" in k or "BASE_URL" in k or "BEDROCK" in k])


class Schemas(unittest.TestCase):
    def test_schemas_are_strict_and_supported(self):
        def walk(node):
            if node.get("type") == "object":
                self.assertIs(node["additionalProperties"], False)
                self.assertEqual(set(node["required"]), set(node["properties"]))
                for sub in node["properties"].values():
                    walk(sub)
            elif node.get("type") == "array":
                walk(node["items"])
        for name in ("plan", "review", "decision", "worker-result", "next-level", "audit", "acceptance"):
            walk(load_schema(name))

    def test_validation(self):
        validate(plan({"M": [task("T1")]}), load_schema("plan"))
        good = {"decision": "BLOCKED", "guidance": "g", "base_revision": 1, "decisions": []}
        validate(good, load_schema("decision"))
        for bad in ({}, {**good, "x": 1}, {**good, "decision": "MAYBE"}, {**good, "guidance": 3}, [], None):
            with self.subTest(bad), self.assertRaises(SchemaError):
                validate(bad, load_schema("decision"))
        with self.assertRaises(SchemaError):
            validate("x", {"type": "string", "maxLength": 1})


class PlanValidation(unittest.TestCase):
    def problems(self, p):
        git = mock.Mock()
        git.exists = lambda commit, path: path == "README.md"
        return "\n".join(plan_problems(p, Config(verification=[Command("check", ["x"])]), git, "c"))

    def test_good(self):
        self.assertEqual(self.problems(plan({"M1": [task("T1")], "M2": [task("T2", ["T1"])]})), "")

    def test_bad(self):
        cases = [
            (plan({"M": [task("T1", ["T2"]), task("T2", ["T1"])]}), "cycle"),
            (plan({"M1": [task("A"), task("B", ["C"])], "M2": [task("C", ["A"])]}), "milestones depend"),
            (plan({"M": [task("T1", verify=["rm"])]}), "unapproved verification"),
            (plan({"M": [task("T1", verify=[])]}), "no verification_ids"),
            (plan({"M": [task("T1", paths=["../x"])]}), "unsafe path"),
            (plan({"M": [task("T1", ["T9"])]}), "invalid dependency"),
            (plan({"M": [task("T1"), task("T1")]}), "not unique"),
            (plan({"M": [task("T1")]}, done=["ghost.py"]), "does not exist"),
            (plan({"M": [task("T1")]}, done=[]), "without evidence_paths"),
        ]
        redo = plan({"M": [task("T1")]})
        redo["roadmap_trace"][-1]["task_ids"] = ["T1"]
        cases.append((redo, "is DONE and must not have tasks"))
        untraced = plan({"M": [task("T1")]})
        untraced["roadmap_trace"].pop(0)
        cases.append((untraced, "not traced"))
        for p, expected in cases:
            with self.subTest(expected):
                self.assertIn(expected, self.problems(p))


class Process(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def run_py(self, code, **kw):
        return run_process(["python3", "-c", code], cwd=self.dir, env=dict(os.environ),
                           log_base=self.dir / "log", **{"timeout": 20, **kw})

    def test_output_stdin_and_redaction(self):
        secret = "sk-" + "a1B2" * 8
        r = self.run_py("import sys; print(sys.stdin.read()); sys.exit(3)", stdin_text=f"key {secret}")
        self.assertEqual((r.returncode, r.stdout.strip()), (3, f"key {secret}"))
        log = self.dir / "log.stdout.log"
        self.assertNotIn(secret, log.read_text())
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.dir.glob("*.raw")), [])

    def spawn_grandchild(self, **kw):
        code = ("import subprocess,sys,time; p=subprocess.Popen(['sleep','60']); "
                "open('pid','w').write(str(p.pid)); time.sleep(60)")
        return self.run_py(code, **kw)

    def assert_grandchild_dead(self):
        pid = int((self.dir / "pid").read_text())
        for _ in range(50):
            try:
                if Path(f"/proc/{pid}/stat").read_text().split(")")[1].split()[0] == "Z":
                    return
            except FileNotFoundError:
                return
            time.sleep(0.05)
        self.fail("grandchild survived")

    def test_timeout_kills_group(self):
        self.assertTrue(self.spawn_grandchild(timeout=1).timed_out)
        self.assert_grandchild_dead()

    def test_stop_kills_group(self):
        with self.assertRaises(Interrupted):
            self.spawn_grandchild(should_stop=lambda: (self.dir / "pid").exists()
                                  and (self.dir / "pid").read_text() != "")
        self.assert_grandchild_dead()

    def test_no_shell(self):
        with self.assertRaises(TypeError):
            run_process("echo hi", cwd=self.dir, env={}, timeout=1, log_base=self.dir / "l")

    def test_redact_patterns(self):
        for text in ("Authorization: Bearer abcdefghijklmnop", "API_KEY=supersecret1", '{"password": "hunter22"}',
                     "https://user:tok3nvalue@host/x", "ghp_" + "a" * 36):
            with self.subTest(text):
                self.assertIn("[REDACTED]", redact(text))
        self.assertEqual(redact("input_tokens: 512, all good"), "input_tokens: 512, all good")


class Persistence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = RunStore(Path(tmp.name) / "s", "run1")
        self.store.create()
        self.state = RunState("run1", "r", "w", "b", "c", "c", "p", "h", "t")

    def test_roundtrip_and_modes(self):
        self.store.save(self.state)
        self.assertEqual(self.store.load(), self.state)
        self.assertEqual(self.store.state_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.dir.stat().st_mode & 0o777, 0o700)

    def test_corrupt_state_refused(self):
        self.store.save(self.state)
        good = json.loads(self.store.state_file.read_text())
        for text in ("{", "[]", json.dumps({**good, "status": "WAT"}), json.dumps({**good, "version": 9}),
                     json.dumps({**good, "extra": 1})):
            self.store.state_file.write_text(text)
            with self.subTest(text[:20]), self.assertRaises(StateError):
                self.store.load()

    def test_single_lock(self):
        with self.store.lock():
            with self.assertRaises(LockError), self.store.lock():
                pass
        self.assertFalse(self.store.lock().held_elsewhere())

    def test_run_id_cannot_escape(self):
        with self.assertRaises(StateError):
            RunStore(Path("/tmp"), "../x")
