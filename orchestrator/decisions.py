"""Applies the architect's typed management decisions to the technical plan.

A batch is checked as a whole against the current plan, the task states and the approved envelope. It is
accepted completely, as one new plan revision, or not at all. Nothing here interprets prose: a decision
that needs human authority becomes a question instead of a change.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field

from .gitops import Git
from .plan import QUALITY_ROW, plan_problems
from .policy import HUMAN_ONLY, RISKS, Config, is_safe_relative
from .state import RunState, canonical_hash

OPEN = ("PENDING", "IMPLEMENTING", "NEEDS_REPAIR", "AWAITING_DECISION", "BLOCKED")
DONE = ("VERIFIED", "REVIEWED")
MAX_CONSULTS = 20   # per run
_SPEC = ("id", "title", "description", "dependencies", "allowed_paths", "acceptance_criteria", "verification_ids",
         "risk", "risk_flags")


@dataclass
class Outcome:
    plan: dict
    problems: list[str] = field(default_factory=list)
    accepted: list[dict] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    effects: list[tuple[str, str, str]] = field(default_factory=list)   # (action, task id, text)
    lineage: dict[str, tuple[str, int]] = field(default_factory=dict)   # new task -> (decision, replans)


def dependents(plan: dict, ids: set[str]) -> set[str]:
    """Tasks that directly or indirectly build on ids (without ids themselves)."""
    out, frontier = set(), set(ids)
    while frontier:
        frontier = {t["id"] for t in plan["tasks"] if frontier & set(t["dependencies"])} - out - ids
        out |= frontier
    return out


def evaluate(plan: dict, payload: dict, st: RunState, config: Config, git: Git) -> Outcome:
    out = Outcome(copy.deepcopy(plan))
    hashes = {}
    fresh = []
    for decision in payload["decisions"]:
        did, digest = decision["decision_id"], canonical_hash(decision)
        if hashes.setdefault(did, digest) != digest or sum(d["decision_id"] == did for d in payload["decisions"]) > 1:
            out.problems.append(f"{did}: decision id used twice in one answer")
        elif st.decisions.get(did) == digest:
            continue  # the same answer again, e.g. after a crash: already applied
        elif did in st.decisions:
            out.problems.append(f"{did}: decision id was already used for a different decision")
        else:
            fresh.append(decision)
    if not fresh or out.problems:
        return out
    if not config.dynamic_planning:
        out.problems.append("dynamic planning is disabled by the approved envelope")
    if payload["base_revision"] != st.plan_revision:
        out.problems.append(f"stale base_revision {payload['base_revision']}; the current plan revision is "
                            f"{st.plan_revision}")
    if out.problems:
        return out
    batch = _Batch(out, st, config, git)
    for decision in fresh:
        if not decision["rationale"].strip():
            out.problems.append(f"{decision['decision_id']}: rationale is empty")
        elif problem := _own_decision(decision, config):
            out.problems.append(f"{decision['decision_id']}: {problem}")
        elif question := _needs_human(decision, config):
            out.questions.append(f"[{decision['decision_id']}] {question}")
        else:
            getattr(batch, decision["type"].lower())(decision)
        out.accepted.append(decision)
    if not out.problems:
        new = out.plan
        new["milestones"] = [m for m in new["milestones"] if m["task_ids"]]
        new["roadmap_trace"] = [r for r in new["roadmap_trace"] if r["id"] != QUALITY_ROW or r["task_ids"]]
        out.problems += plan_problems(new, config, git, st.head, check_evidence=False)
        known = {t["id"] for t in new["tasks"]}
        new["priority"] = [t for t in new["priority"] if t in known]
    return out


def human_categories(config: Config) -> list[str]:
    """What still needs the operator. The rest was delegated, or is enforced by the envelope anyway."""
    return [c for c in HUMAN_ONLY if c not in config.delegated_requires]


def settled(question: str, config: Config) -> bool:
    """Whether everything that this recorded question asks for is now approved or delegated. When in doubt: no."""
    asked, reason, _ = question.partition(" Gerekçe: ")
    named = {c for c, label in HUMAN_ONLY.items() if label in asked}
    reserved = set(human_categories(config)) - ({"NEW_DEPENDENCY"} if config.allow_dependency_changes else set())
    return bool(reason and named) and not named & reserved and "özerk sınır" not in asked


def _own_decision(decision: dict, config: Config) -> str | None:
    """With delegated authority a question to the operator must name a reason that is really theirs."""
    if config.product_authority != "delegated" or decision["type"] != "HUMAN_REQUIRED" \
            or decision["human_category"] in human_categories(config):
        return None
    return (f"HUMAN_REQUIRED with human_category {decision['human_category']} is yours to decide: the operator delegated "
            "product, design, balance, technical and tooling decisions inside the current vision. Decide it, state the "
            f"reason, and go on. Only these need the operator: {', '.join(human_categories(config))}")


def _needs_human(decision: dict, config: Config) -> str | None:
    if decision["type"] == "HUMAN_REQUIRED":
        label = HUMAN_ONLY.get(decision["human_category"])
        return (f"{label}. Gerekçe: " if label else "") + \
            f"{decision['rationale']} (görevler: {', '.join(decision['task_ids']) or '-'})"
    for task in decision["tasks"]:
        reasons = [HUMAN_ONLY[r] for r in task["requires"] if r not in config.delegated_requires
                   and not (r == "NEW_DEPENDENCY" and config.allow_dependency_changes)]
        if RISKS.index(task["risk"]) > RISKS.index(config.autonomous_risk):
            reasons.append(f"risk={task['risk']} (özerk sınır {config.autonomous_risk})")
        if reasons:
            return f"{task['id']} {task['title']!r} insan yetkisi istiyor: {'; '.join(reasons)}. " \
                   f"Gerekçe: {decision['rationale']}"
    return None


class _Batch:
    def __init__(self, out: Outcome, st: RunState, config: Config, git: Git):
        self.out, self.plan, self.st, self.config, self.git = out, out.plan, st, config, git

    def _bad(self, decision: dict, text: str) -> None:
        self.out.problems.append(f"{decision['decision_id']} ({decision['type']}): {text}")

    def _spec(self, tid: str) -> dict | None:
        return next((t for t in self.plan["tasks"] if t["id"] == tid), None)

    def _milestone(self, tid: str) -> dict:
        return next(m for m in self.plan["milestones"] if tid in m["task_ids"])

    def _closed(self, mid: str, ignore: set[str] = frozenset()) -> bool:
        """A milestone whose review has begun must not change its content."""
        members = next(m["task_ids"] for m in self.plan["milestones"] if m["id"] == mid)
        states = [self.st.tasks[t].status for t in members if t in self.st.tasks and t not in ignore]
        return f"milestone:{mid}" in self.st.reviews or bool(states) and all(s == "REVIEWED" for s in states)

    def _targets(self, decision: dict, allowed: tuple[str, ...], exactly_one: bool = False) -> list[str]:
        ids = decision["task_ids"]
        if not ids or exactly_one and len(ids) != 1:
            self._bad(decision, "needs exactly one task id" if exactly_one else "needs task_ids")
            return []
        for tid in ids:
            state = self.st.tasks.get(tid)
            if self._spec(tid) is None or state is None:
                self._bad(decision, f"unknown task {tid}")
            elif state.status not in allowed:
                self._bad(decision, f"task {tid} is {state.status}; {decision['type']} accepts: {', '.join(allowed)}"
                          + (". Finished work is sent back with REJECT, or held with BLOCKED while something other "
                             "than its code is missing" if state.status in DONE else ""))
            else:
                continue
            return []
        return ids

    def _replannable(self, decision: dict, tid: str) -> bool:
        if self.st.tasks[tid].replans >= self.config.max_replans_per_task:
            self._bad(decision, f"task {tid} was already re-planned {self.st.tasks[tid].replans} times without "
                                "success; use BLOCKED or HUMAN_REQUIRED")
            return False
        return True

    def _insert(self, decision: dict, task: dict, replans: int = 0) -> bool:
        tid = task["id"]
        if self._spec(tid) or tid in self.st.tasks or any(c["id"] == tid for c in self.plan["cancelled"]):
            self._bad(decision, f"task id {tid} already exists")
            return False
        rows = {r["id"]: r for r in self.plan["roadmap_trace"]}
        if unknown := set(task["requirement_ids"]) - set(rows) - {QUALITY_ROW}:
            self._bad(decision, f"task {tid}: unknown requirement ids {sorted(unknown)}")
            return False
        mid = task["milestone_id"]
        milestone = next((m for m in self.plan["milestones"] if m["id"] == mid), None)
        if milestone is None:
            milestone = {"id": mid, "title": task["milestone_title"] or mid, "task_ids": []}
            self.plan["milestones"].append(milestone)
        elif milestone["task_ids"] and self._closed(mid):
            self._bad(decision, f"milestone {mid} is already under review or reviewed; use a new milestone id")
            return False
        milestone["task_ids"].append(tid)
        self.plan["tasks"].append({k: task[k] for k in _SPEC})
        for rid in task["requirement_ids"] or [QUALITY_ROW]:
            if rid == QUALITY_ROW and rid not in rows:
                rows[rid] = {"id": rid, "item": "[KALİTE] Yayın kalitesi için eklenen teknik işler",
                             "status": "PARTIAL", "evidence": "dinamik plan", "evidence_paths": [], "task_ids": []}
                self.plan["roadmap_trace"].append(rows[rid])
            row = rows[rid]
            if row["status"] in ("DONE", "BLOCKED"):
                if not decision["evidence"].strip():
                    self._bad(decision, f"requirement {rid} is {row['status']}; evidence is needed to reopen it")
                    return False
                row["status"], row["reopened_by"] = "PARTIAL", decision["decision_id"]
            row["task_ids"].append(tid)
        self.out.effects.append(("add", tid, decision["rationale"]))
        self.out.lineage[tid] = (decision["decision_id"], replans)
        return True

    # --- one method per decision type ------------------------------------------------------

    def add_task(self, decision: dict) -> None:
        if not decision["tasks"]:
            return self._bad(decision, "contains no task")
        for task in decision["tasks"]:
            if not self._insert(decision, task):
                return

    def _weakened(self, old: dict, new: list[dict]) -> str | None:
        criteria = {c for t in new for c in t["acceptance_criteria"]}
        if lost := [c for c in old["acceptance_criteria"] if c not in criteria]:
            return f"acceptance criteria of {old['id']} must be kept verbatim; missing: {lost}"
        if lost := set(old["verification_ids"]) - {v for t in new for v in t["verification_ids"]}:
            return f"verification ids of {old['id']} must be kept; missing: {sorted(lost)}"
        if max(RISKS.index(t["risk"]) for t in new) < RISKS.index(old["risk"]):
            return f"the risk of {old['id']} cannot be lowered; that would skip a review"
        return None

    def update_task(self, decision: dict) -> None:
        for tid in self._targets(decision, OPEN, exactly_one=True):
            old, state = self._spec(tid), self.st.tasks[tid]
            if len(decision["tasks"]) != 1 or decision["tasks"][0]["id"] != tid:
                return self._bad(decision, "needs exactly one complete task with the same id")
            new = decision["tasks"][0]
            if new["milestone_id"] != self._milestone(tid)["id"]:
                return self._bad(decision, "an update cannot move the task to another milestone")
            if problem := self._weakened(old, [new]):
                return self._bad(decision, problem)
            tried = state.total_attempts > 0 or state.status in ("BLOCKED", "AWAITING_DECISION")
            if tried and not self._replannable(decision, tid):
                return
            if state.held and all(old[k] == new[k] for k in ("description", "acceptance_criteria", "allowed_paths")):
                old.update({k: new[k] for k in _SPEC})
                self.out.effects.append(("release", tid, decision["rationale"]))  # only the evidence was missing
                continue
            old.update({k: new[k] for k in _SPEC})
            self.out.effects.append(("replan" if tried else "update", tid, decision["rationale"]))

    def split_task(self, decision: dict) -> None:
        for tid in self._targets(decision, OPEN, exactly_one=True):
            old, state, milestone = self._spec(tid), self.st.tasks[tid], self._milestone(tid)
            if len(decision["tasks"]) < 2:
                return self._bad(decision, "needs at least two tasks")
            if state.commits:
                return self._bad(decision, f"task {tid} already has commits; update it or add tasks")
            if not self._replannable(decision, tid):
                return
            if problem := self._weakened(old, decision["tasks"]):
                return self._bad(decision, problem)
            rows = [r for r in self.plan["roadmap_trace"] if tid in r["task_ids"]]
            position = milestone["task_ids"].index(tid)
            self._drop(decision, tid, [t["id"] for t in decision["tasks"]])
            for task in decision["tasks"]:
                covered = {**task, "requirement_ids": list(dict.fromkeys(
                    [*task["requirement_ids"], *(r["id"] for r in rows)])), "milestone_id": milestone["id"]}
                if not self._insert(decision, covered, state.replans + 1):
                    return
            new = [t["id"] for t in decision["tasks"]]
            milestone["task_ids"] = [t for t in milestone["task_ids"] if t not in new]
            milestone["task_ids"][position:position] = new
            for other in self.plan["tasks"]:
                if tid in other["dependencies"]:
                    other["dependencies"] = [d for d in other["dependencies"] if d != tid] + new

    def _drop(self, decision: dict, tid: str, superseded_by: list[str]) -> None:
        spec = self._spec(tid)
        self.plan["cancelled"].append({"id": tid, "title": spec["title"], "reason": decision["rationale"],
                                       "decision_id": decision["decision_id"], "superseded_by": superseded_by})
        self.plan["tasks"].remove(spec)
        self._milestone(tid)["task_ids"].remove(tid)
        for row in self.plan["roadmap_trace"]:
            row["task_ids"] = [t for t in row["task_ids"] if t != tid]
        self.out.effects.append(("cancel", tid, decision["rationale"]))

    def cancel_task(self, decision: dict) -> None:
        for tid in self._targets(decision, OPEN):
            if self.st.tasks[tid].commits:
                return self._bad(decision, f"task {tid} already has commits")
            if users := [t["id"] for t in self.plan["tasks"] if tid in t["dependencies"]
                         and t["id"] not in decision["task_ids"]]:
                return self._bad(decision, f"tasks {users} depend on {tid}")
            for row in self.plan["roadmap_trace"]:
                if row["id"] != QUALITY_ROW and tid in row["task_ids"] and not set(row["task_ids"]) - set(decision["task_ids"]):
                    paths = decision["evidence_paths"]
                    if not decision["evidence"].strip() or not paths or not all(
                            is_safe_relative(p) and self.git.exists(self.st.head, p) for p in paths):
                        return self._bad(decision, f"cancelling {tid} would drop requirement {row['id']}; add a "
                                                   "replacement task first or prove with evidence and existing "
                                                   "evidence_paths that it is already satisfied")
                    row.update(status="DONE", evidence=decision["evidence"], evidence_paths=paths,
                               skipped_by=decision["decision_id"])
            self._drop(decision, tid, [])

    def reprioritize(self, decision: dict) -> None:
        known = {t["id"] for t in self.plan["tasks"]}
        order = decision["order"]
        if not order or len(set(order)) != len(order) or set(order) - known:
            return self._bad(decision, "order must list existing task ids once")
        self.plan["priority"] = order + [t for t in self.plan["priority"] if t not in order]

    def reject(self, decision: dict) -> None:
        for tid in self._targets(decision, DONE):
            if self._replannable(decision, tid):
                self.out.effects.append(("reject", tid, decision["rationale"]))

    def accept(self, decision: dict) -> None:
        self._targets(decision, DONE)  # recorded only: the review gate itself is not a model decision

    def blocked(self, decision: dict) -> None:
        """Finished work can be held as well, e.g. because evidence for it cannot be produced yet."""
        for tid in self._targets(decision, OPEN + DONE):
            self.out.effects.append(("hold" if self.st.tasks[tid].status in DONE else "block", tid,
                                     decision["rationale"]))

    def consult(self, decision: dict) -> None:
        if len(self.st.consults) + sum(e[0] == "consult" for e in self.out.effects) >= MAX_CONSULTS:
            return self._bad(decision, f"all {MAX_CONSULTS} consultations of this run are used; decide yourself")
        self.out.effects.append(("consult", decision["decision_id"], decision["rationale"]))
