"""V3 groups 3 and 6: the architect's plan decisions, and the way from ROADMAP_COMPLETE to RELEASE_READY."""
import json
from unittest import mock

from orchestrator.errors import ApprovalError, StateError
from orchestrator.policy import Command, Gate
from orchestrator.state import RunStore
from tests.helpers import (NEXT, TakeoverBase, accept, decision, done, failure, gates, git, hours, plan, revision,
                           sequence, task, task_id, verdict, write)


def spec(tid, milestone="M2", **kw):
    """Task as it appears inside a decision."""
    extra = {k: kw.pop(k) for k in ("requirement_ids", "requires", "acceptance_criteria") if k in kw}
    return {**task(tid, **kw), "milestone_id": milestone, "milestone_title": f"ms {milestone}", **extra}


class Management(TakeoverBase):
    """T1 <- T2 in M1; the first review answer carries the decisions under test."""

    def decide(self, *batches, verdicts=None):
        """Each batch is one answer to the first review; later reviews just pass."""
        answers = [{**verdict(), "decisions": list(b)} for b in batches]
        self.reviewer = sequence(*answers, verdict())

    def problems(self, *batch):
        """Run with a batch that must be refused (it is asked twice) and return the reasons."""
        self.decide(batch, batch)
        status = self.go()
        state = self.state()
        self.assertEqual((status["status"], state.plan_revision), ("HUMAN_REQUIRED", 1), status["stop_reason"])
        self.assertEqual(len(state.rejected_decisions), 2)
        self.assertEqual(set(state.tasks), {"T1", "T2"})
        self.assertIn("rejected by the validator", self.codex.requests[-1].prompt)
        self.orch.release(self.run_id)
        return " ".join(state.rejected_decisions[-1]["problems"])


