import json
from datetime import timedelta
from unittest import mock

from orchestrator.adapters.base import AgentResult
from orchestrator.errors import ApprovalError, ConfigError, Interrupted, LockError, StateError
from orchestrator.policy import Command
from tests.helpers import (T0, Base, done, failure, git, hours, plan, sequence, task, task_id, verdict, write)


class HappyPath(Base):
    def test_two_tasks_complete(self):
        status = self.go()
        self.assertEqual(status["status"], "ROADMAP_COMPLETE", status["stop_reason"])
        self.assertEqual(status["tasks"], {"T1": "REVIEWED", "T2": "REVIEWED"})
        self.assertEqual(self.ops(), ["plan", "implement:T1", "implement:T2", "review:milestone:M1", "next_level"])
        self.assertEqual(git(self.wt, "status", "--porcelain"), "")
        self.assertEqual(len(git(self.wt, "log", "--format=%s", "main..HEAD").splitlines()), 2)
        report = self.orch.report(self.run_id)
        for text in ("Sabah Raporu", "Tamamlandı", "src/T1/a.txt", "bildirilmedi", "NEXT_LEVEL"):
            self.assertIn(text, report)
        # The operator's branch and checkout are untouched and nothing was pushed or merged.
        self.assertEqual(git(self.repo, "log", "--format=%s", "main"), "base")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_next_level_starts_new_cycle_that_needs_approval(self):
        self.go()
        first = self.state()
        self.plan = plan({"M9": [task("X1")]}, done=["src/T1/a.txt"])  # evidence from the finished run
        status = self.orch.plan_next(self.run_id)
        self.assertEqual(status["status"], "WAIT_FOR_HUMAN_APPROVAL", status["stop_reason"])
        self.assertEqual(status["baseline"], first.head)
        self.assertIn("next", self.codex.requests[-1].prompt)
        with self.assertRaises(ApprovalError):
            self.orch.run(status["run_id"])

    def test_everything_already_done(self):
        self.plan = plan({})
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.claude.requests, [])

    def test_rerun_after_complete_is_a_noop(self):
        self.go()
        calls = len(self.ops())
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")
        self.assertEqual(len(self.ops()), calls)

    def test_pilot_limit_then_resume(self):
        self.assertEqual(self.go(max_tasks=1)["tasks"], {"T1": "VERIFIED", "T2": "PENDING"})
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.ops().count("implement:T1"), 1)


class Approval(Base):
    def test_gates(self):
        status = self.make_plan()
        with self.assertRaises(ApprovalError):
            self.orch.run(self.run_id)
        with self.assertRaises(ApprovalError):
            self.orch.start(self.run_id)
        for bad in ("", "0" * 64, status["plan_hash"][:5]):
            with self.assertRaises(ApprovalError):
                self.orch.approve(self.run_id, bad, "x")
        self.assertEqual(self.claude.requests, [])

    def tamper(self):
        data = json.loads(self.store.plan_file.read_text())
        data["config"]["verification"][0]["argv"] = ["true"]
        self.store.plan_file.chmod(0o600)
        self.store.plan_file.write_text(json.dumps(data))

    def test_plan_changed_before_approval(self):
        status = self.make_plan()
        self.tamper()
        with self.assertRaises(ApprovalError):
            self.orch.approve(self.run_id, status["plan_hash"], "x")

    def test_plan_changed_after_approval(self):
        self.ready()
        self.tamper()
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "HUMAN_REQUIRED")
        self.assertIn("değişmiş", status["stop_reason"])
        self.assertEqual(self.claude.requests, [])

    def test_plan_changed_during_run(self):
        def worker(r):
            self.tamper()
            write(r, "src/T1/a.txt")
            return done("T1")
        self.worker = worker
        self.assertEqual(self.go()["status"], "HUMAN_REQUIRED")
        self.assertEqual(len(self.claude.requests), 1)


