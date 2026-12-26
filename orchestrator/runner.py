"""The deterministic state machine. Uses no model tokens itself."""
from __future__ import annotations

import json
import os
import random
import socket
import subprocess
import threading
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from . import broker, decisions, envelope, gates, ignored, images as handover, ledger, prompts, quota
from .adapters.base import Adapter, AgentRequest, AgentResult, Isolation
from .android import Device
from .errors import (ApprovalError, Interrupted, LockError, NeedsHuman, OrchestratorError,
                     PolicyError, StateError)
from ._image import IMAGES
from .gateway import IMAGE, Gateway, cache_dir
from .gitops import Git
from .plan import bundle_hash, make_bundle, normalise, plan_problems, untraced_lines
from .policy import RISKS, Command, Config, command_env, command_limits, matches, path_violation
from .process import is_running, redact, run_process
from .reporting import write_report
from .sandbox import wrap
from .shared import PROBE_BUSY_SECONDS, Shared
from .state import (FinalState, ProviderState, ReviewState, RunState, RunStore, SessionState,
                    TaskState, atomic_write, canonical_hash, iso, parse_iso, utcnow)

DONE_STATES = ("VERIFIED", "REVIEWED")
OPERATOR = "OPERATOR"
WAIT_KINDS = (quota.QUOTA, quota.TRANSIENT)
RETRYABLE = (quota.PROTOCOL, quota.TIMEOUT, quota.TURN_LIMIT)
MAX_CONTINUATIONS = 20
MAX_REQUESTS = 10
MAX_IMAGES = 6
BACKUP_TIMEOUT = 300
SERVICE_WAIT = 120                       # seconds to wait for a local service that does not answer
HIDDEN_ACTION = ("Dosyaları inceleyip eski haline getirin, sonra: python -m orchestrator resume --run {run} . Kapıların ve "
                 "kabulün yeniden yapılması için: python -m orchestrator resume --run {run} --retry-blocked")
EXCERPT = 4000


class Clock:
    def now(self) -> datetime:
        return utcnow()

    def sleep_until(self, target: datetime, should_stop: Callable[[], bool]) -> None:
        # Short wall-clock steps, so that suspend/resume of the machine is noticed.
        while (left := (target - self.now()).total_seconds()) > 0:
            if should_stop():
                raise Interrupted("Durdurma istendi")
            time.sleep(min(1.0, left))


