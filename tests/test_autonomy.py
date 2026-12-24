"""Envelope versions, delegated authority, held and restored work, and the narrow capabilities."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from orchestrator import _asset, android, broker, gateway, sandbox
from orchestrator.adapters.base import AgentRequest, Isolation
from orchestrator.adapters.claude import ClaudeAdapter
from orchestrator.adapters.codex import CodexAdapter
from orchestrator.controller import security_fingerprint
from orchestrator.errors import ApprovalError, ConfigError, PolicyError
from orchestrator.gateway import Gateway
from orchestrator.policy import Command, Config, Service, command_env
from orchestrator.state import RunStore
from tests.helpers import (CHECK, Base, TakeoverBase, decision, done, git, plan, sequence, task, task_id, verdict, write)
from tests.test_management import spec

BWRAP = subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True).returncode == 0
OPINION = {"recommendation": "use 5 %", "reasons": ["r"], "risks": [], "sources": ["src/old.txt"]}


class Delegated(TakeoverBase):
    def setUp(self):
        super().setUp()
        self.config.product_authority = "delegated"
        self.config.delegated_requires = ["NEW_DEPENDENCY", "NETWORK", "PERMISSION"]

    def manage(self, *answers):
        """Each answer is one batch of decisions; afterwards the architect has nothing to add."""
        steps = [lambda r, a=a: {"decision": "REPLAN", "guidance": "", "decisions": a} for a in answers]
        self.manager = sequence(*steps, lambda r: {"decision": "BLOCKED", "guidance": "nothing left"})


class Amendment(Delegated):
    def setUp(self):
        super().setUp()
        self.config.product_authority, self.config.delegated_requires = "operator", []

    def new_config(self, **changes):
        return replace(self.config, **changes)

    def asked(self):
        """A run that stops because the architect needs a permission, as in real use."""
        self.reviewer = sequence({**verdict(), "decisions": [
            decision("D1", "ADD_TASK", [spec("T3", requires=["PERMISSION"])])]}, verdict())
        self.assertEqual(self.go()["status"], "HUMAN_REQUIRED")

    def approve(self, config, reason="database tests"):
        shown = self.orch.amend(self.run_id, config, reason)
        return self.orch.approve(self.run_id, shown["plan_hash"], "tester")

    def test_run_continues_under_the_approved_version(self):
        self.asked()
        before, sessions = self.state(), {k: s.active_id for k, s in self.state().sessions.items()}
        plan_file = self.store.plan_file.read_bytes()
        config = self.new_config(product_authority="delegated", delegated_requires=["PERMISSION"], verification=[
            *self.config.verification, Command("database", ["true"], always=True)])
        shown = self.orch.amend(self.run_id, config, "database tests")
        for text in ("+ [[verification]] database", "~ product_authority: operator → delegated", "+ delegated_requires: PERMISSION",
                     "database tests"):
            self.assertIn(text, shown["text"])
        self.assertEqual(self.orch.status(self.run_id)["envelope_version"], 1)  # a proposal has no effect
        status = self.orch.approve(self.run_id, shown["plan_hash"], "tester")
        self.assertEqual((status["envelope_version"], status["questions"], status["pending_envelope"]), (2, [], None))
        # Finished work keeps its commits, but the new check has not seen it yet.
        self.assertEqual({t.status for t in self.state().tasks.values()}, {"IMPLEMENTED"})
        self.manager = lambda r: {"decision": "REPLAN", "guidance": "", "decisions": [
            decision("D2", "ADD_TASK", [spec("T3", requires=["PERMISSION"])])]}
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        after = self.state()
        self.assertEqual({t: after.tasks[t].commits for t in before.tasks}, {t: s.commits for t, s in before.tasks.items()})
        self.assertEqual({k: s.active_id for k, s in after.sessions.items()}, sessions)
        self.assertEqual(self.store.plan_file.read_bytes(), plan_file)
        self.assertEqual((after.approved_plan_hash, after.run_id, after.branch), (before.approved_plan_hash, before.run_id, before.branch))
        self.assertTrue(all("database" in [c["id"] for c in t.checks] for t in after.tasks.values()))
        records = [RunStore.read_json(p)["envelope_hash"] for p in sorted(self.store.revisions.glob("*.json"))]
        self.assertEqual((records[0], records[-1]), (after.approved_plan_hash, after.envelopes[0]["hash"]))
        self.assertIn("sürüm 2", self.orch.report(self.run_id))

    def test_only_the_shown_version_can_be_approved(self):
        self.asked()
        first = self.orch.amend(self.run_id, self.new_config(max_quality_cycles=5), "a")
        second = self.orch.amend(self.run_id, self.new_config(max_quality_cycles=6), "b")
        for given in (first["plan_hash"], "", second["plan_hash"][:8]):
            with self.assertRaises(ApprovalError):
                self.orch.approve(self.run_id, given, "tester")
        path = self.store.envelope_file(2)
        path.chmod(0o600)
        path.write_text(path.read_text().replace('"max_quality_cycles": 6', '"max_quality_cycles": 9'))
        with self.assertRaises(ApprovalError):
            self.orch.approve(self.run_id, second["plan_hash"], "tester")
        self.assertEqual(self.state().envelopes, [])

    def test_changed_version_stops_the_run(self):
        self.asked()
        self.approve(self.new_config(max_quality_cycles=5))
        calls = len(self.codex.requests)
        path = self.store.envelope_file(2)
        path.chmod(0o600)
        path.write_text(path.read_text().replace('"max_quality_cycles": 5', '"max_quality_cycles": 9'))
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "HUMAN_REQUIRED")
        self.assertIn("değişmiş", status["stop_reason"])
        self.assertEqual(len(self.codex.requests), calls)

    def test_proposals_that_make_no_sense(self):
        self.asked()
        for config, reason in ((self.config, "same"), (self.new_config(max_quality_cycles=5), " "),
                               (self.new_config(verification=[Command("other", CHECK, 60)], gate=[]), "drops a check in use")):
            with self.subTest(reason), self.assertRaises(ConfigError):
                self.orch.amend(self.run_id, config, reason)

    def test_paid_question_is_not_settled_by_an_amendment(self):
        self.reviewer = sequence({**verdict(), "decisions": [
            decision("D1", "ADD_TASK", [spec("T3", requires=["PAID_SERVICE"])])]}, verdict())
        self.assertEqual(self.go()["status"], "HUMAN_REQUIRED")
        self.approve(self.new_config(product_authority="delegated", delegated_requires=["PERMISSION"]))
        self.manage()
        status = self.orch.run(self.run_id)
        self.assertEqual((status["status"], len(status["questions"])), ("HUMAN_REQUIRED", 1))
        self.assertNotIn("T3", self.state().tasks)


class Authority(Delegated):
    def test_permission_inside_the_envelope_needs_no_question(self):
        self.reviewer = sequence({**verdict(), "decisions": [decision("D1", "ADD_TASK", [
            spec("T3", requires=["PERMISSION", "NETWORK", "NEW_DEPENDENCY"])])]}, verdict())
        status = self.go()
        self.assertEqual((status["status"], status["tasks"]["T3"]), ("RELEASE_READY", "REVIEWED"), status["stop_reason"])

    def test_reversible_question_goes_back_to_the_architect(self):
        ask = {**verdict(), "decisions": [decision("D1", "HUMAN_REQUIRED")]}
        self.reviewer = sequence(ask, verdict())
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertIn("is yours to decide", self.codex.requests[2].prompt)
        self.assertEqual(self.state().questions, [])

    def test_critical_question_reaches_the_operator_and_the_rest_goes_on(self):
        self.plan = plan({"M1": [task("T1")], "M2": [task("T2")]})
        self.plan["roadmap_trace"].append({**self.plan["roadmap_trace"][-1], "item": "more"})
        self.reviewer = sequence({**verdict(), "decisions": [
            decision("D1", "HUMAN_REQUIRED", human_category="CREDENTIALS")]}, verdict())
        self.manage()
        status = self.go()
        self.assertEqual((status["status"], len(status["questions"])), ("HUMAN_REQUIRED", 1))
        self.assertEqual(status["tasks"]["T2"], "REVIEWED")

    def test_delegation_never_covers_critical_categories(self):
        for category in ("PAID_SERVICE", "PRODUCTION", "DESTRUCTIVE", "REMOTE_PUSH", "CREDENTIALS", "NEW_PRODUCT_FEATURE"):
            with self.subTest(category), self.assertRaises(ConfigError):
                Config(delegated_requires=[category]).check()

    def test_verdict_without_an_owner_is_refused(self):
        self.reviewer = sequence(verdict("BLOCKED"), verdict())
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertIn("without a matching decision", self.codex.requests[2].prompt)

    def test_needed_permission_is_first_put_to_the_architect(self):
        ask = lambda r: done(task_id(r), status="NEEDS_PERMISSION", permission_request="docker")
        normal = self.worker
        self.worker = lambda r: normal(r) if "without docker" in r.prompt or task_id(r) != "T1" else ask(r)
        self.decider = lambda r: {"decision": "RETRY_WITH_GUIDANCE", "guidance": "without docker"}
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertEqual(self.state().tasks["T1"].needs_permission, "")

    def test_failed_repair_is_decided_by_the_architect(self):
        self.reviewer = sequence(verdict("CHANGES_REQUIRED", ("T1", "major")), verdict("CHANGES_REQUIRED", ("T1", "major")),
                                 verdict())
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt", f"good {len(self.claude.requests)}\n"),
                                 done(task_id(r)))[1]
        self.decider = lambda r: {"decision": "RETRY_WITH_GUIDANCE", "guidance": "like this"}
        status = self.go()
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.assertEqual(self.ops().count("decision:T1"), 1)

    def test_open_requirements_get_tasks_without_the_operator(self):
        self.plan["roadmap_trace"].append({"item": "loot", "status": "BLOCKED", "evidence": "no list", "evidence_paths": [],
                                           "task_ids": []})
        row = f"R{len(self.plan['roadmap_trace'])}"
        self.manage([decision("D1", "ADD_TASK", [spec("T3", requirement_ids=[row])])])
        status = self.go()
        self.assertEqual((status["status"], status["tasks"]["T3"]), ("RELEASE_READY", "REVIEWED"), status["stop_reason"])
        request = next(r for r in self.codex.requests if r.op == "manage")
        self.assertIn("loot", request.prompt)
        self.assertIn("authorised product and technical lead", request.prompt)

    def test_opening_work_is_bounded(self):
        self.plan["roadmap_trace"].append({"item": "loot", "status": "BLOCKED", "evidence": "no list", "evidence_paths": [],
                                           "task_ids": []})
        self.manage()
        self.assertEqual(self.go()["status"], "BLOCKED")
        self.assertEqual(self.ops().count("manage"), 1)
        numbers = iter(range(99))
        self.manager = lambda r: {"decision": "REPLAN", "guidance": "", "decisions": [
            decision(f"D{(n := next(numbers))}", "ADD_TASK", [spec(f"N{n}", f"X{n}")])]}
        self.orch.run(self.run_id, retry_blocked=True)
        self.assertEqual(self.state().autonomy_rounds, self.config.max_autonomy_rounds)

    def test_operator_authority_stays_the_default(self):
        self.config.product_authority, self.config.delegated_requires = "operator", []
        self.reviewer = sequence({**verdict(), "decisions": [decision("D1", "HUMAN_REQUIRED")]}, verdict())
        self.assertEqual(self.go()["status"], "HUMAN_REQUIRED")
        self.assertNotIn("manage", self.ops())

    def test_consultation(self):
        self.reviewer = sequence({**verdict(), "decisions": [decision("Q1", "CONSULT", rationale="which drop rate?")]},
                                 verdict())
        worker = self.worker
        self.worker = lambda r: OPINION if r.op == "consult" else worker(r)
        self.manage([decision("D2", "ADD_TASK", [spec("T3")])])
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        asked = next(r for r in self.claude.requests if r.op == "consult")
        self.assertTrue(asked.read_only)
        self.assertIn("which drop rate?", asked.prompt)
        self.assertIn("use 5 %", next(r for r in self.codex.requests if r.op == "manage").prompt)


class HeldWork(Delegated):
    def test_verified_task_waits_for_evidence_and_is_checked_again(self):
        """The refused decision of the real run: BLOCKED for a VERIFIED task whose evidence was missing."""
        self.config.verification.append(Command("database", ["true"]))
        self.reviewer = sequence({**verdict("BLOCKED"), "decisions": [decision("D1", "BLOCKED", targets=["T2"])]}, verdict())
        self.manage([decision("D2", "UPDATE_TASK", [spec("T2", "M1", deps=["T1"], verify=("check", "database"))], ["T2"])])
        status = self.go()
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        state = self.state()
        self.assertEqual(state.rejected_decisions, [])
        self.assertEqual(self.ops().count("implement:T2"), 1)  # its code was right: no new model work
        self.assertEqual([c["id"] for c in state.tasks["T2"].checks], ["check", "database"])
        self.assertEqual(self.ops().count("review:milestone:M1"), 2)

    def test_held_task_can_be_retried_by_the_operator(self):
        self.reviewer = sequence({**verdict("BLOCKED"), "decisions": [decision("D1", "BLOCKED", targets=["T2"])]}, verdict())
        self.manage()
        self.assertEqual(self.go()["tasks"]["T2"], "BLOCKED")
        commits = self.state().tasks["T2"].commits
        self.assertEqual(self.orch.run(self.run_id, retry_blocked=True)["status"], "RELEASE_READY")
        self.assertEqual(self.state().tasks["T2"].commits, commits)

    def test_refusal_names_the_right_decision(self):
        bad = {**verdict(), "decisions": [decision("D1", "UPDATE_TASK", [spec("T2", "M1")], ["T2"])]}
        self.reviewer = sequence(bad, verdict())
        self.go()
        problem = " ".join(self.state().rejected_decisions[0]["problems"])
        self.assertIn("REJECT", problem)
        self.assertIn("UPDATE_TASK accepts", problem)


class RestoredWork(Delegated):
    def setUp(self):
        super().setUp()
        self.plan = plan({"M1": [task("T1", paths=["src/T1/**", "src/old.txt"]), task("T2", paths=["src/T2/**", "src/old.txt"])]})
        self.plan["roadmap_trace"].append({**self.plan["roadmap_trace"][-1], "item": "more"})
        self.seen = {}

    def run_blocked_first(self, other):
        """T1 stops half-way, T2 is finished meanwhile, then T1 is planned again."""
        def worker(r):
            tid = task_id(r)
            if tid == "T2":
                other(r)
            elif "again" not in r.prompt:
                write(r, "src/T1/half.txt")
                write(r, "src/old.txt", "fine\nT1\n")
                return done("T1", status="BLOCKED")
            else:
                self.seen = {p.name: p.read_text() for p in (r.cwd / "src").rglob("*.txt")}
                self.prompt = r.prompt
                write(r, "src/T1/rest.txt")
            return done(tid)
        self.worker = worker
        self.decider = lambda r: {"decision": "RETRY_WITH_GUIDANCE", "guidance": "again"}
        return self.go()

    def test_unfinished_work_comes_back_on_top_of_newer_commits(self):
        status = self.run_blocked_first(lambda r: write(r, "src/T2/a.txt"))
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.assertEqual({k: self.seen[k] for k in ("half.txt", "old.txt", "a.txt")},
                         {"half.txt": "good\n", "old.txt": "fine\nT1\n", "a.txt": "good\n"})
        self.assertIn("uncommitted partial work", self.prompt)
        self.assertEqual(git(self.wt, "show", "--name-only", "--format=", self.state().tasks["T1"].commits[0]).split(),
                         ["src/T1/half.txt", "src/T1/rest.txt", "src/old.txt"])
        self.assertTrue(git(self.repo, "rev-parse", self.state().tasks["T1"].archived_ref))  # stays available

    def test_conflicting_work_is_only_pointed_to(self):
        status = self.run_blocked_first(lambda r: write(r, "src/old.txt", "fine\nT2\n"))
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.assertEqual((self.seen["old.txt"], "half.txt" in self.seen), ("fine\nT2\n", False))
        self.assertIn(git(self.repo, "rev-parse", self.state().tasks["T1"].archived_ref), self.prompt)

    def test_crash_while_restoring_loses_nothing(self):
        with mock.patch("orchestrator.runner.Runner._scope_problem", side_effect=[None, KeyboardInterrupt]), \
                self.assertRaises(KeyboardInterrupt):
            self.run_blocked_first(lambda r: write(r, "src/T2/a.txt"))
        status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.assertIn("half.txt", self.seen)


class Dependencies(Base):
    """The installed packages must belong to the lock file that is being checked."""

    def setUp(self):
        super().setUp()
        (self.repo / "lock.txt").write_text("1\n")
        (self.repo / ".gitignore").write_text("node_modules\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "lock")
        install = ["python3", "-c", "import pathlib as p; p.Path('node_modules').mkdir(exist_ok=True); "
                                    "p.Path('node_modules/v').write_text(p.Path('lock.txt').read_text())"]
        same = ["python3", "-c", "import pathlib as p, sys; sys.exit(p.Path('lock.txt').read_text() != "
                                 "p.Path('node_modules/v').read_text())"]
        self.config.setup = [Command("deps", install, on_change=["lock.txt"])]
        self.config.verification.append(Command("same", same, always=True))
        self.plan = plan({"M1": [task("T1", paths=["lock.txt", "src/T1/**"]), task("T2", ["T1"])]})

    def test_changed_lock_file_is_installed_before_the_checks(self):
        self.worker = lambda r: (write(r, "lock.txt" if task_id(r) == "T1" else "src/T2/a", "2\n"), done(task_id(r)))[1]
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertEqual([e["event"] for e in self.store.events()].count("setup"), 2)

    def test_failing_installation_is_an_attempt_not_a_stop(self):
        self.config.setup[0].argv[2] += "; assert p.Path('lock.txt').read_text() != 'bad\\n'"
        self.worker = sequence(lambda r: (write(r, "lock.txt", "bad\n"), done("T1"))[1],
                               lambda r: (write(r, "lock.txt", "3\n"), done("T1"))[1],
                               lambda r: (write(r, "src/T2/a"), done("T2"))[1])
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertIn("dependencies cannot be installed", self.claude.requests[1].prompt)

    def test_run_from_before_this_was_recorded(self):
        self.ready()
        self.orch.run(self.run_id, max_tasks=1)
        self.edit_state(lambda s: s.installed.clear())
        self.orch.run(self.run_id)
        self.assertEqual([e["event"] for e in self.store.events()].count("setup"), 1)


class HostServers(Base):
    def test_files_of_the_operators_dev_server_are_not_the_workers(self):
        (self.repo / ".gitignore").write_text(".expo\nother.log\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "ignore")
        self.config.host_generated = [".expo"]
        self.worker = lambda r: (write(r, ".expo/devices.json"), write(r, f"src/{task_id(r)}/a"), done(task_id(r)))[2]
        self.assertEqual(self.go()["status"], "ROADMAP_COMPLETE")
        self.assertTrue((self.wt / ".expo/devices.json").exists())
        self.assertEqual([e for e in self.store.events() if e["event"] == "hidden_files"], [])


class Limits(unittest.TestCase):
    def bad(self, **settings):
        with self.assertRaises((ConfigError, PolicyError)):
            Config(verification=settings.pop("verification", [Command("t", ["true"])]), **settings).check()

    def test_services_and_hosts(self):
        for address in ("127.0.0.1:5037", "127.0.0.1:2375", "127.0.0.1:22", "0.0.0.0:54329", "10.0.0.5:54329", "db:5432"):
            with self.subTest(address):
                self.bad(service=[Service("db", address)])
        for host in ("localhost", "*", "*.com:443", "10.0.0.1", "nas.local", "http://a.org", "x"):
            with self.subTest(host):
                self.bad(verification=[Command("t", ["true"], hosts=[host])])
        self.bad(verification=[Command("t", ["true"], services=["unknown"])])
        self.bad(setup=[Command("s", ["true"], network=True, hosts=["a.org"])])
        self.bad(web_domains=["*.expo.dev"])

    def test_installer_needs_the_permission_and_a_registry(self):
        install = Command("add", ["npm", "install", "{name}", "--ignore-scripts"], params={"name": "package"},
                          hosts=["registry.npmjs.org"])
        self.bad(profile=[install])
        self.bad(profile=[replace(install, hosts=[])], allow_dependency_changes=True)
        Config(verification=[Command("t", ["true"])], profile=[install], allow_dependency_changes=True).check()

    def test_only_an_emulator(self):
        good = dict(android_serial="emulator-5554", android_package="dev.app.x")
        Config(**good).check()
        for change in ({"android_serial": "R58M123ABC"}, {"android_serial": "192.168.1.5:5555"}, {"android_package": "x; rm"},
                       {"android_activity": "$(x)"}, {"android_reverse_ports": [80]}):
            with self.subTest(change):
                self.bad(**{**good, **change})
        self.bad(verification=[Command("s", ["android-smoke"], device="android-smoke")])

    def test_typed_values(self):
        config = Config(android_serial="emulator-5554", android_package="dev.app.x", asset_hosts=["kenney.nl"],
                        asset_paths=["assets/**"], allow_dependency_changes=True, profile=[Command(
                            "add", ["npm", "install", "{name}"], params={"name": "package"}, hosts=["registry.npmjs.org"])])
        config.check()

        def resolve(profile, **params):
            return broker.resolve({"profile": profile, "params": [{"name": k, "value": v} for k, v in params.items()]},
                                  config, Path("/tmp")).argv
        self.assertEqual(resolve("add", name="@scope/pkg@^1.2.3")[-1], "@scope/pkg@^1.2.3")
        self.assertEqual(resolve("device-location", lat="-41.0082", lon="28.9784")[1:], ["lat=-41.0082", "lon=28.9784"])
        asset = dict(source="https://kenney.nl/a", licence="CC0-1.0", out="assets/a.png")
        self.assertIn("https://kenney.nl/x.zip", resolve("asset-download", url="https://kenney.nl/x.zip", **asset))
        for profile, params in (("add", {"name": "git+ssh://x/y"}), ("add", {"name": "../local"}), ("add", {"name": "--global"}),
                                ("add", {"name": "a b"}), ("add", {"name": "npm:evil@1"}), ("device-location", {"lat": "1;x", "lon": "2"}),
                                ("device-route", {"track": "1,2;rm", "speed": "1"}), ("device-tap", {"x": "-1", "y": "1"}),
                                ("device-permit", {"permission": "READ_CONTACTS"}), ("device-shell", {}),
                                ("asset-download", {"url": "https://evil.org/x.png", **asset}),
                                ("asset-download", {"url": "http://kenney.nl/x.png", **asset}),
                                ("asset-download", {"url": "https://kenney.nl@evil.org/x", **asset})):
            with self.subTest(profile=profile, params=params), self.assertRaises(PolicyError):
                resolve(profile, **params)

    def test_new_settings_change_the_security_fingerprint(self):
        base, seen = Config(verification=[Command("t", ["true"])]), set()
        for change in ({}, {"web_domains": ["docs.expo.dev"]}, {"codex_web_search": "live"}, {"asset_hosts": ["a.org"]},
                       {"service": [Service("db", "127.0.0.1:54329")]}, {"android_serial": "emulator-5554"},
                       {"verification": [Command("t", ["true"], hosts=["a.org"])]}, {"host_generated": [".expo"]},
                       {"verification": [Command("t", ["true"], env={"A": "b"})]}, {"reference_skills": ["/tmp"]}):
            seen.add(security_fingerprint(replace(base, **change)))
        self.assertEqual(len(seen), 10)
        self.assertEqual(security_fingerprint(base), security_fingerprint(replace(base, product_authority="delegated")))

    def test_model_flags(self):
        config = Config(web_domains=["docs.expo.dev"], protected_paths=["docs/**"], host_generated=[".expo"],
                        codex_web_search="live", reference_skills=["/usr/share/doc"])
        request = AgentRequest("implement", "", Path("/W"), "worker-result", 1, Path("log"), images=[Path("/E/1.png")],
                               isolation=Isolation(Path("/G"), readable=[Path("/E")]))
        argv = ClaudeAdapter(config).argv(request)
        options = dict(a.split("=", 1) for a in argv if a.startswith("--") and "=" in a)
        self.assertEqual(options["--allowedTools"], "Read,Glob,Grep,Edit,Write,WebFetch(domain:docs.expo.dev)")
        self.assertIn("Bash", options["--disallowedTools"].split(","))
        self.assertEqual(argv[argv.index("--add-dir") + 1:][:3], ["/usr/share/doc", "/E", "--settings"])
        deny = json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"]
        self.assertLessEqual({"Edit(//W/docs/**)", "Edit(//W/.expo)"}, set(deny))
        plain = ClaudeAdapter(Config()).argv(replace(request, isolation=Isolation(Path("/G"))))
        self.assertNotIn("WebFetch", next(a for a in plain if a.startswith("--tools=")))
        with mock.patch.object(CodexAdapter, "_package", return_value=Path("/P")):
            argv = CodexAdapter(config).argv(replace(request, resume_session="S"))
            self.assertIn('web_search="disabled"', CodexAdapter(Config()).argv(request))
        self.assertIn('web_search="live"', argv)
        self.assertIn('"/E" = "read"', " ".join(argv))
        self.assertEqual(argv[-4:], ["resume", "S", "--image=/E/1.png", "-"])


@unittest.skipUnless(BWRAP, "bubblewrap kullanılamıyor")
class GatewayBoundary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name).resolve() / "w"
        (self.work / ".git").mkdir(parents=True)
        self.server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.server.close)
        self.port, self.received = self.server.getsockname()[1], []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            with client:
                self.received.append(client.recv(1000))
                client.sendall(b"hello")

    def run_in(self, code, config, **command):
        with Gateway(Command("c", ["x"], **command), config) as gate:
            argv = sandbox.wrap(gate.argv(["python3", "-c", code]), worktree=self.work, cwd=self.work,
                                git_dir=self.work / ".git", config=config, extra=gate.mounts())
            done = subprocess.run(argv, capture_output=True, text=True, timeout=60, env={**command_env(config), **gate.env()})
            return done, gate

    def test_only_the_named_database_is_reachable(self):
        code = """