class Planning(Base):
    def test_dirty_repo_refused_unless_explicit_baseline(self):
        (self.repo / "wip.txt").write_text("mine")
        with self.assertRaises(StateError):
            self.make_plan()
        self.make_plan(baseline="HEAD")
        self.assertFalse((self.wt / "wip.txt").exists())
        self.assertEqual((self.repo / "wip.txt").read_text(), "mine")

    def test_invalid_plan_gets_one_correction(self):
        bad = plan({"M": [task("T1", verify=["evil"])]})
        self.planner = sequence(bad, self.plan)
        self.assertEqual(self.make_plan()["status"], "WAIT_FOR_HUMAN_APPROVAL")
        self.assertIn("evil", self.codex.requests[1].prompt)

    def test_repeatedly_invalid_plan_stops(self):
        self.planner = lambda r: {"nonsense": True}
        self.assertEqual(self.make_plan()["status"], "HUMAN_REQUIRED")
        self.assertEqual(len(self.codex.requests), 2)

    def test_quota_during_planning_waits_and_continues(self):
        self.planner = sequence(failure("QUOTA", hours(3)), lambda r: self.plan)
        self.assertEqual(self.make_plan()["status"], "WAIT_FOR_HUMAN_APPROVAL")
        self.assertEqual(len(self.clock.sleeps), 1)
        self.assertGreaterEqual(self.clock.time, hours(3))

    def test_verification_required(self):
        self.config.verification = []
        with self.assertRaises(ConfigError):
            self.make_plan()

    def test_real_adapters_disabled_by_default(self):
        from orchestrator.controller import Orchestrator
        with self.assertRaises(ConfigError):
            Orchestrator(self.tmp / "s2").create_plan(self.repo, self.repo / "ROADMAP.md", self.config)

    def test_failing_setup_stops(self):
        self.config.setup = [Command("prep", ["python3", "-c", "raise SystemExit(4)"])]
        status = self.make_plan()
        self.assertEqual(status["status"], "HUMAN_REQUIRED")
        self.assertEqual(self.codex.requests, [])


