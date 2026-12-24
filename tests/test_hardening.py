"""Ways around the envelope, lost work and endless loops that a review of this program reproduced."""
import shutil
import subprocess
import unittest
from dataclasses import replace
from unittest import mock

from orchestrator.errors import GitError
from orchestrator.gitops import Git
from orchestrator.policy import Command, Gate
from tests.helpers import CHECK, Base, decision, done, failure, git, plan, sequence, task, task_id, verdict, write
from tests.test_autonomy import OPINION, Delegated
from tests.test_management import spec


def asks(*profiles, **fields):
    return done("T1", status="RUN_COMMANDS", command_requests=[{"profile": p, "params": []} for p in profiles], **fields)


class OutsideTheSandbox(Base):
    """What the controller does itself, with the operator's rights, on content that a worker made."""

    def setUp(self):
        super().setUp()
        self.plan = plan({"M1": [task("T1")]})

    def ignore(self, line):
        (self.repo / ".gitignore").write_text(line + "\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "ignore")

    def test_files_are_not_moved_through_a_link_made_by_a_command(self):
        self.ignore("dist/")
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "rc").write_text("operator\n")
        script = ("import os\nos.makedirs('src/T1/dist', exist_ok=True)\nif not os.path.lexists('src/T1/dist/l') and "
                  f"not os.path.exists('src/T1/ok'): os.symlink({str(outside)!r}, 'src/T1/dist/l')\n")
        self.config.verification = [Command("check", ["python3", "-c", "import runpy; runpy.run_path('src/T1/t.py')"], 60)]
        self.worker = sequence(
            lambda r: (write(r, "src/T1/t.py", script), write(r, "src/T1/payload", "worker\n"), asks("check"))[2],
            lambda r: done("T1", files_to_move=[{"source": "src/T1/dist/l", "target": "src/T1/d"},
                                                {"source": "src/T1/payload", "target": "src/T1/d/rc"}]),
            lambda r: (write(r, "src/T1/ok"), done("T1"))[1])
        self.go()
        self.assertEqual({p.name: p.read_text() for p in outside.iterdir()}, {"rc": "operator\n"})
        self.assertIn("sembolik bağ worktree dışına", self.claude.requests[2].prompt)

    def test_repository_in_a_submodule_directory_is_not_entered(self):
        """Git would run `status` inside it, with the filter commands of its own configuration."""
        library, hit = self.tmp / "library", self.tmp / "hit"
        library.mkdir()
        for args in (["init", "-q"], ["commit", "-qm", "x", "--allow-empty"]):
            git(library, *args)
        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(library), "sub")
        git(self.repo, "commit", "-qm", "submodule")
        tree = self.tmp / "tree"
        git(self.repo, "worktree", "add", "-q", str(tree), "-b", "x")
        self.assertEqual((Git(tree).is_dirty(), Git(tree).ignored()), (False, []))  # an empty directory is normal
        inner = tree / "sub"
        (inner / ".gitattributes").write_text("* filter=x\n")
        (inner / "a").write_text("1\n")
        for args in (["init", "-q"], ["add", "a"], ["commit", "-qm", "y"], ["config", "filter.x.clean", f"touch {hit}; cat"]):
            git(inner, *args)
        for name in ("is_dirty", "ignored", "snapshot"):
            (inner / "a").write_text("2\n")
            with self.subTest(name), self.assertRaises(GitError):
                getattr(Git(tree), name)()
        self.assertFalse(hit.exists())
        self.assertFalse(Git(self.repo).is_dirty())  # the operator's own checkout may use its submodules

    def test_protected_file_changes_only_through_its_command(self):
        (self.repo / "package.json").write_text("{}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "package")
        self.plan = plan({"M1": [task("T1", paths=["src/T1/**", "package.json"])]})
        self.config.allow_dependency_changes, self.config.protected_paths = True, ["package.json"]
        self.config.profile = [Command("add", ["npm", "install", "{p}"], params={"p": "package"}, writes=["package.json"],
                                       hosts=["registry.npmjs.org"])]
        self.worker = sequence(
            lambda r: (write(r, "src/T1/new.json", '{"scripts": {}}\n'), asks("git-status", files_to_delete=["package.json"]))[1],
            lambda r: done("T1", files_to_move=[{"source": "src/T1/new.json", "target": "package.json"}]),
            lambda r: done("T1"))
        self.go()
        self.assertEqual(git(self.wt, "show", "HEAD:package.json"), "{}")

    def test_dev_server_of_the_operator_does_not_stop_a_review(self):
        self.ignore(".expo/")
        self.config.host_generated = [".expo"]
        self.reviewer = lambda r: (write(r, ".expo/devices.json"), verdict())[1]
        status = self.go()
        self.assertEqual(status["status"], "ROADMAP_COMPLETE", status["stop_reason"])
        self.reviewer = None


class Evidence(Delegated):
    def test_results_of_several_commands_belong_to_the_tree_they_ran_on(self):
        self.config.profile = [Command("generate", ["python3", "-c", "import pathlib as p; "
                                                    "p.Path('src/T1/a.txt').write_text('good\\n')"], writes=["src/**"])]
        normal = self.worker
        self.worker = lambda r: normal(r) if task_id(r) != "T1" else done("T1") if "exit code" in r.prompt else (
            write(r, "src/T1/a.txt", "bad\n"), asks("generate", "check"))[1]
        self.assertEqual(self.go()["status"], "RELEASE_READY")
        self.assertEqual(git(self.wt, "show", "HEAD:src/T1/a.txt"), "good")
        self.assertEqual(subprocess.run(CHECK, cwd=self.wt, capture_output=True).returncode, 0)

    def test_gate_of_a_new_envelope_is_run(self):
        self.accepter = lambda r: (self.orch.stop_event.set(), failure("transient"))[1]
        self.assertNotEqual(self.go()["status"], "RELEASE_READY")
        config = replace(self.config, verification=[*self.config.verification, Command("audit", ["false"])],
                         gate=[g for g in self.config.gate if g.category != "security"] + [Gate("security", "security", ["audit"])])
        shown = self.orch.amend(self.run_id, config, "security gate")
        self.orch.approve(self.run_id, shown["plan_hash"], "tester")
        self.manage()
        status = self.orch.run(self.run_id)
        self.assertNotEqual(status["status"], "RELEASE_READY")
        self.assertEqual(status["gates"]["security"], "FAIL")


class Questions(Delegated):
    def amended(self, **changes):
        shown = self.orch.amend(self.run_id, replace(self.config, **changes), "x")
        return self.orch.approve(self.run_id, shown["plan_hash"], "tester")

    def test_amendment_closes_only_the_questions_it_settles(self):
        self.config.product_authority, self.config.delegated_requires = "operator", []
        self.reviewer = sequence({**verdict(), "decisions": [
            decision("D1", "HUMAN_REQUIRED", human_category="PAID_SERVICE"),
            decision("D2", "ADD_TASK", [spec("T3", requires=["PERMISSION"])]),
            decision("D3", "ADD_TASK", [spec("T4", "M9", requires=["PERMISSION", "CREDENTIALS"])]),
            decision("D4", "HUMAN_REQUIRED")]}, verdict())
        self.assertEqual(len(self.go()["questions"]), 4)
        status = self.amended(product_authority="delegated", delegated_requires=["PERMISSION"])
        self.assertEqual([q[:4] for q in status["questions"]], ["[D1]", "[D3]", "[D4]"])
        self.manage()
        self.assertEqual(self.orch.run(self.run_id)["status"], "HUMAN_REQUIRED")
        self.orch.answer(self.run_id, "no paid service", "tester")
        self.manage()
        self.assertEqual(self.orch.run(self.run_id)["status"], "RELEASE_READY")


class Loops(Delegated):
    def test_consultations_end(self):
        normal = self.worker
        self.worker = lambda r: OPINION if r.op == "consult" else normal(r)
        numbers = iter(range(200))

        def ask(r):
            if (n := next(numbers)) > 60:
                self.orch.stop_event.set()
            return {**verdict(), "decision": "REPLAN", "guidance": "", "decisions": [decision(f"Q{n}", "CONSULT")]}
        self.reviewer = sequence(lambda r: {k: v for k, v in ask(r).items() if k not in ("decision", "guidance")}, verdict())
        self.manager = lambda r: {k: v for k, v in ask(r).items() if k in ("decision", "guidance", "decisions")}
        self.go()
        self.assertLess(self.ops().count("manage"), 25)
        self.assertLessEqual(self.ops().count("consult"), 20)

    def test_rejections_end(self):
        reviews = []

        def reject(r):
            reviews.append(1)
            if len(reviews) > 30:
                self.orch.stop_event.set()
            return {**verdict(), "decisions": [decision(f"D{len(reviews)}", "REJECT", targets=["T2"])]}
        self.reviewer = reject
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt", f"good {len(self.claude.requests)}\n"), done(task_id(r)))[1]
        self.manage()
        self.go()
        self.assertLess(len(reviews), 12)


class UnfinishedWork(Delegated):
    def setUp(self):
        super().setUp()
        self.plan = plan({"M1": [task("T1")]})
        self.plan["roadmap_trace"].append({**self.plan["roadmap_trace"][-1], "item": "more"})
        self.seen = []

    def files(self, r):
        self.seen.append(sorted(p.name for p in (r.cwd / "src/T1").glob("*")))

    def test_work_that_was_archived_twice_comes_back_twice(self):
        self.config.product_authority, self.config.delegated_requires = "operator", []

        def worker(r):
            self.files(r)
            if len(self.seen) == 1:
                write(r, "src/T1/half.txt")
                return done("T1", status="NEEDS_PERMISSION", permission_request="x")
            if len(self.seen) == 2:
                write(r, "src/T1/more.txt")
                self.orch.stop_event.set()
                return asks("git-status")
            write(r, "src/T1/end.txt")
            return done("T1")
        self.worker, updates = worker, iter(range(9))
        self.manager = lambda r: {"decision": "REPLAN", "guidance": "", "decisions": [decision(
            f"M{(n := next(updates))}", "UPDATE_TASK", [{**spec("T1", "M1"), "description": f"way {n}"}], ["T1"])]}
        self.go()
        for cycles in (5, 6):
            shown = self.orch.amend(self.run_id, replace(self.config, max_quality_cycles=cycles), "x")
            self.orch.approve(self.run_id, shown["plan_hash"], "tester")
            status = self.orch.run(self.run_id)
        self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
        self.assertEqual(self.seen, [[], ["half.txt"], ["half.txt", "more.txt"]])
        self.assertEqual(len(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/orchestrator").split("T1-")) - 1, 2)

    def test_power_loss_while_archiving_loses_nothing(self):
        """Once while an answer is applied and once after a failed check, when no answer is waiting."""
        for case in ("answer", "check"):
            with self.subTest(case):
                self.setUp()
                self.config.max_worker_attempts_per_task = 1

                def worker(r):
                    self.files(r)
                    if len(self.seen) == 1:
                        write(r, "src/T1/half.txt", "bad\n" if case == "check" else "good\n")
                        return done("T1", status="DONE" if case == "check" else "BLOCKED")
                    write(r, "src/T1/half.txt")
                    return done("T1")
                self.worker = worker
                self.decider = lambda r: {"decision": "RETRY_WITH_GUIDANCE", "guidance": "again"}
                disk, restore = self.tmp / "disk", Git.restore

                def power_loss(g, tree):
                    restore(g, tree)
                    if not disk.exists() and tree == g.tree_of("HEAD"):
                        disk.mkdir()
                        shutil.copy(self.store.state_file, disk / "state")
                        shutil.copytree(self.store.results, disk / "results")
                        raise KeyboardInterrupt
                self.ready()
                with mock.patch.object(Git, "restore", power_loss), self.assertRaises(KeyboardInterrupt):
                    self.orch.run(self.run_id)
                shutil.copy(disk / "state", self.store.state_file)
                shutil.rmtree(self.store.results)
                shutil.copytree(disk / "results", self.store.results)
                status = self.orch.run(self.run_id)
                self.assertEqual(status["status"], "RELEASE_READY", status["stop_reason"])
                self.assertEqual(self.seen, [[], ["half.txt"]])


if __name__ == "__main__":
    unittest.main()
