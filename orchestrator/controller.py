"""Stable local API for the CLI and for future front ends such as HAYDAR.

Methods return plain JSON-compatible data and raise OrchestratorError. There is deliberately no
method that skips approval, quota waits or the execution policy.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from . import sandbox
from .adapters.base import Adapter
from .adapters.claude import ClaudeAdapter
from .adapters.codex import CodexAdapter
from .errors import ApprovalError, ConfigError, LockError, StateError
from .gitops import Git
from .plan import bundle_hash, preview
from .policy import Config
from .quota import clear_wait
from .reporting import build_report, write_report
from .runner import Clock, Runner
from .state import (RunState, RunStore, atomic_write, default_state_root, iso, private_dir, utcnow)

AdapterFactory = Callable[[Config], dict[str, Adapter]]


def real_adapters(config: Config) -> dict[str, Adapter]:
    if not config.enable_real_adapters:
        raise ConfigError("Gerçek model çağrıları kapalı. İnceledikten sonra yapılandırmada "
                          "enable_real_adapters = true yapın.")
    return {"codex": CodexAdapter(config), "claude": ClaudeAdapter(config)}


def preflight(config: Config, real: bool = True) -> dict:
    """Checks tools, flags, login and sandbox. Never calls a model."""
    result: dict = {"python": sys.version.split()[0]}
    if sys.version_info < (3, 11):
        raise ConfigError("Python 3.11+ gerekir")
    if real:
        for adapter in (CodexAdapter(config), ClaudeAdapter(config)):
            info = adapter.preflight()
            if not info["subscription"]:
                raise ConfigError(f"{adapter.name}: abonelik oturumu doğrulanamadı. "
                                  f"'{adapter.name}' ile giriş yapın; API anahtarı kullanılmaz.")
            result[adapter.name] = info["version"]
    with tempfile.TemporaryDirectory(prefix="orch-probe-") as tmp:
        sandbox.probe(config, Path(tmp))
    result["sandbox"] = config.sandbox_mode
    return result


class Orchestrator:
    def __init__(self, state_root: Path | None = None, *, adapter_factory: AdapterFactory = real_adapters,
                 clock: Clock | None = None, say: Callable[[str], None] = lambda text: None):
        self.root = Path(state_root).resolve() if state_root else default_state_root()
        self.adapter_factory = adapter_factory
        self.clock = clock
        self.say = say
        self.stop_event = threading.Event()

    def store(self, run_id: str) -> RunStore:
        return RunStore(self.root, run_id)

    # --- planning ------------------------------------------------------------------------

    def create_plan(self, repo: Path, roadmap: Path, config: Config, *, goal: str = "",
                    baseline: str | None = None, parent_run: str | None = None) -> dict:
        real = self.adapter_factory is real_adapters
        adapters = self.adapter_factory(config)
        if not config.verification:
            raise ConfigError("En az bir [[verification]] komutu tanımlayın; doğrulama olmadan "
                              "hiçbir görev kabul edilemez.")
        roadmap = Path(roadmap).expanduser().resolve()
        text = roadmap.read_text(encoding="utf-8") if roadmap.is_file() else ""
        if not text.strip():
            raise ConfigError(f"Yol haritası bulunamadı veya boş: {roadmap}")
        git = Git(Path(repo).expanduser().resolve())
        if not git.path.is_dir():
            raise ConfigError(f"Depo bulunamadı: {git.path}")
        git = Git(git.toplevel())
        if baseline is None and git.is_dirty():
            raise StateError("Depoda commit edilmemiş değişiklikler var. Kendiniz commit edin ya da "
                             "bilinçli olarak --baseline COMMIT verin (değişiklikler dahil edilmez).")
        commit = git.commit_of(baseline or "HEAD")
        preflight(config, real)

        name = re.sub(r"[^A-Za-z0-9]+", "-", git.path.name).strip("-")[:30] or "project"
        run_id = f"{utcnow():%Y%m%d-%H%M%S}-{name}-{secrets.token_hex(2)}"
        worktrees = Path(config.worktree_root or "~/.local/share/ai-orchestrator/worktrees") \
            .expanduser().resolve()
        worktree, store = worktrees / run_id, self.store(run_id)
        if worktree.is_relative_to(git.path) or self.root.is_relative_to(git.path) \
                or self.root.is_relative_to(worktree) or worktree.is_relative_to(self.root):
            raise ConfigError("State ve worktree dizinleri birbirinin ve hedef deponun dışında olmalı.")
        store.create()
        private_dir(worktrees)
        branch = f"orchestrator/{run_id}"
        git.add_worktree(worktree, branch, commit)
        atomic_write(store.roadmap_file, text)
        atomic_write(store.config_file, _json(config.to_dict()))
        state = RunState(run_id=run_id, repo=str(git.path), worktree=str(worktree), branch=branch,
                         baseline_commit=commit, head=commit, roadmap_path=str(roadmap),
                         roadmap_sha256=hashlib.sha256(text.encode()).hexdigest(),
                         created_at=iso(utcnow()), goal=goal, parent_run=parent_run)
        store.save(state)
        store.event("created", run=run_id, repo=state.repo, baseline=commit)
        self.say(f"RUN_ID: {run_id}")
        with store.lock(), self._signals():
            self._runner(store, state, config, adapters).create_plan()
        return self.status(run_id)

    def plan_next(self, run_id: str) -> dict:
        """Start a new planning cycle from the finished run's NEXT_LEVEL.md. Needs fresh approval."""
        store = self.store(run_id)
        state = store.load()
        if state.status != "COMPLETE" or not store.next_level_file.exists():
            raise StateError("Sonraki seviye için çalışma tamamlanmış ve NEXT_LEVEL.md üretilmiş olmalı.")
        return self.create_plan(Path(state.repo), store.next_level_file, self._config(store),
                                goal=state.goal, baseline=state.head, parent_run=run_id)

    def preview(self, run_id: str) -> dict:
        store = self.store(run_id)
        state = store.load()
        if not state.plan_hash:
            raise StateError("Bu çalışma için henüz geçerli bir plan yok.")
        bundle = store.read_json(store.plan_file)
        return {"plan_hash": bundle_hash(bundle), "text": preview(bundle, state.baseline_checks)}

    def approve(self, run_id: str, plan_hash: str, approved_by: str) -> dict:
        """plan_hash must be the hash the human was shown; it proves which plan was approved."""
        store = self.store(run_id)
        with store.lock():
            state = store.load()
            if state.status != "WAIT_FOR_HUMAN_APPROVAL":
                raise ApprovalError(f"Çalışma onay beklemiyor (durum: {state.status}).")
            actual = bundle_hash(store.read_json(store.plan_file))
            if actual != state.plan_hash:
                raise ApprovalError("Plan dosyası oluşturulduktan sonra değişmiş; yeniden planlayın.")
            if len(plan_hash) < 12 or not actual.startswith(plan_hash):
                raise ApprovalError("Verilen hash bu planla eşleşmiyor.")
            if not approved_by.strip():
                raise ApprovalError("Onaylayan kişi belirtilmeli.")
            state.approved_plan_hash, state.approved_by = actual, approved_by
            state.approved_at, state.status = iso(utcnow()), "READY"
            state.stop_reason = ""
            state.next_action = f"Başlat: python -m orchestrator run --run {run_id}"
            store.save(state)
            store.event("approved", hash=actual, by=approved_by)
        return self.status(run_id)

    # --- execution -----------------------------------------------------------------------

    def run(self, run_id: str, *, max_tasks: int | None = None, max_minutes: float | None = None,
            retry_now: bool = False, retry_blocked: bool = False, accept_head: bool = False) -> dict:
        """Run or resume in the foreground until complete, stopped or blocked."""
        store = self.store(run_id)
        with store.lock(), self._signals():
            state = store.load()
            planning = state.plan_hash is None
            if not planning and not state.approved_plan_hash:
                raise ApprovalError(f"Önce planı onaylayın: python -m orchestrator approve --run {run_id}")
            config = self._config(store)
            adapters = self.adapter_factory(config)
            if state.status != "COMPLETE":
                preflight(config, self.adapter_factory is real_adapters)
            if accept_head:
                self._accept_head(store, state)
            if retry_now:
                for provider in state.providers.values():
                    clear_wait(provider)
            if retry_blocked:
                self._retry_blocked(store, state)
            runner = self._runner(store, state, config, adapters, max_tasks=max_tasks,
                                  max_minutes=max_minutes)
            runner.create_plan() if planning else runner.run()
        return self.status(run_id)

    def start(self, run_id: str, **options: object) -> dict:
        """Run in a detached background process (for HAYDAR or `run --detach`)."""
        store = self.store(run_id)
        state = store.load()
        if state.plan_hash and not state.approved_plan_hash:
            raise ApprovalError("Plan onaylanmadan başlatılamaz.")
        if store.lock().held_elsewhere():
            raise LockError("Bu çalışma zaten yürütülüyor.")
        argv = [sys.executable, "-m", "orchestrator", "--state-root", str(self.root), "run", "--run", run_id]
        for key, value in options.items():
            if value not in (None, False):
                argv += [f"--{key.replace('_', '-')}"] + ([] if value is True else [str(value)])
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}
        fd = os.open(store.dir / "console.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=fd, stderr=fd, env=env,
                                    cwd=store.dir, start_new_session=True)
        finally:
            os.close(fd)
        return {"run_id": run_id, "pid": proc.pid, "console": str(store.dir / "console.log")}

    def stop(self, run_id: str, timeout: float = 30) -> dict:
        store = self.store(run_id)
        store.load()
        if store.lock().held_elsewhere():
            atomic_write(store.stop_file, iso(utcnow()))
            deadline = time.monotonic() + timeout
            while store.lock().held_elsewhere():
                if time.monotonic() > deadline:
                    raise LockError("Durdurma istendi ancak süreç henüz kapanmadı; status ile izleyin.")
                time.sleep(0.2)
        return self.status(run_id)

    # --- information ---------------------------------------------------------------------

    def status(self, run_id: str) -> dict:
        store = self.store(run_id)
        state = store.load()
        counts: dict[str, int] = {}
        for task in state.tasks.values():
            counts[task.status] = counts.get(task.status, 0) + 1
        return {"run_id": run_id, "status": state.status, "running": store.lock().held_elsewhere(),
                "repo": state.repo, "worktree": state.worktree, "branch": state.branch,
                "baseline": state.baseline_commit, "head": state.head,
                "approved": bool(state.approved_plan_hash), "plan_hash": state.plan_hash,
                "task_counts": counts, "tasks": {t.id: t.status for t in state.tasks.values()},
                "reviews": {r.id: r.status for r in state.reviews.values()},
                "waiting": {p.name: {"kind": p.kind, "pending_op": p.pending_op, "reset_at": p.reset_at,
                                     "next_retry_at": p.next_retry_at}
                            for p in state.providers.values() if p.waiting},
                "calls": {p.name: p.calls for p in state.providers.values()},
                "stop_reason": state.stop_reason, "next_action": state.next_action,
                "updated_at": state.updated_at, "report": str(store.report_file)}

    def list_runs(self) -> list[dict]:
        if not self.root.is_dir():
            return []
        return [self.status(p.name) for p in sorted(self.root.iterdir()) if (p / "state.json").is_file()]

    def report(self, run_id: str) -> str:
        store = self.store(run_id)
        state = store.load()
        plan = store.read_json(store.plan_file)["plan"] if store.plan_file.exists() else {}
        if store.lock().held_elsewhere():
            return build_report(store, state, plan)
        write_report(store, state, plan)
        return store.report_file.read_text(encoding="utf-8")

    def events(self, run_id: str, after: int = 0) -> list[dict]:
        return self.store(run_id).events()[after:]

    # --- internals -----------------------------------------------------------------------

    def _config(self, store: RunStore) -> Config:
        return Config.from_dict(store.read_json(store.config_file))

    def _runner(self, store, state, config, adapters, **limits) -> Runner:
        return Runner(store, state, config, adapters, clock=self.clock, say=self.say,
                      stop_event=self.stop_event, **limits)

    def _accept_head(self, store: RunStore, state: RunState) -> None:
        git = Git(Path(state.worktree))
        head = git.head()
        if git.is_dirty() or not git.is_ancestor(state.head, head):
            raise StateError("--accept-head için worktree temiz ve HEAD kayıtlı commit'in devamı olmalı.")
        if head != state.head:
            state.operator_commits += git.rev_list(state.head, head)
            store.event("operator_head", old=state.head, new=head)
            state.head, state.partial, state.inflight = head, None, None
            for task in state.tasks.values():
                if task.status == "IMPLEMENTED":
                    task.status = "IMPLEMENTING"
            store.save(state)

    @staticmethod
    def _retry_blocked(store: RunStore, state: RunState) -> None:
        state.op_failures.clear()
        for review in state.reviews.values():
            if review.status in ("FAILED", "HUMAN_REQUIRED"):
                review.status, review.repair_rounds = "REPAIRING", 0
        for task in state.tasks.values():
            if task.status == "BLOCKED":
                task.status = "NEEDS_REPAIR" if task.commits else "PENDING"
                task.repairing = bool(task.commits)
                task.attempts, task.consulted, task.no_change_claims = 0, False, 0
                if task.blocker:
                    task.feedback = [f for f in task.feedback if f.startswith("REVIEW")] + \
                        [f"GUIDANCE: earlier blocker, the operator asked to retry: {task.blocker}"]
                store.event("retry_blocked", task=task.id)
        store.save(state)

    @contextmanager
    def _signals(self):
        """Ctrl+C, SIGTERM and SIGHUP request an orderly stop: children die, state is saved."""
        self.stop_event.clear()
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        previous = {s: signal.signal(s, lambda *_: self.stop_event.set())
                    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            yield
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


def _json(data: dict) -> str:
    import json
    return json.dumps(data, indent=2, ensure_ascii=False)