class Accepted(Management):
    def test_add_task_without_new_approval(self):
        self.decide([decision("D1", "ADD_TASK", [spec("T3", requirement_ids=["R1"]), spec("T4", deps=["T3"])])])
        status = self.go()
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.assertEqual(status["tasks"], dict.fromkeys(("T1", "T2", "T3", "T4"), "REVIEWED"))
        self.assertEqual([e["event"] for e in self.store.events()].count("approved"), 1)
        record = RunStore.read_json(self.store.revisions / "0002.json")
        self.assertEqual((record["parent"], record["envelope_hash"]), (1, self.state().approved_plan_hash))
        self.assertEqual(record["plan"]["roadmap_trace"][0]["task_ids"], ["T1", "T3"])
        self.assertIn("ADD_TASK", self.orch.report(self.run_id))
        self.assertEqual(self.orch.decisions(self.run_id)["revisions"][1]["decisions"][0]["decision_id"], "D1")

    def test_blocked_task_is_split_and_dependents_follow(self):
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt", "bad" if task_id(r) == "T1" else "good"),
                                 done(task_id(r)))[1]
        parts = [spec("T1a", "M1", paths=["src/T1a/**"]), spec("T1b", "M1", deps=["T1a"], paths=["src/T1b/**"])]
        self.decider = lambda r: {"decision": "REPLAN", "guidance": "", "decisions": [
            decision("D1", "SPLIT_TASK", parts, ["T1"])]}
        status = self.go()
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.assertEqual(status["tasks"], {"T1": "CANCELLED", "T2": "REVIEWED", "T1a": "REVIEWED", "T1b": "REVIEWED"})
        latest = RunStore.read_json(self.store.revisions / "0002.json")["plan"]
        self.assertEqual(next(t for t in latest["tasks"] if t["id"] == "T2")["dependencies"], ["T1a", "T1b"])
        self.assertEqual(latest["roadmap_trace"][0]["task_ids"], ["T1a", "T1b"])
        start = self.ops().index("decision:T1")
        self.assertEqual(self.ops()[start:start + 5], ["decision:T1", "implement:T1a", "implement:T1b", "implement:T2",
                                                       "review:milestone:M1"])

    def test_update_gives_a_stuck_task_new_attempts(self):
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt", "good" if "other way" in r.prompt else "bad"),
                                 done(task_id(r)))[1]
        self.plan = plan({"M1": [task("T1")]})
        self.plan["roadmap_trace"].append({**self.plan["roadmap_trace"][-1], "item": "more"})
        self.decider = lambda r: {"decision": "REPLAN", "guidance": "", "decisions": [
            decision("D1", "UPDATE_TASK", [{**spec("T1", "M1"), "description": "other way"}], ["T1"])]}
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertEqual((self.state().tasks["T1"].replans, self.ops().count("implement:T1")), (1, 4))

    def test_replanning_is_bounded(self):
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt", "bad"), done(task_id(r)))[1]
        numbers = iter(range(99))
        self.decider = lambda r: {"decision": "REPLAN", "guidance": "", "decisions": [
            decision(f"D{next(numbers)}", "UPDATE_TASK", [spec("T1", "M1")], ["T1"])]}
        status = self.go()
        self.assertEqual(status["status"], "BLOCKED")
        self.assertEqual(self.state().tasks["T1"].replans, self.config.max_replans_per_task)
        self.assertIn("re-planned", " ".join(self.state().rejected_decisions[-1]["problems"]))

    def test_priority_and_cancel_with_evidence(self):
        self.plan = plan({"M1": [task("T1", risk="high"), task("T2"), task("T3"), task("T4")]})
        self.plan["roadmap_trace"].append({**self.plan["roadmap_trace"][-1], "item": "more"})
        self.decide([decision("D1", "REPRIORITIZE", order=["T4", "T3"]),
                     decision("D2", "CANCEL_TASK", targets=["T2"], evidence_paths=["src/old.txt"])])
        # The high-risk task is reviewed first, while the others are still open.
        self.assertEqual(self.go(max_tasks=1)["tasks"]["T1"], "VERIFIED")
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.assertEqual([o for o in self.ops() if o.startswith("implement")],
                         ["implement:T1", "implement:T4", "implement:T3"])
        self.assertIn("SKIPPED_WITH_EVIDENCE", self.orch.report(self.run_id))

    def test_reject_reopens_reviewed_work(self):
        self.plan = plan({"M1": [task("T1")], "M2": [task("T2")]})
        self.plan["roadmap_trace"].append({**self.plan["roadmap_trace"][-1], "item": "more"})
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt", f"good {len(self.claude.requests)}\n"),
                                 done(task_id(r)))[1]
        self.reviewer = sequence(verdict(), {**verdict(), "decisions": [
            decision("D1", "REJECT", targets=["T1"]), decision("D2", "ACCEPT", targets=["T2"])]}, verdict())
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertEqual(self.ops().count("implement:T1"), 2)
        self.assertEqual(self.ops().count("review:milestone:M1"), 2)

    def test_repair_reopens_dependent_work(self):
        """T2 was verified on top of T1; a later change of T1 makes that evidence stale."""
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt", f"good {len(self.claude.requests)}\n"),
                                 done(task_id(r)))[1]
        self.reviewer = sequence(verdict("CHANGES_REQUIRED", ("T1", "major")), verdict())
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        checks = [e for e in self.store.events() if e["event"] == "reopened"]
        self.assertEqual([e["task"] for e in checks], ["T2"])
        self.assertEqual(self.state().tasks["T2"].verified_commit, self.state().head)

    def test_block_decision_and_retry(self):
        self.plan = plan({"M1": [task("T1", risk="high"), task("T2"), task("T3")]})
        self.plan["roadmap_trace"].append({**self.plan["roadmap_trace"][-1], "item": "more"})
        self.decide([decision("D1", "BLOCKED", targets=["T2"])])
        self.ready()
        self.orch.run(self.run_id, max_tasks=1)
        status = self.orch.run(self.run_id)
        self.assertEqual((status["status"], status["tasks"]["T2"]), ("BLOCKED", "BLOCKED"))
        self.assertEqual(self.orch.run(self.run_id, retry_blocked=True)["status"], "RELEASE_READY")

    def test_answer_can_replan_a_failed_repair(self):
        self.plan = plan({"M1": [task("T1")]})
        self.plan["roadmap_trace"].append({**self.plan["roadmap_trace"][-1], "item": "more"})
        text = {"now": "bad"}
        self.worker = lambda r: (write(r, "src/T1/a.txt", "good" if not self.state().reviews else text["now"]),
                                 done("T1"))[1]
        self.reviewer = sequence(verdict("CHANGES_REQUIRED", ("T1", "major")), verdict())
        self.decider = lambda r: {"decision": "HUMAN_REQUIRED", "guidance": "", "decisions": [
            decision("D1", "HUMAN_REQUIRED", targets=["T1"])]}
        status = self.go()
        self.assertEqual((status["status"], status["reviews"]["milestone:M1"]), ("HUMAN_REQUIRED", "FAILED"))
        text["now"] = "better"
        self.manager = lambda r: {"decision": "REPLAN", "guidance": "", "decisions": [
            decision("D2", "UPDATE_TASK", [spec("T1", "M1")], ["T1"])]}
        self.orch.answer(self.run_id, "do it differently", "tester")
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])

    def test_human_required_waits_for_an_answer(self):
        self.decide([decision("D1", "HUMAN_REQUIRED")])
        status = self.go()
        self.assertEqual((status["status"], len(status["questions"])), ("HUMAN_REQUIRED", 1))
        self.assertNotIn("acceptance", self.ops())
        self.manager = lambda r: {"decision": "REPLAN", "guidance": "", "decisions": [
            decision("D2", "ADD_TASK", [spec("T3")])]}
        self.orch.answer(self.run_id, "please add T3", "tester")
        status = self.orch.run(self.run_id)
        self.assertEqual((status["status"], status["tasks"]["T3"]), ("RELEASE_READY", "REVIEWED"))
        self.assertIn("please add T3", next(r for r in self.codex.requests if r.op == "manage").prompt)

    def test_same_batch_twice_is_applied_once(self):
        batch = [decision("D1", "ADD_TASK", [spec("T3")])]
        self.reviewer = lambda r: {**verdict(), "decisions": batch, "revision": 1}
        status = self.go()  # the review of M2 repeats the old answer
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.assertEqual(self.state().plan_revision, 2)