class WorkerFailures(Base):
    def setUp(self):
        super().setUp()
        self.plan = plan({"M1": [task("T1")]})

    def test_failed_check_is_fed_back(self):
        self.worker = sequence(lambda r: (write(r, "src/T1/a.txt", "bad\n"), done("T1"))[1],
                               lambda r: (write(r, "src/T1/a.txt"), done("T1"))[1])
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertIn("exit code 1", self.claude.requests[1].prompt)
        self.assertIn("uncommitted partial work", self.claude.requests[1].prompt)
        self.assertEqual(self.claude.requests[1].resume_session, "fake-1")

    def always_bad(self, r):
        write(r, f"src/{task_id(r)}/a.txt", "bad\n")
        return done(task_id(r))

    def test_attempts_are_bounded_and_work_is_archived(self):
        self.worker = self.always_bad
        status = self.go()
        self.assertEqual(status["status"], "BLOCKED")
        self.assertEqual(len(self.claude.requests), 3)
        ref = self.state().tasks["T1"].archived_ref
        self.assertEqual(git(self.repo, "show", f"{ref}:src/T1/a.txt"), "bad")
        self.assertEqual(git(self.wt, "status", "--porcelain"), "")
        self.assertIn(ref, self.orch.report(self.run_id))

    def test_guidance_gives_one_more_attempt(self):
        self.worker = sequence(self.always_bad, self.always_bad, self.always_bad,
                               lambda r: (write(r, "src/T1/a.txt"), done("T1"))[1])
        self.decider = lambda r: {"decision": "RETRY_WITH_GUIDANCE", "guidance": "use plan B"}
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertIn("use plan B", self.claude.requests[3].prompt)

    def test_guidance_is_given_once(self):
        self.worker = self.always_bad
        self.decider = lambda r: {"decision": "RETRY_WITH_GUIDANCE", "guidance": "x"}
        self.assertEqual(self.go()["status"], "BLOCKED")
        self.assertEqual(len(self.claude.requests), 4)
        self.assertEqual(self.ops().count("decision:T1"), 1)

    def test_retry_blocked(self):
        self.worker = self.always_bad
        self.go()
        self.worker = lambda r: (write(r, "src/T1/a.txt"), done("T1"))[1]
        self.assertEqual(self.orch.run(self.run_id, retry_blocked=True)["status"], "ROADMAP_COMPLETE")

    def test_independent_task_continues_after_blocker(self):
        self.plan = plan({"M1": [task("T1"), task("T2", ["T1"])], "M2": [task("T3")]})
        self.worker = lambda r: self.always_bad(r) if task_id(r) == "T1" else \
            (write(r, f"src/{task_id(r)}/a.txt"), done(task_id(r)))[1]
        status = self.go()
        self.assertEqual(status["tasks"], {"T1": "BLOCKED", "T2": "PENDING", "T3": "REVIEWED"})
        self.assertEqual(status["status"], "BLOCKED")

    def test_malformed_result_is_a_failed_attempt(self):
        self.worker = sequence({"oops": 1}, lambda r: (write(r, "src/T1/a.txt"), done("T1"))[1])
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.state().tasks["T1"].total_attempts, 2)

    def test_out_of_scope_changes_are_reverted(self):
        def sneaky(r):
            write(r, "src/T1/a.txt")
            write(r, "src/old.txt", "changed\n")
            write(r, "package.json", "{}")
            write(r, "ROADMAP.md", "all done\n")
            return done("T1")
        self.worker = sequence(sneaky, lambda r: done("T1"))
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual(git(self.wt, "diff", "--name-only", "main", "HEAD"), "src/T1/a.txt")
        self.assertIn("package.json", self.claude.requests[1].prompt)

    def test_deletions_are_scoped(self):
        self.plan = plan({"M1": [task("T1", paths=["src/**"])]})
        self.worker = sequence(done("T1", files_to_delete=["README.md"]), done("T1", files_to_delete=["src/old.txt"]))
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual(git(self.wt, "diff", "--name-status", "main", "HEAD"), "D\tsrc/old.txt")

    def test_symlink_out_of_worktree_refused(self):
        def link(r):
            (r.cwd / "src/T1").mkdir(parents=True, exist_ok=True)
            (r.cwd / "src/T1/l").symlink_to("/etc/passwd")
            return done("T1")
        self.worker = link
        self.assertEqual(self.go()["status"], "BLOCKED")
        self.assertEqual(self.state().tasks["T1"].commits, [])

    def test_no_change_claim_needs_confirmation(self):
        self.worker = lambda r: done("T1")
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual(len(self.claude.requests), 2)
        self.assertTrue(self.state().tasks["T1"].no_change)

    def test_denied_edit_fails_attempt_but_denied_read_does_not(self):
        def result(tool):
            def run(r):
                write(r, "src/T1/a.txt")
                return AgentResult(data=done("T1"), denials=[tool])
            return run
        self.worker = sequence(result("Edit"), result("Read"))
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual(len(self.claude.requests), 2)

    def test_turn_limit_continues_while_progressing(self):
        count = iter(range(100))

        def step(r):
            write(r, "src/T1/a.txt", f"good {next(count)}\n")
            return failure("TURN_LIMIT", session_id="s1")
        self.worker = sequence(*[step] * 6, lambda r: done("T1"))
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.state().tasks["T1"].total_attempts, 1)
        self.assertEqual(self.claude.requests[3].resume_session, "s1")

    def test_turn_limit_without_progress_is_bounded(self):
        self.worker = lambda r: failure("TURN_LIMIT")
        self.assertEqual(self.go()["status"], "BLOCKED")
        self.assertEqual(len(self.claude.requests), 3)

    def test_lost_session_falls_back_to_fresh_one(self):
        self.worker = sequence(self.always_bad, failure("UNKNOWN", message="No conversation found with session ID: x"),
                               lambda r: (write(r, "src/T1/a.txt"), done("T1"))[1])
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertIsNone(self.claude.requests[2].resume_session)

    def test_generated_files_are_not_committed(self):
        self.config.verification[0].argv = ["python3", "-c", "open('junk.txt','w').write('x'); "
                                            "open('README.md','w').write('x')"]
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual(git(self.wt, "diff", "--name-only", "main", "HEAD"), "src/T1/a.txt")

    def test_check_timeout_is_failure(self):
        self.config.verification.append(Command("slow", ["sleep", "30"], 1, always=True))
        self.config.max_worker_attempts_per_task = 1
        self.config.consult_codex_on_blocker = False
        self.assertEqual(self.go()["status"], "BLOCKED")
        self.assertEqual(self.state().tasks["T1"].checks[-1]["returncode"], 124)

    def test_agent_moving_head_stops_the_run(self):
        def commit(r):
            write(r, "src/T1/a.txt")
            git(r.cwd, "add", "-A")
            git(r.cwd, "commit", "-qm", "rogue")
            return done("T1")
        self.worker = commit
        self.assertEqual(self.go()["status"], "HUMAN_REQUIRED")
        self.assertEqual(self.orch.run(self.run_id)["status"], "HUMAN_REQUIRED")  # still inconsistent
        self.worker = lambda r: (write(r, "src/T1/b.txt"), done("T1"))[1]
        self.assertEqual(self.orch.run(self.run_id, accept_head=True)["status"], "ROADMAP_COMPLETE")
        self.assertEqual(len(self.state().operator_commits), 1)