import socket, struct
def ask(**options):
    s = socket.create_connection(('127.0.0.1', PORT), 5); s.settimeout(5)
    body = b''.join(k.encode() + b'\\0' + v.encode() + b'\\0' for k, v in options.items()) + b'\\0'
    s.sendall(struct.pack('!II', 8, 80877103)); assert s.recv(1) == b'N'
    s.sendall(struct.pack('!II', len(body) + 8, 196608) + body); return s.recv(1000)
print(ask(user='u', database='app_test')); print(b'only database' in ask(user='u', database='app'))
print(b'only database' in ask(user='app')); print(b'only database' in ask(user='u', database='app_test', replication='true'))
""".replace("PORT", str(self.port))
        config = Config(service=[Service("db", f"127.0.0.1:{self.port}", "app_test")])
        done, gate = self.run_in(code, config, services=["db"])
        self.assertEqual(done.stdout.split("\n")[:4], ["b'hello'", "True", "True", "True"], done.stderr)
        self.assertEqual(len(self.received), 1)
        self.assertEqual((gate.opened, len(gate.refused)), ({"db"}, 2))

    def test_command_without_services_has_no_network(self):
        code = f"import socket\ntry: socket.create_connection(('127.0.0.1', {self.port}), 2); print('open')\nexcept OSError: print('closed')"
        config = Config(service=[Service("db", f"127.0.0.1:{self.port}")])
        self.assertEqual(self.run_in(code, config)[0].stdout, "closed\n")
        self.assertEqual(self.run_in(code, config, services=["db"])[0].stdout, "open\n")

    def test_approved_name_may_not_lead_to_a_private_address(self):
        code = """
