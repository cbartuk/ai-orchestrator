"""V3 groups 1 and 2: taking over conversations, ownership, streaming state and crash recovery."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from orchestrator import runner as runner_module
from orchestrator.adapters.base import AgentRequest, Isolation
from orchestrator.adapters.claude import ClaudeAdapter
from orchestrator.adapters.codex import CodexAdapter
from orchestrator.adapters.fake import FakeAdapter
from orchestrator.controller import missing_evidence, preflight, security_fingerprint
from orchestrator.errors import ApprovalError, ConfigError, LockError, StateError
from orchestrator.policy import Command, Config
from orchestrator.process import is_running, process_identity, run_process
from orchestrator.schema import load_schema
from orchestrator.shared import Shared
from orchestrator.state import RunStore, iso, utcnow
from tests.helpers import (CLAUDE_ID, CODEX_ID, TakeoverBase, decision, done, failure, git, plan, sequence,
                           task, task_id, verdict, write)
from tests.test_cli import ROOT, FakeCli

OTHER = "33333333-3333-4333-8333-333333333333"


class Continuity(TakeoverBase):
    def test_both_conversations_continue_until_release(self):
        (self.repo / "PLAN.md").write_text("- T0 finished earlier\n- T1 open\n")
        (self.repo / "NOTES.md").write_text("We decided: files live in src\n")
        status = self.take(documents=[("existing_plan", self.repo / "PLAN.md"),
                                      ("decision_record", self.repo / "NOTES.md")], goal="the goal", baseline="HEAD")
        self.assertEqual((self.codex.requests, self.claude.requests), ([], []))  # import never asks a model
        self.orch.approve(self.run_id, status["plan_hash"], "tester", sessions_closed=True)
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.assertEqual(self.ops(), ["reconcile", "implement:T1", "implement:T2", "review:milestone:M1", "audit",
                                      "acceptance", "next_level"])
        self.assertEqual(set(self.resumed(self.codex)), {(CODEX_ID, False)})
        self.assertEqual(set(self.resumed(self.claude)), {(CLAUDE_ID, False)})
        self.assertEqual({r.cwd for r in self.codex.requests + self.claude.requests}, {self.wt})
        first = self.codex.requests[0].prompt
        for text in ("T0 finished earlier", "files live in src", "the goal", str(self.wt), "off limits"):
            self.assertIn(text, first)
        sessions = self.state().sessions
        self.assertTrue(all(s.verified_at and s.generation == 1 for s in sessions.values()))
        # Finished roadmap entries stay finished: only the open tasks were ever given to the developer.
        self.assertEqual({r.op for r in self.claude.requests}, {"implement", "audit"})
        report = self.orch.report(self.run_id)
        for text in (CODEX_ID, "devralındı", "SAHTE MODEL", "ALREADY_COMPLETE", "RELEASE_READY"):
            self.assertIn(text, report)
        # Nothing of the original checkout changed.
        self.assertEqual(git(self.repo, "log", "--format=%s", "main"), "base")
        self.assertEqual(sorted(git(self.repo, "status", "--porcelain").split()), ["??", "??", "NOTES.md", "PLAN.md"])

    def test_next_level_run_inherits_the_conversations(self):
        self.go()
        old = self.run_id
        self.plan = plan({"M9": [task("X1")]})
        status = self.orch.plan_next(old)
        self.assertEqual(status["sessions"]["codex"]["id"], CODEX_ID)
        self.assertEqual(self.codex.requests[-1].resume_session, CODEX_ID)
        self.assertFalse(self.orch.status(old)["sessions"]["codex"]["owned"])
        self.assertEqual(self.orch.shared.owner("codex", CODEX_ID)["run_id"], status["run_id"])

    def test_restart_and_retries_keep_the_conversation(self):
        self.ready()
        self.worker = sequence(lambda r: failure("PROTOCOL"), lambda r: (write(r, "src/T1/a.txt"), done("T1"))[1],
                               lambda r: (write(r, "src/T2/a.txt"), done("T2"))[1])
        self.orch.run(self.run_id, max_tasks=1)
        self.orch = self.new_orchestrator()
        self.assertEqual(self.orch.run(self.run_id)["status"], "RELEASE_READY")
        self.assertEqual(set(self.resumed(self.claude)), {(CLAUDE_ID, False)})

    def test_lost_session_never_becomes_a_fresh_one(self):
        self.ready()
        ok = self.worker
        self.worker = lambda r: failure("UNKNOWN", message=f"No conversation found with session ID: {CLAUDE_ID}")
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "HUMAN_REQUIRED")
        self.assertIn("rollover", status["next_action"])
        self.assertEqual(len(self.claude.requests), 1)
        self.assertEqual(self.state().sessions["claude"].active_id, CLAUDE_ID)
        # Approved handoff: a new conversation with the ledger, linked to the old one.
        self.worker = ok
        self.orch.rollover(self.run_id, "claude", "handoff", "oturum kayıp", "tester")
        self.assertEqual(self.orch.run(self.run_id)["status"], "RELEASE_READY")
        second, third = self.claude.requests[1:3]
        self.assertIsNone(second.resume_session)
        self.assertIn("<ledger>", second.prompt)
        self.assertNotIn("<ledger>", third.prompt)
        session = self.state().sessions["claude"]
        self.assertEqual((third.resume_session, session.generation), (session.active_id, 2))
        self.assertEqual((session.history[-1]["previous"], session.history[-1]["by"]), (CLAUDE_ID, "tester"))
        self.assertIn("oturum kayıp", self.orch.report(self.run_id))

    def test_approved_fork(self):
        self.ready()
        self.orch.rollover(self.run_id, "codex", "fork", "güvenli kopya", "tester")
        self.assertEqual(self.orch.run(self.run_id)["status"], "RELEASE_READY")
        self.assertEqual(self.resumed(self.codex)[0], (CODEX_ID, True))
        new = self.state().sessions["codex"].active_id
        self.assertNotEqual(new, CODEX_ID)
        self.assertEqual(set(self.resumed(self.codex)[1:]), {(new, False)})
        for sid in (CODEX_ID, new):  # both stay reserved for this run
            self.assertEqual(self.orch.shared.owner("codex", sid)["run_id"], self.run_id)

    def announce(self, sid=None, cwd=None):
        """A provider that answers from another conversation or directory than it was told to."""
        class Odd(FakeAdapter):
            def run(self, request, should_stop):
                request.on_session(sid or request.resume_session, cwd or str(request.cwd))
                raise AssertionError("the call must be aborted as soon as the mismatch is known")
        self.codex = Odd("codex", None)
        self.ready()
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "HUMAN_REQUIRED")
        self.assertEqual(self.state().sessions["codex"].active_id, CODEX_ID)
        self.assertFalse(status["sessions"]["codex"]["verified"])
        return status["stop_reason"]

    def test_unexpected_session_id_is_not_adopted(self):
        self.assertIn(OTHER, self.announce(sid=OTHER))
        self.assertEqual(self.state().sessions["codex"].history[-1]["id"], OTHER)

    def test_wrong_working_directory_stops_the_call(self):
        self.assertIn(str(self.repo), self.announce(cwd=str(self.repo)))

    def test_silent_provider_is_not_trusted(self):
        class Silent(FakeAdapter):
            def run(self, request, should_stop):
                request.on_session = None
                return super().run(request, should_stop)
        self.codex = Silent("codex", self.codex.handler)
        self.assertEqual(self.go()["status"], "HUMAN_REQUIRED")
        self.assertEqual(self.state().plan_revision, 0)

    def test_new_sessions_only_on_request(self):
        status = self.take(codex=None, claude=None)
        self.assertIn("YENİ oturum", self.orch.preview(self.run_id)["text"])
        self.orch.approve(self.run_id, status["plan_hash"], "tester")
        self.assertEqual(self.orch.run(self.run_id)["status"], "RELEASE_READY")
        for adapter in (self.codex, self.claude):
            created = self.state().sessions[adapter.name].active_id
            self.assertEqual(self.resumed(adapter)[0], (None, False))
            self.assertEqual(set(self.resumed(adapter)[1:]), {(created, False)})


class Import(TakeoverBase):
    def test_preview_shows_what_is_taken_over(self):
        (self.repo / "D.md").write_text("- Storage engine: TBD\n")
        self.config.out_of_scope = ["mobile app"]
        with self.assertRaises(StateError):  # uncommitted files are never included silently
            self.take()
        self.take(documents=[("decision_record", self.repo / "D.md")], baseline="HEAD")
        text = self.orch.preview(self.run_id)["text"]
        for part in (str(self.repo), str(self.wt), CODEX_ID, CLAUDE_ID, "Storage engine: TBD", "mobile app",
                     self.state().baseline_commit, "YETKİ ZARFI", "Yayın kapıları"):
            self.assertIn(part, text)

    def test_refused_imports(self):
        def rejected(error, change=lambda: None, **kw):
            change()
            with self.assertRaises(error):
                self.take(**kw)
        rejected(ConfigError, codex="latest")
        rejected(ConfigError, claude="last")
        with self.assertRaises(ConfigError):  # both providers must be decided explicitly
            self.orch.import_project(self.repo, self.repo / "ROADMAP.md", self.config, sessions={"codex": (CODEX_ID, None)})
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        for name in ("codex", "claude"):  # sessions of another project
            sid = OTHER if name == "codex" else OTHER.replace("3", "4")
            self.session_files(elsewhere, **{name: sid})
            rejected(ConfigError, **{name: sid})
        with self.assertRaises(ConfigError):  # not a directory of this repository
            self.orch.import_project(self.repo, self.repo / "ROADMAP.md", self.config, sessions={
                "codex": (CODEX_ID, elsewhere), "claude": (CLAUDE_ID, None)})
        kept, self.config.gate = self.config.gate, self.config.gate[1:]
        rejected(ConfigError)
        self.config.gate = kept
        git(self.repo, "remote", "add", "origin", "https://user:token123456@example.com/x.git")
        rejected(ConfigError)
        self.assertEqual(self.orch.list_runs(), [])

    def test_discovery_is_read_only_and_tolerant(self):
        sessions = self.tmp / "home/.codex/sessions/2026/01/01"
        (sessions / f"rollout-2026-01-01T00-00-00-{OTHER}.jsonl").write_text("new format\n")
        (sessions / "rollout-broken.jsonl").write_bytes(b"\xff\xfe")
        found = self.orch.sessions(self.repo)
        self.assertEqual({(s["provider"], s["id"]) for s in found}, {("codex", CODEX_ID), ("claude", CLAUDE_ID)})
        self.ready()
        self.assertEqual({s["owned_by"] for s in self.orch.sessions(self.repo)}, {self.run_id})

    def test_every_roadmap_entry_must_be_traced(self):
        full = self.plan
        partial = {**full, "roadmap_trace": full["roadmap_trace"][:-1]}
        self.planner = sequence(lambda r: partial, lambda r: full)
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertIn("'more'", self.codex.requests[1].prompt)
        self.planner = lambda r: partial
        self.orch.release(self.run_id)
        self.assertEqual(self.go()["status"], "HUMAN_REQUIRED")
        self.assertEqual(self.claude.requests[-1].op, "audit")  # no development without a valid plan

    def test_scope_conflict_is_asked_not_guessed(self):
        settled = self.plan
        self.planner = lambda r: {**settled, "scope_conflicts": ["roadmap wants X, decision forbids X"]}
        status = self.go()
        self.assertEqual((status["status"], self.claude.requests), ("HUMAN_REQUIRED", []))
        self.assertIn("X", status["questions"][0])
        with self.assertRaises(StateError):
            self.orch.answer(self.run_id, "  ", "tester")
        self.orch.answer(self.run_id, "X is out", "tester")
        self.planner = lambda r: settled
        self.assertEqual(self.orch.run(self.run_id)["status"], "RELEASE_READY")
        self.assertIn("X is out", self.codex.requests[1].prompt)

    def test_unsupported_resume_is_detected_before_anything_happens(self):
        cli = FakeCli("setUp")
        cli.setUp()
        self.addCleanup(cli.doCleanups)
        self.assertIn("codex", preflight(cli.real, resume=True))
        script = cli.bin / "claude"
        script.write_text(script.read_text().replace(" --fork-session", ""))
        preflight(cli.real)
        with self.assertRaises(ConfigError):
            preflight(cli.real, resume=True)


class Arguments(unittest.TestCase):
    """The order was verified against the installed CLIs; see `verify-isolation`."""

    def request(self, **kw):
        return AgentRequest("review", "p", Path("/wt"), "review", 1, Path("l"), isolation=Isolation(Path("/g")), **kw)

    def test_codex(self):
        adapter = CodexAdapter(Config(codex_bin="python3"))
        argv = adapter.argv(self.request(resume_session=CODEX_ID))
        self.assertEqual(argv[-3:], ["resume", CODEX_ID, "-"])
        self.assertLess(argv.index("--cd"), argv.index("resume"))
        self.assertNotIn("--no-subagents", argv)  # refused by the CLI in combination with resume
        self.assertNotIn("--sandbox", argv)       # would silently disable the permission profile
        self.assertTrue(any("permissions.orchestrator" in a and '"/wt" = "read"' in a for a in argv))
        self.assertNotIn("write", " ".join(argv).replace("overwrite", ""))
        self.assertEqual(adapter.argv(self.request(resume_session=CODEX_ID, fork=True))[-3:], ["fork", CODEX_ID, "-"])
        self.assertIn("--no-subagents", adapter.argv(self.request()))

    def test_claude(self):
        adapter = ClaudeAdapter(Config())
        argv = adapter.argv(self.request(resume_session=CLAUDE_ID))
        self.assertEqual(argv[argv.index("--resume") + 1], CLAUDE_ID)
        self.assertNotIn("--fork-session", argv)
        self.assertNotIn("--continue", argv)
        self.assertIn("--fork-session", adapter.argv(self.request(resume_session=CLAUDE_ID, fork=True)))
        reading = next(a for a in adapter.argv(self.request(read_only=True)) if a.startswith("--tools="))
        self.assertEqual(reading, "--tools=Read,Glob,Grep")


class Ownership(TakeoverBase):
    def test_handover_must_be_confirmed(self):
        status = self.take()
        with self.assertRaises(ApprovalError):
            self.orch.approve(self.run_id, status["plan_hash"], "tester")
        self.assertIsNone(self.orch.shared.owner("codex", CODEX_ID))

    def test_one_owner_at_a_time(self):
        first = self.take()
        one, second = self.run_id, self.take()
        self.orch.approve(self.run_id, second["plan_hash"], "tester", sessions_closed=True)
        with self.assertRaises(LockError):
            self.orch.approve(one, first["plan_hash"], "tester", sessions_closed=True)
        with self.assertRaises(LockError):
            self.take()
        self.orch.release(second["run_id"])
        self.orch.approve(one, first["plan_hash"], "tester", sessions_closed=True)
        with self.assertRaises(LockError):
            self.orch.reclaim(second["run_id"], "tester", sessions_closed=True)

    def test_partial_claim_is_rolled_back(self):
        status = self.take()
        self.orch.shared.claim("claude", CLAUDE_ID, "someone-else", "x")
        self.orch.shared.release("claude", CLAUDE_ID, "not-the-owner")
        with self.assertRaises(LockError):
            self.orch.approve(self.run_id, status["plan_hash"], "tester", sessions_closed=True)
        self.assertIsNone(self.orch.shared.owner("codex", CODEX_ID))
        self.assertEqual(self.orch.shared.owner("claude", CLAUDE_ID)["run_id"], "someone-else")

    def test_release_and_reclaim(self):
        self.ready()
        self.orch.run(self.run_id, max_tasks=1)
        calls = len(self.ops())
        self.orch.release(self.run_id)
        status = self.orch.run(self.run_id)
        self.assertEqual((status["status"], len(self.ops())), ("HUMAN_REQUIRED", calls))
        self.assertIn("reclaim", status["next_action"])
        with self.assertRaises(ApprovalError):
            self.orch.reclaim(self.run_id, "tester")
        self.assertFalse(self.orch.reclaim(self.run_id, "tester", True)["sessions"]["claude"]["verified"])
        self.assertEqual(self.orch.run(self.run_id)["status"], "RELEASE_READY")

    def test_other_account_is_refused(self):
        self.codex.account = "codex-a"
        self.ready()
        self.orch.run(self.run_id, max_tasks=1)
        self.codex.account = "codex-b"
        with self.assertRaises(StateError):
            self.orch.run(self.run_id)

    def test_mock_run_cannot_continue_with_real_models(self):
        from orchestrator.controller import Orchestrator
        self.ready()
        with self.assertRaises(StateError):
            Orchestrator(self.tmp / "state").run(self.run_id)


class Gating(TakeoverBase):
    def test_unattended_needs_evidence_for_these_versions(self):
        real = Config(codex_bin="python3", claude_bin="python3")
        versions, shared = {"codex": "c 1", "claude": "k 1"}, Shared(self.tmp / "state")
        self.take()
        state = self.state()

        def missing(supervised, config=real):
            return missing_evidence(config, versions, shared, state, supervised)
        self.assertEqual(len(missing(True)), 2)
        self.assertEqual(len(missing(False)), 6)
        for name in versions:
            shared.add_receipt("isolation", name, security_fingerprint(real), {"version": versions[name]})
        self.assertEqual(missing(True), [])
        for name in versions:
            shared.add_receipt("smoke", name, security_fingerprint(real), {"version": versions[name]})
        self.assertEqual(len(missing(False)), 2)  # the imported conversations have never really been resumed
        for session in state.sessions.values():
            session.verified_at = iso(utcnow())
        self.assertEqual(missing(False), [])
        versions["codex"] = "c 2"  # an update invalidates the evidence
        self.assertEqual(len(missing(False)), 2)
        self.assertEqual(missing(True, replace(real, agent_isolation="none", allow_unsandboxed=True)), [])


class Fingerprint(unittest.TestCase):
    """Evidence is only valid for the security configuration it was collected with."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="orch-test-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        for name in ("one", "two"):
            (self.tmp / name).mkdir()
        self.config = Config(codex_bin="python3", claude_bin="python3", readonly_paths=[str(self.tmp / "one")],
                             verification=[Command("t", ["true"])], profile=[Command("p", ["ls", "{f}"], params={"f": "path"})])
        self.value = security_fingerprint(self.config)

    def test_every_security_setting_counts(self):
        two = str(self.tmp / "two")
        for change in (dict(agent_isolation="none"), dict(sandbox_mode="none"), dict(allow_unsandboxed=True),
                       dict(readonly_paths=[]), dict(readonly_paths=[two]), dict(agent_readonly_paths=[two]),
                       dict(env_passthrough=["X"]), dict(protected_paths=["a"]), dict(allowed_paths=["src/**"]),
                       dict(allowed_generated=[]), dict(allow_dependency_changes=True), dict(allow_unlocked_install=True),
                       dict(allowed_registries=["https://r"]), dict(worktree_root=two), dict(command_memory_mb=1),
                       dict(codex_ignore_user_config=False), dict(claude_bin="git"), dict(codex_bin="git"),
                       dict(verification=[Command("t", ["false"])]), dict(setup=[Command("s", ["true"], network=True)]),
                       dict(profile=[]), dict(profile=[Command("p", ["ls", "{f}"], params={"f": "name"})]),
                       dict(profile=[Command("p", ["ls", "{f}"], params={"f": "path"}, writes=["src/**"])])):
            with self.subTest(change):
                self.assertNotEqual(security_fingerprint(replace(self.config, **change)), self.value)

    def test_unrelated_settings_and_order_do_not(self):
        both = [str(self.tmp / "one"), str(self.tmp / "two")]
        self.assertEqual(security_fingerprint(replace(
            self.config, worker_timeout_seconds=5, product_acceptance=["x"], propose_next_level=False, codex_model="m",
            verification=[Command("t", ["true"], 5, description="d", always=True)])), self.value)
        self.assertEqual(security_fingerprint(replace(self.config, readonly_paths=both)),
                         security_fingerprint(replace(self.config, readonly_paths=both[::-1])))

    def test_effective_targets_and_flags_count(self):
        link = self.tmp / "link"
        link.symlink_to(self.tmp / "one")
        config = replace(self.config, readonly_paths=[str(link)])
        before = security_fingerprint(config)
        link.unlink()
        link.symlink_to(self.tmp / "two")
        self.assertNotEqual(security_fingerprint(config), before)
        with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(self.tmp / "two")):
            self.assertNotEqual(security_fingerprint(self.config), self.value)
        with mock.patch("orchestrator.adapters.claude.DENIED_TOOLS", ["WebFetch"]):
            self.assertNotEqual(security_fingerprint(self.config), self.value)
        self.assertEqual(security_fingerprint(self.config), self.value)

    def test_changed_configuration_invalidates_both_receipts(self):
        versions, shared = {"codex": "c 1", "claude": "k 1"}, Shared(self.tmp / "state")
        for name, version in versions.items():
            for kind in ("isolation", "smoke"):
                shared.add_receipt(kind, name, self.value, {"version": version})
        self.assertEqual(missing_evidence(self.config, versions, shared, None, False), [])
        changed = replace(self.config, agent_readonly_paths=[str(self.tmp / "two")])
        self.assertEqual(len(missing_evidence(changed, versions, shared, None, False)), 4)
        self.assertEqual(missing_evidence(self.config, versions, shared, None, False), [])  # undone: valid again
        for path in shared.dir.glob("receipt-*"):  # and a copied or older record without the value does not count
            path.write_text(json.dumps({"version": "c 1"}))
        self.assertEqual(len(missing_evidence(self.config, versions, shared, None, False)), 4)


