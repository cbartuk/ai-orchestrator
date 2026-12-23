"""Offline two-task run with fake adapters on a throwaway repository. No model, no network."""
from __future__ import annotations

import subprocess
from pathlib import Path

from .adapters.base import AgentRequest
from .adapters.fake import FakeAdapter
from .controller import Orchestrator
from .policy import Command, Config

_TEST = "import unittest\nfrom {m} import {f}\n\n\nclass T(unittest.TestCase):\n" \
        "    def test_it(self):\n        self.assertEqual({f}(2, 3), {r})\n"


def _codex(request: AgentRequest) -> dict:
    if request.op == "plan":
        def task(tid, name, deps):
            return {"id": tid, "title": f"{name} fonksiyonu", "description": f"{name}(a, b) ekle",
                    "dependencies": deps, "allowed_paths": [f"{name}.py", f"test_{name}.py"],
                    "acceptance_criteria": [f"{name} test edilir"], "verification_ids": ["tests"],
                    "risk": "low", "risk_flags": []}
        return {"summary": "Toplama hazır; çarpma ve çıkarma eksik.", "architecture_notes": "Düz modüller.",
                "roadmap_trace": [
                    {"item": "Toplama", "status": "DONE", "evidence": "add.py ve testi var",
                     "evidence_paths": ["add.py"], "task_ids": []},
                    {"item": "Çarpma", "status": "NOT_STARTED", "evidence": "yok", "evidence_paths": [],
                     "task_ids": ["T1"]},
                    {"item": "Çıkarma", "status": "NOT_STARTED", "evidence": "yok", "evidence_paths": [],
                     "task_ids": ["T2"]}],
                "milestones": [{"id": "M1", "title": "Aritmetik", "task_ids": ["T1", "T2"]}],
                "tasks": [task("T1", "mul", []), task("T2", "sub", ["T1"])],
                "proposed_commands": [], "open_questions": []}
    if request.op == "review":
        return {"verdict": "PASS", "summary": "Ölçütler karşılandı.", "findings": []}
    return {"summary": "Bölme eklenebilir.", "items": [
        {"id": "N1", "title": "Bölme", "category": "feature", "priority": "medium",
         "rationale": "Dört işlem tamamlanır", "evidence": "div.py yok",
         "acceptance_criteria": ["Sıfıra bölme test edilir"]}]}


def _claude(request: AgentRequest) -> dict:
    tid, name, sign, value = ("T1", "mul", "*", 6) if '"id": "T1"' in request.prompt else ("T2", "sub", "-", -1)
    (request.cwd / f"{name}.py").write_text(f"def {name}(a, b):\n    return a {sign} b\n")
    (request.cwd / f"test_{name}.py").write_text(_TEST.format(m=name, f=name, r=value))
    return {"task_id": tid, "status": "DONE", "summary": f"{name} eklendi", "changed_paths": [f"{name}.py"],
            "files_to_delete": [], "known_issues": [], "next_action": ""}


def run_demo(base: Path, say=print) -> dict:
    repo = base / "demo-repo"
    repo.mkdir(parents=True)
    (repo / "add.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "test_add.py").write_text(_TEST.format(m="add", f="add", r=5))
    (repo / "ROADMAP.md").write_text("# Yol haritası\n\n- Toplama\n- Çarpma\n- Çıkarma\n")
    git = ["git", "-c", "user.name=demo", "-c", "user.email=demo@localhost", "-c", "commit.gpgsign=false"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "baseline"]):
        subprocess.run([*git, *args], cwd=repo, check=True)
    config = Config(worktree_root=str(base / "worktrees"),
                    verification=[Command("tests", ["python3", "-m", "unittest", "-q"], 60)])
    orch = Orchestrator(base / "state", say=say, adapter_factory=lambda _: {
        "codex": FakeAdapter("codex", _codex), "claude": FakeAdapter("claude", _claude)})
    planned = orch.create_plan(repo, repo / "ROADMAP.md", config, goal="Demo aritmetik kütüphanesi")
    shown = orch.preview(planned["run_id"])
    say(shown["text"])
    orch.approve(planned["run_id"], shown["plan_hash"], "demo (sahte onay)")
    return orch.run(planned["run_id"])
