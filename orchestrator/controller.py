"""Stable local API for the CLI and for future front ends such as HAYDAR.

Methods return plain JSON-compatible data and raise OrchestratorError. There is deliberately no
method that skips approval, quota waits or the execution policy.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Callable

from . import decisions, envelope, gates, sandbox, takeover
from .adapters.base import Adapter, AgentRequest, Isolation
from .adapters.claude import ClaudeAdapter
from .adapters.codex import CodexAdapter
from .errors import ApprovalError, ConfigError, LockError, OrchestratorError, StateError
from .gateway import Gateway
from .gateway import probe as probe_gateway
from .gitops import Git
from .plan import bundle_hash, make_bundle, normalise, plan_problems, preview
from .policy import Config, agent_env
from .process import is_running, terminate
from .quota import clear_wait
from .reporting import build_report, write_report
from .runner import HIDDEN_ACTION, Clock, Runner
from .shared import Shared
from .state import (FINISHED, FinalState, ProviderState, RunState, RunStore, SessionState, atomic_write, canonical_hash,
                    default_state_root, iso, private_dir, utcnow)

AdapterFactory = Callable[[Config], dict[str, Adapter]]
PROVIDERS = ("codex", "claude")
OVERAGE = ("Ücretli ek kullanımı bu araç önleyemez, yalnızca sonradan fark edebilir. Her iki sağlayıcı hesabında ek "
           "kullanımın (extra usage / kredi) kapalı olduğunu kontrol edin ve --confirm-no-overage ile onaylayın.")
CLOSED = ("Etkileşimli codex/claude terminalleri kilitlerimizi tanımaz. Devralınan oturumların açık olduğu bütün "
          "terminalleri işleri bitince kapatın ve --confirm-sessions-closed ile onaylayın.")


# Settings without influence on what a process may reach. Everything else counts, also settings added later.
_NOT_SECURITY = (
    "enable_real_adapters", "require_human_plan_approval", "max_worker_attempts_per_task", "max_review_repair_rounds",
    "max_transient_retries", "max_command_rounds_per_attempt", "max_replans_per_task", "max_quality_cycles",
    "claude_max_turns_per_call", "worker_timeout_seconds", "review_timeout_seconds", "plan_timeout_seconds",
    "consult_codex_on_blocker", "propose_next_level", "dynamic_planning", "roadmap_trace_strict", "autonomous_risk",
    "product_acceptance", "out_of_scope", "gate", "quota_fallback_probe_initial_seconds",
    "quota_fallback_probe_max_seconds", "product_authority", "delegated_requires", "max_autonomy_rounds", "allow_extra_usage", "on_overage", "codex_model", "claude_model")


def security_fingerprint(config: Config) -> str:
    """Deterministic value of the security configuration that is really in effect on this machine.

    It covers the settings, the current targets of all configured paths and programs, and the permission
    flags and mounts which this version of the controller derives from them.
    """
    def where(path: str | Path) -> list[str]:
        path = Path(path).expanduser().absolute()
        return [str(path), str(path.resolve())]

    data = {k: v for k, v in asdict(config).items() if k not in _NOT_SECURITY}
    for name in ("readonly_paths", "agent_readonly_paths", "reference_skills"):
        data[name] = sorted(where(p) for p in data[name])
    for name in ("env_passthrough", "protected_paths", "allowed_paths", "allowed_generated"):
        data[name] = sorted(data[name])
    for name in ("verification", "setup", "profile"):
        data[name] = sorted(({k: v for k, v in c.items() if k not in ("description", "timeout_seconds", "always")}
                             for c in data[name]), key=lambda c: c["id"])
    data["service"] = sorted(data["service"], key=lambda s: s["id"])
    env = agent_env()
    codex_home = Path(env.get("CODEX_HOME") or Path(env.get("HOME", "")) / ".codex")
    data["homes"] = [where(env.get("HOME", "")), where(codex_home),
                     where(env.get("CLAUDE_CONFIG_DIR") or Path(env.get("HOME", "")) / ".claude")]
    data["programs"] = [where(shutil.which(b, path=env.get("PATH")) or b) for b in (config.codex_bin, config.claude_bin)]
    if not config.codex_ignore_user_config and (codex_home / "config.toml").is_file():
        data["codex_user_config"] = hashlib.sha256((codex_home / "config.toml").read_bytes()).hexdigest()

    work, git_dir = Path("/WORKTREE"), Path("/GIT_DIR")
    isolation = Isolation(git_dir, [Path("/HIDDEN")], [work / "FROZEN"], [Path("/EVIDENCE")])
    neutral = replace(config, codex_model="", claude_model="", claude_max_turns_per_call=1,
                      readonly_paths=sorted(config.readonly_paths),  # each is mounted onto itself: order has no effect
                      agent_readonly_paths=sorted(config.agent_readonly_paths),
                      reference_skills=sorted(config.reference_skills))
    data["flags"] = []
    for adapter in (CodexAdapter(neutral), ClaudeAdapter(neutral)):
        for resume, read_only in ((None, False), ("SESSION", False), (None, True)):
            argv = adapter.argv(AgentRequest("review", "", work, "review", 1, Path("log"), resume, read_only=read_only,
                                             isolation=isolation))
            data["flags"].append([a for n, a in enumerate(argv) if n == 0 or argv[n - 1] not in (
                "--json-schema", "--output-schema")])
    data["mounts"] = [sandbox.wrap(["x"], worktree=work, cwd=work, git_dir=git_dir, config=neutral, network=network)
                      for network in (False, True)]
    data["mounts"] += [Gateway(c, config).argv(["x"]) + Gateway(c, config).mounts()[-3:]
                       for c in sorted(config.setup + config.verification + config.profile, key=lambda c: c.id)]
    data["mounts"].append(sandbox.wrap_agent(["x"], worktree=work, git_dir=git_dir, hidden=isolation.hidden,
                                             frozen=isolation.frozen, mounts=[]))
    return canonical_hash(data)


def real_adapters(config: Config) -> dict[str, Adapter]:
    if not config.enable_real_adapters:
        raise ConfigError("Gerçek model çağrıları kapalı. İnceledikten sonra yapılandırmada "
                          "enable_real_adapters = true yapın.")
    return {"codex": CodexAdapter(config), "claude": ClaudeAdapter(config)}


def preflight(config: Config, real: bool = True, resume: bool = False, accounts: dict | None = None) -> dict:
    """Checks tools, flags, login and sandbox. Never calls a model. accounts receives the fingerprints."""
    result: dict = {"python": sys.version.split()[0]}
    if sys.version_info < (3, 11):
        raise ConfigError("Python 3.11+ gerekir")
    if real:
        for adapter in (CodexAdapter(config), ClaudeAdapter(config)):
            info = adapter.preflight(resume)
            if not info["subscription"]:
                raise ConfigError(f"{adapter.name}: abonelik oturumu doğrulanamadı. "
                                  f"'{adapter.name}' ile giriş yapın; API anahtarı kullanılmaz.")
            result[adapter.name] = info["version"]
            if accounts is not None:
                accounts[adapter.name] = info["account"]
    with tempfile.TemporaryDirectory(prefix="orch-probe-") as tmp:
        sandbox.probe(config, Path(tmp))
        probe_gateway(config, Path(tmp))
    result["sandbox"] = config.sandbox_mode
    return result


def missing_evidence(config: Config, versions: dict, shared: Shared, state: RunState | None,
                     supervised: bool) -> list[str]:
    """What has not been proven yet on this machine for these CLI versions with exactly this security
    configuration; empty = may start."""
    out, fingerprint = [], security_fingerprint(config)
    for name in (p for p in PROVIDERS if p in versions):
        what = f"{name} {versions[name]} ve bu güvenlik yapılandırması ({fingerprint[:12]}) için"
        receipt = shared.receipt("isolation", name, fingerprint)
        if config.agent_isolation == "strict" and (receipt or {}).get("version") != versions[name]:
            out.append(f"{what} izolasyon doğrulanmadı (model çağrısı yapmaz): "
                       "python -m orchestrator verify-isolation --config CONFIG")
        receipt = shared.receipt("smoke", name, fingerprint)
        if not supervised and (receipt or {}).get("version") != versions[name]:
            out.append(f"{what} gerçek duman testi yok (kota harcar): python -m orchestrator "
                       f"smoke --provider {name} --config CONFIG --confirm-real-call")
    if not supervised and state:
        out += [f"{s.provider} oturumunun gerçekten sürdürülebildiği henüz bu çalışmada görülmedi: önce gözetimli "
                "pilot (run --max-tasks 1)" for s in state.sessions.values() if not s.verified_at]
    return out


class Orchestrator:
    def __init__(self, state_root: Path | None = None, *, adapter_factory: AdapterFactory = real_adapters,
                 clock: Clock | None = None, say: Callable[[str], None] = lambda text: None,
                 env: dict[str, str] | None = None):
        self.root = Path(state_root).resolve() if state_root else default_state_root()
        self.shared = Shared(self.root)
        self.adapter_factory = adapter_factory
        self.env = agent_env() if env is None else env  # where the CLIs keep their sessions
        self.clock = clock
        self.say = say
        self.stop_event = threading.Event()

    def store(self, run_id: str) -> RunStore:
        return RunStore(self.root, run_id)

    @property
    def real(self) -> bool:
        return self.adapter_factory is real_adapters

    # --- planning ------------------------------------------------------------------------

    def _new_run(self, repo: Path, roadmap: Path, config: Config, goal: str, baseline: str | None,
                 parent_run: str | None) -> tuple[RunStore, RunState]:
        """Worktree, branch and private state for a run. The target checkout itself stays untouched."""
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
        if takeover.credentials_in_git_config(git):
            raise ConfigError("Deponun Git yapılandırmasında gömülü kimlik bilgisi var (remote URL veya extraheader). "
                              "Modeller Git verisini okuyabildiği için önce bir credential helper'a taşıyın.")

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
                         created_at=iso(utcnow()), goal=goal, parent_run=parent_run, mock=not self.real)
        store.save(state)
        store.event("created", run=run_id, repo=state.repo, baseline=commit)
        self.say(f"RUN_ID: {run_id}")
        return store, state

    def create_plan(self, repo: Path, roadmap: Path, config: Config, *, goal: str = "",
                    baseline: str | None = None, parent_run: str | None = None, overage_confirmed_by: str = "",
                    sessions: dict[str, SessionState] | None = None) -> dict:
        adapters = self.adapter_factory(config)
        if self.real and not overage_confirmed_by:
            raise ApprovalError(OVERAGE)
        accounts: dict[str, str] = {}
        versions = preflight(config, self.real, bool(sessions), accounts)
        self._require(config, versions, None, supervised=True)
        store, state = self._new_run(repo, roadmap, config, goal, baseline, parent_run)
        with store.lock(), self._signals():
            state.overage_confirmed_by = overage_confirmed_by
            for session in (sessions or {}).values():
                self._transfer(session, parent_run, state)
            self._environment(state, config, versions, accounts, adapters)
            self._runner(store, state, config, adapters).create_plan()
        return self.status(state.run_id)

    def import_project(self, repo: Path, roadmap: Path, config: Config, *,
                       sessions: dict[str, tuple[str | None, Path | None]],
                       documents: list[tuple[str, Path]] = (), goal: str = "", baseline: str | None = None) -> dict:
        """Prepare the takeover of an existing project. No model is called and nothing is taken over yet.

        sessions: provider -> (explicit id or None for a new conversation, original directory or None).
        """
        self.adapter_factory(config)
        if set(sessions) != set(PROVIDERS):
            raise ConfigError("Her iki sağlayıcı için ya oturum kimliği verin ya da açıkça yeni oturum isteyin.")
        if missing := config.missing_gates():
            raise ConfigError("Devralmada her yayın kapısı ya tanımlanmalı ya da gerekçesiyle 'not_applicable' "
                              f"işaretlenmeli. Eksik [[gate]] kategorileri: {', '.join(missing)}")
        git = Git(Path(repo).expanduser().resolve())
        if not git.path.is_dir():
            raise ConfigError(f"Depo bulunamadı: {git.path}")
        git = Git(git.toplevel())
        found, states = {}, {}
        for name in PROVIDERS:
            sid, cwd = sessions[name]
            original = Path(cwd).expanduser().resolve() if cwd else git.path
            try:
                inside = original.is_dir() and Git(original).common_dir() == git.common_dir()
            except OrchestratorError:
                inside = False
            if not inside:
                raise ConfigError(f"{name}: {original} bu deponun bir dizini değil.")
            if sid and (owner := self.shared.owner(name, sid)):
                raise LockError(f"{name} oturumu {sid} zaten {owner['run_id']} çalışmasına ait. Önce: python -m "
                                f"orchestrator release --run {owner['run_id']}")
            note = takeover.check_session(name, sid, original, self.env) if sid else "yeni oturum istendi"
            found[name] = {"id": sid, "original_cwd": str(original), "check": note}
            states[name] = SessionState(name, sid, "imported" if sid else "created", original_cwd=str(original))
        copies = takeover.read_documents(list(documents))
        accounts: dict[str, str] = {}
        versions = preflight(config, self.real, True, accounts)
        store, state = self._new_run(repo, roadmap, config, goal, baseline, None)
        with store.lock():
            for entry, text in copies:
                atomic_write(store.imports / entry["copy"], text, 0o400)
            scan = [(Path(state.roadmap_path).name, store.roadmap_file.read_text(encoding="utf-8")),
                    *((Path(e["path"]).name, text) for e, text in copies)]
            state.sessions = states
            state.takeover = {"sessions": found, "roadmap": state.roadmap_path, "documents": [e for e, _ in copies],
                              "unresolved": takeover.unresolved(scan)}
            self._environment(state, config, versions, accounts, {})
            bundle = make_bundle(state, None, config)
            atomic_write(store.plan_file, _json(bundle), 0o400)
            state.plan_hash, state.status = bundle_hash(bundle), "WAIT_FOR_HUMAN_APPROVAL"
            state.stop_reason = "Devralma önizlemesi hazır; henüz hiçbir oturum devralınmadı"
            state.next_action = f"İncele ve onayla: python -m orchestrator approve --run {state.run_id}"
            store.save(state)
            store.event("imported", sessions={n: f["id"] for n, f in found.items()},
                        documents=[e["path"] for e, _ in copies])
        return self.status(state.run_id)

    def sessions(self, repo: Path) -> list[dict]:
        """Existing conversations of this project, for the operator to choose from. Read-only."""
        found = takeover.discover(repo, self.env)
        for item in found:
            owner = self.shared.owner(item["provider"], item["id"])
            item["owned_by"] = owner["run_id"] if owner else None
        return found

    def plan_next(self, run_id: str, overage_confirmed_by: str = "") -> dict:
        """Start a new planning cycle from the finished run's NEXT_LEVEL.md. Needs fresh approval."""
        store = self.store(run_id)
        state = store.load()
        if state.status not in FINISHED or not store.next_level_file.exists():
            raise StateError("Sonraki seviye için çalışma tamamlanmış ve NEXT_LEVEL.md üretilmiş olmalı.")
        return self.create_plan(Path(state.repo), store.next_level_file, self._config(store, state),
                                goal=state.goal, baseline=state.head, parent_run=run_id,
                                overage_confirmed_by=overage_confirmed_by, sessions=state.sessions)

    def _transfer(self, session: SessionState, parent: str, state: RunState) -> None:
        """A follow-up run continues the parent's conversations; only one run may own them."""
        if not session.owned:
            raise StateError(f"{session.provider} oturumunun sahipliği bırakılmış. Önce: python -m orchestrator "
                             f"reclaim --run {parent} --confirm-sessions-closed")
        store = self.store(parent)
        with store.lock():
            old = store.load()
            mine = old.sessions[session.provider]
            for sid in _session_ids(mine):
                self.shared.release(session.provider, sid, parent)
                self.shared.claim(session.provider, sid, state.run_id, session.confirmed_by)
            mine.owned, mine.released_at = False, iso(utcnow())
            store.save(old)
        state.sessions[session.provider] = SessionState(**{**asdict(session), "verified_at": None})

    def preview(self, run_id: str) -> dict:
        store = self.store(run_id)
        state = store.load()
        if not state.plan_hash:
            raise StateError("Bu çalışma için henüz geçerli bir plan yok.")
        bundle = store.read_json(store.plan_file)
        if state.pending_envelope:
            _, config, _ = envelope.approved(store, state)
            record = store.read_json(store.envelope_file(len(state.envelopes) + 2))
            return {"plan_hash": canonical_hash(record), "text": envelope.preview(bundle, record, config),
                    "amendment": True}
        return {"plan_hash": bundle_hash(bundle), "text": preview(bundle, state.baseline_checks), "amendment": False}

    def amend(self, run_id: str, config: Config, reason: str) -> dict:
        """Propose a new version of the approved envelope for this run. Changes nothing until it is approved."""
        store = self.store(run_id)
        with store.lock():
            state = store.load()
            if state.status in FINISHED:
                raise StateError("Çalışma tamamlanmış; yetki zarfı yalnızca süren bir çalışmada değiştirilebilir.")
            if not reason.strip():
                raise ConfigError("Değişikliğin gerekçesi verilmeli (--reason).")
            parent, current, _ = envelope.approved(store, state)
            if current.to_dict() == config.to_dict():
                raise ConfigError("Yeni yapılandırma yürürlükteki zarfla aynı; onaylanacak bir değişiklik yok.")
            if state.takeover and (missing := config.missing_gates()):
                raise ConfigError(f"Eksik [[gate]] kategorileri: {', '.join(missing)}")
            if state.plan_revision:
                plan = self._current_plan(store, state)
                if problems := plan_problems(plan, config, Git(Path(state.worktree)), state.head, check_evidence=False):
                    raise ConfigError("Yürürlükteki teknik plan yeni zarfa uymuyor: " + "; ".join(problems[:5]))
            record = envelope.proposal(state, parent, config, reason.strip()[:2000])
            store.ensure_dirs()
            atomic_write(store.envelope_file(record["version"]), _json(record), 0o400)
            state.pending_envelope = canonical_hash(record)
            store.save(state)
            store.event("envelope_proposed", version=record["version"], hash=state.pending_envelope, parent=parent,
                        reason=record["reason"])
        return self.preview(run_id)

    def _approve_envelope(self, store: RunStore, state: RunState, given: str, by: str) -> None:
        """The operator accepted exactly this version. Results that it makes incomplete are checked again."""
        version = len(state.envelopes) + 2
        record = store.read_json(store.envelope_file(version))
        digest = canonical_hash(record)
        if digest != state.pending_envelope:
            raise ApprovalError("Önerilen yetki zarfı oluşturulduktan sonra değişmiş; yeniden önerin.")
        if len(given) < 12 or not digest.startswith(given):
            raise ApprovalError("Verilen hash bu yetki zarfıyla eşleşmiyor.")
        _, old, _ = envelope.approved(store, state)
        new, now = Config.from_dict(record["config"]), iso(utcnow())
        state.envelopes.append({"hash": digest, "version": version, "by": by, "at": now, "reason": record["reason"]})
        state.pending_envelope = None

        # What this version now allows is decided again by the architect. Every other question stays open for `answer`.
        waiting = [r for r in state.reviews.values() if r.status == "HUMAN_REQUIRED"]
        still_open = [q for q in state.questions if not decisions.settled(q, new)]
        asked = [q for q in state.questions if q not in still_open] + [f"{r.title}: {r.summary}" for r in waiting]
        state.answers.append({"questions": asked, "by": by, "at": now, "answer": (
            f"The operator approved envelope version {version}. Reason: {record['reason']}\nIts capabilities are in force "
            "now and are listed in the prompt. The questions above are closed; repeat one only if it still needs the "
            "operator." + ("" if not still_open else " Still waiting for the operator, do not repeat: "
                           + " | ".join(still_open)))})
        state.questions, state.replan_requested = still_open, state.plan_revision > 0
        # Gate results and the acceptance belong to the version under which they were produced.
        state.release_ready_head = None
        state.final = FinalState(carried=gates.carry_over(state), history=state.final.history)
        state.autonomy_rounds, state.autonomy_mark = 0, ""
        for review in waiting:
            review.status, review.repair_rounds = "REPAIRING", 0
        before = {c.id: c for c in old.verification if c.always}
        if fresh := [c.id for c in new.verification if c.always and before.get(c.id) != c]:
            for task in state.tasks.values():
                if task.status in ("VERIFIED", "REVIEWED"):
                    task.status = "IMPLEMENTED"  # its commits stay; the new checks run on the current commit
        state.stop_reason = f"Yetki zarfı sürüm {version} onaylandı"
        state.next_action = f"Devam: python -m orchestrator resume --run {state.run_id}"
        state.status = "PAUSED" if state.status in ("HUMAN_REQUIRED", "BLOCKED") else state.status
        store.save(state)
        store.event("envelope_approved", version=version, hash=digest, by=by, recheck=fresh)

    def approve(self, run_id: str, plan_hash: str, approved_by: str, *, sessions_closed: bool = False,
                no_overage: bool = False) -> dict:
        """plan_hash must be the hash the human was shown; it proves which plan was approved.

        sessions_closed: the operator confirms that the interactive terminals of the imported sessions are
        closed. no_overage: paid extra usage is switched off in both provider accounts.
        """
        store = self.store(run_id)
        with store.lock():
            state = store.load()
            if state.pending_envelope:
                if not approved_by.strip():
                    raise ApprovalError("Onaylayan kişi belirtilmeli.")
                self._approve_envelope(store, state, plan_hash, approved_by)
                return self.status(run_id)
            if state.status != "WAIT_FOR_HUMAN_APPROVAL":
                raise ApprovalError(f"Çalışma onay beklemiyor (durum: {state.status}).")
            actual = bundle_hash(store.read_json(store.plan_file))
            if actual != state.plan_hash:
                raise ApprovalError("Plan dosyası oluşturulduktan sonra değişmiş; yeniden planlayın.")
            if len(plan_hash) < 12 or not actual.startswith(plan_hash):
                raise ApprovalError("Verilen hash bu planla eşleşmiyor.")
            if not approved_by.strip():
                raise ApprovalError("Onaylayan kişi belirtilmeli.")
            if self.real and not (no_overage or state.overage_confirmed_by):
                raise ApprovalError(OVERAGE)
            if state.takeover:
                if any(s.origin == "imported" for s in state.sessions.values()) and not sessions_closed:
                    raise ApprovalError(CLOSED)
                self._own(state, approved_by)
            if no_overage:
                state.overage_confirmed_by = approved_by
            state.approved_plan_hash, state.approved_by = actual, approved_by
            state.approved_at, state.status = iso(utcnow()), "READY"
            state.stop_reason = ""
            state.next_action = f"Başlat: python -m orchestrator run --run {run_id}"
            store.save(state)
            store.event("approved", hash=actual, by=approved_by)
        return self.status(run_id)

    # --- execution -----------------------------------------------------------------------

    def run(self, run_id: str, *, max_tasks: int | None = None, max_minutes: float | None = None,
            retry_now: bool = False, retry_blocked: bool = False, accept_head: bool = False,
            retry_next_level: bool = False, terminate_orphan: bool = False) -> dict:
        """Run or resume in the foreground until complete, stopped or blocked."""
        store = self.store(run_id)
        with store.lock(), self._signals():
            state = store.load()
            planning = state.plan_hash is None
            if not planning and not state.approved_plan_hash:
                raise ApprovalError(f"Önce planı onaylayın: python -m orchestrator approve --run {run_id}")
            if state.mock and self.real:
                raise StateError("Bu çalışma sahte modellerle oluşturuldu; gerçek modellerle sürdürülemez.")
            try:
                config = self._config(store, state)
            except ApprovalError:  # an approved file was changed: the runner records this and starts nothing
                self._runner(store, state, Config(), {}).run()
                return self.status(run_id)
            adapters = self.adapter_factory(config)
            if state.status not in FINISHED or accept_head or retry_blocked or retry_next_level:
                accounts: dict[str, str] = {}
                versions = preflight(config, self.real, bool(state.sessions), accounts)
                if self.real and not state.overage_confirmed_by:
                    raise ApprovalError(OVERAGE)
                self._require(config, versions, state, supervised=max_tasks is not None)
                self._environment(state, config, versions, accounts, adapters)
            if terminate_orphan and state.inflight and is_running(state.inflight.get("proc")):
                terminate(state.inflight["proc"])
                store.event("orphan_terminated", proc=state.inflight["proc"])
            runner = self._runner(store, state, config, adapters, max_tasks=max_tasks,
                                  max_minutes=max_minutes)
            if accept_head:
                runner.accept_head()
            if retry_now:
                for provider in state.providers.values():
                    clear_wait(provider)
                    self.shared.clear_quota(provider.account)
            if retry_blocked:
                if state.finished_ignored is not None and runner.hidden_changes():
                    state.release_ready_head = None  # validated again from the start
                self._retry_blocked(store, state)
            if retry_next_level and state.next_level_status == "FAILED":
                state.next_level_status = "NOT_STARTED"
            runner.create_plan() if planning else runner.run()
        return self.status(run_id)

    def start(self, run_id: str, **options: object) -> dict:
        """Run in a detached background process (for HAYDAR or `run --detach`)."""
        store = self.store(run_id)
        state = store.load()
        if state.plan_hash and not state.approved_plan_hash:
            raise ApprovalError("Plan onaylanmadan başlatılamaz.")
        config = self._config(store, state)
        if self.real:
            self._require(config, preflight(config, True, bool(state.sessions)), state, supervised=False)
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

    # --- session ownership and operator decisions --------------------------------------------

    def release(self, run_id: str) -> dict:
        """Give the conversations back, so that the operator may open them interactively again."""
        store = self.store(run_id)
        with store.lock():
            state = store.load()
            if state.inflight and is_running(state.inflight.get("proc")):
                raise StateError("Bir model süreci hâlâ çalışıyor; oturum bırakılamaz.")
            if not state.sessions:
                raise StateError("Bu çalışmanın devralınmış oturumu yok.")
            for session in state.sessions.values():
                for sid in _session_ids(session):
                    self.shared.release(session.provider, sid, run_id)
                session.owned, session.released_at = False, iso(utcnow())
            store.save(state)
            store.event("released", sessions={s.provider: s.active_id for s in state.sessions.values()})
        return self.status(run_id)

    def reclaim(self, run_id: str, by: str, sessions_closed: bool = False) -> dict:
        """Take released conversations back. Their continuity has to be shown again by the next call."""
        store = self.store(run_id)
        with store.lock():
            state = store.load()
            if not state.sessions or not state.approved_plan_hash:
                raise StateError("Geri alınacak, onaylanmış bir devralma yok.")
            if not sessions_closed:
                raise ApprovalError(CLOSED)
            for session in state.sessions.values():
                session.verified_at = None if not session.owned else session.verified_at
            self._own(state, by)
            store.save(state)
            store.event("reclaimed", by=by)
        return self.status(run_id)

    def rollover(self, run_id: str, provider: str, mode: str, reason: str, by: str) -> dict:
        """Authorise the replacement of a conversation. The old one is kept and stays linked."""
        store = self.store(run_id)
        with store.lock():
            state = store.load()
            session = state.sessions.get(provider)
            if session is None:
                raise StateError(f"Bu çalışmada devralınmış bir {provider} oturumu yok.")
            if mode not in ("fork", "handoff") or not reason.strip():
                raise ConfigError("mode 'fork' veya 'handoff' olmalı ve bir gerekçe verilmeli.")
            if mode == "fork" and not session.active_id:
                raise StateError("Çatallanacak etkin bir oturum yok.")
            session.rollover = {"mode": mode, "reason": reason.strip()[:500], "by": by, "at": iso(utcnow())}
            store.save(state)
            store.event("rollover_authorised", provider=provider, mode=mode, reason=reason, by=by)
        return self.status(run_id)

    def answer(self, run_id: str, text: str, by: str) -> dict:
        """Settle open questions. The architect turns the answer into plan decisions on the next run."""
        store = self.store(run_id)
        with store.lock():
            state = store.load()
            waiting = [r for r in state.reviews.values() if r.status == "HUMAN_REQUIRED"]
            if not text.strip() or not (state.questions or waiting):
                raise StateError("Yanıt bekleyen soru yok." if text.strip() else "Yanıt boş.")
            asked = state.questions + [f"{r.title}: {r.summary}" for r in waiting]
            state.answers.append({"questions": asked, "answer": text.strip(), "by": by, "at": iso(utcnow())})
            state.questions = []
            state.autonomy_rounds, state.autonomy_mark = 0, ""
            state.replan_requested = state.plan_revision > 0
            for review in waiting:
                review.status, review.repair_rounds = "REPAIRING", 0
            state.stop_reason = "Sorular yanıtlandı"
            state.next_action = f"Devam: python -m orchestrator resume --run {run_id}"
            store.save(state)
            store.event("answered", questions=asked, by=by)
        return self.status(run_id)

    # --- information ---------------------------------------------------------------------

    def status(self, run_id: str) -> dict:
        store = self.store(run_id)
        state = store.load()
        counts: dict[str, int] = {}
        for task in state.tasks.values():
            counts[task.status] = counts.get(task.status, 0) + 1
        stale, action = self._stale(store, state)
        return {"run_id": run_id, "status": "HUMAN_REQUIRED" if stale else state.status, "running": store.lock().held_elsewhere(),
                "repo": state.repo, "worktree": state.worktree, "branch": state.branch,
                "baseline": state.baseline_commit, "head": state.head,
                "approved": bool(state.approved_plan_hash), "plan_hash": state.plan_hash,
                "envelope_version": len(state.envelopes) + 1, "pending_envelope": state.pending_envelope,
                "task_counts": counts, "tasks": {t.id: t.status for t in state.tasks.values()},
                "reviews": {r.id: r.status for r in state.reviews.values()},
                "waiting": {p.name: {"kind": p.kind, "pending_op": p.pending_op, "reset_at": p.reset_at,
                                     "next_retry_at": p.next_retry_at}
                            for p in state.providers.values() if p.waiting},
                "calls": {p.name: p.calls for p in state.providers.values()},
                "mock": state.mock, "plan_revision": state.plan_revision, "questions": state.questions,
                "sessions": {s.provider: {"id": s.active_id, "generation": s.generation, "owned": s.owned,
                                          "verified": bool(s.verified_at), "origin": s.origin}
                             for s in state.sessions.values()},
                "roadmap_complete": state.status in (*FINISHED, "FINAL_VALIDATION") and not stale,
                "release_ready": state.status == "RELEASE_READY" and not stale,
                "gates": {g["id"]: g["status"] for g in state.final.gates},
                "next_level": state.next_level_status,
                "stop_reason": stale or state.stop_reason,
                "next_action": action if stale else state.next_action,
                "updated_at": state.updated_at, "report": str(store.report_file)}

    def list_runs(self) -> list[dict]:
        if not self.root.is_dir():
            return []
        return [self.status(p.name) for p in sorted(self.root.iterdir()) if (p / "state.json").is_file()]

    def report(self, run_id: str) -> str:
        store = self.store(run_id)
        state = store.load()
        plan = self._current_plan(store, state)
        stale, action = self._stale(store, state)
        if stale:  # shown, not saved: the recorded result is valid again once the change is undone
            state.status, state.stop_reason, state.next_action = "HUMAN_REQUIRED", stale, action
            state.final.problems = [stale]
        if store.lock().held_elsewhere():
            return build_report(store, state, plan)
        write_report(store, state, plan)
        return store.report_file.read_text(encoding="utf-8")

    def events(self, run_id: str, after: int = 0) -> list[dict]:
        return self.store(run_id).events()[after:]

    def decisions(self, run_id: str) -> dict:
        """Accepted plan revisions and refused decisions with their reasons."""
        store = self.store(run_id)
        state = store.load()
        revisions = [store.read_json(p) for p in sorted(store.revisions.glob("[0-9]*.json"))]
        return {"revision": state.plan_revision, "rejected": state.rejected_decisions, "revisions": [
            {"revision": r["revision"], "parent": r["parent"], "decisions": r["decisions"]} for r in revisions
            if r["revision"] <= state.plan_revision]}

    # --- internals -----------------------------------------------------------------------

    @staticmethod
    def _current_plan(store: RunStore, state: RunState) -> dict:
        if state.plan_revision_hash:
            return store.read_json(store.revisions / f"{state.plan_revision:04d}.json")["plan"]
        plan = store.read_json(store.plan_file)["plan"] if store.plan_file.exists() else None
        return normalise(plan) if plan else {}

    def _stale(self, store: RunStore, state: RunState) -> tuple[str, str]:
        """(why, what to do) if a finished run no longer describes its commit and worktree; empty = still valid.
        What cannot be checked does not count as valid."""
        if state.status not in FINISHED:
            return "", ""
        accept = f"python -m orchestrator resume --run {state.run_id} --accept-head"
        prefix = f"{state.status} yalnızca {state.head[:12]} commit'i ve o andaki dosyalar için geçerliydi: "
        if not Path(state.worktree).is_dir():  # the operator removed the worktree; the branch may still exist
            try:
                head = Git(Path(state.repo)).commit_of(f"refs/heads/{state.branch}")
            except (OrchestratorError, OSError):
                return "", ""  # merged and removed: the recorded commit is all there is to talk about
            return ("", "") if head == state.head else (f"{prefix}yeni commit {head[:12]}", accept)
        try:
            runner = self._runner(store, state, self._config(store, state), {})
            changes = runner.changed_since_finish()
            moved = runner.git.head() != state.head or runner.git.is_dirty()
        except (OrchestratorError, OSError, KeyError) as exc:
            changes, moved = [f"denetlenemedi: {exc}"], False
        if not changes:
            return "", ""
        return prefix + "; ".join(changes)[:1500], accept if moved else HIDDEN_ACTION.format(run=state.run_id)

    def _require(self, config: Config, versions: dict, state: RunState | None, supervised: bool) -> None:
        if not self.real:
            return
        if missing := missing_evidence(config, versions, self.shared, state, supervised):
            raise ApprovalError("Gerçek modellerle başlatılamaz:\n  - " + "\n  - ".join(missing) + (
                "" if supervised else "\nGözetimli çalışma için ön planda --max-tasks N kullanın."))

    def _environment(self, state: RunState, config: Config, versions: dict, accounts: dict,
                     adapters: dict[str, Adapter]) -> None:
        """Record who runs this and how it is confined; a takeover must stay on its account."""
        for name in PROVIDERS:
            provider = state.providers.setdefault(name, ProviderState(name))
            account = accounts.get(name) or getattr(adapters.get(name), "account", "")
            if provider.account and account and account != provider.account:
                if name in state.sessions:
                    raise StateError(f"{name} şu anda başka bir hesapla açık. Devralınan oturum o hesaba ait değil; "
                                     "önceki hesapla yeniden giriş yapın.")
                clear_wait(provider)
            provider.account = account or provider.account
        state.isolation = f"model süreçleri: {config.agent_isolation}, komutlar: {config.sandbox_mode}" if self.real \
            else "sahte modeller (süreç yok)"

    def _own(self, state: RunState, by: str) -> None:
        claimed = []
        try:
            for session in state.sessions.values():
                for sid in _session_ids(session):
                    self.shared.claim(session.provider, sid, state.run_id, by)
                    claimed.append((session.provider, sid))
        except LockError:
            for provider, sid in claimed:
                self.shared.release(provider, sid, state.run_id)
            raise
        for session in state.sessions.values():
            session.owned, session.confirmed_by, session.released_at = True, by, None

    def _config(self, store: RunStore, state: RunState) -> Config:
        """The approved configuration; before the first approval the one the run was created with."""
        if state.approved_plan_hash:
            return envelope.approved(store, state)[1]
        return Config.from_dict(store.read_json(store.config_file))

    def _runner(self, store, state, config, adapters, **limits) -> Runner:
        return Runner(store, state, config, adapters, clock=self.clock, say=self.say,
                      stop_event=self.stop_event, shared=self.shared, **limits)

    @staticmethod
    def _retry_blocked(store: RunStore, state: RunState) -> None:
        state.op_failures.clear()
        state.op_feedback.clear()
        state.autonomy_rounds, state.autonomy_mark = 0, ""
        if not state.release_ready_head:  # a new bounded series of quality cycles
            state.final = FinalState(carried=gates.carry_over(state), history=state.final.history)
            state.finished_ignored = None
        for review in state.reviews.values():
            if review.status in ("FAILED", "HUMAN_REQUIRED"):
                review.status, review.repair_rounds = "REPAIRING", 0
        for task in state.tasks.values():
            if task.status == "BLOCKED" and task.held:  # finished work: look at the evidence again
                task.status, task.held, task.blocker, task.replans = "IMPLEMENTED", False, None, 0
                store.event("retry_blocked", task=task.id)
            elif task.status == "BLOCKED":
                task.status = "NEEDS_REPAIR" if task.commits else "PENDING"
                task.repairing = bool(task.commits)
                task.attempts, task.consulted, task.no_change_claims = 0, False, 0
                task.needs_permission, task.replans = "", 0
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


def _session_ids(session: SessionState) -> list[str]:
    return list(dict.fromkeys(i for i in [session.active_id, *(h["id"] for h in session.history)] if i))


def _json(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False)
