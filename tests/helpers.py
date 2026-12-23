"""Fake repository, scripted providers and simulated clock. Nothing here calls a model or network."""
from __future__ import annotations

import os
import random
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from orchestrator.adapters.base import AgentRequest, AgentResult
from orchestrator.adapters.fake import FakeAdapter
from orchestrator.controller import Orchestrator
from orchestrator.errors import Interrupted
from orchestrator.policy import Command, Config
from orchestrator.quota import ErrorInfo

T0 = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self):
        self.time = T0
        self.sleeps: list[float] = []
        self.on_sleep = None

    def now(self):
        return self.time

    def sleep_until(self, target, should_stop):
        if self.on_sleep:
            self.on_sleep(target)
        if should_stop():
            raise Interrupted("stop")
        self.sleeps.append((target - self.time).total_seconds())
        self.time = max(self.time, target)


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "commit.gpgsign=false",
                           *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def task(tid, deps=(), risk="low", paths=None, verify=("check",)):
    return {"id": tid, "title": f"title {tid}", "description": "d", "dependencies": list(deps),
            "allowed_paths": paths or [f"src/{tid}/**"], "acceptance_criteria": ["works"],
            "verification_ids": list(verify), "risk": risk, "risk_flags": []}


def plan(milestones: dict[str, list[dict]], done=("README.md",)):
    tasks = [t for ts in milestones.values() for t in ts]
    trace = [{"item": f"item {t['id']}", "status": "NOT_STARTED", "evidence": "none", "evidence_paths": [],
              "task_ids": [t["id"]]} for t in tasks]
    trace.append({"item": "existing", "status": "DONE", "evidence": "present", "evidence_paths": list(done),
                  "task_ids": []})
    return {"summary": "s", "architecture_notes": "a", "roadmap_trace": trace,
            "milestones": [{"id": m, "title": f"ms {m}", "task_ids": [t["id"] for t in ts]}
                           for m, ts in milestones.items()],
            "tasks": tasks, "proposed_commands": [], "open_questions": []}


def done(tid, **extra):
    return {"task_id": tid, "status": "DONE", "summary": "ok", "changed_paths": [], "files_to_delete": [],
            "known_issues": [], "next_action": "", **extra}


def verdict(value="PASS", *findings):
    return {"verdict": value, "summary": "r", "findings": [
        {"task_id": t, "severity": s, "file": "f", "description": "bad", "required_change": "fix it"}
        for t, s in findings]}


def failure(kind, reset=None, message="err", **extra):
    return AgentResult(error=ErrorInfo(kind, message, reset), **extra)


def write(request: AgentRequest, path: str, text: str = "good\n"):
    target = request.cwd / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


def task_id(request: AgentRequest) -> str:
    return request.log_base.name.rsplit("implement-", 1)[1]


NEXT = {"summary": "next", "items": [{"id": "N1", "title": "n", "category": "quality", "priority": "low",
                                      "rationale": "r", "evidence": "e", "acceptance_criteria": ["c"]}]}

# Fails if any file under src contains the word "bad".
CHECK = ["python3", "-c", "import pathlib,sys; "
         "b=[str(p) for p in pathlib.Path('src').rglob('*') if p.is_file() and 'bad' in p.read_text()]; "
         "print('files', b); sys.exit(bool(b))"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="orch-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("existing\n")
        (self.repo / "ROADMAP.md").write_text("# Roadmap\n- existing\n- more\n")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "old.txt").write_text("fine\n")
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        self.clock = FakeClock()
        self.plan = plan({"M1": [task("T1"), task("T2", ["T1"])]})
        self.config = Config(worktree_root=str(self.tmp / "wt"), verification=[Command("check", CHECK, 60)])
        self.worker = lambda r: (write(r, f"src/{task_id(r)}/a.txt"), done(task_id(r)))[1]
        self.reviewer = lambda r: verdict()
        self.decider = lambda r: {"decision": "BLOCKED", "guidance": "no"}
        self.planner = lambda r: self.plan
        self.proposer = lambda r: NEXT
        self.codex = FakeAdapter("codex", lambda r: {
            "plan": self.planner, "review": self.reviewer, "decision": self.decider,
            "next_level": self.proposer}[r.op](r))
        self.claude = FakeAdapter("claude", lambda r: self.worker(r))
        self.orch = self.new_orchestrator()

    def new_orchestrator(self):
        orch = Orchestrator(self.tmp / "state", clock=self.clock,
                            adapter_factory=lambda c: {"codex": self.codex, "claude": self.claude})
        original = orch._runner
        orch._runner = lambda *a, **k: _seeded(original(*a, **k))
        return orch

    def make_plan(self, **kw):
        status = self.orch.create_plan(self.repo, self.repo / "ROADMAP.md", self.config, **kw)
        self.run_id = status["run_id"]
        self.store = self.orch.store(self.run_id)
        self.wt = Path(status["worktree"])
        return status

    def ready(self):
        status = self.make_plan()
        self.assertEqual(status["status"], "WAIT_FOR_HUMAN_APPROVAL", status["stop_reason"])
        self.orch.approve(self.run_id, status["plan_hash"], "tester")

    def go(self, **kw):
        self.ready()
        return self.orch.run(self.run_id, **kw)

    def ops(self):
        return [e["op"] for e in self.store.events() if e["event"] == "call"]

    def state(self):
        return self.store.load()

    def edit_state(self, change):
        state = self.store.load()
        change(state)
        self.store.save(state)


def _seeded(runner):
    runner.rng = random.Random(1)
    return runner


def sequence(*steps):
    """Handler that plays steps in order and repeats the last one."""
    items = list(steps)

    def handler(request):
        step = items.pop(0) if len(items) > 1 else items[0]
        return step(request) if callable(step) else step
    return handler


def hours(n):
    return T0 + timedelta(hours=n)


def executable(path: Path, text: str) -> str:
    path.write_text(text)
    os.chmod(path, 0o755)
    return str(path)
