"""Compact canonical memory of a run, derived only from persisted state.

It replaces conversation history when a session has to be continued in a new one, so a handoff never
copies transcripts between models.
"""
from __future__ import annotations

import json

from .gates import obligations
from .policy import Config
from .state import RunState, RunStore, atomic_write


def build(st: RunState, plan: dict, config: Config) -> dict:
    titles = {t["id"]: t["title"] for t in plan.get("tasks", [])}
    current = [t.id for t in st.tasks.values() if t.status in ("IMPLEMENTING", "NEEDS_REPAIR", "IMPLEMENTED")]
    return {
        "goal": st.goal[:2000], "baseline": st.baseline_commit, "head": st.head, "branch": st.branch,
        "constraints": {"allowed_paths": config.allowed_paths, "out_of_scope": config.out_of_scope,
                        "protected_paths": config.protected_paths,
                        "dependency_changes": config.allow_dependency_changes},
        "product_acceptance": config.product_acceptance,
        "architecture_notes": plan.get("architecture_notes", "")[:4000],
        "plan_revision": st.plan_revision,
        "operator_answers": st.answers,
        "obligations": [{k: o[k] for k in ("id", "item", "status", "tasks")} for o in obligations(plan, st)],
        "tasks": [{"id": t.id, "title": titles.get(t.id, ""), "status": t.status, "commits": t.commits,
                   "checks": {c["id"]: c["returncode"] for c in t.checks},
                   "known_issues": t.known_issues[:5]} for t in st.tasks.values()],
        "cancelled": plan.get("cancelled", []),
        "current_tasks": current,
        "reviews": [{"id": r.id, "status": r.status, "range": [r.base, r.head], "summary": r.summary[:500]}
                    for r in st.reviews.values()],
        "open_questions": st.questions,
        "sessions": {s.provider: {"generation": s.generation, "history": s.history} for s in st.sessions.values()},
    }


def write(store: RunStore, st: RunState, plan: dict, config: Config) -> None:
    atomic_write(store.ledger_file, json.dumps(build(st, plan, config), indent=1, ensure_ascii=False))