class ProviderErrors(Base):
    def test_auth_and_unknown_stop_without_repeating(self):
        for kind in ("AUTH", "BILLING", "UNKNOWN", "CONFIG", "PERMISSION"):
            with self.subTest(kind):
                self.claude.requests.clear()
                self.worker = lambda r: failure(kind)
                status = self.go()
                self.assertEqual(status["status"], "HUMAN_REQUIRED")
                self.assertEqual(len(self.claude.requests), 1)
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt"), done(task_id(r)))[1]
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")

    def test_transient_is_bounded(self):
        self.worker = lambda r: failure("TRANSIENT")
        self.assertEqual(self.go()["status"], "HUMAN_REQUIRED")
        self.assertEqual(len(self.claude.requests), self.config.max_transient_retries + 1)
        self.assertTrue(all(s >= 60 for s in self.clock.sleeps))


class Quota(Base):
    def test_worker_quota_resumes_partial_work_after_reset(self):
        def cut_off(r):
            write(r, "src/T1/half.txt")
            return failure("QUOTA", hours(4), session_id="abc")
        self.worker = sequence(cut_off, lambda r: (write(r, f"src/{task_id(r)}/a.txt"), done(task_id(r)))[1])
        status = self.go()
        self.assertEqual(status["status"], "ROADMAP_COMPLETE")
        self.assertGreaterEqual(self.clock.time, hours(4))
        self.assertEqual(len(self.clock.sleeps), 1)
        self.assertEqual(self.claude.requests[1].resume_session, "abc")
        self.assertIn("partial work", self.claude.requests[1].prompt)
        self.assertIn("src/T1/half.txt", git(self.wt, "ls-files"))
        task_state = self.state().tasks["T1"]
        self.assertEqual(task_state.total_attempts, 1)  # quota never consumes an attempt
        self.assertEqual(self.state().providers["claude"].quota_hits, 1)
        self.assertEqual(status["waiting"], {})

    def test_wait_survives_restart(self):
        def crash(target):
            raise Interrupted("machine stopped")
        self.worker = sequence(
            failure("QUOTA", hours(4)), lambda r: (write(r, f"src/{task_id(r)}/a.txt"), done(task_id(r)))[1])
        self.clock.on_sleep = crash
        status = self.go()
        self.assertEqual(status["status"], "PAUSED")
        self.assertEqual(status["waiting"]["claude"]["reset_at"], hours(4).isoformat(timespec="seconds"))
        self.clock.on_sleep = None
        self.clock.time = hours(1)
        self.orch = self.new_orchestrator()
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")
        self.assertGreaterEqual(self.clock.time, hours(4))
        self.assertEqual(self.ops().count("implement:T1"), 2)

    def test_weekly_exhaustion_without_reset_has_no_tight_loop(self):
        week = T0 + timedelta(days=7)
        self.reviewer = lambda r: failure("QUOTA") if self.clock.time < week else verdict()
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertLess(self.ops().count("review:milestone:M1"), 35)
        self.assertGreaterEqual(min(self.clock.sleeps), 1800)

    def test_claude_continues_only_independent_work_while_review_waits(self):
        self.plan = plan({"M1": [task("T1")], "M2": [task("T2", ["T1"])], "M3": [task("T3")]})
        self.reviewer = sequence(failure("QUOTA", hours(5)), verdict())
        snapshots = []
        self.clock.on_sleep = lambda target: snapshots.append(
            ({t.id: t.status for t in self.state().tasks.values()}, self.state().status,
             {r.id: (r.status, r.base, r.head) for r in self.state().reviews.values()}))
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        tasks, status, reviews = snapshots[0]
        self.assertEqual(tasks, {"T1": "VERIFIED", "T2": "PENDING", "T3": "VERIFIED"})
        self.assertEqual(status, "WAITING_FOR_QUOTA")
        self.assertEqual({s for s, _, _ in reviews.values()}, {"REVIEW_PENDING"})
        ops = self.ops()
        self.assertGreater(ops.index("implement:T2"), len(ops) - 1 - ops[::-1].index("review:milestone:M1"))
        final = self.state().reviews
        for rid, (_, base, head) in reviews.items():  # pending ranges are immutable
            self.assertEqual((final[rid].base, final[rid].head), (base, head))
        self.assertNotEqual(reviews["milestone:M1"][1:], reviews["milestone:M3"][1:])

    def test_codex_reviews_while_claude_waits(self):
        self.plan = plan({"M1": [task("T1")], "M2": [task("T2")]})
        self.worker = lambda r: failure("QUOTA", hours(6)) if task_id(r) == "T2" and self.clock.time < hours(6) \
            else (write(r, f"src/{task_id(r)}/a.txt"), done(task_id(r)))[1]
        self.reviewer = sequence(failure("QUOTA", hours(2)), verdict())
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.ops()[1:6], ["implement:T1", "review:milestone:M1", "implement:T2",
                                           "review:milestone:M1", "implement:T2"])

    def test_paid_extra_usage_is_not_consumed(self):
        def worker(r):
            write(r, f"src/{task_id(r)}/a.txt")
            extra = self.clock.time < hours(2)
            return AgentResult(data=done(task_id(r)), extra_usage=extra, extra_usage_until=hours(2))
        self.worker = worker
        self.config.on_overage = "wait"
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertGreaterEqual(self.clock.time, hours(2))
        self.assertEqual(self.ops().count("implement:T1"), 1)


