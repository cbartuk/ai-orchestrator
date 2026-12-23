"""Release gates: what was measured, on which commit, and what still prevents RELEASE_READY.

Everything here is deterministic. The architect's acceptance is necessary but never sufficient: it cannot
override a failed or missing check, an open obligation or stale evidence.
"""
from __future__ import annotations

import re

from .gitops import Git
from .policy import Config, is_safe_relative
from .state import RunState

SEVERE = ("critical", "high")
UNAVAILABLE_CODES = (126, 127)


def evaluate(config: Config, checks: dict[str, dict]) -> list[dict]:
    """Gate results from check results ({id: {returncode, stdout, ...}})."""
    out = []
    for gate in config.gate:
        result = {"id": gate.id, "category": gate.category, "required": gate.required, "checks": gate.checks,
                  "status": "PASS", "detail": "", "value": None}
        out.append(result)
        if gate.not_applicable:
            result.update(status="NOT_APPLICABLE", detail=gate.not_applicable)
            continue
        details = []
        for cid in gate.checks:
            code = checks[cid]["returncode"]
            if code in UNAVAILABLE_CODES and code != gate.expected_exit_code:
                result["status"] = "UNAVAILABLE"
                details.append(f"{cid}: komut çalıştırılamadı (kod {code})")
            elif code != gate.expected_exit_code:
                result["status"] = "FAIL" if result["status"] == "PASS" else result["status"]
                details.append(f"{cid}: çıkış kodu {code}, beklenen {gate.expected_exit_code}")
        if gate.metric and result["status"] == "PASS":
            found = [m for cid in gate.checks for m in re.findall(gate.metric, checks[cid]["stdout"])]
            try:
                value = float(found[-1].replace(",", "."))
            except (IndexError, ValueError):
                result["status"] = "UNAVAILABLE"
                details.append("ölçüm çıktıda bulunamadı")
            else:
                result["value"] = value
                low, high = gate.minimum, gate.maximum
                if low is not None and value < low or high is not None and value > high:
                    result["status"] = "FAIL"
                details.append(f"ölçülen {value:g} (sınır: {low if low is not None else '-∞'} … "
                               f"{high if high is not None else '∞'})")
        result["detail"] = "; ".join(details)
    for category in config.missing_gates():
        out.append({"id": category, "category": category, "required": True, "checks": [], "value": None,
                    "status": "UNCONFIGURED", "detail": "ne kontrol ne de uygulanmama gerekçesi tanımlı"})
    return out


def obligations(plan: dict, st: RunState) -> list[dict]:
    """Every original requirement with its real state; nothing disappears from this list."""
    out = []
    for row in plan.get("roadmap_trace", []):
        states = [st.tasks[t].status if t in st.tasks else "PENDING" for t in row["task_ids"]]
        if row.get("skipped_by"):
            status = "SKIPPED_WITH_EVIDENCE"
        elif row["status"] == "DONE":
            status = "ALREADY_COMPLETE"
        elif not states:
            status = "BLOCKED"
        elif all(s == "REVIEWED" for s in states):
            status = "REVIEWED"
        elif "BLOCKED" in states:
            status = "BLOCKED"
        elif all(s in ("VERIFIED", "REVIEWED") for s in states):
            status = "VERIFIED"
        elif all(s in ("IMPLEMENTED", "VERIFIED", "REVIEWED") for s in states):
            status = "CLAIMED"
        else:
            status = "OUTSTANDING"
        out.append({"id": row.get("id", ""), "item": row["item"], "status": status, "tasks": row["task_ids"],
                    "evidence": row["evidence"], "evidence_paths": row["evidence_paths"]})
    return out


SATISFIED = ("REVIEWED", "ALREADY_COMPLETE", "SKIPPED_WITH_EVIDENCE")


