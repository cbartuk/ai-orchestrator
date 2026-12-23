"""The deterministic state machine. Uses no model tokens itself."""
from __future__ import annotations

import random
import threading
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from . import prompts, quota
from .adapters.base import Adapter, AgentRequest, AgentResult
from .errors import (ApprovalError, Interrupted, NeedsHuman, OrchestratorError,
                     PolicyError, StateError)
from .gitops import Git
from .plan import bundle_hash, make_bundle, plan_problems
from .policy import Command, Config, command_env, path_violation
from .process import redact, run_process
from .reporting import write_report
from .sandbox import wrap
from .state import (ProviderState, ReviewState, RunState, RunStore, TaskState, atomic_write, iso,
                    parse_iso, utcnow)

DONE_STATES = ("VERIFIED", "REVIEWED")
WAIT_KINDS = (quota.QUOTA, quota.TRANSIENT)
RETRYABLE = (quota.PROTOCOL, quota.TIMEOUT, quota.TURN_LIMIT)
MAX_CONTINUATIONS = 20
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
                 max_tasks: int | None = None, max_minutes: float | None = None):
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
        self._finished_tasks = 0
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
            st.next_action = ("Nedeni giderin, ardından: python -m orchestrator resume "
                              f"--run {st.run_id}")
        except BaseException as exc:
            st.status, st.stop_reason = "HUMAN_REQUIRED", f"İç hata: {type(exc).__name__}: {exc}"
            self.store.event("internal_error", traceback=redact(traceback.format_exc()))
            raise
        finally:
            self.store.stop_file.unlink(missing_ok=True)
            self._save()
            self._log("stopped", f"Durum: {st.status}. {st.stop_reason}", status=st.status,
                      reason=st.stop_reason)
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
        while True:
            self._check_stop()
            if not quota.available(st.providers["codex"], self.clock.now()):
                self._wait(["codex"])
                continue
            self._status("PLANNING")
            result = self._call("codex", "plan", prompts.plan(st, roadmap, self.config), "plan",
                                self.config.plan_timeout_seconds)
            if result.error and result.error.kind in WAIT_KINDS:
                continue
            if result.error:
                problems = [result.error.message]
            else:
                problems = plan_problems(result.data, self.config, self.git, st.baseline_commit)
            if not problems:
                break
            st.plan_feedback = problems[:40]
            self._log("plan_rejected", "Plan doğrulamadan geçmedi", problems=problems)
            if self._op_failed("plan") >= 2:
                st.op_failures.pop("plan")
                raise NeedsHuman("Codex geçerli bir plan üretemedi: " + "; ".join(problems[:5]))
        bundle = make_bundle(st, result.data, self.config)
        atomic_write(self.store.plan_file, _dump(bundle), 0o400)
        self.plan = result.data
        st.plan_hash = bundle_hash(bundle)
        st.plan_feedback = []
        self._status("WAIT_FOR_HUMAN_APPROVAL")
        st.stop_reason = "Plan hazır, insan onayı bekleniyor"
        st.next_action = f"İncele ve onayla: python -m orchestrator approve --run {st.run_id}"

    def _prepare(self) -> None:
        st = self.state
        for command in self.config.setup:
            self._log("setup", f"Kurulum: {command.id}", command=command.argv)
            check = self._execute(command, "setup")
            if check["returncode"] != 0:
                raise NeedsHuman(f"Kurulum komutu başarısız: {command.id} "
                                 f"(kod {check['returncode']}). Log: {check['log']}")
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
        st.prepared = True
        self._save()

    def load_approved_plan(self) -> None:
        """Re-checked before every operation: the plan must be byte-for-byte what was approved."""
        st = self.state
        if not st.approved_plan_hash:
            raise ApprovalError("Plan henüz bir insan tarafından onaylanmadı.")
        bundle = self.store.read_json(self.store.plan_file)
        if bundle_hash(bundle) != st.approved_plan_hash:
            raise ApprovalError("Onaylanan plan değişmiş; yeni bir plan ve onay gerekir.")
        if (bundle["worktree"], bundle["repo"], bundle["branch"], bundle["baseline_commit"]) != \
                (st.worktree, st.repo, st.branch, st.baseline_commit):
            raise StateError("Durum dosyası onaylanan planla uyuşmuyor.")
        self.config = Config.from_dict(bundle["config"])
        self.plan = bundle["plan"]
        self.specs = {t["id"]: t for t in self.plan["tasks"]}
        self.milestone_of = {t: m["id"] for m in self.plan["milestones"] for t in m["task_ids"]}

    def _run_body(self) -> None:
        st = self.state
        self.load_approved_plan()
        if st.status == "COMPLETE":
            return
        if set(st.tasks) != set(self.specs):
            if st.tasks:
                raise StateError("Görev listesi onaylanan planla uyuşmuyor.")
            st.tasks = {tid: TaskState(tid) for tid in self.specs}
        self._reconcile()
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
            ready = [action for provider, action in steps
                     if provider is None or quota.available(st.providers[provider], self.clock.now())]
            if ready:
                ready[0]()
            else:
                self._wait([provider for provider, _ in steps])
            self._save()

    def _reconcile(self) -> None:
        """Compare persisted state with Git before touching anything."""
        st, flight = self.state, self.state.inflight
        if not Path(st.worktree).is_dir():
            raise StateError(f"Worktree bulunamadı: {st.worktree}")
        if self.git.branch() != st.branch:
            raise StateError(f"Worktree beklenen dalda değil: {st.branch}")
        head = self.git.head()
        if flight and flight["op"] == "checkpoint" and head == flight["commit"] != st.head:
            # Crashed between moving the branch and saving the state: the commit is ours. Its index
            # may be stale, the files are already right.
            self.git.run("read-tree", head)
            self._checkpointed(flight["task_id"], head, flight["paths"])
        elif head != st.head:
            raise StateError(f"Worktree HEAD ({head[:12]}) kayıtlı durumla ({st.head[:12]}) uyuşmuyor. "
                             "Bilinçli elle commit için: resume --accept-head")
        elif flight and flight["op"] == "verify" and st.partial:
            self.git.restore(st.partial["tree"])  # drop files generated by the killed check
        elif flight and flight["op"] == "implement":
            self._capture_partial(flight["task_id"])
            self._log("interrupted_work", "Yarıda kalan çalışma bulundu; görev kaldığı yerden sürecek",
                      task=flight["task_id"], partial=bool(st.partial))
        elif flight and flight["op"] in ("setup", "baseline"):
            self.git.restore(self.git.tree_of(st.head))
        st.inflight = None
        tree, clean = self.git.snapshot(), self.git.tree_of(st.head)
        if tree == clean:
            if st.partial:
                task = st.tasks[st.partial["task_id"]]
                if task.status == "IMPLEMENTED":
                    task.status = "IMPLEMENTING"
            st.partial = None
        elif not st.partial or st.partial["tree"] != tree:
            raise StateError("Worktree içinde beklenmeyen, commit edilmemiş değişiklikler var. "
                             f"İnceleyin: git -C {st.worktree} status")
        self._save()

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
                commits = {c for t in members for c in st.tasks[t].commits}
                review.commits = [c for c in self.git.rev_list(st.baseline_commit, st.head) if c in commits]
                review.base = self.git.parent(review.commits[0]) if review.commits else st.head
                review.head = review.commits[-1] if review.commits else st.head
                review.status = "REVIEW_PENDING"
                self._log("review_pending", f"İnceleme sırada: {title}", review=rid,
                          base=review.base, head=review.head)
        self._save()

    def _next_steps(self) -> list[tuple[str | None, Callable[[], None]]]:
        """Candidate operations in priority order, at most a few; provider None needs no model."""
        st = self.state
        order = [t for m in self.plan["milestones"] for t in m["task_ids"]]
        steps: list[tuple[str | None, Callable[[], None]]] = []
        for tid in order:
            if st.tasks[tid].status == "IMPLEMENTED":
                return [(None, lambda t=tid: self._verify(t))]
        for review in st.reviews.values():
            if review.status == "REVIEW_PENDING":
                steps.append(("codex", lambda r=review: self._review(r)))
                break
        for tid in order:
            if st.tasks[tid].status == "AWAITING_DECISION":
                steps.append(("codex", lambda t=tid: self._decide(t)))
                break
        for wanted in ("IMPLEMENTING", "NEEDS_REPAIR", "PENDING"):
            ready = [t for t in order if st.tasks[t].status == wanted
                     and (wanted != "PENDING" or self._deps_ready(t))]
            if ready:
                steps.append(("claude", lambda t=ready[0]: self._implement(t)))
                break
        if not steps and all(t.status == "REVIEWED" for t in st.tasks.values()) \
                and self.config.propose_next_level and not st.next_level_done:
            steps.append(("codex", self._next_level))
        return steps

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
        st = self.state
        if all(t.status == "REVIEWED" for t in st.tasks.values()):
            self._status("COMPLETE")
            st.finished_at = iso(self.clock.now())
            st.stop_reason = "Yol haritası tamamlandı ve incelendi"
            st.next_action = f"Dalı inceleyip birleştirin: {st.branch}"
            if self.store.next_level_file.exists():
                st.next_action += f". Sonraki seviye: python -m orchestrator next --run {st.run_id}"
            return
        human = [r.title for r in st.reviews.values() if r.status == "HUMAN_REQUIRED"]
        blocked = [f"{t.id}: {t.blocker}" for t in st.tasks.values() if t.status == "BLOCKED"]
        self._status("HUMAN_REQUIRED" if human else "BLOCKED")
        st.stop_reason = "; ".join([f"İnsan kararı gerekli: {h}" for h in human] + blocked)[:2000] \
            or "Yürütülebilir görev kalmadı"
        st.next_action = ("Engelleri inceleyin; yeniden denemek için: python -m orchestrator resume "
                          f"--run {st.run_id} --retry-blocked")

    # --- model calls ---------------------------------------------------------------------

    def _op_failed(self, op: str) -> int:
        self.state.op_failures[op] = self.state.op_failures.get(op, 0) + 1
        self._save()
        return self.state.op_failures[op]

    def _call(self, provider: str, op: str, prompt: str, schema: str, timeout: float,
              task_id: str | None = None, resume: str | None = None) -> AgentResult:
        st, ps = self.state, self.state.providers[provider]
        base = self._log_base(f"{provider}-{op}")
        atomic_write(self.store.handoffs / f"{base.name}.md", redact(prompt))
        before = self.git.snapshot() if provider == "codex" else None
        st.inflight = {"op": "implement" if task_id else op, "task_id": task_id,
                       "provider": provider, "started_at": iso(self.clock.now())}
        ps.calls += 1
        self._save()
        self._log("call", f"{provider} → {op}", provider=provider, op=op, log=base.name)
        request = AgentRequest(op.split(":")[0], prompt, Path(st.worktree), schema, timeout, base, resume)
        try:
            result = self.adapters[provider].run(request, self.should_stop)
        finally:
            if task_id:
                self._capture_partial(task_id)
            st.inflight = None
            self._save()
        if self.git.head() != st.head or self.git.branch() != st.branch:
            raise StateError(f"{provider} çağrısı sırasında Git HEAD/dal değişti.")
        if before is not None and self.git.snapshot() != before:
            raise PolicyError("Salt okunur Codex çağrısı sırasında worktree değişti.")
        for key, value in result.usage.items():
            ps.usage[key] = ps.usage.get(key, 0) + value
        if result.session_id and result.session_id not in ps.sessions:
            ps.sessions.append(result.session_id)
        error = result.error
        self.store.event("result", provider=provider, op=op, session=result.session_id,
                         error=error.kind if error else None,
                         message=redact(error.message) if error else None, denials=result.denials)
        if error:
            error.message = redact(error.message)
        if error is None or error.kind in RETRYABLE:
            quota.clear_wait(ps)
            if result.extra_usage and not self.config.allow_extra_usage:
                info = quota.ErrorInfo(quota.QUOTA, "Plan kotası bitti; ücretli ek kullanım kullanılmıyor",
                                       quota.sane_reset(result.extra_usage_until, self.clock.now()))
                quota.schedule_wait(ps, info, op, self.clock.now(), self.config, self.rng)
        elif error.kind in WAIT_KINDS:
            if resume is None or not _lost_session(error.message):
                quota.schedule_wait(ps, error, op, self.clock.now(), self.config, self.rng)
                self._log("provider_wait", f"{provider}: {error.kind}: {error.message[:160]}",
                          provider=provider, kind=error.kind, reset_at=ps.reset_at,
                          next_retry_at=ps.next_retry_at)
                if error.kind == quota.TRANSIENT and ps.consecutive > self.config.max_transient_retries:
                    quota.clear_wait(ps)
                    raise NeedsHuman(f"{provider}: geçici hata sürekli yineleniyor: {error.message}")
        elif not (resume and _lost_session(error.message)):
            quota.clear_wait(ps)
            raise NeedsHuman(f"{provider} {error.kind} hatası: {error.message}")
        self._save()
        return result

    # --- worker --------------------------------------------------------------------------

    def _implement(self, tid: str) -> None:
        st, task, spec = self.state, self.state.tasks[tid], self.specs[tid]
        task.status = "IMPLEMENTING"
        self._status("IMPLEMENTING")
        self._save()
        resume = task.session_id
        result = self._call("claude", f"implement:{tid}",
                            prompts.implement(spec, task, st, self.plan, bool(st.partial)),
                            "worker-result", self.config.worker_timeout_seconds, tid, resume)
        error = result.error
        if error and resume and _lost_session(error.message):
            task.session_id = None
            return
        task.session_id = result.session_id or task.session_id
        if error and error.kind in WAIT_KINDS:
            return
        tree = st.partial["tree"] if st.partial else None
        if error and error.kind == quota.TURN_LIMIT:
            # Not a failure: keep going as long as the call made progress.
            progressed = tree is not None and tree != (task.progress_tree or None)
            task.progress_tree = tree or ""
            task.continuations += 1
            if progressed and task.continuations <= MAX_CONTINUATIONS:
                self._log("continuation", f"{tid}: tur sınırı, sürdürülüyor", task=tid)
                return
        task.attempts += 1
        task.total_attempts += 1
        task.continuations, task.progress_tree = 0, ""
        if error:
            self._attempt_failed(tid, f"Worker call failed: {error.kind}: {error.message}")
            return
        data = result.data
        task.worker_summary = redact(data["summary"])
        task.known_issues = [redact(i) for i in data["known_issues"]]
        if data["task_id"] != tid:
            self._attempt_failed(tid, f"Wrong task_id {data['task_id']!r}; expected {tid!r}.")
        elif data["status"] == "BLOCKED":
            self._give_up(tid, f"Worker BLOCKED: {task.worker_summary}")
        elif bad := sorted(set(result.denials) - {"Read", "Glob", "Grep"}):
            # Refused reads are harmless; a refused change means the result is incomplete.
            self._attempt_failed(tid, f"Permission denied for tools {bad}. Work within the allowed "
                                      "tools and paths.")
        elif problem := self._apply_deletions(spec, data["files_to_delete"]) or self._scope_problem(tid):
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

    def _apply_deletions(self, spec: dict, paths: list[str]) -> str | None:
        root = Path(self.state.worktree)
        for path in paths:
            reason = path_violation(path, spec["allowed_paths"], self.config, self._roadmap_path())
            target = root / path
            if reason or target.is_dir() and not target.is_symlink() or \
                    not target.parent.resolve().is_relative_to(root.resolve()):
                return f"files_to_delete refused: {path}: {reason or 'not a regular file'}"
        for path in paths:
            (root / path).unlink(missing_ok=True)
        return None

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

    def _give_up(self, tid: str, reason: str) -> None:
        """Archive the unfinished work under a ref so independent tasks start from a clean tree."""
        st, task = self.state, self.state.tasks[tid]
        task.blocker = reason[:3000]
        clean, tree = self.git.tree_of(st.head), self.git.snapshot()
        if tree != clean:
            commit = self.git.commit_tree(tree, st.head, f"Archived unfinished work: {tid}\n")
            task.archived_ref = f"refs/orchestrator/{st.run_id}/{tid}-{task.total_attempts}"
            self.git.keep_ref(task.archived_ref, commit)
            self.git.restore(clean)
        st.partial, task.session_id, task.no_change_claims = None, None, 0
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
        argv = wrap(command.argv, worktree=root, cwd=cwd, git_dir=self.git.common_dir(),
                    config=self.config, network=command.network)
        base = self._log_base(f"{op}-{tid + '-' if tid else ''}{command.id}")
        st.inflight = {"op": op, "task_id": tid, "started_at": iso(self.clock.now())}
        self._save()
        try:
            done = run_process(argv, cwd=root, env=command_env(self.config), log_base=base,
                               timeout=command.timeout_seconds, should_stop=self.should_stop)
        except OSError as exc:
            raise NeedsHuman(f"Komut başlatılamadı: {command.id}: {exc}") from exc
        code = 124 if done.timed_out else 125 if done.output_overflow else done.returncode
        output = redact((done.stdout[-EXCERPT:] + "\n" + done.stderr[-EXCERPT:]).strip())
        st.inflight = None
        return {"id": command.id, "argv": command.argv, "returncode": code,
                "seconds": round(done.duration, 1), "log": f"{base.name}.stdout.log",
                "excerpt": output[-EXCERPT:]}

    def _verify(self, tid: str) -> None:
        st, task, spec = self.state, self.state.tasks[tid], self.specs[tid]
        self._status("VERIFYING")
        tree = st.partial["tree"] if st.partial else self.git.tree_of(st.head)
        task.checks = []
        for command in self.config.verification:
            if not command.always and command.id not in spec["verification_ids"]:
                continue
            try:
                check = self._execute(command, "verify", tid)
            finally:
                if self.git.head() != st.head:
                    raise StateError("Doğrulama komutu Git HEAD değerini değiştirdi.")
                if self.git.snapshot() != tree:
                    self.git.restore(tree)  # generated files are never committed
                st.inflight = None
            task.checks.append(check)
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
            st.head = commit
            task.commits.append(commit)
            task.changed_paths = sorted({*task.changed_paths, *paths})
        task.status, task.blocker, task.feedback = "VERIFIED", None, []
        task.session_id, task.repairing = None, False
        st.partial = st.inflight = None
        self._finished_tasks += 1
        self._save()
        self._log("checkpoint", f"{tid}: doğrulandı, commit {commit[:12] if commit else '(değişiklik yok)'}",
                  task=tid, commit=commit)

    # --- architect -----------------------------------------------------------------------

    def _review(self, review: ReviewState) -> None:
        st = self.state
        self._status("MILESTONE_REVIEW")
        result = self._call("codex", f"review:{review.id}", prompts.review(review, st, self.plan), "review",
                            self.config.review_timeout_seconds)
        if result.error and result.error.kind in WAIT_KINDS:
            return
        problem = result.error.message if result.error else None
        if not problem:
            data = result.data
            verdict, findings = data["verdict"], data["findings"]
            unknown = {f["task_id"] for f in findings} - set(review.task_ids)
            if unknown:
                problem = f"İnceleme bilinmeyen görevlere atıf yapıyor: {sorted(unknown)}"
            elif verdict == "CHANGES_REQUIRED" and not findings:
                problem = "CHANGES_REQUIRED kararı bulgu içermiyor"
            elif verdict == "PASS" and any(f["severity"] != "minor" for f in findings):
                verdict = "CHANGES_REQUIRED"  # contradictory answer: the strict reading wins
        if problem:
            self._log("review_invalid", f"Geçersiz inceleme: {problem}", review=review.id)
            if self._op_failed(review.id) >= 2:
                review.status, review.summary = "HUMAN_REQUIRED", problem
            return
        review.verdict, review.summary, review.findings = verdict, data["summary"], findings
        review.history.append({"verdict": verdict, "base": review.base, "head": review.head,
                               "commits": review.commits, "findings": findings})
        self._log("review", f"{review.title}: {verdict}", review=review.id, verdict=verdict,
                  findings=len(findings))
        if verdict == "PASS":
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
                st.tasks[tid].blocker = f"Onarım sonrası inceleme geçmedi: {review.summary}"
                st.tasks[tid].status = "BLOCKED"
        else:
            review.status = "HUMAN_REQUIRED"

    def _decide(self, tid: str) -> None:
        task = self.state.tasks[tid]
        self._status("MILESTONE_REVIEW")
        result = self._call("codex", f"decision:{tid}", prompts.decision(self.specs[tid], task), "decision",
                            self.config.review_timeout_seconds)
        if result.error and result.error.kind in WAIT_KINDS:
            return
        if result.error and self._op_failed(f"decision:{tid}") < 2:
            return
        task.consulted = True
        decision = result.data["decision"] if result.data else "BLOCKED"
        self._log("decision", f"{tid}: mimar kararı {decision}", task=tid, decision=decision)
        if decision == "RETRY_WITH_GUIDANCE":
            task.status = "NEEDS_REPAIR" if task.repairing else "PENDING"
            task.attempts = self.config.max_worker_attempts_per_task - 1
            task.feedback = [f for f in task.feedback if f.startswith("REVIEW")]
            task.feedback.append(f"GUIDANCE from the architect: {result.data['guidance']}")
        else:
            if result.data:
                task.blocker = f"{task.blocker}\nMimar ({decision}): {result.data['guidance']}"
            self._block(tid)

    def _next_level(self) -> None:
        st = self.state
        self._status("NEXT_LEVEL")
        result = self._call("codex", "next_level", prompts.next_level(st, self.plan), "next-level",
                            self.config.review_timeout_seconds)
        if result.error and result.error.kind in WAIT_KINDS:
            return
        if result.error:
            if self._op_failed("next_level") >= 2:
                st.next_level_done = True  # the roadmap itself is complete; only the proposal is missing
                st.next_level_summary = f"Öneri üretilemedi: {result.error.message}"
            return
        rank = {"high": 0, "medium": 1, "low": 2}
        lines = ["# Sonraki Geliştirme Seviyesi (ÖNERİ — onaylanmadı)", "", result.data["summary"], ""]
        for item in sorted(result.data["items"], key=lambda i: rank[i["priority"]]):
            lines += [f"## {item['id']}: {item['title']}", "",
                      f"- Tür: {item['category']} | Öncelik: {item['priority']}",
                      f"- Gerekçe: {item['rationale']}", f"- Kanıt: {item['evidence']}",
                      "- Kabul ölçütleri:", *[f"  - {c}" for c in item["acceptance_criteria"]], ""]
        atomic_write(self.store.next_level_file, "\n".join(lines))
        st.next_level_done, st.next_level_summary = True, result.data["summary"]
        self._log("next_level", "NEXT_LEVEL.md hazırlandı")


def _lost_session(message: str) -> bool:
    text = message.lower()
    return "no conversation found" in text or "session id" in text and "not found" in text


def _dump(data: dict) -> str:
    import json
    return json.dumps(data, indent=2, ensure_ascii=False)