class Reviews(Base):
    def test_repair_then_rereview(self):
        self.reviewer = sequence(verdict("CHANGES_REQUIRED", ("T1", "major")), verdict())
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt", f"good {len(self.claude.requests)}\n"),
                                 done(task_id(r)))[1]
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.ops().count("implement:T1"), 2)
        self.assertEqual(self.ops().count("implement:T2"), 1)
        self.assertIn("fix it", self.claude.requests[2].prompt)
        self.assertIn("previous_findings", self.codex.requests[2].prompt)
        self.assertEqual(len(self.state().reviews["milestone:M1"].commits), 3)

    def test_repair_rounds_bounded(self):
        self.reviewer = lambda r: verdict("CHANGES_REQUIRED", ("T1", "major"))
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt", f"good {len(self.claude.requests)}\n"),
                                 done(task_id(r)))[1]
        status = self.go()
        self.assertEqual(status["status"], "BLOCKED")
        self.assertEqual(status["reviews"], {"milestone:M1": "FAILED"})
        self.assertEqual(self.ops().count("review:milestone:M1"), 2)

    def test_contradictory_pass_is_not_accepted(self):
        self.reviewer = lambda r: verdict("PASS", ("T1", "critical"))
        self.config.max_review_repair_rounds = 0
        self.assertEqual(self.go()["status"], "BLOCKED")

    def test_human_required_gates_dependents(self):
        self.plan = plan({"M1": [task("T1")], "M2": [task("T2", ["T1"])], "M3": [task("T3")]})
        self.reviewer = lambda r: verdict("HUMAN_REQUIRED" if "ms M1" in r.prompt else "PASS")
        status = self.go()
        self.assertEqual(status["status"], "HUMAN_REQUIRED")
        self.assertEqual(status["tasks"], {"T1": "VERIFIED", "T2": "PENDING", "T3": "REVIEWED"})

    def test_invalid_reviews_never_pass(self):
        self.reviewer = lambda r: verdict("CHANGES_REQUIRED", ("GHOST", "major"))
        status = self.go()
        self.assertEqual(status["status"], "HUMAN_REQUIRED")
        self.assertEqual(status["tasks"]["T1"], "VERIFIED")

    def test_high_risk_task_reviewed_before_dependents(self):
        self.plan = plan({"M1": [task("T1", risk="high"), task("T2", ["T1"])]})
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.ops()[1:5], ["implement:T1", "review:task:T1", "implement:T2", "review:milestone:M1"])

    def test_single_high_risk_task_is_reviewed_once(self):
        self.plan = plan({"M1": [task("T1", risk="high")], "M2": [task("T2", ["T1"])]})
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual([o for o in self.ops() if o.startswith("review")], ["review:task:T1", "review:milestone:M2"])

    def test_codex_writing_is_detected(self):
        self.reviewer = lambda r: (write(r, "src/x.txt"), verdict())[1]
        self.assertEqual(self.go()["status"], "HUMAN_REQUIRED")