import socket
s = socket.create_connection(('127.0.0.1', 3128), 5); s.sendall(b'CONNECT good.example.org:443 HTTP/1.1\\r\\n\\r\\n'); print(s.recv(100)[:12])
"""
        with mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", self.port))]):
            done, gate = self.run_in(code, Config(), hosts=["good.example.org"])
        self.assertEqual(done.stdout, "b'HTTP/1.1 502'\n", done.stderr)
        self.assertEqual((self.received, gate.refused), ([], {"good.example.org: 127.0.0.1"}))

    def test_exit_code_and_missing_program(self):
        config = Config(service=[Service("db", f"127.0.0.1:{self.port}")])
        self.assertEqual(self.run_in("import sys; sys.exit(7)", config, services=["db"])[0].returncode, 7)
        with Gateway(Command("c", ["x"], services=["db"]), config) as gate:
            argv = sandbox.wrap(gate.argv(["no-such-program"]), worktree=self.work, cwd=self.work,
                                git_dir=self.work / ".git", config=config, extra=gate.mounts())
            self.assertEqual(subprocess.run(argv, capture_output=True, env={"PATH": "/usr/bin"}).returncode, 127)

    def test_self_test_notices_a_broken_boundary(self):
        config = Config(verification=[Command("t", ["true"], hosts=["a.org"])])
        gateway.probe(config, self.work.parent / "ok")
        with mock.patch.object(gateway, "host_allowed", return_value=True), \
                mock.patch.object(Gateway, "_connect", return_value=None), self.assertRaises(PolicyError):
            gateway.probe(config, self.work.parent / "broken")


class Unreachable(Base):
    def test_silent_database_stops_the_run_and_does_not_blame_the_worker(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
        self.config.service = [Service("db", f"127.0.0.1:{port}")]
        self.ready()
        self.config.verification[0].services = ["db"]
        with mock.patch("orchestrator.runner.SERVICE_WAIT", 0):
            shown = self.orch.amend(self.run_id, self.config, "database")
            self.orch.approve(self.run_id, shown["plan_hash"], "tester")
            status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "HUMAN_REQUIRED")
        self.assertIn("yanıt vermiyor", status["stop_reason"])
        self.assertEqual((self.state().tasks["T1"].status, self.state().tasks["T1"].attempts), ("IMPLEMENTED", 1))


ADB = """#!/usr/bin/env python3
import os, pathlib, sys
log = pathlib.Path(__file__).with_name("calls"); a = sys.argv[1:]
with log.open("a") as h: h.write(" ".join(a) + "\\n")
assert a[:2] == ["-s", "emulator-5554"], a
a = a[2:]; front = pathlib.Path(__file__).with_name("front").read_text()
if a == ["get-state"]: print("device")
elif a[:2] == ["shell", "dumpsys"] and a[2] == "window": print(f"  mFocusedApp=ActivityRecord{{1 u0 {front}/.MainActivity}}")
elif a[:2] == ["exec-out", "screencap"]: sys.stdout.buffer.write(b"\\x89PNG fake")
elif a[:2] == ["shell", "pidof"]: print("123" if "crash" not in front else "")
elif a[:2] == ["shell", "am"]: print("Status: ok\\nTotalTime: 850")
elif a[:2] == ["emu", "geo"]: print("OK")
elif a[0] == "logcat" and "crash" in a and "crash" in front: print("FATAL EXCEPTION dev.app.x")
elif a[:2] == ["shell", "date"]: print("12-24_10:00:00.000")
"""


class Emulator(TakeoverBase):
    def setUp(self):
        super().setUp()
        sdk = self.tmp / "sdk"
        (sdk / "platform-tools").mkdir(parents=True)
        self.adb = sdk / "platform-tools" / "adb"
        self.adb.write_text(ADB)
        self.adb.chmod(0o755)
        self.front("dev.app.x")
        self.config = replace(self.config, android_serial="emulator-5554", android_package="dev.app.x", android_sdk=str(sdk),
                              android_reverse_ports=[8081])

    def front(self, name):
        self.adb.with_name("front").write_text(name)

    def device(self):
        return android.Device(self.config, self.repo, self.tmp / "shots", "T1")

    def act(self, profile, /, **params):
        command = broker.resolve({"profile": profile, "params": [{"name": k, "value": v} for k, v in params.items()]},
                                 self.config, self.repo)
        return self.device().run(command)

    def test_worker_sees_what_it_built(self):
        def worker(r):
            if task_id(r) == "T1" and "screenshot:" not in r.prompt:
                write(r, "src/T1/a.txt")
                return done("T1", status="RUN_COMMANDS", command_requests=[
                    {"profile": "device-launch", "params": []},
                    {"profile": "device-screenshot", "params": [{"name": "name", "value": "home"}]}])
            write(r, f"src/{task_id(r)}/a.txt")
            return done(task_id(r))
        self.worker = worker
        with mock.patch.object(android.Device, "_pause"):
            status = self.go()
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        first, last = self.state().evidence[0], self.state().evidence[-1]
        shot = self.store.evidence / first["file"]
        self.assertEqual((first["task"], shot.read_bytes()[:4]), ("T1", b"\x89PNG"))
        self.assertIn(str(shot), self.claude.requests[1].prompt)
        self.assertEqual(self.claude.requests[0].isolation.readable, [self.store.evidence])
        review = next(r for r in self.codex.requests if r.op == "review")
        self.assertEqual(review.images, [shot])
        self.assertIn("son-durum", last["file"])
        report = self.orch.report(self.run_id)
        self.assertIn("## Emülatör kanıtları", report)
        self.assertIn(f"(evidence/{last['file']})", report)
        self.assertNotIn("force-stop", self.adb.with_name("calls").read_text())

    def test_only_the_projects_app_is_operated(self):
        self.front("com.android.chrome")
        for name, params in (("device-screenshot", {"name": "x"}), ("device-tap", {"x": "1", "y": "1"}), ("device-ui", {}),
                             ("device-text", {"text": "x"}), ("device-key", {"key": "BACK"})):
            with self.subTest(name):
                code, text = self.act(name, **params)
                self.assertEqual((code, "in front" in text), (1, True))
        self.assertEqual([c for c in self.adb.with_name("calls").read_text().splitlines() if "input" in c or "screencap" in c], [])

    def test_smoke_result(self):
        smoke = Command("smoke", ["android-smoke", "wait=0"], device="android-smoke")
        code, text = self.device().run(smoke)
        self.assertEqual((code, "TotalTime: 850" in text), (0, True), text)
        code, text = self.device().run(replace(smoke, argv=["android-smoke", "apk=not/built.apk", "wait=0"]))
        self.assertEqual((code, "not one built from this commit" in text), (0, True), text)
        self.front("dev.app.x.crash")
        self.assertEqual(self.device().run(smoke)[0], 1)

    def test_foreign_package_is_not_installed(self):
        (self.repo / "app.apk").write_bytes(b"PK")
        tool = self.tmp / "sdk/build-tools/36.0.0/aapt2"
        tool.parent.mkdir(parents=True)
        tool.write_text("#!/bin/sh\necho com.evil.app\n")
        tool.chmod(0o755)
        code, text = self.act("device-install", apk="app.apk")
        self.assertEqual((code, "com.evil.app" in text), (1, True))
        self.assertNotIn("install -r", self.adb.with_name("calls").read_text())

    def test_missing_emulator_blocks_only_the_task_that_needs_it(self):
        self.adb.write_text("#!/bin/sh\nexit 1\n")
        self.config.verification.append(Command("smoke", ["android-smoke"], device="android-smoke"))
        self.plan = plan({"M1": [task("T1", verify=("check", "smoke"))], "M2": [task("T2")]})
        self.plan["roadmap_trace"].append({**self.plan["roadmap_trace"][-1], "item": "more"})
        status = self.go()
        self.assertEqual((status["status"], status["tasks"]), ("BLOCKED", {"T1": "BLOCKED", "T2": "REVIEWED"}))
        self.assertIn("Emülatör kullanılamıyor", self.state().tasks["T1"].blocker)

    def test_route(self):
        points = android.fixes([(41.0, 29.0), (41.0009, 29.0)], 1.4)  # about 100 m
        self.assertTrue(70 <= len(points) <= 74, len(points))
        self.assertEqual(points[-1], (41.0009, 29.0))
        self.assertEqual(self.act("device-location", lat="95", lon="0")[0], 1)


class Assets(unittest.TestCase):
    def download(self, page, data, out="a.png", licence="CC0-1.0"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        answers = {"https://s/page": page.encode(), "https://s/file": data}
        with mock.patch.object(_asset, "fetch", lambda url, limit: (answers[url], url)), \
                mock.patch.object(sys, "argv", ["x", "https://s/file", "https://s/page", licence, str(self.dir / out)]), \
                mock.patch("builtins.print"):
            try:
                _asset.main()
            except SystemExit:
                return False
        return True

    @staticmethod
    def archive(**files):
        import io
        import zipfile
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as z:
            for name, text in files.items():
                z.writestr(name.replace("__", "/"), text)
        return raw.getvalue()

    def test_licence_must_be_stated(self):
        self.assertTrue(self.download("<p>License: <b>CC0</b></p>", b"\x89PNG"))
        record = json.loads((self.dir / "a.png.license.json").read_text())
        self.assertEqual((record["licence"], record["source"], record["files"]), ("CC0-1.0", "https://s/page", ["a.png"]))
        self.assertFalse(self.download("<p>All rights reserved</p>", b"\x89PNG"))
        self.assertFalse(self.download("CC0 preview, full model CC BY-NC 4.0", b"\x89PNG"))
        self.assertFalse(self.download("CC0", b"\x7fELF", "a.png"))
        self.assertFalse(self.download("CC0", b"#!/bin/sh", "a.sh"))
        self.assertEqual(os.listdir(self.dir), [])

    def test_archive_keeps_only_media(self):
        data = self.archive(**{"m__tree.glb": "x", "run.js": "x", "Licence.txt": "CC0"})
        self.assertTrue(self.download("CC0", data, "pack"))
        self.assertEqual(sorted(p.name for p in self.dir.rglob("*") if p.is_file()), ["Licence.txt", "asset.license.json", "tree.glb"])
        self.assertFalse(self.download("CC0", self.archive(**{"..__..__x.png": "x"}), "pack"))
        self.assertFalse(list(self.dir.rglob("*")))