class Refused(Management):
    def test_reasons(self):
        cases = {
            "removed obligation": ([decision("D", "CANCEL_TASK", targets=["T2"])], "is VERIFIED"),
            "cycle": ([decision("D", "ADD_TASK", [spec("T3", deps=["T4"]), spec("T4", deps=["T3"])])], "cycle"),
            "unknown command": ([decision("D", "ADD_TASK", [spec("T3", verify=["rm"])])], "unapproved verification id"),
            "outside path": ([decision("D", "ADD_TASK", [spec("T3", paths=["../x"])])], "unsafe path"),
            "protected path": ([decision("D", "ADD_TASK", [spec("T3", paths=["CLAUDE.md"])])], "protected"),
            "duplicate task": ([decision("D", "ADD_TASK", [spec("T1")])], "already exists"),
            "reviewed milestone": ([decision("D", "ADD_TASK", [spec("T3", "M1")])], "use a new milestone"),
            "unknown requirement": ([decision("D", "ADD_TASK", [spec("T3", requirement_ids=["R77"])])], "R77"),
            "duplicate decision": ([decision("D", "ADD_TASK", [spec("T3")]), decision("D", "ADD_TASK", [spec("T4")])],
                                   "used twice"),
            "atomic batch": ([decision("D1", "ADD_TASK", [spec("T3")]), decision("D2", "BLOCKED", targets=["T9"])],
                             "unknown task T9"),
            "no reason": ([decision("D", "ADD_TASK", [spec("T3")], rationale=" ")], "rationale"),
            "bad order": ([decision("D", "REPRIORITIZE", order=["T1", "T1"])], "order"),
        }
        for name, (batch, expected) in cases.items():
            with self.subTest(name):
                self.assertIn(expected, self.problems(*batch))

    def test_envelope_limits(self):
        self.config.allowed_paths = ["src/**"]
        self.assertIn("not inside the approved area", self.problems(
            decision("D", "ADD_TASK", [spec("T3", paths=["docs/**"])])))
        self.config.dynamic_planning = False
        self.assertIn("disabled", self.problems(decision("D", "ADD_TASK", [spec("T3")])))

    def test_stale_revision(self):
        self.reviewer = lambda r: {**verdict(), "decisions": [decision("D", "ADD_TASK", [spec("T3")])], "revision": 7}
        self.assertEqual(self.go()["status"], "HUMAN_REQUIRED")
        self.assertIn("stale base_revision", self.state().rejected_decisions[0]["problems"][0])

    def test_corrected_answer_is_accepted(self):
        self.decide([decision("D1", "ADD_TASK", [spec("T3", verify=["rm"])])],
                    [decision("D1", "ADD_TASK", [spec("T3")])])
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertEqual(len(self.state().rejected_decisions), 1)
        self.assertIn("REDDEDİLDİ", self.orch.report(self.run_id))

    def weakened(self, **change):
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt", "bad"), done(task_id(r)))[1]
        self.config.verification.append(Command("extra", ["true"], 60))
        self.plan = plan({"M1": [task("T1", risk="medium", verify=["check", "extra"])]})
        self.plan["roadmap_trace"].append({**self.plan["roadmap_trace"][-1], "item": "more"})
        new = {**spec("T1", "M1", risk="medium", verify=["check", "extra"]), **change}
        self.decider = lambda r: {"decision": "REPLAN", "guidance": "", "decisions": [
            decision("D", "UPDATE_TASK", [new], ["T1"])]}
        self.assertEqual(self.go()["status"], "BLOCKED")
        self.orch.release(self.run_id)
        self.config.verification.pop()
        return self.state().rejected_decisions[-1]["problems"][0]

    def test_obligations_cannot_be_weakened(self):
        self.assertIn("kept verbatim", self.weakened(acceptance_criteria=["easier"]))
        self.assertIn("verification ids", self.weakened(verification_ids=["check"]))
        self.assertIn("cannot be lowered", self.weakened(risk="low"))

    def test_human_only_actions_become_questions(self):
        self.config.autonomous_risk = "medium"
        self.decide([decision("D1", "ADD_TASK", [spec("T3", requires=["PAID_SERVICE"])]),
                     decision("D2", "ADD_TASK", [spec("T4", risk="high")]),
                     decision("D3", "ADD_TASK", [spec("T5", requires=["NEW_PRODUCT_FEATURE"])])])
        status = self.go()
        self.assertEqual((status["status"], len(status["questions"])), ("HUMAN_REQUIRED", 3))
        self.assertEqual(set(status["tasks"]), {"T1", "T2"})

    def test_revision_files_are_protected(self):
        self.decide([decision("D1", "ADD_TASK", [spec("T3")])])
        self.ready()
        self.orch.run(self.run_id)
        path = self.store.revisions / "0002.json"
        record = json.loads(path.read_text())
        record["plan"]["tasks"][0]["allowed_paths"] = ["**"]
        path.chmod(0o600)
        path.write_text(json.dumps(record))
        self.assertIn("revizyon", self.orch.run(self.run_id)["stop_reason"])