class Crash(BaseException):
    """Not even `except Exception` sees it, like SIGKILL."""


class CrashAnywhere(TakeoverBase):
    """The controller dies instead of performing its n-th state save, for every n of a complete run."""
    PARTS = 8

    def setUp(self):
        super().setUp()
        self.fresh = 0
        self.config.verification[0].argv = ["true"]
        self.reviewer = self.review_once
        extra = decision("D1", "ADD_TASK", [task("T3")])
        extra["tasks"][0]["milestone_id"] = "M2"
        self.extra = extra

    def review_once(self, request):
        """Rejects the first milestone review, adds a task with the second one."""
        history = self.state().reviews["milestone:M1"].history
        if "milestone-M2" in request.log_base.name:
            return verdict()
        if not history:
            return verdict("CHANGES_REQUIRED", ("T2", "major"))
        return {**verdict(), "decisions": [self.extra]}

    def play(self, crash_at=None):
        """One complete life of a run; returns the number of saves."""
        for provider, sid in (("codex", CODEX_ID), ("claude", CLAUDE_ID)):
            if owner := self.orch.shared.owner(provider, sid):  # left by a failed iteration
                self.orch.shared.release(provider, sid, owner["run_id"])
        count, original = 0, RunStore.save

        def save(store, state):
            nonlocal count
            count += 1
            if crash_at is not None and count >= crash_at:
                raise Crash
            original(store, state)
        self.codex.requests.clear()
        self.claude.requests.clear()
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt", f"good {len(self.claude.requests)}\n"),
                                 done(task_id(r)))[1]
        self.ready()
        with mock.patch.object(RunStore, "save", save):
            try:
                self.orch.run(self.run_id)
            except Crash:
                pass
        return count

    def check(self, part):
        saves = self.play()
        complete = self.ops()
        self.orch.release(self.run_id)
        self.assertGreater(saves, 30)
        for n in range(1 + part, saves + 1, self.PARTS):
            with self.subTest(crash_instead_of_save=n):
                self.play(n)
                self.orch = self.new_orchestrator()
                status = self.orch.run(self.run_id)
                self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
                state = self.state()
                # Every answer was applied once: no lost and no doubled decisions, revisions or commits.
                self.assertEqual((state.plan_revision, list(state.decisions)), (2, ["D1"]))
                subjects = git(self.wt, "log", "--format=%s", "main..HEAD").splitlines()
                self.assertEqual(sorted(s.split(":")[0] for s in subjects),
                                 ["fix(T2)", "task(T1)", "task(T2)", "task(T3)"])
                # At most the one call that was running is repeated, always in the same conversation.
                self.assertLessEqual(len(self.ops()), len(complete) + 1)
                self.assertEqual(set(self.resumed(self.claude)), {(CLAUDE_ID, False)})
                self.assertEqual(set(self.resumed(self.codex)), {(CODEX_ID, False)})
                self.assertEqual(git(self.wt, "status", "--porcelain"), "")
                self.assertIsNone(state.unapplied)
                self.assertEqual(list(self.store.results.iterdir()), [])
                self.orch.release(self.run_id)

    def test_part_1(self):
        self.check(0)


