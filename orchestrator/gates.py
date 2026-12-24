"""Release gates: what was measured, on which commit, and what still prevents RELEASE_READY.

Everything here is deterministic. The architect's acceptance is necessary but never sufficient: it cannot
override a failed or missing check, an open obligation or stale evidence.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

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


# --- findings -----------------------------------------------------------------------------

def finding_path(name: str) -> str:
    """The path of a finding without a line number."""
    return re.sub(r"(:\d+(-\d+)?)+$", "", name.strip()).removeprefix("./").rstrip("/")


def _exists(git: Git, commit: str, path: str) -> bool:
    return is_safe_relative(path) and bool(PurePosixPath(path).parts) and git.exists(commit, path)


def misplaced(findings: list[dict], git: Git, commit: str) -> list[str]:
    """A severe finding must name one existing path, otherwise no later evidence could be tied to it."""
    return [f"finding {f['id']}: file must be one existing repository path, not {f['file']!r}" for f in findings
            if f["severity"] in SEVERE and not _exists(git, commit, finding_path(f["file"]))]


def recorded(st: RunState) -> dict[str, dict]:
    """Severe findings on the controller's record: this cycle's audit and what earlier cycles left open."""
    audit = [{**f, "found_head": st.final.head} for f in (st.final.audit or {}).get("findings", [])]
    return {f["id"]: f for f in [*audit, *st.final.carried] if f["severity"] in SEVERE}


def judged(answer: dict, st: RunState) -> list[dict]:
    """The answer's findings, but severity, place and time come from the record: they cannot be reworded away."""
    known, out = recorded(st), []
    for f in answer["findings"]:
        if old := known.get(f["id"]):
            severity = "critical" if "critical" in (f["severity"], old["severity"]) else old["severity"]
            f = {**f, **{k: old[k] for k in ("category", "file", "description")}, "severity": severity}
        out.append({**f, "found_head": (old or {}).get("found_head") or st.baseline_commit})
    return out


def keep_open(findings: list[dict], st: RunState) -> list[dict]:
    """Record of these findings for the next cycle, under ids that stay unique."""
    known, used, out = recorded(st), {c["id"] for c in st.final.carried}, []
    kept = set(used)
    for f in findings:
        fid, n = f["id"], 1
        while f["id"] not in kept and (n == 1 or fid in used):
            fid, n = f"C{st.final.cycle}{'' if n == 1 else f'.{n}'}-{f['id']}"[:64], n + 1
        used.add(fid)
        out.append({**{k: f[k] for k in ("severity", "category", "file", "description")}, "id": fid,
                    "found_head": known.get(f["id"], {}).get("found_head") or st.final.head})
    return out


def carry_over(st: RunState) -> list[dict]:
    """What the next cycle must still answer: everything on record that no valid answer has closed. The record
    of the current cycle itself stays as it is, because readiness is checked against it again."""
    answer = st.final.acceptance
    if answer is None or answer["verdict"] == "INVALID":
        return keep_open(list(recorded(st).values()), st)
    return keep_open([f for f in judged(answer, st) if f["severity"] in SEVERE and f["resolution"] == "OPEN"], st)


def _quoted(git: Git, commit: str, path: str, quote: str) -> bool:
    """The quote consists of whole consecutive lines of this file and is long enough to mean something."""
    if not _exists(git, commit, path):
        return False
    lines = [line.strip() for line in quote.strip().splitlines()]
    source = [line.strip() for line in git.read(commit, path).strip().splitlines()]
    if not lines or sum(c.isalnum() for c in quote) < 8 and lines != source:
        return False
    return any(source[n:n + len(lines)] == lines for n in range(len(source) - len(lines) + 1))


def _within(paths: list[str], place: str) -> bool:
    return any(p == place or p.startswith(place + "/") for p in paths)


def _unproven(f: dict, st: RunState, git: Git, passed: set[str], commits: set[str]) -> list[str]:
    """Why the evidence does not support closing this severe finding. Prose alone never does."""
    out, refs, place = [], f.get("evidence_refs", []), finding_path(f["file"])
    named = {c for c in commits if any(len(r) >= 7 and c.startswith(r) for r in refs)}
    if wrong := [r for r in refs if r not in passed and not any(len(r) >= 7 and c.startswith(r) for c in commits)
                 and not _exists(git, st.head, r)]:
        out.append(f"evidence_refs do not exist: {wrong}")
    if not passed & set(refs):
        out.append("evidence_refs must name a gate that passed on this commit")
    quotes = [(finding_path(e["path"]), e["quote"]) for e in f.get("code_evidence", [])]
    if wrong := [path for path, quote in quotes if not _quoted(git, st.head, path, quote)]:
        out.append(f"code_evidence is not a verbatim quote of whole lines at {st.head[:12]}: {wrong}")
    if f["resolution"] == "RESOLVED":
        fixes = [c for c in git.rev_list(f["found_head"], st.head) if c in named]
        if not fixes:
            out.append("evidence_refs must name the commit that fixed it, made after the finding was recorded at "
                       f"{f['found_head'][:12]}")
        elif not any(_within(git.changed_paths(git.parent(c), c), place) for c in fixes):
            out.append(f"none of the named commits changes {place}")
        elif not _within(git.changed_paths(f["found_head"], st.head), place):
            out.append(f"{place} is the same as when the finding was recorded")
    elif not quotes:
        out.append("NOT_A_DEFECT needs code_evidence that disproves the finding")
    elif _exists(git, st.head, place) and not _within([path for path, _ in quotes], place):
        out.append(f"code_evidence must include {place}, where the finding was reported")
    return [f"finding {f['id']}: {f['resolution']} is not proven: {problem}" for problem in out]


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
    known, ids = recorded(st), [f["id"] for f in answer["findings"]]
    if twice := sorted({i for i in ids if ids.count(i) > 1}):
        out.append(f"findings with more than one resolution: {twice}")
    if silent := sorted(set(known) - set(ids)):
        out.append(f"critical/high audit findings without a resolution: {silent}")
    out += [f"finding {f['id']}: {f['resolution']} needs a reason" for f in answer["findings"]
            if f["resolution"] != "OPEN" and not f["reason"].strip()]
    out += misplaced([f for f in answer["findings"] if f["id"] not in known], git, st.head)
    for f in judged(answer, st):
        if f["severity"] in SEVERE and f["resolution"] != "OPEN":
            out += _unproven(f, st, git, passed, commits)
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
        out.append(f"beklenmeyen ignore edilen dosyalar: {', '.join(unexplained[:10])}")
    if final.audit is None:
        out.append("kalite taraması yapılmadı")
    answer = final.acceptance
    if answer is None or answer["verdict"] != "ACCEPT":
        out.append("nihai Codex kabulü yok")
        out += [f"geçersiz kabul yanıtı: {p}" for p in (answer or {}).get("problems", [])]
    else:
        out += acceptance_problems(answer, plan, st, config, git)
        out += [f"ölçüt {c['id']}: {c['status']}" for c in answer["criteria"] if c["status"] != "MET"]
        out += [f"açık {f['severity']} bulgu {f['id']}: {f['description'][:160]}" for f in judged(answer, st)
                if f["severity"] in SEVERE and f["resolution"] == "OPEN"]
    return out
