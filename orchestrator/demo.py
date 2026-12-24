"""Offline runs with fake adapters on a throwaway repository. No model, no network.

run_demo: plan, approve, two tasks. run_takeover_demo: two imported (invented) conversations, a command
round trip, a review repair, a dynamically added task, a failing release gate and the final acceptance.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .adapters.base import AgentRequest
from .adapters.fake import FakeAdapter
from .controller import Orchestrator
from .gitops import Git
from .policy import GATE_CATEGORIES, Command, Config, Gate
from .takeover import encode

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
                "proposed_commands": [], "open_questions": [], "scope_conflicts": []}
    if request.op == "review":
        return {"verdict": "PASS", "summary": "Ölçütler karşılandı.", "findings": [], "base_revision": 1,
                "decisions": []}
    return {"summary": "Bölme eklenebilir.", "items": [
        {"id": "N1", "title": "Bölme", "category": "feature", "priority": "medium",
         "rationale": "Dört işlem tamamlanır", "evidence": "div.py yok",
         "acceptance_criteria": ["Sıfıra bölme test edilir"]}]}


def _claude(request: AgentRequest) -> dict:
    tid, name, sign, value = ("T1", "mul", "*", 6) if '"id": "T1"' in request.prompt else ("T2", "sub", "-", -1)
    (request.cwd / f"{name}.py").write_text(f"def {name}(a, b):\n    return a {sign} b\n")
    (request.cwd / f"test_{name}.py").write_text(_TEST.format(m=name, f=name, r=value))
    return _done(tid, f"{name} eklendi", [f"{name}.py"])


def _done(tid: str, summary: str, paths: list[str], **extra) -> dict:
    return {"task_id": tid, "status": "DONE", "summary": summary, "changed_paths": paths, "files_to_delete": [],
            "files_to_move": [], "command_requests": [], "permission_request": "", "known_issues": [],
            "next_action": "", **extra}


def _repository(base: Path, files: dict[str, str]) -> Path:
    repo = base / "demo-repo"
    repo.mkdir(parents=True)
    (repo / "add.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "test_add.py").write_text(_TEST.format(m="add", f="add", r=5))
    (repo / "ROADMAP.md").write_text("# Yol haritası\n\n- Toplama\n- Çarpma\n- Çıkarma\n")
    for name, text in files.items():
        (repo / name).write_text(text)
    git = ["git", "-c", "user.name=demo", "-c", "user.email=demo@localhost", "-c", "commit.gpgsign=false"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "baseline"]):
        subprocess.run([*git, *args], cwd=repo, check=True)
    return repo


def run_demo(base: Path, say=print) -> dict:
    repo = _repository(base, {})
    config = Config(worktree_root=str(base / "worktrees"),
                    verification=[Command("tests", ["python3", "-m", "unittest", "-q"], 60)])
    orch = Orchestrator(base / "state", say=say, adapter_factory=lambda _: {
        "codex": FakeAdapter("codex", _codex), "claude": FakeAdapter("claude", _claude)})
    planned = orch.create_plan(repo, repo / "ROADMAP.md", config, goal="Demo aritmetik kütüphanesi")
    shown = orch.preview(planned["run_id"])
    say(shown["text"])
    orch.approve(planned["run_id"], shown["plan_hash"], "demo (sahte onay)")
    return orch.run(planned["run_id"])


# --- V3: takeover ------------------------------------------------------------------------------

_CODEX_ID, _CLAUDE_ID = "00000000-0000-4000-8000-00000000c0de", "00000000-0000-4000-8000-00000000c1a0"
_STYLE = """import pathlib, sys
files = [p for p in pathlib.Path(".").glob("*.py") if p.name != "check_style.py"]
bad = [p.name for p in files if "GECICI" in p.read_text()]
print("kontrol edilen dosya:", len(files))
print("geçici işaret kalan dosyalar:", bad)
sys.exit(bool(bad))
"""


class _Script:
    """Scripted architect and developer. They only see what the real ones would see: prompt and worktree."""

    def __init__(self):
        self.reviews = 0
        self.asked = False

    def codex(self, request: AgentRequest) -> dict:
        def spec(tid, title, paths, milestone, name, requirement="", **extra):
            return {"id": tid, "title": title, "description": title, "dependencies": [], "allowed_paths": paths,
                    "acceptance_criteria": [f"{title}: test edilir"], "verification_ids": ["tests"], "risk": "low",
                    "risk_flags": [], "milestone_id": milestone, "milestone_title": name,
                    "requirement_ids": [requirement] if requirement else [], "requires": [], **extra}

        def decide(did, task, why):
            return {"decision_id": did, "type": "ADD_TASK", "rationale": why, "evidence": "git diff",
                    "task_ids": [], "tasks": [task], "order": [], "evidence_paths": [], "human_category": "NONE"}
        if request.op == "reconcile":
            return _codex(AgentRequest("plan", "", request.cwd, "plan", 0, request.log_base))
        revision = int(m[1]) if (m := re.search(r"base_revision must be (\d+)", request.prompt)) else 0
        if request.op == "review":
            self.reviews += 1
            if self.reviews == 1:
                return {"verdict": "CHANGES_REQUIRED", "summary": "Çıkarma yalnızca bir örnekle test edilmiş.",
                        "base_revision": revision, "decisions": [], "findings": [
                            {"task_id": "T2", "severity": "major", "file": "test_sub.py",
                             "description": "Negatif sayılar test edilmiyor", "required_change": "Test ekle"}]}
            added = [decide("D-USAGE", spec("T3", "Kullanım belgesi", ["USAGE.md"], "M2", "Belgeler"),
                            "Yeni işlevler belgelenmemiş")] if self.reviews == 2 else []
            return {"verdict": "PASS", "summary": "Ölçütler karşılandı.", "findings": [],
                    "base_revision": revision, "decisions": added}
        if request.op == "acceptance":
            return self._accept(request, revision, spec, decide)
        return _codex(request)

    @staticmethod
    def _accept(request: AgentRequest, revision: int, spec, decide) -> dict:
        def tagged(name):
            return json.loads(re.search(rf"<{name}>\n(.*?)\n</{name}>", request.prompt, re.S)[1])
        gates, audit = tagged("gate_results"), tagged("audit")
        failed = [g["id"] for g in gates if g["status"] == "FAIL"]
        criteria = [{"id": c, "status": "MET", "evidence": "Birim testleri geçti", "evidence_refs": ["unit"]}
                    for c in tagged("criteria")]
        findings = [{**{k: f[k] for k in ("id", "severity", "category", "file", "description")},
                     "resolution": "OPEN", "reason": "", "evidence_refs": [], "code_evidence": []}
                    for f in audit["findings"]]
        if not failed and "<open_findings>" in request.prompt:
            head = Git(request.cwd).head()  # the last commit is the repair
            findings += [{**{k: v for k, v in f.items() if k != "found_head"}, "resolution": "RESOLVED",
                          "reason": "İşaret kaldırıldı, lint kapısı geçti", "evidence_refs": [head, "lint"],
                          "code_evidence": []} for f in tagged("open_findings")]
        if failed:
            fix = decide("D-FIX", spec("T4", "Geçici işareti kaldır", ["mul.py"], "M3", "Kalite onarımı"),
                         f"Kapı başarısız: {failed}")
            return {"verdict": "CHANGES_REQUIRED", "summary": "Zorunlu bir kapı geçmiyor.", "criteria": criteria,
                    "findings": findings, "base_revision": revision, "decisions": [fix]}
        return {"verdict": "ACCEPT", "summary": "Bütün kapılar ve ölçütler karşılandı.", "criteria": criteria,
                "findings": findings, "base_revision": revision, "decisions": []}

    def claude(self, request: AgentRequest) -> dict:
        root = request.cwd
        if request.op == "audit":
            left = "GECICI" in (root / "mul.py").read_text()
            return {"summary": "Depo tarandı.", "checked_areas": ["hesap", "testler"], "findings": [
                {"id": "A1", "severity": "high", "category": "leftover", "file": "mul.py",
                 "description": "Geçici işaret kalmış", "recommendation": "Kaldır"}] if left else []}
        tid = request.log_base.name.rsplit("implement-", 1)[1]
        if tid == "T1" and not self.asked:
            self.asked = True
            (root / "mul.py").write_text("# GECICI\ndef mul(a, b):\n    return a * b\n")
            (root / "test_mul.py").write_text(_TEST.format(m="mul", f="mul", r=6))
            return _done(tid, "Testleri çalıştırıp sonucu göreceğim", ["mul.py"], status="RUN_COMMANDS",
                         command_requests=[{"profile": "tests", "params": []}])
        if tid == "T1":
            return _done(tid, "mul eklendi, istenen testler geçti", ["mul.py"])
        if tid == "T2" and "Negatif" in request.prompt:
            text = _TEST.format(m="sub", f="sub", r=-1) + "        self.assertEqual(sub(-2, -3), 1)\n"
            (root / "test_sub.py").write_text(text)
            return _done(tid, "Negatif sayı testi eklendi", ["test_sub.py"])
        if tid == "T2":
            (root / "sub.py").write_text("def sub(a, b):\n    return a - b\n")
            (root / "test_sub.py").write_text(_TEST.format(m="sub", f="sub", r=-1))
            return _done(tid, "sub eklendi", ["sub.py"])
        if tid == "T3":
            (root / "USAGE.md").write_text("mul(a, b) çarpar, sub(a, b) çıkarır.\n")
            return _done(tid, "Belge eklendi", ["USAGE.md"])
        (root / "mul.py").write_text("def mul(a, b):\n    return a * b\n")
        return _done(tid, "Geçici işaret kaldırıldı", ["mul.py"])


def run_takeover_demo(base: Path, say=print) -> dict:
    repo = _repository(base, {"check_style.py": _STYLE,
                              "PLAN.md": "# Önceki plan\n\n- [x] Toplama\n- [ ] Çarpma\n- [ ] Çıkarma\n",
                              "DECISIONS.md": "# Kararlar\n\n- Her işlev kendi modülünde durur.\n"})
    home = base / "home"  # invented conversations; the real ones of this account are never looked at
    claude = home / ".claude" / "projects" / encode(repo) / f"{_CLAUDE_ID}.jsonl"
    codex = home / ".codex" / "sessions" / "2026" / "01" / "01" / f"rollout-2026-01-01T00-00-00-{_CODEX_ID}.jsonl"
    for path, first in ((claude, {}), (codex, {"type": "session_meta", "payload": {"id": _CODEX_ID, "cwd": str(repo)}})):
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(first) + "\n")
    measured = [Gate("unit", "unit", ["tests"]), Gate("functional", "functional", ["tests"]),
                Gate("lint", "lint", ["style"], metric=r"kontrol edilen dosya: (\d+)", minimum=2)]
    others = [Gate(c, c, not_applicable="Demo: derleme, ağ veya arayüz içermeyen saf Python modülleri")
              for c in GATE_CATEGORIES if c not in ("unit", "functional", "lint")]
    config = Config(worktree_root=str(base / "worktrees"), gate=measured + others,
                    product_acceptance=["Dört işlemden üçü doğru sonuç verir"], out_of_scope=["Bölme"],
                    protected_paths=["check_style.py"],
                    verification=[Command("tests", ["python3", "-m", "unittest", "-q"], 60),
                                  Command("style", ["python3", "check_style.py"], 60)])
    script = _Script()
    orch = Orchestrator(base / "state", say=say, env={"HOME": str(home)}, adapter_factory=lambda _: {
        "codex": FakeAdapter("codex", script.codex), "claude": FakeAdapter("claude", script.claude)})
    found = {s["provider"]: s["id"] for s in orch.sessions(repo)}
    say(f"Bulunan (uydurma) oturumlar: {found}")
    imported = orch.import_project(repo, repo / "ROADMAP.md", config, goal="Demo aritmetik kütüphanesi",
                                   sessions={name: (sid, None) for name, sid in found.items()},
                                   documents=[("existing_plan", repo / "PLAN.md"),
                                              ("decision_record", repo / "DECISIONS.md")])
    shown = orch.preview(imported["run_id"])
    say(shown["text"])
    orch.approve(imported["run_id"], shown["plan_hash"], "demo (sahte onay)", sessions_closed=True)
    return orch.run(imported["run_id"])