class CrashAnywhere2(CrashAnywhere):
    def test_part_1(self):
        self.check(1)


class CrashAnywhere3(CrashAnywhere):
    def test_part_1(self):
        self.check(2)


class CrashAnywhere4(CrashAnywhere):
    def test_part_1(self):
        self.check(3)


class CrashAnywhere5(CrashAnywhere):
    def test_part_1(self):
        self.check(4)


class CrashAnywhere6(CrashAnywhere):
    def test_part_1(self):
        self.check(5)


class CrashAnywhere7(CrashAnywhere):
    def test_part_1(self):
        self.check(6)


class CrashAnywhere8(CrashAnywhere):
    def test_part_1(self):
        self.check(7)


class Processes(FakeCli):
    def start(self):
        self.ready()
        code = ("import sys; from pathlib import Path; from orchestrator.controller import Orchestrator; "
                "Orchestrator(Path(sys.argv[1])).run(sys.argv[2])")
        return subprocess.Popen([sys.executable, "-c", code, str(self.tmp / "state"), self.run_id], cwd=ROOT,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def ready(self):
        from orchestrator.controller import Orchestrator
        self.config = self.real
        self.orch = Orchestrator(self.tmp / "state")
        status = self.make_plan(overage_confirmed_by="tester")
        self.orch.approve(self.run_id, status["plan_hash"], "tester")

    def wait_for(self, condition):
        deadline = time.time() + 30
        while not condition():
            self.assertLess(time.time(), deadline, "timed out")
            time.sleep(0.05)

    def test_session_is_known_before_the_call_ends_and_children_die_with_the_controller(self):
        self.override("claude", hang=True)
        controller = self.start()
        marker = self.bin / "hanging"
        self.wait_for(lambda: marker.exists() and marker.read_text())
        self.wait_for(lambda: self.state().inflight["session_id"])
        flight = self.state().inflight
        self.assertEqual((flight["session_id"], flight["task_id"], flight["op"]), ("se-1", "T1", "implement"))
        self.assertTrue(is_running(flight["proc"]))
        worker = process_identity(int(marker.read_text()))
        controller.send_signal(signal.SIGKILL)
        controller.wait()
        self.wait_for(lambda: not is_running(worker) and not is_running(flight["proc"]))
        (self.bin / "claude.override").unlink()
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "ROADMAP_COMPLETE", status["stop_reason"])
        second = self.calls("claude")[1]["argv"]
        self.assertEqual(second[second.index("--resume") + 1], "se-1")

    def test_answer_that_arrived_before_the_crash_is_used(self):
        self.ready()
        with mock.patch.object(runner_module.Runner, "_write_journal", side_effect=KeyboardInterrupt), \
                mock.patch.object(runner_module.Runner, "_guard", lambda s, body: body()), \
                self.assertRaises(KeyboardInterrupt):
            self.orch.run(self.run_id)
        # Restore what a killed controller leaves: raw output of a finished call that is still marked in flight.
        state = self.state()
        log = sorted(self.store.logs.glob("*implement-T1.stdout.log"))[-1]
        log.rename(log.with_name(log.name.replace(".stdout.log", ".stdout.raw")))
        state.inflight = {"action": "A000099", "op": "implement", "name": "implement:T1", "task_id": "T1",
                          "provider": "claude", "schema": "worker-result", "session_id": "se-1", "attempt": 1,
                          "log": log.name.removesuffix(".stdout.log"), "head": state.head, "revision": 1}
        self.store.save(state)
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "ROADMAP_COMPLETE", status["stop_reason"])
        self.assertEqual(len(self.calls("claude")), 2)  # T1 once, T2 once
        self.assertIn("result_recovered", [e["event"] for e in self.store.events()])

    def test_orphan_blocks_resume_until_resolved(self):
        self.ready()
        orphan = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(lambda: orphan.poll() is None and orphan.kill())
        identity = process_identity(orphan.pid)
        flight = {"action": "A000001", "op": "implement", "name": "implement:T1", "task_id": "T1", "provider": "claude",
                  "schema": "worker-result", "log": "0099-x", "session_id": None, "proc": identity}
        self.edit_state(lambda s: (setattr(s, "inflight", flight), setattr(s, "tasks", {})))
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "HUMAN_REQUIRED")
        self.assertIn("--terminate-orphan", status["next_action"])
        self.assertIsNone(orphan.poll())  # never killed without being asked
        # A process that merely got the same PID is not ours: neither a reason to wait nor to kill it.
        flight["proc"] = {**identity, "start": identity["start"] - 1}
        self.edit_state(lambda s: setattr(s, "inflight", flight))
        self.assertEqual(self.orch.run(self.run_id, terminate_orphan=True, max_tasks=1)["status"], "PAUSED")
        self.assertIsNone(orphan.poll())
        flight["proc"] = identity
        self.edit_state(lambda s: setattr(s, "inflight", {**flight, "name": "x", "op": "review"}))
        self.assertEqual(self.orch.run(self.run_id, terminate_orphan=True)["status"], "ROADMAP_COMPLETE")
        self.assertIsNotNone(orphan.wait(5))

    def test_malformed_and_partial_stream(self):
        seen = []
        script = ("import sys,time; w=sys.stdout.write; w('{\"type\": \"thread.sta'); sys.stdout.flush(); time.sleep(.2); "
                  "w('rted\", \"thread_id\": \"th\"}\\nnot json\\n{broken\\n'); sys.exit(3)")
        result = run_process([sys.executable, "-c", script], cwd=self.tmp, env=dict(os.environ), timeout=20,
                             log_base=self.tmp / "s", on_line=seen.append)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(json.loads(seen[0])["thread_id"], "th")

    def test_real_runs_need_overage_confirmation(self):
        from orchestrator.controller import Orchestrator
        self.config = self.real
        self.orch = Orchestrator(self.tmp / "state")
        with self.assertRaises(ApprovalError):
            self.make_plan()
        self.assertFalse((self.bin / "codex.calls").exists())


class SchemaCopies(unittest.TestCase):
    def test_decisions_look_the_same_everywhere(self):
        shapes = [load_schema(n)["properties"]["decisions"] for n in ("review", "decision", "acceptance")]
        self.assertEqual(shapes[0], shapes[1])
        self.assertEqual(shapes[1], shapes[2])