def criteria(plan: dict, config: Config) -> dict[str, str]:
    """Everything the final acceptance must judge, by id."""
    out = {f"P{n}": text for n, text in enumerate(config.product_acceptance, 1)}
    out.update({r["id"]: r["item"] for r in plan["roadmap_trace"]})
    return out


def acceptance_problems(answer: dict, plan: dict, st: RunState, config: Config, git: Git) -> list[str]:
    """Formal defects of an acceptance answer: missing criteria or evidence that does not exist."""
    out = []
    expected = criteria(plan, config)
    given = {c["id"]: c for c in answer["criteria"]}
    if missing := sorted(set(expected) - set(given)):
        out.append(f"criteria without a judgement: {missing}")
    if unknown := sorted(set(given) - set(expected)):
        out.append(f"unknown criteria: {unknown}")
    passed = {g["id"] for g in st.final.gates if g["status"] == "PASS"}
    commits = set(git.rev_list(st.baseline_commit, st.head)) | {st.baseline_commit}
    for item in given.values():
        if item["status"] != "MET":
            continue
        good = [r for r in item["evidence_refs"] if r in passed or any(
            len(r) >= 7 and c.startswith(r) for c in commits) or is_safe_relative(r) and git.exists(st.head, r)]
        if not item["evidence"].strip() or not good or len(good) != len(item["evidence_refs"]):
            out.append(f"{item['id']}: MET needs evidence_refs that exist: passed gate ids, commits of this branch "
                       "or repository paths")
    audit = {f["id"] for f in [*(st.final.audit or {}).get("findings", []), *st.final.carried]
             if f["severity"] in SEVERE}
    if silent := sorted(audit - {f["id"] for f in answer["findings"]}):
        out.append(f"critical/high audit findings without a resolution: {silent}")
    out += [f"finding {f['id']}: {f['resolution']} needs a reason" for f in answer["findings"]
            if f["resolution"] != "OPEN" and not f["reason"].strip()]
    return out


def readiness_problems(plan: dict, st: RunState, config: Config, git: Git, unexplained: list[str]) -> list[str]:
    """Why this exact HEAD is not release-ready; empty = ready according to the agreed gates."""
    final, out = st.final, []
    if not config.gate:
        return ["yayın kapıları tanımlanmamış"]
    if (final.head, final.revision) != (st.head, st.plan_revision) or not final.gates:
        out.append("kapı kanıtları güncel HEAD ve plan revizyonuna ait değil")
    out += [f"kapı {g['id']}: {g['status']} — {g['detail']}" for g in final.gates
            if g["required"] and g["status"] not in ("PASS", "NOT_APPLICABLE")]
    out += [f"yükümlülük {o['id']} {o['item'][:80]!r}: {o['status']}" for o in obligations(plan, st)
            if o["status"] not in SATISFIED]
    out += [f"inceleme {r.title!r}: {r.status}" for r in st.reviews.values() if r.status != "PASS"]
    out += [f"yanıt bekleyen soru: {q[:200]}" for q in st.questions]
    if st.partial or git.head() != st.head or git.is_dirty():
        out.append("worktree'de incelenmemiş değişiklik var")
    if unexplained:
        out.append(f"açıklanamayan ignore edilen dosyalar: {unexplained[:10]}")
    if final.audit is None:
        out.append("kalite taraması yapılmadı")
    answer = final.acceptance
    if answer is None or answer["verdict"] != "ACCEPT":
        out.append("nihai Codex kabulü yok")
        out += [f"geçersiz kabul yanıtı: {p}" for p in (answer or {}).get("problems", [])]
    else:
        out += acceptance_problems(answer, plan, st, config, git)
        out += [f"ölçüt {c['id']}: {c['status']}" for c in answer["criteria"] if c["status"] != "MET"]
        out += [f"açık {f['severity']} bulgu {f['id']}: {f['description'][:160]}" for f in answer["findings"]
                if f["severity"] in SEVERE and f["resolution"] == "OPEN"]
    return out