class Runner:
    def __init__(self, store: RunStore, state: RunState, config: Config,
                 adapters: dict[str, Adapter], *, clock: Clock | None = None,
                 rng: random.Random | None = None, stop_event: threading.Event | None = None,
                 say: Callable[[str], None] = lambda text: None,
                 max_tasks: int | None = None, max_minutes: float | None = None,
                 shared: Shared | None = None):
        self.store, self.state, self.config, self.adapters = store, state, config, adapters
        self.clock = clock or Clock()
        self.rng = rng or random.Random()
        self.stop_event = stop_event or threading.Event()
        self.say = say
        self.max_tasks, self.max_minutes = max_tasks, max_minutes
        self.git = Git(Path(state.worktree))
        self.plan: dict = {}
        self.specs: dict[str, dict] = {}
        self.milestone_of: dict[str, str] = {}
        self.shared = shared
        self._finished_tasks = 0
        self._halt = ""                      # reason to stop once the current result is applied
        self._journal: Path | None = None    # result file to drop once its effects are saved
        self._passed: dict[tuple[str, str], dict] = {}   # (tree, check id) -> passing result
        self._seen_pictures: set[tuple[str, str]] = set()
        self.envelope_hash = state.approved_plan_hash
        for name in ("codex", "claude"):
            state.providers.setdefault(name, ProviderState(name))

    # --- helpers -------------------------------------------------------------------------

    def should_stop(self) -> bool:
        return self.stop_event.is_set() or self.store.stop_file.exists()

    def _check_stop(self) -> None:
        if self.should_stop():
            raise Interrupted("Durdurma istendi")

    def _save(self) -> None:
        self.store.save(self.state)
        if self._journal and self.state.unapplied is None:
            self._journal.unlink(missing_ok=True)
            self._journal = None

    def _log(self, event: str, text: str, /, **data) -> None:
        self.store.event(event, **data)
        self.say(f"[{self.clock.now().astimezone():%H:%M:%S}] {text}")

    def _status(self, status: str) -> None:
        self.state.status = status

    def _log_base(self, name: str) -> Path:
        used = [int(p.name[:4]) for d in (self.store.logs, self.store.handoffs) for p in d.glob("[0-9]*")]
        return self.store.logs / f"{max(used, default=0) + 1:04d}-{name.replace(':', '-')}"

    def _capture_partial(self, task_id: str) -> None:
        tree = self.git.snapshot()
        clean = tree == self.git.tree_of(self.state.head)
        self.state.partial = None if clean else {"task_id": task_id, "tree": tree}

    # --- lifecycle -----------------------------------------------------------------------

    def _guard(self, body: Callable[[], None]) -> RunState:
        """Run body; every way out leaves a persisted, explained state and a report."""
        st = self.state
        self.store.stop_file.unlink(missing_ok=True)
        st.stop_reason = st.next_action = ""
        try:
            body()
        except Interrupted as exc:
            st.status, st.stop_reason = "PAUSED", str(exc)
            st.next_action = f"Devam: python -m orchestrator resume --run {st.run_id}"
        except OrchestratorError as exc:
            st.status, st.stop_reason = "HUMAN_REQUIRED", redact(str(exc))
            st.next_action = exc.action.format(run=st.run_id) if exc.action else (
                f"Nedeni giderin, ardından: python -m orchestrator resume --run {st.run_id}")
        except BaseException as exc:
            st.status, st.stop_reason = "HUMAN_REQUIRED", f"İç hata: {type(exc).__name__}: {exc}"
            self.store.event("internal_error", traceback=redact(traceback.format_exc()))
            raise
        finally:
            self.store.stop_file.unlink(missing_ok=True)
            self._save()
            self._log("stopped", f"Durum: {st.status}. {st.stop_reason}", status=st.status,
                      reason=st.stop_reason)
            if self.plan:
                ledger.write(self.store, st, self.plan, self.config)
            write_report(self.store, st, self.plan)
        return st

    def create_plan(self) -> RunState:
        return self._guard(self._plan_body)

    def run(self) -> RunState:
        return self._guard(self._run_body)

    def _plan_body(self) -> None:
        st = self.state
        self._status("PLANNING")
        self._reconcile()
        if not st.prepared:
            self._prepare()
        roadmap = self.store.roadmap_file.read_text(encoding="utf-8")
        plan = self._request_plan("plan", "PLANNING", lambda: prompts.plan(st, roadmap, self.config))
        bundle = make_bundle(st, plan, self.config)
        atomic_write(self.store.plan_file, _dump(bundle), 0o400)
        self.plan = normalise(plan)
        st.plan_hash = bundle_hash(bundle)
        self._status("WAIT_FOR_HUMAN_APPROVAL")
        st.stop_reason = "Plan hazır, insan onayı bekleniyor"
        st.next_action = f"İncele ve onayla: python -m orchestrator approve --run {st.run_id}"
        self._check_halt()

    def _request_plan(self, op: str, status: str, prompt: Callable[[], str],
                      extra: Callable[[dict], list[str]] = lambda plan: []) -> dict:
        """Ask the architect for a complete plan until it is valid; one correction, then a human."""
        st = self.state
        while True:
            self._check_stop()
            self._status(status)
            if not self._available("codex"):
                self._wait(["codex"])
                continue
            result = self._call("codex", op, prompt(), "plan", self.config.plan_timeout_seconds)
            if result.error and result.error.kind in WAIT_KINDS:
                continue
            if result.error:
                problems = [result.error.message]
            else:
                problems = plan_problems(result.data, self.config, self.git, st.baseline_commit) + extra(result.data)
            if not problems:
                st.plan_feedback = []
                return result.data
            st.plan_feedback = problems[:40]
            self._log("plan_rejected", "Plan doğrulamadan geçmedi", problems=problems)
            if self._op_failed(op) >= 2:
                st.op_failures.pop(op)
                raise NeedsHuman("Codex geçerli bir plan üretemedi: " + "; ".join(problems[:5]))

    def _takeover_plan(self) -> None:
        """First technical plan of a takeover. The envelope is already approved, the plan is Codex's job."""
        st = self.state
        if not st.prepared:
            self._prepare()
        roadmap = self.store.roadmap_file.read_text(encoding="utf-8")
        documents = [(d["kind"], d["path"], (self.store.imports / d["copy"]).read_text(encoding="utf-8"))
                     for d in st.takeover["documents"]]

        def untraced(plan: dict) -> list[str]:
            missing = untraced_lines(roadmap, plan) if self.config.roadmap_trace_strict else []
            return [f"roadmap entry is not quoted by any roadmap_trace row: {line!r}" for line in missing[:20]]
        plan = self._request_plan("reconcile", "RECONCILING", lambda: prompts.reconcile(
            st, roadmap, documents, self.config), untraced)
        limit = RISKS.index(self.config.autonomous_risk)
        questions = [f"Kapsam çelişkisi: {c}" for c in plan["scope_conflicts"]] + [
            f"Görev {t['id']} {t['title']!r} risk={t['risk']}, özerk sınır {self.config.autonomous_risk}"
            for t in plan["tasks"] if RISKS.index(t["risk"]) > limit]
        if questions:
            st.questions = questions
            raise NeedsHuman("Ürün kapsamını etkileyen, yalnızca sizin çözebileceğiniz konular var: "
                             + " | ".join(questions), 'Yanıtlayın: python -m orchestrator answer --run {run} --text "..."')
        self._new_revision(normalise(plan), [])
        st.tasks = {tid: TaskState(tid) for tid in self.specs}
        self._save()
        self._log("takeover_plan", f"Mevcut plan uzlaştırıldı: {len(st.tasks)} açık görev", tasks=list(st.tasks))

    def _new_revision(self, plan: dict, accepted: list[dict]) -> None:
        """Write the immutable revision first; it takes effect with the next state save."""
        st = self.state
        number = st.plan_revision + 1
        record = {"revision": number, "parent": st.plan_revision, "parent_hash": st.plan_revision_hash,
                  "envelope_hash": self.envelope_hash, "decisions": accepted, "plan": plan}
        self.store.ensure_dirs()
        atomic_write(self.store.revisions / f"{number:04d}.json", _dump(record), 0o400)
        st.plan_revision, st.plan_revision_hash = number, canonical_hash(record)
        for decision in accepted:
            st.decisions[decision["decision_id"]] = canonical_hash(decision)
        self._use_plan(plan)

    def _use_plan(self, plan: dict) -> None:
        self.plan = plan
        self.specs = {t["id"]: t for t in plan["tasks"]}
        self.milestone_of = {t: m["id"] for m in plan["milestones"] for t in m["task_ids"]}

    def _check_halt(self) -> None:
        if self._halt:
            reason, self._halt = self._halt, ""
            raise NeedsHuman(reason)

    def _prepare(self) -> None:
        st = self.state
        for command in self.config.setup:
            self._log("setup", f"Kurulum: {command.id}", command=command.argv)
            check = self._execute(command, "setup")
            if check["returncode"] != 0:
                raise NeedsHuman(f"Kurulum komutu başarısız: {command.id} "
                                 f"(kod {check['returncode']}). Log: {check['log']}")
            st.installed[command.id] = self._setup_key(command)
        if self.git.is_dirty():
            raise NeedsHuman("Kurulum komutları izlenen/ignore edilmemiş dosyaları değiştirdi. "
                             ".gitignore dosyasını veya [[setup]] komutunu düzeltin.")
        clean = self.git.tree_of(st.head)
        st.baseline_checks = []
        for command in self.config.verification:
            self._log("baseline_check", f"Baseline kontrolü: {command.id}", command=command.argv)
            st.baseline_checks.append(self._execute(command, "baseline"))
        if self.git.snapshot() != clean:
            self.git.restore(clean)
        # Whatever the operator's own commands left in ignored files is the reference from now on.
        st.ignored_baseline = ignored.baseline(self.git, self.config, self.store.quarantine)
        st.prepared = True
        self._save()

    def load_approved_plan(self) -> None:
        """Re-checked before every operation: the plan must be byte-for-byte what was approved."""
        st = self.state
        self.envelope_hash, self.config, known = envelope.approved(self.store, st)
        bundle = self.store.read_json(self.store.plan_file)
        if (bundle["worktree"], bundle["repo"], bundle["branch"], bundle["baseline_commit"]) != \
                (st.worktree, st.repo, st.branch, st.baseline_commit):
            raise StateError("Durum dosyası onaylanan planla uyuşmuyor.")
        if st.plan_revision == 0 and bundle["plan"]:
            st.plan_revision = 1  # the plan the human saw is the first revision
        if st.plan_revision == 0:
            return
        if st.plan_revision_hash is None:
            self._use_plan(normalise(bundle["plan"]))
            return
        record = self.store.read_json(self.store.revisions / f"{st.plan_revision:04d}.json")
        if canonical_hash(record) != st.plan_revision_hash or record["envelope_hash"] not in known:
            raise ApprovalError("Teknik plan revizyonu denetleyici dışında değişmiş; çalışma durduruldu.")
        self._use_plan(record["plan"])

    def _run_body(self) -> None:
        self.store.ensure_dirs()
        st = self.state
        self.load_approved_plan()
        self._reconcile()
        if st.plan_revision == 0:
            self._takeover_plan()
            self._check_halt()
        elif not st.tasks:
            st.tasks = {tid: TaskState(tid) for tid in self.specs}
        if {t.id for t in st.tasks.values() if t.status != "CANCELLED"} != set(self.specs):
            raise StateError("Görev listesi onaylanan planla uyuşmuyor.")
        st.started_at = st.started_at or iso(self.clock.now())
        started = self.clock.now()
        while True:
            self._check_stop()
            self.load_approved_plan()
            if self.max_tasks is not None and self._finished_tasks >= self.max_tasks:
                raise Interrupted("Pilot görev sınırına ulaşıldı")
            if self.max_minutes is not None and \
                    self.clock.now() - started >= timedelta(minutes=self.max_minutes):
                raise Interrupted("Pilot süre sınırına ulaşıldı")
            self._refresh_reviews()
            steps = self._next_steps()
            if not steps:
                self._finish()
                return
            ready = [action for provider, action in steps if provider is None or self._available(provider)]
            if ready:
                st.finished_at = st.finished_ignored = None
                ready[0]()
            else:
                self._wait([provider for provider, _ in steps])
            self._save()
            self._check_halt()

    def _reconcile(self) -> None:
        """Compare persisted state with Git before touching anything."""
        st, flight = self.state, self.state.inflight
        if not Path(st.worktree).is_dir():
            raise StateError(f"Worktree bulunamadı: {st.worktree}")
        if self.git.branch() != st.branch:
            raise StateError(f"Worktree beklenen dalda değil: {st.branch}")
        if flight and is_running(flight.get("proc")):
            raise StateError(
                f"Önceki denetleyicinin başlattığı süreç hâlâ çalışıyor (pid {flight['proc']['pid']}). Aynı oturum "
                "iki kez sürdürülmez.", "Bitmesini bekleyin ya da yalnızca o süreci sonlandırın: python -m "
                "orchestrator resume --run {run} --terminate-orphan")
        head = self.git.head()
        if flight and flight["op"] == "checkpoint" and head == flight["commit"] != st.head:
            # Crashed between moving the branch and saving the state: the commit is ours. Its index
            # may be stale, the files are already right.
            self.git.run("read-tree", head)
            self._checkpointed(flight["task_id"], head, flight["paths"])
        elif head != st.head:
            self._drop_readiness()
            raise StateError(f"Worktree HEAD ({head[:12]}) kayıtlı durumla ({st.head[:12]}) uyuşmuyor. "
                             "Bilinçli elle commit için: resume --accept-head")
        elif flight and flight["op"] in ("verify", "command", "gate", "setup", "baseline"):
            # Drop files generated by the killed command.
            self.git.restore(st.partial["tree"] if st.partial else self.git.tree_of(st.head))
        elif flight and flight["op"] == "implement":
            if "ignored" in flight:
                self._quarantine(flight)
            self._capture_partial(flight["task_id"])
            self._log("interrupted_work", "Yarıda kalan çalışma bulundu; görev kaldığı yerden sürecek",
                      task=flight["task_id"], partial=bool(st.partial))
        if flight and flight.get("provider"):
            self._recover_result(flight)
        st.inflight = None
        for path in self.store.results.glob("*.json"):
            if not st.unapplied or path.stem != st.unapplied["action"]:
                path.unlink()  # its effects were saved just before a crash
        tree, clean = self.git.snapshot(), self.git.tree_of(st.head)
        if tree == clean and st.partial and st.partial["tree"] != clean:
            known = {t.archived_ref for t in st.tasks.values()}
            refs = self.git.refs(f"refs/orchestrator/{st.run_id}/")
            if any(t == st.partial["tree"] and ref not in known for ref, t in refs.items()):
                tree = st.partial["tree"]  # stopped while archiving it, before the state knew the reference
                self.git.restore(tree)
        if tree == clean:
            if st.partial:
                task = st.tasks[st.partial["task_id"]]
                if task.status == "IMPLEMENTED":
                    task.status = "IMPLEMENTING"
            st.partial = None
        elif not st.partial or st.partial["tree"] != tree:
            self._drop_readiness()
            raise StateError("Worktree içinde beklenmeyen, commit edilmemiş değişiklikler var. "
                             f"İnceleyin: git -C {st.worktree} status")
        if st.finished_ignored is not None and (hidden := self.hidden_changes()):
            raise StateError("Çalışma tamamlandıktan sonra Git'in yok saydığı dosyalar değişmiş: "
                             + ", ".join(hidden[:10]), HIDDEN_ACTION)
        self._save()

    def accept_head(self) -> None:
        """The operator committed on the branch: adopt it, and trust nothing that depended on the old state."""
        st, old, head = self.state, self.state.head, self.git.head()
        if st.inflight and is_running(st.inflight.get("proc")):
            raise StateError("Önceki denetleyicinin başlattığı süreç hâlâ çalışıyor; önce --terminate-orphan.")
        if self.git.is_dirty() or not self.git.is_ancestor(old, head):
            raise StateError("--accept-head için worktree temiz ve HEAD kayıtlı commit'in devamı olmalı.")
        if head == old:
            return
        self.load_approved_plan()
        commits, paths = self.git.rev_list(old, head), set(self.git.changed_paths(old, head))
        st.operator_commits += commits
        st.finished_ignored = None
        st.head, st.partial, st.inflight, st.unapplied = head, None, None, None
        for task in st.tasks.values():
            task.pending_requests = []
            if task.status == "IMPLEMENTED":
                task.status = "IMPLEMENTING"
        touched = {t.id for t in st.tasks.values() if t.status in DONE_STATES and set(t.changed_paths) & paths}
        self._reopen(touched | (decisions.dependents(self.plan, touched) if self.plan else set()))
        for task in st.tasks.values():
            if task.status in DONE_STATES:
                task.status = "IMPLEMENTED"  # checks run again on the new content; its review stays valid
        rid = f"operator:{head[:12]}"
        st.reviews[rid] = ReviewState(rid, f"Operatör commitleri ({len(commits)})", [], base=old, head=head,
                                      commits=commits)
        self._drop_readiness()
        self._save()
        self._log("operator_head", f"Elle atılan {len(commits)} commit kabul edildi; etkilenen testler ve incelemeler "
                  "yenilenecek", old=old, new=head, reopened=sorted(touched))

    def _drop_readiness(self) -> None:
        """Readiness belongs to one exact commit; any other content must be validated again."""
        st = self.state
        st.release_ready_head = None
        st.final = FinalState(carried=gates.carry_over(st), history=st.final.history)

    def hidden_changes(self) -> list[str]:
        """Ignored files that differ from the finished run, or appeared or changed in an unfinished one."""
        st = self.state
        found = ignored.deviations(self.git, self.config, st.ignored_baseline if st.finished_ignored is None
                                   else st.finished_ignored)
        return [f"{path} ({kind} ignore edilen dosya)" for path, kind in found.items()
                if st.finished_ignored is not None or kind != "silinmiş"]

    def changed_since_finish(self) -> list[str]:
        """Why the result of a finished run no longer describes its worktree. Changes nothing."""
        st, out = self.state, []
        self.load_approved_plan()
        if self.git.branch() != st.branch:
            out.append(f"worktree artık {st.branch} dalında değil")
        if (head := self.git.head()) != st.head:
            out.append(f"yeni commit {head[:12]}")
        if self.git.is_dirty():
            out.append("commit edilmemiş dosyalar")
        out += self.hidden_changes()
        return out or (self._readiness() if st.status == "RELEASE_READY" else [])

    def _recover_result(self, flight: dict) -> None:
        """Use the answer of a call that finished just before the controller died; do not pay for it twice."""
        if (self.store.results / f"{flight['action']}.json").exists():
            self.state.unapplied = {k: flight[f] for k, f in (("action", "action"), ("op", "name"), ("schema", "schema"))}
            return
        recover = getattr(self.adapters.get(flight["provider"]), "recover", None)
        if not recover or not flight.get("log"):
            return
        result = recover(AgentRequest(flight["name"], "", Path(self.state.worktree), flight["schema"], 0,
                                      self.store.logs / flight["log"]))
        if result and (not flight.get("session_id") or result.session_id == flight["session_id"]):
            self._write_journal(flight, result)
            self._log("result_recovered", f"{flight['name']}: çökmeden önce tamamlanan yanıt kurtarıldı",
                      op=flight["name"])

    def _write_journal(self, flight: dict, result: AgentResult) -> None:
        self.store.ensure_dirs()
        self._journal = self.store.results / f"{flight['action']}.json"
        atomic_write(self._journal, _dump({
            "op": flight["name"], "task_id": flight["task_id"], "data": result.data,
            "session_id": result.session_id, "denials": result.denials, "hidden_files": result.hidden_files}))
        self.state.unapplied = {"action": flight["action"], "op": flight["name"], "schema": flight["schema"]}

    def _replay(self, op: str) -> AgentResult | None:
        st, entry = self.state, self.state.unapplied
        if not entry or entry["op"] != op:
            return None
        self._journal = self.store.results / f"{entry['action']}.json"
        st.unapplied = None  # on disk it stays until the effects are saved
        if not self._journal.exists():
            return None
        saved = self.store.read_json(self._journal)
        self._log("result_replayed", f"{op}: kaydedilmiş yanıt uygulanıyor, yeniden sorulmadı", op=op,
                  action=entry["action"])
        return AgentResult(data=saved["data"], session_id=saved["session_id"], denials=saved["denials"],
                           hidden_files=saved["hidden_files"])

    # --- scheduling ----------------------------------------------------------------------

    def _milestone_passed(self, mid: str) -> bool:
        review = self.state.reviews.get(f"milestone:{mid}")
        if review:
            return review.status == "PASS"
        tasks = next(m["task_ids"] for m in self.plan["milestones"] if m["id"] == mid)
        return len(tasks) == 1 and self.state.tasks[tasks[0]].status == "REVIEWED"

    def _deps_ready(self, tid: str) -> bool:
        """The review gate: nothing may build on work that still needs a review."""
        for dep in self.specs[tid]["dependencies"]:
            status = self.state.tasks[dep].status
            if self.milestone_of[dep] != self.milestone_of[tid]:
                if not self._milestone_passed(self.milestone_of[dep]):
                    return False
            elif status not in (("REVIEWED",) if self.specs[dep]["risk"] == "high" else DONE_STATES):
                return False
        return True

    def _refresh_reviews(self) -> None:
        st = self.state
        for milestone in self.plan["milestones"]:
            ids = milestone["task_ids"]
            units = [(f"task:{t}", f"{t}: {self.specs[t]['title']}", [t])
                     for t in ids if self.specs[t]["risk"] == "high"]
            risky_open = any(t for _, _, (t,) in units if f"task:{t}" not in st.reviews
                             or st.reviews[f"task:{t}"].status != "PASS")
            if not (len(ids) == 1 and units) and not risky_open:
                units.append((f"milestone:{milestone['id']}",
                              f"{milestone['id']}: {milestone['title']}", ids))
            for rid, title, members in units:
                if not all(st.tasks[t].status in DONE_STATES for t in members):
                    continue
                review = st.reviews.get(rid)
                if review is None:
                    review = st.reviews[rid] = ReviewState(rid, title, list(members))
                elif review.status != "REPAIRING":
                    continue
                review.task_ids = list(members)
                commits = {c for t in members for c in st.tasks[t].commits}
                review.commits = [c for c in self.git.rev_list(st.baseline_commit, st.head) if c in commits]
                review.base = self.git.parent(review.commits[0]) if review.commits else st.head
                review.head = review.commits[-1] if review.commits else st.head
                review.status = "REVIEW_PENDING"
                self._log("review_pending", f"İnceleme sırada: {title}", review=rid,
                          base=review.base, head=review.head)
        self._save()

    def _order(self) -> list[str]:
        base = [t for m in self.plan["milestones"] for t in m["task_ids"]]
        rank = {t: i for i, t in enumerate(self.plan["priority"])}
        return sorted(base, key=lambda t: rank.get(t, len(rank)))

    def _next_steps(self) -> list[tuple[str | None, Callable[[], None]]]:
        """Candidate operations in priority order, at most a few; provider None needs no model."""
        st = self.state
        order = self._order()
        owner = st.partial["task_id"] if st.partial else None
        steps: list[tuple[str | None, Callable[[], None]]] = []
        for tid in order:
            if st.tasks[tid].status == "IMPLEMENTED" and owner in (None, tid):
                return [(None, lambda t=tid: self._verify(t))]
            if st.tasks[tid].pending_requests:
                return [(None, lambda t=tid: self._run_requests(t))]
        for review in st.reviews.values():
            if review.status == "REVIEW_PENDING":
                steps.append(("codex", lambda r=review: self._review(r)))
                break
        if asked := next((c for c in st.consults if c["status"] == "OPEN"), None):
            steps.append(("claude", lambda c=asked: self._consult(c)))
        elif st.replan_requested and self.config.dynamic_planning:
            steps.append(("codex", self._replan))
        for wanted in ("IMPLEMENTING", "NEEDS_REPAIR", "PENDING"):
            ready = [t for t in order if st.tasks[t].status == wanted and owner in (None, t)
                     and (wanted != "PENDING" or self._deps_ready(t))]
            if ready:
                steps.append(("claude", lambda t=ready[0]: self._implement(t)))
                break
        # Last, so that several blockers are collected before the architect is asked once.
        for tid in order:
            if st.tasks[tid].status == "AWAITING_DECISION":
                steps.append(("codex", lambda t=tid: self._decide(t)))
                break
        if not steps and not self._roadmap_open():
            steps = self._final_steps()
            if not steps and self._goal_reached() and self.config.propose_next_level \
                    and st.next_level_status == "NOT_STARTED":
                steps.append(("codex", self._next_level))
        elif not steps and self._may_advance():
            steps.append(("codex", lambda: self._replan(advance=True)))
        return steps

    def _delegated(self) -> bool:
        return self.config.product_authority == "delegated" and self.config.dynamic_planning

    def _may_advance(self) -> bool:
        """Nothing is runnable but the roadmap is open: ask the delegated architect once per plan and commit."""
        st = self.state
        return self._delegated() and st.plan_revision > 0 and st.autonomy_rounds < self.config.max_autonomy_rounds \
            and st.autonomy_mark != f"{st.head}:{st.plan_revision}"

    def _roadmap_open(self) -> list[str]:
        """Why the roadmap is not complete; empty = ROADMAP_COMPLETE."""
        st = self.state
        out = [f"İnsan kararı gerekli: {q}" for q in st.questions]
        out += [f"İzin gerekli, {t.id}: {t.needs_permission}" for t in st.tasks.values() if t.needs_permission
                and t.status == "BLOCKED"]
        out += [f"İnsan kararı gerekli: {r.title}: {r.summary}" for r in st.reviews.values()
                if r.status == "HUMAN_REQUIRED"]
        out += [f"{t.id}: {t.blocker}" for t in st.tasks.values() if t.status == "BLOCKED" and not t.needs_permission]
        out += [f"{o['id']} {o['item'][:100]}: {o['status']}" for o in gates.obligations(self.plan, st)
                if o["status"] not in gates.SATISFIED]
        out += [f"{r.title}: {r.status}" for r in st.reviews.values() if r.status not in ("PASS", "HUMAN_REQUIRED")]
        return out

    def _goal_reached(self) -> bool:
        return self.state.release_ready_head == self.state.head if self.config.gate else True

    def _available(self, name: str) -> bool:
        """May this provider be asked now? Follows what other runs learned about the same account."""
        ps, now = self.state.providers[name], self.clock.now()
        if self.shared and ps.account:
            known = self.shared.quota(ps.account)
            if known and now < parse_iso(known["next_retry_at"]):
                if not ps.waiting or ps.next_retry_at != known["next_retry_at"]:
                    quota.adopt_wait(ps, known)
                return False
            if not known and ps.waiting and ps.kind == quota.QUOTA:
                quota.clear_wait(ps)  # another run found the quota renewed
        return quota.available(ps, now)

    def _wait(self, names: list[str]) -> None:
        st = self.state
        waiting = [st.providers[n] for n in dict.fromkeys(names) if st.providers[n].waiting]
        first = min(waiting, key=lambda p: parse_iso(p.next_retry_at))
        self._status("WAITING_FOR_QUOTA" if first.kind == quota.QUOTA else "WAITING_FOR_RETRY")
        until = parse_iso(first.next_retry_at)
        st.next_action = f"Otomatik devam edilecek: {until.astimezone():%Y-%m-%d %H:%M}"
        self._save()
        write_report(self.store, st, self.plan)
        self._log("waiting", f"{first.name} bekleniyor ({first.kind}); sonraki deneme "
                  f"{until.astimezone():%Y-%m-%d %H:%M}", provider=first.name, kind=first.kind,
                  until=first.next_retry_at)
        self.clock.sleep_until(until, self.should_stop)
        self._check_stop()
        st.next_action = ""

    def _finish(self) -> None:
        self._show_app()
        st, resume = self.state, f"python -m orchestrator resume --run {self.state.run_id}"
        if problems := self._roadmap_open():
            human = st.questions or any(r.status == "HUMAN_REQUIRED" for r in st.reviews.values()) \
                or any(t.needs_permission and t.status == "BLOCKED" for t in st.tasks.values())
            self._status("HUMAN_REQUIRED" if human else "BLOCKED")
            st.stop_reason = "; ".join(problems)[:2000]
            st.next_action = f"Engelleri inceleyin; yeniden denemek için: {resume} --retry-blocked"
            if st.questions:
                st.next_action = f'Yanıtlayın: python -m orchestrator answer --run {st.run_id} --text "..."'
            elif any(t.needs_permission and t.status == "BLOCKED" for t in st.tasks.values()):
                st.next_action = ("İzin yetki zarfını değiştirir: komut profilini yapılandırmaya ekleyip önerin (python "
                                  f"-m orchestrator amend --run {st.run_id} --config CONFIG --reason ...) ya da izinsiz "
                                  "sürdürün: " + resume + " --retry-blocked")
            return
        st.finished_at = st.finished_at or iso(self.clock.now())
        if not self.config.gate:
            self._status("ROADMAP_COMPLETE")
            st.stop_reason = ("Yol haritası tamamlandı ve incelendi. Yayın kapıları tanımlı olmadığı için yayına "
                              "hazırlık DEĞERLENDİRİLMEDİ.")
        elif problems := self._readiness():
            st.release_ready_head, st.finished_at = None, None
            st.final.problems = problems
            human = (st.final.acceptance or {}).get("verdict") == "HUMAN_REQUIRED" or any(
                g["required"] and g["status"] in ("UNAVAILABLE", "UNCONFIGURED") for g in st.final.gates)
            self._status("HUMAN_REQUIRED" if human else "BLOCKED")
            st.stop_reason = "Yol haritası tamam, ancak yayına hazır değil: " + "; ".join(problems)[:1900]
            st.next_action = f"Raporu inceleyin; yeni bir kalite döngüsü için: {resume} --retry-blocked"
            return
        else:
            st.final.problems = []
            st.release_ready_head = st.head
            self._status("RELEASE_READY")
            st.stop_reason = ("Üzerinde anlaşılan bütün yayın kapıları bu commit için geçti. Bu, dağıtım izni "
                              "değildir.")
        if st.finished_ignored is None:
            st.finished_ignored = ignored.fingerprints(self.git, self.config)
        st.next_action = f"Dalı inceleyip birleştirin: {st.branch}"
        if any(s.owned for s in st.sessions.values()):
            st.next_action += f". Oturumları geri almak için: python -m orchestrator release --run {st.run_id}"
        if st.next_level_status == "DONE":
            st.next_action += f". Sonraki seviye: python -m orchestrator next --run {st.run_id}"
        elif st.next_level_status == "FAILED":
            st.next_action += f". Sonraki seviye önerisi üretilemedi; yeniden: {resume} --retry-next-level"

    def _readiness(self) -> list[str]:
        found = ignored.deviations(self.git, self.config, self.state.ignored_baseline)
        return gates.readiness_problems(self.plan, self.state, self.config, self.git, [
            f"{path} ({kind})" for path, kind in found.items() if kind != "silinmiş"])

    # --- model calls ---------------------------------------------------------------------

    def _op_failed(self, op: str) -> int:
        self.state.op_failures[op] = self.state.op_failures.get(op, 0) + 1
        self._save()
        return self.state.op_failures[op]

    def _call(self, provider: str, op: str, prompt: str, schema: str, timeout: float,
              task_id: str | None = None, resume: str | None = None, read_only: bool = False,
              images: list[Path] | None = None) -> AgentResult:
        if replayed := self._replay(op):
            return replayed
        st, ps = self.state, self.state.providers[provider]
        session, fork = st.sessions.get(provider), False
        if session:
            resume, fork, prompt = self._continue_session(session, prompt)
        probe = None
        if self.shared and ps.account and self.shared.quota(ps.account):
            # The known wait is over. Exactly one run asks whether the account works again.
            probe = self.shared.probe_lock(ps.account)
            try:
                probe.__enter__()
            except LockError as exc:
                known = self.shared.quota(ps.account) or {"kind": quota.QUOTA, "message": str(exc), "reset_at": None,
                                                          "consecutive": 1}
                quota.adopt_wait(ps, {**known, "next_retry_at": iso(
                    self.clock.now() + timedelta(seconds=PROBE_BUSY_SECONDS))})
                return AgentResult(error=quota.ErrorInfo(quota.QUOTA, str(exc)))
        try:
            return self._call_provider(provider, op, prompt, schema, timeout, task_id, resume, fork, read_only,
                                       session, images)
        finally:
            if probe:
                probe.__exit__()

    def _call_provider(self, provider: str, op: str, prompt: str, schema: str, timeout: float,
                       task_id: str | None, resume: str | None, fork: bool, read_only: bool,
                       session: SessionState | None, images: list[Path] | None = None) -> AgentResult:
        st, ps = self.state, self.state.providers[provider]
        base = self._log_base(f"{provider}-{op}")
        atomic_write(self.store.handoffs / f"{base.name}.md", redact(prompt))
        writes = provider == "claude" and not read_only
        before = None if writes else self.git.snapshot()
        hidden_before = self.git.ignored()
        st.action_seq += 1
        flight = st.inflight = {
            "action": f"A{st.action_seq:06d}", "op": "implement" if task_id else op, "name": op, "task_id": task_id,
            "attempt": st.tasks[task_id].total_attempts + 1 if task_id else None, "provider": provider,
            "schema": schema, "log": base.name, "head": st.head, "revision": st.plan_revision,
            "session_id": resume, "started_at": iso(self.clock.now()), "ignored": hidden_before}
        ps.calls += 1
        self._save()
        self._log("call", f"{provider} → {op}", provider=provider, op=op, log=base.name, action=flight["action"],
                  session=resume)
        worktree = Path(st.worktree)
        request = AgentRequest(
            op.split(":")[0], prompt, worktree, schema, timeout, base, resume, fork, read_only,
            Isolation(self.git.common_dir(), [Path(st.repo), self.store.dir.parent], self._read_only_paths(),
                      ([self.store.evidence] if self.config.android_serial else [])
                      + ([self.store.images] if self.config.image_paths else [])),
            images or [],
            on_session=self._session_seen(provider, flight, resume, fork),
            on_spawn=lambda identity: self._flight(proc=identity),
            on_compaction=lambda: self._compacted(provider))
        result = None
        try:
            result = self.adapters[provider].run(request, self.should_stop)
        finally:
            if task_id:
                moved = self._quarantine(flight)
                self._capture_partial(task_id)
                if result:
                    result.hidden_files = moved
            st.inflight = None
            if result and result.error is None:
                if session and not flight.get("seen"):
                    raise StateError(f"{provider} hangi oturumu kullandığını bildirmedi; sonuç kabul edilmedi.")
                self._write_journal(flight, result)
                if session and not session.verified_at:
                    session.verified_at, session.execution_cwd = iso(self.clock.now()), st.worktree
            pending, outcome = st.unapplied, result
            self._save()
            st.unapplied = None  # cleared on disk by the save that contains the effects
        if self.git.head() != st.head or self.git.branch() != st.branch:
            raise StateError(f"{provider} çağrısı sırasında Git HEAD/dal değişti.")
        if before is not None and (self.git.snapshot() != before or any(
                not any(matches(p, g) for g in self.config.host_generated)  # written by the operator's own servers
                for p in set(self.git.ignored()) - set(hidden_before))):
            raise PolicyError(f"Salt okunur {provider.capitalize()} çağrısı sırasında worktree değişti.")
        for key, value in result.usage.items():
            ps.usage[key] = ps.usage.get(key, 0) + value
        if result.session_id and result.session_id not in ps.sessions:
            ps.sessions.append(result.session_id)
        error = result.error
        self.store.event("result", provider=provider, op=op, session=result.session_id,
                         error=error.kind if error else None, action=flight["action"],
                         message=redact(error.message) if error else None, denials=result.denials)
        if error:
            error.message = redact(error.message)
            if session and _lost_session(error.message):
                raise NeedsHuman(
                    f"{provider} oturumu {resume} sürdürülemedi: {error.message}. Sessizce yeni bir konuşma açılmaz.",
                    "Oturumun bu hesapta olduğunu doğrulayın. Devamlılık kaybını kabul ediyorsanız: python -m "
                    f"orchestrator rollover --run {{run}} --provider {provider} --mode handoff --reason ...")
        if error is None or error.kind in RETRYABLE:
            self._quota_ok(ps)
            if result.extra_usage and not self.config.allow_extra_usage:
                message = "Plan kotası bitti; sağlayıcı bu çağrıyı ücretli ek kullanımdan karşıladı"
                if self.config.on_overage == "stop":
                    self._halt = (message + ". Bu çağrının ücreti oluşmuş olabilir. Hesabınızda ek kullanımı kapatın, "
                                  "sonra devam edin.")
                else:
                    info = quota.ErrorInfo(quota.QUOTA, message + "; yenilenme bekleniyor",
                                           quota.sane_reset(result.extra_usage_until, self.clock.now()))
                    self._quota_hit(ps, info, op)
        elif error.kind in WAIT_KINDS:
            if resume is None or not _lost_session(error.message):
                self._quota_hit(ps, error, op)
                self._log("provider_wait", f"{provider}: {error.kind}: {error.message[:160]}",
                          provider=provider, kind=error.kind, reset_at=ps.reset_at,
                          next_retry_at=ps.next_retry_at)
                if error.kind == quota.TRANSIENT and ps.consecutive > self.config.max_transient_retries:
                    quota.clear_wait(ps)
                    raise NeedsHuman(f"{provider}: geçici hata sürekli yineleniyor: {error.message}")
        elif not (resume and _lost_session(error.message)):
            quota.clear_wait(ps)
            raise NeedsHuman(f"{provider} {error.kind} hatası: {error.message}")
        self._save_keeping(pending if outcome and outcome.error is None else None)
        return result

    def _read_only_paths(self) -> list[Path]:
        """Inside the worktree: generated output, and the protected files as far as they exist."""
        root = Path(self.state.worktree)
        found = {p for p in ignored.generated(self.git, self.config) if (root / p).is_dir()}
        tracked: list[str] | None = None
        for pattern in [*self.config.protected_paths, *self.config.host_generated]:
            base = pattern.removesuffix("/**").rstrip("/")
            if not any(c in base for c in "*?["):
                found |= {base} if (root / base).exists() else set()
                continue
            if tracked is None:
                tracked = self.git.run("ls-files", "-z").split("\0")
            found |= {p for p in tracked if p and matches(p, pattern) and (root / p).exists()}
        return [root / p for p in sorted(found)]

    def _quarantine(self, flight: dict) -> list[str]:
        moved = ignored.quarantine_new(self.git, self.config, flight.get("ignored", []), self.store.quarantine, flight["action"])
        if moved:
            self._log("hidden_files", f"{flight['task_id']}: ignore edilen dosyalar karantinaya alındı",
                      task=flight["task_id"], paths=moved)
        return moved

    def _save_keeping(self, pending: dict | None) -> None:
        """Save bookkeeping while the journalled answer still counts as not applied."""
        self.state.unapplied = pending
        self._save()
        self.state.unapplied = None

    def _flight(self, **data: object) -> None:
        self.state.inflight.update(data)
        self._save()

    def _quota_ok(self, ps: ProviderState) -> None:
        quota.clear_wait(ps)
        if self.shared:
            self.shared.clear_quota(ps.account)

    def _quota_hit(self, ps: ProviderState, error: quota.ErrorInfo, op: str) -> None:
        quota.schedule_wait(ps, error, op, self.clock.now(), self.config, self.rng)
        if self.shared and error.kind == quota.QUOTA:
            self.shared.set_quota(ps.account, ps, self.state.run_id)

    # --- provider sessions ---------------------------------------------------------------

    def _continue_session(self, session: SessionState, prompt: str) -> tuple[str | None, bool, str]:
        """(id to resume, fork?, prompt). Never invents a fresh conversation on its own."""
        if not session.owned:
            raise NeedsHuman(f"{session.provider} oturumunun sahipliği bırakılmış.",
                             "Etkileşimli terminali kapatıp geri alın: python -m orchestrator reclaim --run {run} "
                             "--confirm-sessions-closed")
        if session.rollover and session.rollover["mode"] == "fork":
            return session.active_id, True, prompt
        if session.rollover:
            book = ledger.build(self.state, self.plan, self.config)
            return None, False, prompts.handoff(book, session.rollover["reason"]) + prompt
        if session.active_id is None and session.origin != "created":
            raise StateError(f"{session.provider} için etkin oturum kimliği yok.")
        return session.active_id, False, prompt

    def _session_seen(self, provider: str, flight: dict, resume: str | None, fork: bool):
        """Runs while the provider process is alive: persist its session before anything can go wrong."""
        def seen(session_id: str, cwd: str | None) -> None:
            st = self.state
            if cwd is not None and Path(cwd).resolve() != Path(st.worktree).resolve():
                raise StateError(f"{provider} beklenen worktree yerine {cwd} dizininde çalışmaya başladı; çağrı kesildi.")
            session = st.sessions.get(provider)
            if session is None:
                if flight["task_id"]:
                    st.tasks[flight["task_id"]].session_id = session_id
            elif resume and not fork:
                if session_id != resume:
                    session.history.append({"id": session_id, "generation": session.generation, "at": iso(self.clock.now()),
                                            "reason": "beklenmeyen kimlik, etkin oturum yapılmadı", "by": provider})
                    raise StateError(f"{provider} {resume} yerine {session_id} oturumunu açtı; çağrı kesildi, etkin "
                                     "oturum değiştirilmedi.")
            elif session.active_id != session_id:
                self._new_generation(session, session_id)
            flight.update(session_id=session_id, seen=True)
            self._save()
        return seen

    def _new_generation(self, session: SessionState, session_id: str) -> None:
        st, order = self.state, session.rollover or {"reason": "ilk oturum", "by": session.confirmed_by, "mode": "new"}
        if self.shared:
            self.shared.claim(session.provider, session_id, st.run_id, session.confirmed_by)
        previous = session.active_id
        if previous:
            session.generation += 1
        session.active_id, session.rollover, session.verified_at = session_id, None, None
        session.history.append({"id": session_id, "generation": session.generation, "previous": previous,
                                "mode": order["mode"], "reason": order["reason"], "by": order["by"],
                                "at": iso(self.clock.now())})
        self._log("session_started", f"{session.provider}: oturum {session_id} (nesil {session.generation})",
                  provider=session.provider, session=session_id, previous=previous, mode=order["mode"])

    def _compacted(self, provider: str) -> None:
        if session := self.state.sessions.get(provider):
            session.compactions += 1
        self._log("compaction", f"{provider}: sağlayıcı konuşma bağlamını özetledi", provider=provider)

    # --- worker --------------------------------------------------------------------------

    def _implement(self, tid: str) -> None:
        st, task, spec = self.state, self.state.tasks[tid], self.specs[tid]
        self._restore_archive(tid)
        task.status = "IMPLEMENTING"
        self._status("IMPLEMENTING")
        self._save()
        resume = task.session_id
        session = st.sessions.get("claude")
        same_talk = bool(resume) if session is None else bool(session.active_id) and not session.rollover
        prompt = prompts.commands_done(tid, task.command_results) if task.command_results and same_talk \
            else prompts.implement(spec, task, st, self.plan, bool(st.partial), self.config) + self._pictures()
        result = self._call("claude", f"implement:{tid}", prompt, "worker-result",
                            self.config.worker_timeout_seconds, tid, resume)
        error = result.error
        if error and resume and _lost_session(error.message):
            task.session_id = None
            return
        task.session_id = result.session_id or task.session_id
        if error and error.kind in WAIT_KINDS:
            return
        task.command_results = ""
        tree = st.partial["tree"] if st.partial else None
        if error and error.kind == quota.TURN_LIMIT:
            # Not a failure: keep going as long as the call made progress.
            progressed = tree is not None and tree != (task.progress_tree or None)
            task.progress_tree = tree or ""
            task.continuations += 1
            if progressed and task.continuations <= MAX_CONTINUATIONS:
                self._log("continuation", f"{tid}: tur sınırı, sürdürülüyor", task=tid)
                return
        asking = bool(result.data) and result.data["status"] == "RUN_COMMANDS" and result.data["task_id"] == tid
        if asking and result.data["command_requests"] and not result.hidden_files \
                and task.command_rounds < self.config.max_command_rounds_per_attempt:
            task.command_rounds += 1
            task.continuations, task.progress_tree = 0, ""
            task.pending_requests = result.data["command_requests"]
            if problem := self._apply_files(spec, result.data) or self._scope_problem(tid):
                task.command_results = f"<controller_notice>\n{redact(problem)}\n</controller_notice>\n"
            self._capture_partial(tid)
            return
        task.attempts += 1
        task.total_attempts += 1
        task.continuations, task.progress_tree, task.command_rounds = 0, "", 0
        if error:
            self._attempt_failed(tid, f"Worker call failed: {error.kind}: {error.message}")
            return
        data = result.data
        task.worker_summary = redact(data["summary"])
        task.known_issues = [redact(i) for i in data["known_issues"]]
        if data["task_id"] != tid:
            self._attempt_failed(tid, f"Wrong task_id {data['task_id']!r}; expected {tid!r}.")
        elif result.hidden_files:
            self._scope_problem(tid)
            self._capture_partial(tid)
            self._attempt_failed(tid, f"You wrote files that Git ignores: {result.hidden_files}. They were removed. "
                                      "Ignored files and generated directories are not part of a task.")
        elif asking:
            self._scope_problem(tid)
            self._capture_partial(tid)
            self._attempt_failed(tid, "RUN_COMMANDS without command_requests, or the limit of "
                                      f"{self.config.max_command_rounds_per_attempt} command rounds per attempt was reached "
                                      "without finishing the task.")
        elif data["status"] == "NEEDS_PERMISSION":
            task.needs_permission = redact(data["permission_request"].strip() or task.worker_summary)[:1000]
            reason = f"Onaylı profillerde olmayan bir işlem gerekiyor: {task.needs_permission}"
            if self._delegated():
                self._give_up(tid, reason)  # the architect may know another way before the operator is asked
            else:
                self._archive(tid)
                task.blocker = reason
                self._block(tid)
        elif data["status"] == "BLOCKED":
            self._give_up(tid, f"Worker BLOCKED: {task.worker_summary}")
        elif bad := sorted(set(result.denials) - {"Read", "Glob", "Grep", "WebFetch", "WebSearch"}):
            # Refused reads are harmless; a refused change means the result is incomplete.
            self._attempt_failed(tid, f"Permission denied for tools {bad}. Work within the allowed "
                                      "tools and paths.")
        elif problem := self._apply_files(spec, data) or self._scope_problem(tid):
            self._capture_partial(tid)
            self._attempt_failed(tid, problem)
        else:
            self._capture_partial(tid)
            if st.partial is None:
                task.no_change_claims += 1
                if task.repairing or task.no_change_claims < 2:
                    self._attempt_failed(tid, "You reported DONE but changed no file. Implement the task; "
                                              "if it is truly satisfied already, report DONE again and "
                                              "cite the evidence in summary.")
                    return
            task.status = "IMPLEMENTED"
            self._log("implemented", f"{tid}: uygulandı (iddia), doğrulanacak", task=tid)

    def _refused(self, path: str, spec: dict) -> str | None:
        """Why the controller must not touch this path for the worker, or None."""
        root = Path(self.state.worktree).resolve()
        if reason := path_violation(path, spec["allowed_paths"], self.config, self._roadmap_path()):
            return reason
        if any(matches(path, p) for p in self.config.protected_paths):
            return "operatör tarafından korunan yol"  # also one that a command profile may write
        if not (root / path).parent.resolve().is_relative_to(root):
            return "sembolik bağ worktree dışına çıkıyor"
        return "normal dosya değil" if (root / path).is_dir() and not (root / path).is_symlink() else None

    def _apply_files(self, spec: dict, data: dict) -> str | None:
        """Deletions and moves requested by the worker; all of them or none."""
        root, deletes, moves = Path(self.state.worktree), data["files_to_delete"], data["files_to_move"]
        for path in [*deletes, *(m["source"] for m in moves), *(m["target"] for m in moves)]:
            if reason := self._refused(path, spec):
                return f"files_to_delete/files_to_move refused: {path}: {reason}"
        if len({m["target"] for m in moves}) != len(moves):
            return "files_to_move refused: two files have the same target"
        for move in moves:
            if not (root / move["source"]).exists() or os.path.lexists(root / move["target"]):
                return f"files_to_move refused: {move['source']} -> {move['target']}: source missing or target exists"
        try:
            for path in deletes:
                (root / path).unlink(missing_ok=True)
            for move in moves:
                # Again: an earlier move can have put a symbolic link into this path.
                for path in move.values():
                    if reason := self._refused(path, spec):
                        return f"files_to_move refused: {path}: {reason}"
                (root / move["target"]).parent.mkdir(parents=True, exist_ok=True)
                os.rename(root / move["source"], root / move["target"])
        except OSError as exc:
            return f"files_to_delete/files_to_move failed: {exc.strerror}: {exc.filename}"
        return None

    def _run_requests(self, tid: str) -> None:
        """Broker round: run what the worker asked for and keep the answer for its next call."""
        st, task, spec = self.state, self.state.tasks[tid], self.specs[tid]
        self._status("IMPLEMENTING")
        root, parts, broken = Path(st.worktree), [], None   # broken: why dependencies are missing; None = not checked
        for number, request in enumerate(task.pending_requests):
            if number == MAX_REQUESTS:
                parts.append(f"Only {MAX_REQUESTS} commands run per answer; the rest was ignored.")
                break
            label = json.dumps({"profile": request["profile"], "params": {
                p["name"]: p["value"] for p in request["params"]}}, ensure_ascii=False)
            try:
                command = broker.resolve(request, self.config, root)
            except PolicyError as exc:
                self._log("command_refused", f"{tid}: komut reddedildi: {exc}", task=tid, request=label[:500])
                parts.append(f"{label}\nREFUSED: {exc}")
                continue
            before = self.git.snapshot()  # with the output that an earlier command of this answer left
            installs = self._installs(command)
            if not installs and not command.device and command.id not in broker.GIT:
                broken = self._sync_setup() if broken is None else broken
                if broken:
                    parts.append(f"{label}\nNOT RUN: {broken}")
                    continue
            check = self._execute(command, "command", tid)
            broken = None if installs else broken
            for setup in installs:  # node_modules now belongs to the changed files, or to nothing known
                st.installed[setup.id] = "" if check["returncode"] else self._setup_key(setup)
            notes = self._settle(before, command, f"{tid}-{task.command_rounds}", spec["allowed_paths"])
            self._log("command", f"{tid}: {command.id} → {check['returncode']}", task=tid, id=command.id,
                      argv=command.argv, returncode=check["returncode"], log=check["log"])
            if check["returncode"] == 0 and command.id in {c.id for c in self.config.verification}:
                self._passed[(before, command.id)] = check  # the later verification of this tree may reuse it
            parts.append(f"{label}\nexit code {check['returncode']}\n{check['excerpt']}" + (f"\nNOTE: {notes}" if notes else ""))
        self._capture_partial(tid)
        task.pending_requests = []
        task.command_results += "<command_results>\n" + "\n\n".join(parts) + "\n</command_results>"

    # --- installed dependencies --------------------------------------------------------------

    def _setup_key(self, command: Command, commit: str = "") -> str:
        """Fingerprint of the files (lock file, manifests) that a setup command was run for."""
        root = Path(self.state.worktree)
        return canonical_hash({p: self.git.read(commit, p) if commit else (
            (root / p).read_text(encoding="utf-8", errors="replace") if (root / p).is_file() else "")
            for p in command.on_change})

    def _installs(self, command: Command) -> list[Command]:
        return [s for s in self.config.setup if set(s.on_change) & set(command.writes)]

    def _sync_setup(self) -> str:
        """Repeat a setup command whose input files changed since. Returns why it failed; empty = in order."""
        st = self.state
        for command in self.config.setup:
            if not command.on_change:
                continue
            wanted = self._setup_key(command)
            if command.id not in st.installed:  # installed before this was recorded: it was run on the baseline
                st.installed[command.id] = self._setup_key(command, st.baseline_commit)
            if st.installed[command.id] == wanted:
                continue
            self._log("setup", f"Bağımlılıklar değişti, yeniden kuruluyor: {command.id}", command=command.argv)
            st.installed[command.id] = ""
            before = self.git.snapshot()
            check = self._execute(command, "setup")
            self._settle(before, command, f"setup-{command.id}")
            if check["returncode"]:
                return f"setup command {command.id} failed with exit code {check['returncode']}:\n{check['excerpt']}"
            st.installed[command.id] = wanted
        return ""

    def _work_tree(self) -> str:
        return self.state.partial["tree"] if self.state.partial else self.git.tree_of(self.state.head)

    def _settle(self, before: str, command: Command, label: str, scope: list[str] | None = None) -> str:
        """After a command: keep declared outputs that are in the task's scope, undo everything else."""
        after = self.git.snapshot()
        notes = []
        if after != before:
            changed = [path for _, _, path in self.git.changes(before, after)]
            keep = [p for p in changed if scope is not None and any(matches(p, w) for w in command.writes)
                    and not path_violation(p, scope, self.config, self._roadmap_path())]
            if undo := [p for p in changed if p not in keep]:
                self.git.revert_paths(undo, source=before) if keep else self.git.restore(before)
                notes.append(f"changes by the command were undone: {undo[:20]}")
        if moved := ignored.enforce(self.git, self.config, self.state.ignored_baseline, self.store.quarantine, label):
            self._log("hidden_files", f"{command.id}: beklenmeyen ignore edilen dosyalar karantinada", id=command.id,
                      paths=moved)
            notes.append(f"unexpected ignored files were removed: {moved[:20]}")
        return "; ".join(notes)

    def _roadmap_path(self) -> list[str]:
        path = Path(self.state.roadmap_path)
        repo = Path(self.state.repo)
        return [str(path.relative_to(repo))] if path.is_relative_to(repo) else []

    def _scope_problem(self, tid: str) -> str | None:
        """Revert everything outside the approved scope and describe it."""
        root = Path(self.state.worktree).resolve()
        bad: dict[str, str] = {}
        for status, mode, path in self.git.changes(self.git.tree_of(self.state.head), self.git.snapshot()):
            reason = path_violation(path, self.specs[tid]["allowed_paths"], self.config, self._roadmap_path())
            if not reason and mode == "120000" and not (root / path).resolve().is_relative_to(root):
                reason = "worktree dışına sembolik bağ"
            if not reason and mode == "160000":
                reason = "iç içe Git deposu"
            if reason:
                bad[path] = reason
        if not bad:
            return None
        self.git.revert_paths(list(bad))
        self._log("scope_violation", f"{tid}: kapsam dışı değişiklikler geri alındı", task=tid, paths=bad)
        return "Changes outside the approved scope were reverted by the controller: " + \
            "; ".join(f"{p} ({r})" for p, r in bad.items())

    def _attempt_failed(self, tid: str, reason: str) -> None:
        task = self.state.tasks[tid]
        reason = redact(reason)
        self._log("attempt_failed", f"{tid}: deneme {task.attempts}/"
                  f"{self.config.max_worker_attempts_per_task} başarısız", task=tid, reason=reason)
        # Review findings and architect guidance stay valid across attempts; old failures do not.
        task.feedback = [f for f in task.feedback if f.startswith(("REVIEW", "GUIDANCE"))] + [reason]
        if task.attempts >= self.config.max_worker_attempts_per_task:
            self._give_up(tid, f"{task.attempts} deneme sonunda çözülemedi: {reason}")
        else:
            task.status = "IMPLEMENTING"

    def _archive(self, tid: str) -> None:
        """Keep unfinished work under a ref so that other tasks start from a clean tree."""
        st, task = self.state, self.state.tasks[tid]
        clean, tree = self.git.tree_of(st.head), self.git.snapshot()
        if tree != clean:
            commit = self.git.commit_tree(tree, st.head, f"Archived unfinished work: {tid}\n")
            name, taken, n = f"refs/orchestrator/{st.run_id}/{tid}-", self.git.refs(f"refs/orchestrator/{st.run_id}/"), \
                task.total_attempts
            while f"{name}{n}" in taken:  # never replace earlier work
                n += 1
            task.archived_ref, task.restored_ref = f"{name}{n}", ""
            self.git.keep_ref(task.archived_ref, commit)
            self.git.restore(clean)
        st.partial, task.session_id, task.no_change_claims = None, None, 0
        task.pending_requests, task.command_results, task.command_rounds = [], "", 0

    def _restore_archive(self, tid: str) -> None:
        """Put the archived unfinished work of this task back, once, merged with what happened since."""
        st, task = self.state, self.state.tasks[tid]
        if not task.archived_ref or task.restored_ref == task.archived_ref or st.partial:
            return
        commit = self.git.commit_of(task.archived_ref)
        tree = self.git.merged_tree(st.head, commit)
        if tree is None:
            task.restored_ref = task.archived_ref
            task.feedback.append(f"GUIDANCE: your earlier unfinished work no longer merges with the current code. It is "
                                 f"kept as commit {commit} (profile git-show); take over by hand what is still right.")
            self._log("work_restored", f"{tid}: saklanan yarım çalışma çakışıyor, yalnızca başvuru olarak verildi",
                      task=tid, ref=task.archived_ref, merged=False)
            return
        st.inflight = {"op": "command", "task_id": tid, "started_at": iso(self.clock.now())}  # a crash undoes it
        self._save()
        self.git.restore(tree)
        self._scope_problem(tid)
        self._capture_partial(tid)
        st.inflight, task.restored_ref = None, task.archived_ref
        self._save()
        self._log("work_restored", f"{tid}: saklanan yarım çalışma güncel commit ile birleştirilip geri getirildi",
                  task=tid, ref=task.archived_ref, merged=True)

    def _give_up(self, tid: str, reason: str) -> None:
        task = self.state.tasks[tid]
        task.blocker = reason[:3000]
        self._archive(tid)
        if self.config.consult_codex_on_blocker and not task.consulted:
            task.status = "AWAITING_DECISION"
            self._log("blocker", f"{tid}: takıldı, mimara sorulacak", task=tid, reason=reason)
        else:
            self._block(tid)

    def _block(self, tid: str) -> None:
        task = self.state.tasks[tid]
        task.status = "BLOCKED"
        for review in self.state.reviews.values():
            if review.status == "REPAIRING" and tid in review.task_ids:
                review.status = "FAILED"
        self._log("task_blocked", f"{tid}: ENGELLENDİ", task=tid, reason=task.blocker)

    # --- verification and checkpoint -----------------------------------------------------

    def _execute(self, command: Command, op: str, tid: str | None = None) -> dict:
        st, root = self.state, Path(self.state.worktree)
        cwd = (root / command.cwd).resolve()
        if not cwd.is_relative_to(root.resolve()) or not cwd.is_dir():
            raise PolicyError(f"{command.id}: cwd worktree içinde yok: {command.cwd}")
        base = self._log_base(f"{op}-{tid + '-' if tid else ''}{command.id}")
        st.inflight = {"op": op, "task_id": tid, "started_at": iso(self.clock.now())}
        self._save()
        if command.device:
            return self._on_device(command, base, tid)
        if command.committed and (dirty := [
                path for _, _, path in self.git.changes(self.git.tree_of(st.head), self.git.snapshot())
                if any(matches(path, p) for p in command.committed)]):
            return self._no_result(command, base, "Refused: this profile only runs committed, verified code, but these files "
                                   f"differ from HEAD: {dirty[:30]}. Finish this task without it; a later task can run it.")
        if down := self._unreachable(command):
            return self._no_result(command, base, f"Yerel servis yanıt vermiyor: {down}")
        if problem := self._back_up(command):
            return self._no_result(command, base, f"Yedek alınamadığı için çalıştırılmadı: {problem}")
        with Gateway(command, self.config) as gate:
            mounts = gate.mounts()
            for name in command.caches:
                mounts += ["--bind", str(cache_dir(name)), f"/run/cache/{name}"]
            if command.id == handover.IMPORT:
                mounts += ["--ro-bind", str(self.store.images), IMAGES,
                           "--ro-bind", str(Path(__file__).with_name("_image.py")), IMAGE]
            argv = wrap(gate.argv(command.argv), worktree=root, cwd=cwd, git_dir=self.git.common_dir(),
                        config=self.config, network=command.network, extra=mounts)
            try:
                done = run_process(argv, cwd=root, env={**command_env(self.config), **gate.env(), **command.env},
                                   log_base=base, timeout=command.timeout_seconds, should_stop=self.should_stop,
                                   on_spawn=lambda identity: self._flight(proc=identity),
                                   limits=command_limits(self.config))
            except OSError as exc:
                raise NeedsHuman(f"Komut başlatılamadı: {command.id}: {exc}") from exc
            finally:
                if gate.opened or gate.refused:
                    self.store.event("network", id=command.id, task=tid, opened=sorted(gate.opened),
                                     refused=sorted(gate.refused))
        code = 124 if done.timed_out else 125 if done.output_overflow else done.returncode
        if code == 1 and done.stderr.startswith("bwrap: execvp "):
            code = 127  # the program does not exist: that is not a failed check
        output = redact((done.stdout[-EXCERPT:] + "\n" + done.stderr[-EXCERPT:]).strip())
        if gate.refused:
            output += f"\n[controller] connections that are not approved were refused: {sorted(gate.refused)[:10]}"
        st.inflight = None
        self._stdout = done.stdout
        return {"id": command.id, "argv": command.argv, "returncode": code,
                "seconds": round(done.duration, 1), "log": f"{base.name}.stdout.log",
                "excerpt": output[-EXCERPT:]}

    def _unreachable(self, command: Command) -> str:
        """Address of an approved local service that stays silent; a short restart is waited for."""
        for service in (s for s in self.config.service if s.id in command.services):
            deadline = time.monotonic() + SERVICE_WAIT
            while True:
                try:
                    socket.create_connection((service.host, service.port), 5).close()
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        return f"{service.id} ({service.address})"
                    self._check_stop()
                    time.sleep(2)
        return ""

    def _back_up(self, command: Command) -> str:
        """The operator's fixed backup command for every service that this command can change. Runs on the host, takes
        nothing from the models, and its output stays in the run directory, which they cannot see."""
        for service in (s for s in self.config.service if s.id in command.services and s.backup):
            stamp = utcnow().strftime("%Y%m%dT%H%M%S%f")
            path = self.store.backups / f"{stamp}-{service.id}.backup"
            try:
                with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
                    done = subprocess.run(service.backup, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.PIPE,
                                          timeout=BACKUP_TIMEOUT, cwd="/")
                problem = done.stderr.decode("utf-8", "replace").strip()[-300:] or f"exit code {done.returncode}" \
                    if done.returncode else "" if path.stat().st_size else "empty backup"
            except (OSError, subprocess.TimeoutExpired) as exc:
                problem = str(exc)
            if problem:
                path.unlink(missing_ok=True)
                self._log("backup", f"{service.id}: yedek alınamadı: {redact(problem)}", id=command.id)
                return f"{service.id}: {redact(problem)}"
            self._log("backup", f"{service.id}: {command.id} öncesi yedek alındı: {path.name}", id=command.id,
                      file=path.name, bytes=path.stat().st_size)
        return ""

    def _pictures(self) -> str:
        """Take over new pictures of the architect and tell the developer what there is."""
        folder_of = getattr(self.adapters["codex"], "image_folder", None)
        if not self.config.image_paths or folder_of is None:
            return ""
        since = parse_iso(self.state.created_at).timestamp()
        for folder in filter(None, map(folder_of, self.state.providers["codex"].sessions)):
            for name, about in handover.collect(folder, self.store.images, since):
                if (name, about) not in self._seen_pictures:
                    self._seen_pictures.add((name, about))
                    self._log("image", f"Codex görseli {name}: {about}", file=name)
        return prompts.pictures(self.store.images)

    def _no_result(self, command: Command, base: Path, reason: str) -> dict:
        """The check could not run at all, which says nothing about the code."""
        self.state.inflight, self._stdout = None, ""
        atomic_write(Path(f"{base}.stdout.log"), reason)
        return {"id": command.id, "argv": command.argv, "returncode": 127, "seconds": 0.0, "excerpt": reason,
                "log": f"{base.name}.stdout.log", "unavailable": reason}

    def _on_device(self, command: Command, base: Path, tid: str | None) -> dict:
        st, begin = self.state, time.monotonic()
        device = Device(self.config, Path(st.worktree), self.store.evidence, tid or "gate", self.should_stop)
        code, text = device.run(command)
        text = redact(text)
        st.evidence += [{"task": tid, "file": p.name, "command": command.id, "head": st.head, "revision": st.plan_revision,
                         "at": iso(self.clock.now())} for p in device.files]
        if code == 127:
            return self._no_result(command, base, f"Emülatör kullanılamıyor: {text}")
        self._check_stop()
        atomic_write(Path(f"{base}.stdout.log"), text)
        st.inflight, self._stdout = None, text
        return {"id": command.id, "argv": command.argv, "returncode": code,
                "seconds": round(time.monotonic() - begin, 1), "log": f"{base.name}.stdout.log", "excerpt": text[-EXCERPT:]}

    def _show_app(self) -> None:
        """Leave the current state of the app visible on the emulator. Best effort, never a reason to fail."""
        if not self.config.android_serial or self.state.status == "PAUSED":
            return
        for step in (["device-launch"], ["device-wait", "seconds=8"], ["device-screenshot", "name=son-durum"]):
            check = self._on_device(Command(step[0], step, device="action"), self._log_base("final-" + step[0]), None)
            if check["returncode"]:
                self._log("device", f"Uygulama emülatörde açık bırakılamadı: {check['excerpt'][:200]}", id=step[0])
                return

    def _verify(self, tid: str) -> None:
        st, task, spec = self.state, self.state.tasks[tid], self.specs[tid]
        self._status("VERIFYING")
        tree = self._work_tree()
        task.checks = []
        if problem := self._sync_setup():
            self._attempt_failed(tid, f"The dependencies cannot be installed: {problem}")
            return
        for command in self.config.verification:
            if not command.always and command.id not in spec["verification_ids"]:
                continue
            if known := self._passed.get((tree, command.id)):
                task.checks.append({**known, "reused": True})  # same content, same command, already passed
                continue
            try:
                check = self._execute(command, "verify", tid)
            finally:
                if self.git.head() != st.head:
                    raise StateError("Doğrulama komutu Git HEAD değerini değiştirdi.")
                self._settle(tree, command, f"{tid}-verify")  # generated files are never committed
                st.inflight = None
            task.checks.append(check)
            if reason := check.get("unavailable"):
                self._log("check", f"{tid}: {command.id} çalıştırılamadı: {reason}", task=tid, id=command.id,
                          argv=command.argv, returncode=127, seconds=0)
                if not command.device or command.always:
                    raise NeedsHuman(f"{command.id} doğrulaması çalıştırılamadı: {reason}")
                task.blocker = reason
                self._archive(tid)
                self._block(tid)
                return
            if check["returncode"] == 127 and "/" not in command.argv[0]:
                raise NeedsHuman(f"Doğrulama komutu {command.id} çalıştırılamıyor: '{command.argv[0]}' sandbox içinde "
                                 "bulunamadı. Bunu hiçbir model düzeltemez; aracı kurun veya readonly_paths ekleyin.")
            if check["returncode"] == 0:
                self._passed[(tree, command.id)] = check
            self._log("check", f"{tid}: {command.id} → {check['returncode']}", task=tid, id=command.id,
                      argv=command.argv, returncode=check["returncode"], seconds=check["seconds"])
        failed = [c for c in task.checks if c["returncode"] != 0]
        if failed or not task.checks:
            self._attempt_failed(tid, "\n\n".join(
                f"Check {c['id']} {c['argv']} failed with exit code {c['returncode']}:\n{c['excerpt']}"
                for c in failed) or "No verification command ran.")
            return
        self._checkpoint(tid, tree)

    def _checkpoint(self, tid: str, tree: str) -> None:
        st, task = self.state, self.state.tasks[tid]
        clean = self.git.tree_of(st.head)
        if tree == clean:
            task.no_change = not task.commits
            self._checkpointed(tid, None, [])
            return
        paths = [path for _, _, path in self.git.changes(clean, tree)]
        kind = "fix" if task.repairing else "task"
        commit = self.git.commit_tree(tree, st.head, f"{kind}({tid}): {self.specs[tid]['title']}\n\n"
                                      f"Orchestrator-Run: {st.run_id}\nOrchestrator-Task: {tid}\n")
        # Write-ahead: after a crash here _reconcile recognises the commit as ours.
        st.inflight = {"op": "checkpoint", "task_id": tid, "commit": commit, "paths": paths}
        self._save()
        self.git.advance(st.branch, commit, st.head)
        self._checkpointed(tid, commit, paths)

    def _checkpointed(self, tid: str, commit: str | None, paths: list[str]) -> None:
        st, task = self.state, self.state.tasks[tid]
        if commit:
            repaired = bool(task.commits)
            st.head = commit
            task.commits.append(commit)
            task.changed_paths = sorted({*task.changed_paths, *paths})
            if repaired:
                self._reopen(decisions.dependents(self.plan, {tid}))
            for review in st.reviews.values():
                if review.status == "PASS" and tid in review.task_ids:
                    review.status = "REPAIRING"  # it passed without this commit
        self._finished_tasks += not task.verified_commit or bool(commit)
        # Checked again without a change: an existing review stays valid.
        reviews = [r.status for r in st.reviews.values() if tid in r.task_ids]
        kept = not commit and "PASS" in reviews and "REPAIRING" not in reviews
        task.status, task.blocker, task.feedback = "REVIEWED" if kept else "VERIFIED", None, []
        task.session_id, task.repairing = None, False
        task.verified_commit, task.verified_revision = st.head, st.plan_revision
        st.partial = st.inflight = None
        self._save()
        if self.plan:
            ledger.write(self.store, st, self.plan, self.config)
        self._log("checkpoint", f"{tid}: doğrulandı, commit {commit[:12] if commit else '(değişiklik yok)'}",
                  task=tid, commit=commit)

    def _reopen(self, ids: set[str]) -> None:
        """The basis of these finished tasks changed: check them again, and review them again if needed."""
        st = self.state
        for tid in ids:
            task = st.tasks[tid]
            if task.status not in DONE_STATES:
                continue
            for review in st.reviews.values():
                if task.status == "REVIEWED" and review.status == "PASS" and tid in review.task_ids:
                    review.status = "REPAIRING"
            task.status = "IMPLEMENTED"
            self._log("reopened", f"{tid}: bağlı olduğu iş değişti, yeniden doğrulanacak", task=tid)

    # --- architect -----------------------------------------------------------------------

    def _review(self, review: ReviewState) -> None:
        st = self.state
        self._status("MILESTONE_REVIEW")
        shots = [self.store.evidence / e["file"] for e in st.evidence if e["task"] in review.task_ids]
        result = self._call("codex", f"review:{review.id}", prompts.review(review, st, self.plan, self.config, shots),
                            "review", self.config.review_timeout_seconds,
                            images=[p for p in shots if p.is_file()][-MAX_IMAGES:])
        if result.error and result.error.kind in WAIT_KINDS:
            return
        problem = result.error.message if result.error else None
        if not problem:
            data = result.data
            verdict, findings = data["verdict"], data["findings"]
            operator = review.id.startswith("operator:")
            unknown = {f["task_id"] for f in findings} - set([OPERATOR] if operator else review.task_ids)
            if unknown:
                problem = f"İnceleme bilinmeyen görevlere atıf yapıyor: {sorted(unknown)}"
            elif verdict == "CHANGES_REQUIRED" and not findings:
                problem = "CHANGES_REQUIRED kararı bulgu içermiyor"
            elif verdict == "PASS" and any(f["severity"] != "minor" for f in findings):
                verdict = "CHANGES_REQUIRED"  # contradictory answer: the strict reading wins
            elif verdict in ("BLOCKED", "HUMAN_REQUIRED") and self._delegated() and not any(
                    d["type"] in ("HUMAN_REQUIRED", "BLOCKED") for d in data["decisions"]):
                problem = (f"verdict {verdict} without a matching decision leaves the work without an owner. Decide it: PASS, "
                           "CHANGES_REQUIRED with findings, BLOCKED decisions for tasks that have to wait for "
                           "something, or a HUMAN_REQUIRED decision with its human_category")
            if problem:
                st.op_feedback[review.id] = [redact(problem)]
        outcome = None
        if not problem:
            outcome, problem = self._evaluate(data, review.id)
        if problem:
            self._log("review_invalid", f"Geçersiz inceleme: {problem}", review=review.id, reason=problem)
            if self._op_failed(review.id) >= 2:
                review.status, review.summary = "HUMAN_REQUIRED", problem
            return
        review.verdict, review.summary, review.findings = verdict, data["summary"], findings
        review.history.append({"verdict": verdict, "base": review.base, "head": review.head,
                               "commits": review.commits, "findings": findings})
        self._log("review", f"{review.title}: {verdict}", review=review.id, verdict=verdict,
                  findings=len(findings))
        st.op_failures.pop(review.id, None)
        if operator and verdict == "CHANGES_REQUIRED" and any(d["type"] == "ADD_TASK" for d in outcome.accepted):
            review.status = "PASS"  # the findings on the operator's commits became tasks
        elif operator and verdict != "PASS":
            review.status = "HUMAN_REQUIRED"
        elif verdict == "PASS":
            review.status = "PASS"
            for tid in review.task_ids:
                st.tasks[tid].status = "REVIEWED"
        elif verdict == "CHANGES_REQUIRED" and review.repair_rounds < self.config.max_review_repair_rounds:
            review.repair_rounds += 1
            review.status = "REPAIRING"
            for tid in dict.fromkeys(f["task_id"] for f in findings):
                task = st.tasks[tid]
                task.status, task.repairing, task.attempts = "NEEDS_REPAIR", True, 0
                task.no_change_claims, task.session_id = 0, None
                task.feedback = [
                    f"REVIEW ({f['severity']}) {f['file']}: {f['description']}\nRequired: {f['required_change']}"
                    for f in findings if f["task_id"] == tid]
        elif verdict == "CHANGES_REQUIRED":
            review.status = "FAILED"
            for tid in dict.fromkeys(f["task_id"] for f in findings):
                task = st.tasks[tid]
                task.blocker, task.repairing = f"Onarım sonrası inceleme geçmedi: {review.summary}", True
                task.status = "AWAITING_DECISION" if self._delegated() and not task.consulted else "BLOCKED"
                task.feedback = [f"REVIEW ({f['severity']}) {f['file']}: {f['description']}\nRequired: "
                                 f"{f['required_change']}" for f in findings if f["task_id"] == tid]
        else:
            review.status = "HUMAN_REQUIRED"
        self._adopt(outcome)

    # --- technical plan management ---------------------------------------------------------

    def _evaluate(self, data: dict, op: str) -> tuple[decisions.Outcome, str | None]:
        """Check the typed decisions of an answer without applying them. A refusal is recorded and explained."""
        st = self.state
        outcome = decisions.evaluate(self.plan, data, st, self.config, self.git)
        if not outcome.problems:
            st.op_feedback.pop(op, None)
            return outcome, None
        problems = [redact(p) for p in outcome.problems[:30]]
        st.op_feedback[op] = problems
        st.rejected_decisions = [*st.rejected_decisions, {
            "op": op, "at": iso(self.clock.now()), "revision": st.plan_revision, "problems": problems,
            "decisions": [{k: d[k] for k in ("decision_id", "type", "task_ids", "rationale")}
                          for d in data["decisions"]]}][-100:]
        self._log("decisions_rejected", f"Yönetim kararları reddedildi: {problems[0]}", op=op, problems=problems)
        return outcome, "Yönetim kararları reddedildi: " + "; ".join(problems[:5])

    def _adopt(self, outcome: decisions.Outcome) -> None:
        """Turn an accepted batch into a new plan revision. Effects and revision are saved together."""
        st = self.state
        if not outcome.accepted:
            return
        self._new_revision(outcome.plan, outcome.accepted)
        st.questions += outcome.questions
        st.replan_requested = False
        for action, tid, text in outcome.effects:
            text, owner = redact(text), st.partial and st.partial["task_id"] == tid
            if action == "add":
                origin, replans = outcome.lineage[tid]
                st.tasks[tid] = TaskState(tid, origin=origin, replans=replans)
                continue
            if action == "consult":  # here tid is the decision id
                st.consults.append({"id": tid, "question": text, "status": "OPEN", "answer": ""})
                st.replan_requested = True
                continue
            task = st.tasks[tid]
            if action == "update":
                task.feedback.append(f"GUIDANCE from the architect: the task definition changed: {text}")
                continue
            if owner or action in ("cancel", "block"):
                self._archive(tid)
            if action == "cancel":
                task.status, task.blocker = "CANCELLED", None
                for rid, review in list(st.reviews.items()):
                    review.task_ids = [t for t in review.task_ids if t != tid]
                    if not review.task_ids and not rid.startswith("operator:"):
                        del st.reviews[rid]
            elif action == "block":
                task.blocker = text
                self._block(tid)
            elif action == "hold":  # its commits stay; it is checked and reviewed again once it is released
                task.blocker, task.held = text, True
                self._block(tid)
                for review in st.reviews.values():
                    if tid in review.task_ids:
                        review.status = "REPAIRING"
            elif action == "release":
                task.status, task.held, task.blocker, task.consulted = "IMPLEMENTED", False, None, False
                task.replans += 1
                for review in st.reviews.values():
                    if tid in review.task_ids and review.status == "FAILED":
                        review.status = "REPAIRING"
            elif action == "replan":
                task.status, task.held, task.needs_permission = "NEEDS_REPAIR" if task.commits else "PENDING", False, ""
                task.replans, task.attempts, task.consulted, task.blocker = task.replans + 1, 0, False, None
                task.feedback = [f for f in task.feedback if f.startswith("REVIEW")] + [
                    f"GUIDANCE from the architect: {text}"]
                for review in st.reviews.values():
                    if tid in review.task_ids and review.status == "FAILED":
                        review.status = "REPAIRING"
            elif action == "reject":
                task.status, task.repairing, task.attempts, task.replans = "NEEDS_REPAIR", True, 0, task.replans + 1
                task.feedback = [f"REVIEW (architect): {text}"]
                for review in st.reviews.values():
                    if tid in review.task_ids and review.status in ("PASS", "REVIEW_PENDING"):
                        review.status = "REPAIRING"
        self._log("plan_revision", f"Teknik plan revizyonu {st.plan_revision}: "
                  + ", ".join(f"{d['type']}({d['decision_id']})" for d in outcome.accepted),
                  revision=st.plan_revision, hash=st.plan_revision_hash,
                  decisions=[{k: d[k] for k in ("decision_id", "type", "task_ids", "rationale")}
                             for d in outcome.accepted], questions=outcome.questions)

    def _replan(self, advance: bool = False) -> None:
        """Let the architect turn an answer into plan decisions, or (advance) open the way for blocked work."""
        st = self.state
        self._status("MILESTONE_REVIEW")
        result = self._call("codex", "manage", prompts.manage(st, self.plan, self.config, self._roadmap_open()
                                                              if advance else None), "decision",
                            self.config.review_timeout_seconds)
        if result.error and result.error.kind in WAIT_KINDS:
            return
        outcome, problem = (None, result.error.message) if result.error else self._evaluate(result.data, "manage")
        if problem:
            if self._op_failed("manage") >= 2:
                st.op_failures.pop("manage")
                if not advance:
                    raise NeedsHuman(f"Codex yanıtınızı geçerli plan kararlarına çeviremedi: {problem}")
                st.autonomy_mark = f"{st.head}:{st.plan_revision}"  # the open points themselves are reported
            return
        st.op_failures.pop("manage", None)
        st.replan_requested = False
        self._adopt(outcome)
        if advance:
            st.autonomy_rounds += 1
            st.autonomy_mark = f"{st.head}:{st.plan_revision}"

    def _consult(self, asked: dict) -> None:
        """The architect wants the developer's opinion before deciding. Read-only; the decision stays with Codex."""
        st = self.state
        self._status("MILESTONE_REVIEW")
        op = f"consult:{asked['id']}"
        result = self._call("claude", op, prompts.consult(asked, self.plan, self.config, st), "opinion",
                            self.config.review_timeout_seconds, read_only=True)
        if result.error and result.error.kind in WAIT_KINDS:
            return
        if result.error and self._op_failed(op) < 2:
            return
        st.op_failures.pop(op, None)
        asked["status"] = "ANSWERED"
        asked["answer"] = f"No opinion available: {result.error.message}" if result.error else \
            json.loads(redact(json.dumps(result.data, ensure_ascii=False)))
        st.replan_requested = True
        self._log("consult", f"Claude görüşü alındı: {asked['id']}", id=asked["id"], question=asked["question"],
                  answer=asked["answer"])

    def _decide(self, tid: str) -> None:
        task = self.state.tasks[tid]
        self._status("MILESTONE_REVIEW")
        op = f"decision:{tid}"
        result = self._call("codex", op, prompts.decision(self.specs[tid], task, self.state, self.plan, self.config),
                            "decision", self.config.review_timeout_seconds)
        if result.error and result.error.kind in WAIT_KINDS:
            return
        outcome, problem = (None, result.error.message) if result.error else self._evaluate(result.data, op)
        asks = bool(outcome) and any(e[0] == "consult" for e in outcome.effects)
        if not problem and result.data["decision"] == "REPLAN" and not asks and tid not in {e[1] for e in outcome.effects}:
            problem = f"REPLAN contains no decision that changes task {tid}"
            self.state.op_feedback[op] = [problem]
        if problem and self._op_failed(op) < 2:
            return
        self.state.op_failures.pop(op, None)
        if problem:
            outcome, result.data = None, None
        if outcome and asks and tid not in {e[1] for e in outcome.effects}:
            self._adopt(outcome)
            return  # this task is decided with the developer's opinion at hand
        task.consulted = True
        if outcome:
            self._adopt(outcome)
            if tid in {e[1] for e in outcome.effects}:
                return  # the plan change decides what happens to this task
        decision = result.data["decision"] if result.data else "BLOCKED"
        self._log("decision", f"{tid}: mimar kararı {decision}", task=tid, decision=decision)
        if decision == "RETRY_WITH_GUIDANCE":
            task.status, task.needs_permission = "NEEDS_REPAIR" if task.repairing else "PENDING", ""
            for review in self.state.reviews.values():
                if tid in review.task_ids and review.status == "FAILED":
                    review.status = "REPAIRING"
            task.attempts = self.config.max_worker_attempts_per_task - 1
            task.feedback = [f for f in task.feedback if f.startswith("REVIEW")]
            task.feedback.append(f"GUIDANCE from the architect: {result.data['guidance']}")
        else:
            if result.data:
                task.blocker = f"{task.blocker}\nMimar ({decision}): {result.data['guidance']}"
            self._block(tid)

    # --- final validation ------------------------------------------------------------------

    def _final_steps(self) -> list[tuple[str | None, Callable[[], None]]]:
        """ROADMAP_COMPLETE reached: gates, developer audit, architect acceptance, each once per commit."""
        st, final = self.state, self.state.final
        if not self.config.gate or st.release_ready_head == st.head:
            return []
        if (final.head, final.revision) != (st.head, st.plan_revision) or not final.gates:
            return [(None, self._run_gates)]
        if any(g["required"] and g["status"] in ("UNAVAILABLE", "UNCONFIGURED") for g in final.gates):
            return []  # no model can repair this; asking one would only spend quota
        if final.audit is None:
            return [("claude", self._audit)]
        if final.acceptance is None:
            return [("codex", self._accept)]
        return []

    def _run_gates(self) -> None:
        st = self.state
        self._status("ROADMAP_COMPLETE")
        self._log("roadmap_complete", "Yol haritası tamamlandı; yayın kapıları denetleniyor", head=st.head,
                  revision=st.plan_revision)
        self._status("FINAL_VALIDATION")
        tree, checks = self.git.tree_of(st.head), {}
        if problem := self._sync_setup():
            raise NeedsHuman(f"Yayın kapıları için bağımlılıklar kurulamadı: {problem}")
        for command in self.config.verification:
            if not any(command.id in g.checks for g in self.config.gate):
                continue
            try:  # always executed afresh: this is the evidence for the release decision
                check = self._execute(command, "gate")
            finally:
                if self.git.head() != st.head:
                    raise StateError("Kapı komutu Git HEAD değerini değiştirdi.")
                self._settle(tree, command, f"gate-{command.id}")
                st.inflight = None
            checks[command.id] = {**check, "stdout": self._stdout}
            self._log("gate_check", f"Kapı kontrolü {command.id} → {check['returncode']}", id=command.id,
                      argv=command.argv, returncode=check["returncode"], log=check["log"])
        previous = st.final
        st.final = FinalState(
            cycle=previous.cycle + 1, head=st.head, revision=st.plan_revision,
            gates=gates.evaluate(self.config, checks), signatures=previous.signatures, carried=gates.carry_over(st),
            history=previous.history,
            checks={cid: {k: v for k, v in c.items() if k != "stdout"} for cid, c in checks.items()})
        self._log("gates", "Yayın kapıları: " + ", ".join(f"{g['id']}={g['status']}" for g in st.final.gates),
                  cycle=st.final.cycle, head=st.head, results={g["id"]: g["status"] for g in st.final.gates})

    def _audit(self) -> None:
        st = self.state
        self._status("FINAL_VALIDATION")
        result = self._call("claude", "audit", prompts.audit(st, self.plan, self.config), "audit",
                            self.config.worker_timeout_seconds, read_only=True)
        if result.error and result.error.kind in WAIT_KINDS:
            return
        problem = result.error.message if result.error else None
        if not problem and len({f["id"] for f in result.data["findings"]}) != len(result.data["findings"]):
            problem = "bulgu kimlikleri benzersiz değil"
        if not problem:
            wrong = [f"finding id {f['id']} belongs to an earlier finding" for f in result.data["findings"]
                     if f["id"] in {c["id"] for c in st.final.carried}]
            problem = "; ".join(wrong + gates.misplaced(result.data["findings"], self.git, st.head))
        if problem:
            st.op_feedback["audit"] = [redact(problem)]
            self._log("audit_invalid", f"Kalite taraması tamamlanamadı: {problem}", reason=problem)
            if self._op_failed("audit") >= self.config.max_worker_attempts_per_task:
                st.op_failures.pop("audit")
                raise NeedsHuman(f"Kalite taraması tamamlanamadı: {problem}")
            return
        st.op_failures.pop("audit", None)
        st.op_feedback.pop("audit", None)
        st.final.audit = json.loads(redact(json.dumps(result.data, ensure_ascii=False)))
        self._log("audit", f"Kalite taraması: {len(result.data['findings'])} bulgu", findings=len(result.data["findings"]))

    def _accept(self) -> None:
        """The architect judges aggregated evidence once per cycle; the controller has the last word."""
        st, final = self.state, self.state.final
        self._status("FINAL_VALIDATION")
        failed = {cid: c["excerpt"] for cid, c in final.checks.items() if c["returncode"]}
        result = self._call("codex", "acceptance", prompts.acceptance(st, self.plan, self.config, failed), "acceptance",
                            self.config.plan_timeout_seconds)
        if result.error and result.error.kind in WAIT_KINDS:
            return
        data, outcome, problems = result.data, None, []
        if result.error:
            problems = [result.error.message]
        else:
            problems = gates.acceptance_problems(data, self.plan, st, self.config, self.git)
            if data["verdict"] == "ACCEPT" and data["decisions"]:
                problems.append("ACCEPT must not contain decisions")
            if data["verdict"] == "CHANGES_REQUIRED" and not data["decisions"]:
                problems.append("CHANGES_REQUIRED must contain the decisions that repair the problems")
            if data["verdict"] == "ACCEPT" and not problems:
                final.acceptance = data
                problems = self._readiness()
                final.acceptance = None
            if not problems and data["verdict"] == "CHANGES_REQUIRED":
                outcome, problem = self._evaluate(data, "acceptance")
                problems = [problem] if problem else []
        if problems:
            st.op_feedback["acceptance"] = [redact(p) for p in problems[:30]]
            self._log("acceptance_invalid", f"Nihai değerlendirme kabul edilmedi: {problems[0]}", problems=problems)
            if self._op_failed("acceptance") >= 2:
                st.op_failures.pop("acceptance")
                if data:  # keep it as evidence of why the run is not ready
                    final.acceptance = {**data, "verdict": "INVALID", "problems": st.op_feedback["acceptance"]}
                else:
                    raise NeedsHuman("Codex geçerli bir nihai değerlendirme üretemedi: " + "; ".join(problems[:5]))
            return
        st.op_failures.pop("acceptance", None)
        st.op_feedback.pop("acceptance", None)
        final.acceptance = data
        final.history.append({"cycle": final.cycle, "head": st.head, "revision": st.plan_revision,
                              "verdict": data["verdict"], "summary": redact(data["summary"]),
                              "gates": {g["id"]: g["status"] for g in final.gates}, "at": iso(self.clock.now())})
        self._log("acceptance", f"Nihai değerlendirme (döngü {final.cycle}): {data['verdict']}", verdict=data["verdict"],
                  cycle=final.cycle, head=st.head)
        if data["verdict"] == "ACCEPT":
            st.release_ready_head = st.head
        elif data["verdict"] == "CHANGES_REQUIRED":
            signature = canonical_hash([
                sorted((g["id"], g["status"]) for g in final.gates if g["status"] not in ("PASS", "NOT_APPLICABLE")),
                sorted(c["id"] for c in data["criteria"] if c["status"] != "MET"),
                sorted((f["severity"], f["file"]) for f in data["findings"] if f["resolution"] == "OPEN")])
            if signature in final.signatures or final.cycle >= self.config.max_quality_cycles:
                self._log("no_progress", "Kalite döngüsü ilerlemiyor veya sınıra ulaştı; yeni onarım görevi açılmadı",
                          cycle=final.cycle, repeated=signature in final.signatures)
                return
            final.signatures.append(signature)
            self._adopt(outcome)

    def _next_level(self) -> None:
        st = self.state
        self._status("NEXT_LEVEL")
        result = self._call("codex", "next_level", prompts.next_level(st, self.plan), "next-level",
                            self.config.review_timeout_seconds)
        if result.error and result.error.kind in WAIT_KINDS:
            return
        if result.error:
            if self._op_failed("next_level") >= 2:
                st.op_failures.pop("next_level")
                st.next_level_status = "FAILED"  # does not change what was reached; only the proposal is missing
                st.next_level_summary = f"Öneri üretilemedi: {result.error.message}"
                self._log("next_level_failed", st.next_level_summary, reason=result.error.message)
            return
        rank = {"high": 0, "medium": 1, "low": 2}
        lines = ["# Sonraki Geliştirme Seviyesi (ÖNERİ — onaylanmadı)", "", result.data["summary"], ""]
        for item in sorted(result.data["items"], key=lambda i: rank[i["priority"]]):
            lines += [f"## {item['id']}: {item['title']}", "",
                      f"- Tür: {item['category']} | Öncelik: {item['priority']}",
                      f"- Gerekçe: {item['rationale']}", f"- Kanıt: {item['evidence']}",
                      "- Kabul ölçütleri:", *[f"  - {c}" for c in item["acceptance_criteria"]], ""]
        atomic_write(self.store.next_level_file, "\n".join(lines))
        st.next_level_status, st.next_level_summary = "DONE", result.data["summary"]
        self._log("next_level", "NEXT_LEVEL.md hazırlandı")


def _lost_session(message: str) -> bool:
    text = message.lower()
    return "no conversation found" in text or "no rollout found" in text or \
        "session id" in text and "not found" in text


def _dump(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False)