class Gated(TakeoverBase):
    """All gates are decided; ends at RELEASE_READY by default."""

    def setUp(self):
        super().setUp()
        # The gate sees the marker file; the task checks do not, so only final validation can fail.
        lint = ["python3", "-c", "import pathlib,sys; print('score 7'); sys.exit(pathlib.Path('src/T2/todo').exists())"]
        self.config.verification.append(Command("lint", lint, 60))
        self.config.gate = gates("functional", "unit", lint=["lint"])

    def not_ready(self, reason, status="BLOCKED", **kw):
        result = self.go(**kw)
        self.assertEqual(result["status"], status, result["stop_reason"])
        self.assertFalse(result["release_ready"])
        self.assertIn(reason, result["stop_reason"])
        self.assertNotIn("next_level", self.ops())
        return result

    def finding(self, severity="high", **kw):
        return {"id": "A1", "severity": severity, "category": "security", "file": "src/old.txt:1", "description": "hole", **kw}

    def closed(self, resolution, refs=("unit",), quotes=(("src/old.txt", "fine"),), **kw):
        return self.finding(resolution=resolution, reason="because", evidence_refs=list(refs),
                            code_evidence=[{"path": p, "quote": q} for p, q in quotes], **kw)

    def head(self):
        return git(self.wt, "rev-parse", "HEAD")

    def fixer(self, r):
        """T3 repairs the place of the finding, every other task does its own work."""
        write(r, "src/old.txt" if task_id(r) == "T3" else f"src/{task_id(r)}/a.txt", "repaired\n")
        return done(task_id(r))


