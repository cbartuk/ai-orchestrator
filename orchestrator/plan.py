"""Semantic validation of the architect's plan and the hash-bound approval bundle."""
from __future__ import annotations

from .gitops import Git
from .policy import Config, is_safe_relative
from .state import RunState, canonical_hash


def plan_problems(plan: dict, config: Config, git: Git, baseline: str) -> list[str]:
    """Everything the JSON schema cannot express. Empty list = acceptable."""
    out: list[str] = []
    tasks = {t["id"]: t for t in plan["tasks"]}
    if len(tasks) != len(plan["tasks"]):
        out.append("task ids are not unique")
    owner: dict[str, str] = {}
    milestone_ids = [m["id"] for m in plan["milestones"]]
    if len(set(milestone_ids)) != len(milestone_ids):
        out.append("milestone ids are not unique")
    for milestone in plan["milestones"]:
        if not milestone["task_ids"]:
            out.append(f"milestone {milestone['id']} has no tasks")
        for tid in milestone["task_ids"]:
            if tid not in tasks:
                out.append(f"milestone {milestone['id']} references unknown task {tid}")
            elif tid in owner:
                out.append(f"task {tid} belongs to more than one milestone")
            owner[tid] = milestone["id"]
    commands = {c.id for c in config.verification}
    for tid, task in tasks.items():
        if tid not in owner:
            out.append(f"task {tid} belongs to no milestone")
        for dep in task["dependencies"]:
            if dep not in tasks or dep == tid:
                out.append(f"task {tid} has invalid dependency {dep}")
        if not task["allowed_paths"]:
            out.append(f"task {tid} has no allowed_paths")
        out += [f"task {tid} has unsafe path {p!r}" for p in task["allowed_paths"]
                if not is_safe_relative(p)]
        if not task["acceptance_criteria"]:
            out.append(f"task {tid} has no acceptance_criteria")
        if not task["verification_ids"]:
            out.append(f"task {tid} has no verification_ids")
        out += [f"task {tid} uses unapproved verification id {v!r}"
                for v in task["verification_ids"] if v not in commands]
    if not out:
        if _cyclic({t: d["dependencies"] for t, d in tasks.items()}):
            out.append("task dependencies contain a cycle")
        # Review gates make a whole milestone wait, so milestones must be acyclic as well.
        links: dict[str, list[str]] = {m: [] for m in milestone_ids}
        for tid, task in tasks.items():
            links[owner[tid]] += [owner[d] for d in task["dependencies"] if owner[d] != owner[tid]]
        if _cyclic(links):
            out.append("milestones depend on each other in a cycle")
    if not plan["roadmap_trace"]:
        out.append("roadmap_trace is empty")
    traced: set[str] = set()
    for row in plan["roadmap_trace"]:
        name = row["item"][:80]
        traced.update(row["task_ids"])
        out += [f"roadmap item {name!r} references unknown task {t}" for t in row["task_ids"] if t not in tasks]
        if row["status"] == "DONE":
            if row["task_ids"]:
                out.append(f"roadmap item {name!r} is DONE and must not have tasks")
            if not row["evidence_paths"]:
                out.append(f"roadmap item {name!r} is DONE without evidence_paths")
            out += [f"roadmap item {name!r}: evidence path {p!r} does not exist in the baseline"
                    for p in row["evidence_paths"]
                    if not is_safe_relative(p) or not git.exists(baseline, p)]
        elif row["status"] in ("PARTIAL", "NOT_STARTED") and not row["task_ids"]:
            out.append(f"roadmap item {name!r} is {row['status']} but has no task")
    out += [f"task {t} is not traced to any roadmap item" for t in tasks if t not in traced]
    return out


def _cyclic(graph: dict[str, list[str]]) -> bool:
    remaining = {k: set(v) for k, v in graph.items()}
    while remaining:
        free = [k for k, deps in remaining.items() if not deps & remaining.keys()]
        if not free:
            return True
        for key in free:
            del remaining[key]
    return False


def make_bundle(state: RunState, plan: dict, config: Config) -> dict:
    """Everything the human approves: plan, exact commands, limits and what they apply to."""
    return {"run_id": state.run_id, "repo": state.repo, "worktree": state.worktree,
            "branch": state.branch, "baseline_commit": state.baseline_commit,
            "roadmap_sha256": state.roadmap_sha256, "goal": state.goal,
            "config": config.to_dict(), "plan": plan}


def bundle_hash(bundle: dict) -> str:
    return canonical_hash(bundle)


def preview(bundle: dict, baseline_checks: list[dict]) -> str:
    plan, config = bundle["plan"], bundle["config"]
    mark = {"DONE": "✔ tamam", "PARTIAL": "◐ kısmi", "NOT_STARTED": "○ başlanmadı", "BLOCKED": "✖ engelli"}
    lines = [f"PLAN ÖNİZLEME — {bundle['run_id']}", f"Depo: {bundle['repo']}",
             f"Worktree: {bundle['worktree']}  (dal: {bundle['branch']})",
             f"Baseline: {bundle['baseline_commit']}", "", plan["summary"], "", "Yol haritası eşlemesi:"]
    for row in plan["roadmap_trace"]:
        refs = ", ".join(row["task_ids"] or row["evidence_paths"])
        lines.append(f"  [{mark[row['status']]}] {row['item']}  ({refs or '-'}) — {row['evidence']}")
    tasks = {t["id"]: t for t in plan["tasks"]}
    for milestone in plan["milestones"]:
        lines += ["", f"Kilometre taşı {milestone['id']}: {milestone['title']}"]
        for tid in milestone["task_ids"]:
            t = tasks[tid]
            lines += [f"  {tid} [{t['risk']}] {t['title']}",
                      f"      bağımlılık: {', '.join(t['dependencies']) or '-'} | kapsam: "
                      f"{', '.join(t['allowed_paths'])} | doğrulama: {', '.join(t['verification_ids'])}"]
            lines += [f"      • {c}" for c in t["acceptance_criteria"]]
            lines += [f"      ! {r}" for r in t["risk_flags"]]
    lines += ["", "Çalıştırılacak komutlar (yalnızca bunlar):"]
    for section in ("setup", "verification"):
        for c in config[section]:
            extra = (" [ağ açık]" if c["network"] else "") + (" [her görevde]" if c["always"] else "")
            lines.append(f"  {c['id']}: {c['argv']} (cwd={c['cwd']}){extra}")
    if baseline_checks:
        lines += ["", "Baseline kontrolleri:"]
        lines += [f"  {c['id']}: çıkış kodu {c['returncode']}" for c in baseline_checks]
    for title, key in (("Codex'in önerdiği (ÇALIŞTIRILMAYACAK) komutlar", "proposed_commands"),
                       ("Açık sorular", "open_questions")):
        if plan[key]:
            lines += ["", f"{title}:"] + [f"  - {item}" for item in plan[key]]
    lines += ["", f"Sandbox: {config['sandbox_mode']} | bağımlılık değişikliği: "
              f"{'izinli' if config['allow_dependency_changes'] else 'yasak'} | push/deploy: yasak"]
    return "\n".join(lines)