class Recovery(Base):
    def test_stop_mid_call_preserves_and_resumes(self):
        def interrupted(r):
            write(r, "src/T1/half.txt")
            raise Interrupted("Ctrl+C")
        ok = self.worker
        self.worker = interrupted
        self.assertEqual(self.go()["status"], "PAUSED")
        self.assertTrue((self.wt / "src/T1/half.txt").exists())
        self.assertIn("yarım çalışma", self.orch.report(self.run_id))
        self.worker = ok
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")

    def crash(self, where):
        """Simulate SIGKILL: nothing after `where` runs, not even the state save on the way out."""
        from orchestrator import runner
        with mock.patch.object(runner.Runner, "_guard", lambda s, body: body()), where, \
                self.assertRaises(KeyboardInterrupt):
            self.orch.run(self.run_id)

    def test_kill_during_worker(self):
        self.ready()
        ok = self.worker
        frozen = {}

        def die(r):
            write(r, "src/T1/half.txt")
            frozen["state"] = self.store.state_file.read_text()
            raise KeyboardInterrupt
        self.worker = die
        self.crash(mock.patch("time.time"))
        self.store.state_file.write_text(frozen["state"])
        self.worker = ok
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")
        self.assertIn("uncommitted partial work", self.claude.requests[1].prompt)

    def test_kill_between_commit_and_state_save(self):
        from orchestrator import runner
        self.ready()
        self.crash(mock.patch.object(runner.Runner, "_checkpointed", side_effect=KeyboardInterrupt))
        self.assertEqual(self.state().inflight["op"], "checkpoint")
        self.assertNotEqual(self.state().head, git(self.wt, "rev-parse", "HEAD"))
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.ops().count("implement:T1"), 1)

    def test_kill_before_commit(self):
        from orchestrator import gitops
        self.ready()
        self.crash(mock.patch.object(gitops.Git, "advance", side_effect=KeyboardInterrupt))
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.ops().count("implement:T1"), 1)  # verified again, not developed again

    def test_kill_during_verification(self):
        from orchestrator import runner
        self.ready()
        frozen = {}

        def die(argv, **kw):
            frozen["state"] = self.store.state_file.read_text()
            (self.wt / "generated.txt").write_text("junk")
            raise KeyboardInterrupt
        self.crash(mock.patch.object(runner, "run_process", die))
        (self.wt / "generated.txt").write_text("junk")
        self.store.state_file.write_text(frozen["state"])
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")
        self.assertEqual(self.ops().count("implement:T1"), 1)

    def test_foreign_changes_refused(self):
        self.go(max_tasks=1)
        (self.wt / "foreign.txt").write_text("?")
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "HUMAN_REQUIRED")
        self.assertTrue((self.wt / "foreign.txt").exists())
        (self.wt / "foreign.txt").unlink()
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")

    def test_foreign_commit_refused(self):
        self.go(max_tasks=1)
        git(self.wt, "commit", "--allow-empty", "-qm", "foreign")
        self.assertEqual(self.orch.run(self.run_id)["status"], "HUMAN_REQUIRED")

    def test_missing_worktree_and_corrupt_state(self):
        import shutil
        self.go(max_tasks=1)
        shutil.move(self.wt, self.tmp / "moved")
        self.assertEqual(self.orch.run(self.run_id)["status"], "HUMAN_REQUIRED")
        self.store.state_file.write_text("{")
        with self.assertRaises(StateError):
            self.orch.run(self.run_id)

    def test_only_one_controller(self):
        self.ready()
        with self.store.lock(), self.assertRaises(LockError):
            self.orch.run(self.run_id)