class Release(Gated):
    def leave_todo(self):
        def worker(r):
            tid = task_id(r)
            write(r, f"src/{tid}/a.txt")
            if tid == "T2":
                write(r, "src/T2/todo", "later")
            if tid == "FIX":
                return done(tid, files_to_delete=["src/T2/todo"])
            return done(tid)
        self.worker = worker

    def repair(self, request):
        bad = [g for g in json.loads(request.prompt.split("<gate_results>")[1].split("</gate_results>")[0])
               if g["status"] == "FAIL"]
        if not bad:
            return accept(request)
        return accept(request, "CHANGES_REQUIRED", decisions=[
            decision(f"F{revision(request)}", "ADD_TASK", [spec("FIX", "MF", paths=["src/T2/**", "src/FIX/**"])])])

    def test_failed_gate_is_repaired_then_ready(self):
        self.leave_todo()
        self.accepter = self.repair
        status = self.go()
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.assertTrue(status["release_ready"])
        state = self.state()
        self.assertEqual((state.final.cycle, state.release_ready_head), (2, git(self.wt, "rev-parse", "HEAD")))
        self.assertEqual(self.ops()[-7:], ["audit", "acceptance", "implement:FIX", "review:milestone:MF", "audit",
                                           "acceptance", "next_level"])
        events = [e["event"] for e in self.store.events()]
        self.assertEqual(events.count("roadmap_complete"), 2)

    def test_model_accept_cannot_override_a_failed_gate(self):
        self.leave_todo()
        self.not_ready("kapı lint: FAIL")
        self.assertEqual(self.ops().count("acceptance"), 2)

    def test_same_failure_again_is_no_progress(self):
        self.leave_todo()
        numbers = iter(range(99))

        def useless(r):
            n = next(numbers)
            return accept(r, "CHANGES_REQUIRED", decisions=[decision(f"D{n}", "ADD_TASK", [spec(f"X{n}", f"MX{n}")])])
        self.accepter = useless
        self.not_ready("lint")
        self.assertEqual((self.state().final.cycle, self.ops().count("implement:X0")), (2, 1))
        self.assertIn("no_progress", [e["event"] for e in self.store.events()])

    def test_missing_evidence_is_not_accepted(self):
        def bad(change):
            def handler(r):
                answer = accept(r)
                change(answer)
                return answer
            self.accepter = handler
            result = self.not_ready("")
            self.orch.release(self.run_id)
            return result["stop_reason"]
        self.assertIn("without a judgement", bad(lambda a: a["criteria"].pop()))
        self.assertIn("evidence_refs that exist", bad(lambda a: a["criteria"][0].update(evidence_refs=["made-up"])))
        self.assertIn("evidence_refs that exist", bad(lambda a: a["criteria"][0].update(evidence_refs=[])))
        self.assertIn("UNVERIFIED", bad(lambda a: a["criteria"][0].update(status="UNVERIFIED")))

    def test_open_severe_finding_prevents_readiness(self):
        self.auditor = lambda r: {"summary": "a", "checked_areas": [], "findings": [
            self.finding(recommendation="close it")]}
        self.not_ready("without a resolution")  # ignoring it is an invalid answer
        self.orch.release(self.run_id)
        self.accepter = lambda r: accept(r, findings=[self.closed("OPEN", (), ())])
        self.not_ready("açık high bulgu A1")
        self.orch.release(self.run_id)
        self.accepter = lambda r: accept(r, findings=[self.closed("NOT_A_DEFECT")])
        self.assertEqual(self.go()["status"], "RELEASE_READY")

    def test_open_finding_is_not_forgotten_in_the_next_cycle(self):
        audits = iter([[self.finding(recommendation="x")], []])
        self.auditor = lambda r: {"summary": "a", "checked_areas": [], "findings": next(audits)}
        self.accepter = sequence(
            lambda r: accept(r, "CHANGES_REQUIRED", findings=[self.closed("OPEN", (), ())],
                             decisions=[decision("D1", "ADD_TASK", [spec("T3", paths=["src/old.txt", "src/T3/**"])])]),
            lambda r: accept(r),
            lambda r: accept(r, findings=[self.closed("RESOLVED", ("unit", self.head()), (), id="C1-A1")]))
        self.worker = self.fixer
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertEqual(self.ops().count("acceptance"), 3)
        self.assertIn("C1-A1", self.state().op_feedback.get("acceptance", [""])[0] or self.codex.requests[-2].prompt)

    def test_unavailable_required_check(self):
        self.config.verification[-1].argv = ["no-such-linter"]
        result = self.not_ready("UNAVAILABLE", "HUMAN_REQUIRED")
        self.assertNotIn("acceptance", self.ops())  # no quota is spent on what no model can fix
        self.assertEqual(result["gates"]["lint"], "UNAVAILABLE")
        self.assertIn("ÇALIŞTIRILAMADI", self.orch.report(self.run_id))

    def test_metric_thresholds(self):
        self.config.gate = [g for g in self.config.gate if g.id != "performance"] + [
            Gate("speed", "performance", ["lint"], metric=r"score (\d+)", minimum=8)]
        self.not_ready("ölçülen 7")
        self.orch.release(self.run_id)
        self.config.gate[-1].minimum = 7
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.orch.release(self.run_id)
        self.config.gate[-1].metric = r"absent (\d+)"
        self.not_ready("UNAVAILABLE", "HUMAN_REQUIRED")

    def test_final_acceptance_waits_for_quota(self):
        self.accepter = sequence(lambda r: failure("QUOTA", hours(9)), lambda r: accept(r))
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertGreaterEqual(self.clock.time, hours(9))
        self.assertEqual(self.ops().count("audit"), 1)

    def test_changed_head_ends_readiness(self):
        self.go()
        (self.wt / "src/T1/a.txt").write_text("manual\n")
        self.assertEqual(self.orch.status(self.run_id)["status"], "HUMAN_REQUIRED")
        git(self.wt, "commit", "-qam", "manual")
        status = self.orch.status(self.run_id)
        self.assertEqual((status["status"], status["release_ready"]), ("HUMAN_REQUIRED", False))
        calls = len(self.ops())
        self.assertEqual(self.orch.run(self.run_id)["status"], "HUMAN_REQUIRED")
        self.assertIsNone(self.state().release_ready_head)
        self.assertEqual(len(self.ops()), calls)
        status = self.orch.run(self.run_id, accept_head=True)
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        head = git(self.wt, "rev-parse", "HEAD")
        self.assertEqual(self.state().release_ready_head, head)
        again = self.ops()[calls:]
        self.assertEqual(again.count("acceptance"), 1)
        self.assertIn("review:milestone:M1", again)            # T1 was touched
        self.assertIn(f"review:operator:{head[:12]}", again)   # and the manual commit itself is reviewed
        self.assertFalse([o for o in again if o.startswith("implement")])

    def test_operator_commit_that_breaks_a_check_is_repaired_and_reviewed(self):
        self.go()
        (self.wt / "src/T1/a.txt").write_text("bad\n")
        git(self.wt, "commit", "-qam", "manual")
        calls = len(self.ops())
        status = self.orch.run(self.run_id, accept_head=True)
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        again = self.ops()[calls:]
        self.assertEqual(again.count("implement:T1"), 1)
        self.assertGreater(len(again) - again[::-1].index("review:milestone:M1"), again.index("implement:T1"))
        self.assertEqual((self.wt / "src/T1/a.txt").read_text(), "good\n")

    def test_findings_on_operator_commits_go_to_the_operator(self):
        self.go()
        write(mock.Mock(cwd=self.wt), "src/manual.txt")
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-qm", "manual")
        self.reviewer = lambda r: verdict("CHANGES_REQUIRED", ("OPERATOR", "major")) if "operator" in r.log_base.name \
            else verdict()
        self.assertEqual(self.orch.run(self.run_id, accept_head=True)["status"], "HUMAN_REQUIRED")

    def test_ready_survives_a_removed_worktree(self):
        self.go()
        git(self.repo, "worktree", "remove", str(self.wt))
        self.assertTrue(self.orch.status(self.run_id)["release_ready"])

    def test_proposal_failure_is_reported_apart_and_retryable(self):
        self.proposer = lambda r: failure("PROTOCOL")
        status = self.go()
        self.assertEqual((status["status"], status["next_level"]), ("RELEASE_READY", "FAILED"))
        self.assertIn("--retry-next-level", status["next_action"])
        self.assertIn("ÜRETİLEMEDİ", self.orch.report(self.run_id))
        with self.assertRaises(StateError):
            self.orch.plan_next(self.run_id)
        self.proposer = lambda r: NEXT
        status = self.orch.run(self.run_id, retry_next_level=True)
        self.assertEqual((status["status"], status["next_level"]), ("RELEASE_READY", "DONE"))
        # The proposal is outside the approved scope: it needs its own approval.
        self.plan = plan({"M9": [task("X1")]})
        with self.assertRaises(ApprovalError):
            self.orch.run(self.orch.plan_next(self.run_id)["run_id"])

    def test_without_gates_readiness_is_not_claimed(self):
        self.config.gate = []
        status = self.make_plan()
        self.orch.approve(self.run_id, status["plan_hash"], "tester")
        status = self.orch.run(self.run_id)
        self.assertEqual((status["status"], status["release_ready"]), ("ROADMAP_COMPLETE", False))
        self.assertIn("DEĞERLENDİRİLMEDİ", status["stop_reason"])


class Evidence(Gated):
    """A severe finding is closed by facts the controller can check, never by an explanation."""

    def setUp(self):
        super().setUp()
        self.worker = self.fixer

    def audits(self, *batches):
        items = iter(batches)
        self.auditor = lambda r: {"summary": "a", "checked_areas": [], "findings": next(items)}

    def repaired(self):
        """A1 stands in src/old.txt, is left open in cycle 1 and repaired by T3; T4 changes something else."""
        self.audits([self.finding(recommendation="x")], [])
        tasks = [spec("T3", paths=["src/old.txt"]), spec("T4", deps=["T3"], paths=["src/T4/**"])]
        self.accepter = sequence(
            lambda r: accept(r, "CHANGES_REQUIRED", findings=[self.closed("OPEN", (), ())],
                             decisions=[decision("D1", "ADD_TASK", tasks)]),
            lambda r: accept(r, findings=[self.closed("RESOLVED", ("unit", self.commit("T3")), (), id="C1-A1")]))
        status = self.go()
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])

    def commit(self, tid):
        return self.state().tasks[tid].commits[-1]

    def judge(self, *findings, change=lambda st: None):
        """What the controller says to an ACCEPT with these findings, on the finished run."""
        runner = self.orch._runner(self.store, self.state(), self.config, {})
        runner.load_approved_plan()
        change(runner.state)
        answer = {**runner.state.final.acceptance, "findings": list(findings)}
        runner.state.final.acceptance = answer
        return " | ".join(runner._readiness())

    def test_resolved_needs_the_repair_and_a_passed_gate(self):
        self.repaired()
        fix, other, before = self.commit("T3"), self.commit("T4"), self.commit("T1")

        def resolved(*refs, **kw):
            return self.closed("RESOLVED", refs, (), id="C1-A1", **kw)
        self.assertEqual(self.judge(resolved(fix[:12], "unit")), "")
        for problem, finding in {
                "must name a gate that passed": resolved(fix), "must name the commit that fixed it": resolved("unit"),
                "do not exist": resolved(fix, "unit", "0123456789ab"), "made after the finding": resolved(before, "unit"),
                "changes src/old.txt": resolved(other, "unit"),
                "that passed on this commit": resolved(fix, "build"),       # declared inapplicable, never ran
                "none of the named commits": resolved(other, "unit", file="src/T4/a.txt"),    # the record decides
                "not a verbatim quote": {**resolved(fix, "unit"), "code_evidence": [
                    {"path": "src/old.txt", "quote": "made up"}]}}.items():
            with self.subTest(problem):
                self.assertIn(problem, self.judge(finding))

        def failed(st):
            next(g for g in st.final.gates if g["id"] == "unit")["status"] = "FAIL"
        self.assertIn("must name a gate that passed", self.judge(resolved(fix, "unit"), change=failed))

    def test_reverted_repair_is_no_repair(self):
        self.repaired()
        (self.wt / "src/old.txt").write_text("fine\n")
        git(self.wt, "commit", "-qam", "revert")

        def moved(st):
            st.head = st.final.head = self.head()
        self.assertIn("same as when the finding was recorded", self.judge(
            self.closed("RESOLVED", ("unit", self.commit("T3")), (), id="C1-A1"), change=moved))

    def test_not_a_defect_needs_code_that_exists(self):
        self.repaired()

        def dismissed(*quotes, refs=("unit",)):
            return self.closed("NOT_A_DEFECT", refs, quotes, id="C1-A1")
        self.assertEqual(self.judge(dismissed(("src/old.txt", "repaired"))), "")
        self.assertEqual(self.judge(dismissed(("./src/old.txt:1", " repaired\n"), ("README.md", "existing"))), "")
        for problem, finding in {
                "needs code_evidence": dismissed(), "must name a gate": dismissed(("src/old.txt", "repaired"), refs=()),
                "must include src/old.txt": dismissed(("README.md", "existing"))}.items():
            with self.subTest(problem):
                self.assertIn(problem, self.judge(finding))
        for path, quote in (("src/old.txt", "pair"), ("src/old.txt", "fine"), ("src/old.txt", ""), ("src/gone.txt", "repaired"),
                            ("../repo/src/old.txt", "repaired"), ("/etc/passwd", "root"), ("ROADMAP.md", "- more"),
                            (".", "repaired")):
            with self.subTest(path, quote=quote):
                self.assertIn("not a verbatim quote", self.judge(dismissed((path, quote))))

    def test_findings_cannot_be_reworded_or_repeated(self):
        self.repaired()
        self.assertIn("açık high bulgu C1-A1: hole", self.judge(
            self.closed("OPEN", (), (), id="C1-A1", severity="low", description="harmless")))
        good = self.closed("RESOLVED", ("unit", self.commit("T3")), (), id="C1-A1")
        self.assertIn("more than one resolution", self.judge(good, {**good, "resolution": "OPEN"}))
        self.assertIn("without a resolution", self.judge())
        self.assertIn("one existing repository path", self.judge(good, self.closed("OPEN", (), (), id="N1", file="many files")))

    def test_explanations_alone_never_release(self):
        for resolution in ("RESOLVED", "NOT_A_DEFECT"):
            with self.subTest(resolution):
                self.audits(*[[self.finding(recommendation="x")]] * 3)
                self.accepter = lambda r: accept(r, findings=[self.closed(resolution, (), ())])
                self.not_ready(f"A1: {resolution} is not proven")
                self.assertIn("is not proven", self.codex.requests[-1].prompt)  # the architect was told why
                self.orch.release(self.run_id)

    def test_finding_of_the_current_commit_cannot_be_resolved(self):
        self.audits([self.finding(recommendation="x")])
        self.accepter = lambda r: accept(r, findings=[self.closed("RESOLVED", ("unit", self.head()), ())])
        self.not_ready("made after the finding was recorded")

    def test_finding_survives_an_invalid_answer_and_a_retry(self):
        self.audits([self.finding(recommendation="x")], [], [])
        self.accepter = lambda r: accept(r)
        self.not_ready("without a resolution: ['A1']")
        status = self.orch.run(self.run_id, retry_blocked=True)  # the second audit does not mention it any more
        self.assertEqual(status["status"], "BLOCKED")
        self.assertIn("without a resolution: ['C1-A1']", status["stop_reason"])
        self.accepter = lambda r: accept(r, findings=[self.closed("NOT_A_DEFECT", id="C1-A1")])
        self.assertEqual(self.orch.run(self.run_id, retry_blocked=True)["status"], "RELEASE_READY")
        self.assertIn("kanıt: unit, src/old.txt", self.orch.report(self.run_id))

    def test_audit_must_name_an_existing_place(self):
        self.audits([self.finding(recommendation="x", file="somewhere")], [])
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertEqual(self.ops().count("audit"), 2)
        self.assertIn("one existing repository path", self.claude.requests[-1].prompt)


class AfterRelease(Gated):
    """RELEASE_READY speaks for one commit and the files of that moment."""

    def setUp(self):
        super().setUp()
        (self.repo / ".gitignore").write_text("*.local\ndist/\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "ignore")
        self.config.setup = [Command("conf", ["python3", "-c", "open('conf.local','w').write('original')"], 60)]

    def finished(self):
        status = self.go()
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.calls = len(self.ops())

    def invalid(self, *reasons):
        status, report = self.orch.status(self.run_id), self.orch.report(self.run_id)
        self.assertEqual((status["status"], status["release_ready"], status["roadmap_complete"]),
                         ("HUMAN_REQUIRED", False, False))
        for reason in reasons:
            self.assertIn(reason, status["stop_reason"])
        self.assertIn("HAZIR DEĞİL", report)
        self.assertNotIn("`RELEASE_READY`)", report)
        self.assertFalse(self.orch.list_runs()[0]["release_ready"])
        return status

    def valid(self):
        status = self.orch.status(self.run_id)
        self.assertEqual((status["status"], status["release_ready"]), ("RELEASE_READY", True), status["stop_reason"])

    def test_new_changed_and_deleted_ignored_files(self):
        self.finished()
        conf = self.wt / "conf.local"
        for change, undo, reason in (
                (lambda: (self.wt / "src/evil.local").write_text("x"), lambda: (self.wt / "src/evil.local").unlink(),
                 "src/evil.local (beklenmeyen"),
                (lambda: conf.write_text("changed"), lambda: conf.write_text("original"), "conf.local (değiştirilmiş"),
                (conf.unlink, lambda: conf.write_text("original"), "conf.local (silinmiş")):
            with self.subTest(reason):
                self.valid()
                change()
                self.assertIn("--retry-blocked", self.invalid(reason)["next_action"])
                undo()
        self.valid()
        self.assertEqual(self.state().status, "RELEASE_READY")  # looking at it has changed nothing

    def test_generated_output_may_change(self):
        self.finished()
        write(mock.Mock(cwd=self.wt), "dist/out.js")
        self.valid()

    def test_resume_refuses_until_undone_and_spends_nothing(self):
        self.finished()
        extra = self.wt / "extra.local"
        extra.write_text("x")
        for _ in range(2):
            status = self.orch.run(self.run_id)
            self.assertEqual((status["status"], status["release_ready"]), ("HUMAN_REQUIRED", False))
            self.assertIn("extra.local", status["stop_reason"])
        self.assertTrue(extra.exists())
        extra.unlink()
        self.assertEqual(self.orch.run(self.run_id)["status"], "RELEASE_READY")
        self.assertEqual(len(self.ops()), self.calls)
        self.valid()

    def test_retry_validates_everything_again(self):
        self.finished()
        (self.wt / "conf.local").unlink()
        (self.wt / "extra.local").write_text("x")
        status = self.orch.run(self.run_id, retry_blocked=True)
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.assertEqual(self.ops()[self.calls:], ["audit", "acceptance"])
        self.assertEqual(((self.wt / "conf.local").read_text(), (self.wt / "extra.local").exists()), ("original", False))
        self.assertTrue(list(self.store.quarantine.rglob("extra.local")))
        self.valid()

    def test_other_broken_foundations(self):
        self.finished()
        git(self.wt, "checkout", "-q", "--detach")
        self.invalid("dalında değil")
        git(self.wt, "checkout", "-q", self.state().branch)
        self.valid()
        plan_file = self.store.plan_file
        text = plan_file.read_text()
        plan_file.chmod(0o600)
        plan_file.write_text(text.replace('"allow_remote_push": false', '"allow_remote_push": true'))
        self.invalid("denetlenemedi", "Onaylanan plan değişmiş")
        plan_file.write_text(text)
        self.valid()
        link = (self.wt / ".git").read_text()
        (self.wt / ".git").write_text("gitdir: /nonexistent\n")
        self.invalid("denetlenemedi")  # what cannot be checked is not valid
        (self.wt / ".git").write_text(link)
        self.edit_state(lambda st: st.final.acceptance["criteria"][0].update(evidence_refs=["made-up"]))
        self.invalid("evidence_refs that exist")

    def test_roadmap_completion_without_gates_is_checked_too(self):
        self.config.gate = []
        status = self.make_plan()
        self.orch.approve(self.run_id, status["plan_hash"], "tester")
        self.assertEqual(self.orch.run(self.run_id)["status"], "ROADMAP_COMPLETE")
        (self.wt / "extra.local").write_text("x")
        self.assertEqual(self.orch.status(self.run_id)["status"], "HUMAN_REQUIRED")
