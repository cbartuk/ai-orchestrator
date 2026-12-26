"""Typed run state, atomic persistence, audit events and locking."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import LockError, StateError

STATE_VERSION = 2

# ROADMAP_COMPLETE = every obligation is implemented, verified and reviewed. It says nothing about
# release quality: only RELEASE_READY means that all agreed gates passed on the final HEAD.
RUN_STATUSES = {"PREFLIGHT", "PLANNING", "RECONCILING", "WAIT_FOR_HUMAN_APPROVAL", "READY", "IMPLEMENTING",
                "VERIFYING", "MILESTONE_REVIEW", "NEXT_LEVEL", "WAITING_FOR_QUOTA",
                "WAITING_FOR_RETRY", "PAUSED", "BLOCKED", "HUMAN_REQUIRED", "ROADMAP_COMPLETE",
                "FINAL_VALIDATION", "RELEASE_READY"}
FINISHED = ("ROADMAP_COMPLETE", "RELEASE_READY")
# IMPLEMENTED = the worker claims it; VERIFIED = our checks passed; REVIEWED = Codex passed it.
TASK_STATUSES = {"PENDING", "IMPLEMENTING", "IMPLEMENTED", "VERIFIED", "REVIEWED",
                 "NEEDS_REPAIR", "AWAITING_DECISION", "BLOCKED", "CANCELLED"}
REVIEW_STATUSES = {"REVIEW_PENDING", "REPAIRING", "PASS", "FAILED", "HUMAN_REQUIRED"}


@dataclass
class TaskState:
    id: str
    status: str = "PENDING"
    attempts: int = 0            # in the current round
    total_attempts: int = 0
    no_change_claims: int = 0
    continuations: int = 0
    progress_tree: str = ""       # tree at the last turn-limit stop, to detect progress
    session_id: str | None = None
    feedback: list[str] = field(default_factory=list)
    commits: list[str] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)
    changed_paths: list[str] = field(default_factory=list)
    worker_summary: str = ""
    known_issues: list[str] = field(default_factory=list)
    consulted: bool = False
    repairing: bool = False
    no_change: bool = False
    blocker: str | None = None
    archived_ref: str | None = None
    origin: str = "plan"             # plan | decision id that created the task
    replans: int = 0                 # how often the architect re-planned this line of work
    verified_commit: str = ""        # HEAD and plan revision the last passing checks ran on
    verified_revision: int = 0
    command_rounds: int = 0          # broker round trips in the current attempt
    pending_requests: list[dict] = field(default_factory=list)   # asked for by the worker, not yet run
    command_results: str = ""        # answer to the worker's last command request
    needs_permission: str = ""       # operation the envelope does not allow; only a human can add it
    held: bool = False               # BLOCKED although its commits passed: checked again when released
    restored_ref: str = ""           # archived_ref whose content was already put back into the worktree


@dataclass
class ReviewState:
    id: str
    title: str
    task_ids: list[str]
    status: str = "REVIEW_PENDING"
    base: str | None = None      # immutable range for this round: base..head
    head: str | None = None
    commits: list[str] = field(default_factory=list)
    repair_rounds: int = 0
    verdict: str | None = None
    summary: str = ""
    findings: list[dict] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)


@dataclass
class ProviderState:
    name: str
    waiting: bool = False
    kind: str | None = None
    pending_op: str | None = None
    message: str = ""
    reset_at: str | None = None
    next_retry_at: str | None = None
    consecutive: int = 0
    calls: int = 0
    quota_hits: int = 0
    usage: dict[str, int] = field(default_factory=dict)
    sessions: list[str] = field(default_factory=list)
    account: str = ""                # non-secret fingerprint, shared between runs for quota state
    observed: bool = False           # the wait was reported by another run on the same account


@dataclass
class SessionState:
    """One continuous provider conversation. active_id is never cleared by task completion."""
    provider: str
    active_id: str | None = None
    origin: str = "imported"         # imported | created
    generation: int = 1
    original_cwd: str = ""
    execution_cwd: str = ""
    owned: bool = False              # the operator confirmed that no interactive CLI uses it
    confirmed_by: str = ""
    released_at: str | None = None
    verified_at: str | None = None   # first successful call with this id in the execution cwd
    rollover: dict | None = None     # operator-approved {mode, reason, by, at}, not yet carried out
    compactions: int = 0
    history: list[dict] = field(default_factory=list)


@dataclass
class FinalState:
    """The bounded quality cycle that follows ROADMAP_COMPLETE."""
    cycle: int = 0
    head: str = ""                   # everything below is evidence for exactly this commit
    revision: int = 0
    gates: list[dict] = field(default_factory=list)
    checks: dict[str, dict] = field(default_factory=dict)
    audit: dict | None = None
    acceptance: dict | None = None
    problems: list[str] = field(default_factory=list)
    signatures: list[str] = field(default_factory=list)
    carried: list[dict] = field(default_factory=list)   # severe findings still open, with the commit they were found at
    history: list[dict] = field(default_factory=list)


@dataclass
class RunState:
    run_id: str
    repo: str
    worktree: str
    branch: str
    baseline_commit: str
    head: str
    roadmap_path: str
    roadmap_sha256: str
    created_at: str
    status: str = "PREFLIGHT"
    version: int = STATE_VERSION
    goal: str = ""
    parent_run: str | None = None
    updated_at: str = ""
    started_at: str | None = None
    finished_at: str | None = None
    plan_hash: str | None = None
    approved_plan_hash: str | None = None
    approved_by: str | None = None
    approved_at: str | None = None
    stop_reason: str = ""
    next_action: str = ""
    tasks: dict[str, TaskState] = field(default_factory=dict)
    reviews: dict[str, ReviewState] = field(default_factory=dict)
    providers: dict[str, ProviderState] = field(default_factory=dict)
    prepared: bool = False           # setup commands and baseline checks are done
    baseline_checks: list[dict] = field(default_factory=list)
    inflight: dict | None = None     # operation started but not known to have finished
    partial: dict | None = None      # {task_id, tree}: expected uncommitted work
    op_failures: dict[str, int] = field(default_factory=dict)
    plan_feedback: list[str] = field(default_factory=list)
    operator_commits: list[str] = field(default_factory=list)
    next_level_status: str = "NOT_STARTED"   # NOT_STARTED | DONE | FAILED
    next_level_summary: str = ""
    # --- V3 ---
    mock: bool = False                       # scripted adapters: nothing here proves real behaviour
    takeover: dict | None = None             # what was imported and from where
    sessions: dict[str, SessionState] = field(default_factory=dict)
    plan_revision: int = 0                   # 0 = no technical plan yet
    plan_revision_hash: str | None = None
    decisions: dict[str, str] = field(default_factory=dict)        # accepted decision id -> content hash
    rejected_decisions: list[dict] = field(default_factory=list)
    op_feedback: dict[str, list[str]] = field(default_factory=dict)  # why the last answer was refused
    questions: list[str] = field(default_factory=list)             # only the operator can answer these
    answers: list[dict] = field(default_factory=list)
    replan_requested: bool = False                                 # the operator answered: ask the architect
    action_seq: int = 0
    unapplied: dict | None = None            # finished model call whose result is journalled but not applied
    final: FinalState = field(default_factory=FinalState)
    release_ready_head: str | None = None
    overage_confirmed_by: str = ""
    isolation: str = ""                      # how the model processes of the last run were confined
    ignored_baseline: dict[str, str] = field(default_factory=dict)
    finished_ignored: dict[str, str] | None = None   # the same at the moment the run was finished
    envelopes: list[dict] = field(default_factory=list)      # approved versions after the first: {hash, by, at, reason}
    pending_envelope: str | None = None                      # proposed next version, waiting for the operator
    installed: dict[str, str] = field(default_factory=dict)  # setup id -> fingerprint of the files it was run for
    autonomy_rounds: int = 0                                 # how often the architect was asked to open blocked work
    autonomy_mark: str = ""                                  # HEAD and revision of the last such answer
    consults: list[dict] = field(default_factory=list)       # architect's questions to the developer
    evidence: list[dict] = field(default_factory=list)       # screenshots taken on the device

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "RunState":
        try:
            data = migrate(data)
            data["tasks"] = {k: _build(TaskState, v) for k, v in data["tasks"].items()}
            data["reviews"] = {k: _build(ReviewState, v) for k, v in data["reviews"].items()}
            data["providers"] = {k: _build(ProviderState, v) for k, v in data["providers"].items()}
            data["sessions"] = {k: _build(SessionState, v) for k, v in data["sessions"].items()}
            data["final"] = _build(FinalState, data["final"])
            state = _build(cls, data)
        except (KeyError, TypeError, AttributeError) as exc:
            raise StateError(f"state.json geçersiz: {exc}") from exc
        if state.status not in RUN_STATUSES:
            raise StateError(f"Bilinmeyen çalışma durumu: {state.status!r}")
        for task in state.tasks.values():
            if task.status not in TASK_STATUSES:
                raise StateError(f"Bilinmeyen görev durumu: {task.status!r}")
        for review in state.reviews.values():
            if review.status not in REVIEW_STATUSES:
                raise StateError(f"Bilinmeyen inceleme durumu: {review.status!r}")
        return state


def migrate(data: dict) -> dict:
    """Older layouts are upgraded in memory; RunStore keeps the old file when it is first rewritten."""
    data = dict(data)
    if data.get("version") == 1:
        if data.pop("next_level_done"):
            failed = str(data.get("next_level_summary", "")).startswith("Öneri üretilemedi")
            data["next_level_status"] = "FAILED" if failed else "DONE"
        if data["status"] == "COMPLETE":
            data["status"] = "ROADMAP_COMPLETE"
        if data.get("approved_plan_hash"):
            data["plan_revision"] = 1
        data.update(version=2, sessions={}, final=asdict(FinalState()))
    if data.get("version") != STATE_VERSION:
        raise StateError(
            f"Desteklenmeyen state sürümü: {data.get('version')!r} (bu sürüm {STATE_VERSION} yazar, 1'i yükseltir). "
            "Dosya değiştirilmedi. Çalışmayı oluşturan orchestrator sürümünü kullanın ya da mevcut dalı "
            "baseline vererek yeni bir çalışma başlatın.")
    return data


def _build(cls, data: dict):
    extra = set(data) - {f.name for f in fields(cls)}
    if extra:
        raise StateError(f"state.json bilinmeyen alanlar içeriyor: {sorted(extra)}")
    return cls(**data)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(text)


def canonical_hash(data: Any) -> str:
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def default_state_root() -> Path:
    if os.environ.get("AI_ORCHESTRATOR_STATE"):
        return Path(os.environ["AI_ORCHESTRATOR_STATE"]).expanduser().resolve()
    base = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(base).expanduser().resolve() / "ai-orchestrator"


class RunStore:
    """All files of one run. Lives outside every agent-writable directory."""

    def __init__(self, root: Path, run_id: str):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,80}", run_id):
            raise StateError(f"Geçersiz çalışma kimliği: {run_id!r}")
        self.dir = Path(root) / run_id
        self.state_file = self.dir / "state.json"
        self.events_file = self.dir / "events.jsonl"
        self.plan_file = self.dir / "approved-plan.json"
        self.config_file = self.dir / "config.json"
        self.roadmap_file = self.dir / "roadmap-snapshot.md"
        self.stop_file = self.dir / "stop.request"
        self.report_file = self.dir / "morning-report.md"
        self.next_level_file = self.dir / "NEXT_LEVEL.md"
        self.logs = self.dir / "logs"
        self.handoffs = self.dir / "handoffs"
        self.revisions = self.dir / "plan-revisions"
        self.results = self.dir / "results"
        self.envelopes = self.dir / "envelopes"
        self.evidence = self.dir / "evidence"
        self.images = self.dir / "generated-images"     # accepted pictures of the architect, readable by both models
        self.backups = self.dir / "service-backups"
        self.imports = self.dir / "imports"
        self.quarantine = self.dir / "quarantine"
        self.ledger_file = self.dir / "ledger.json"

    def create(self) -> None:
        private_dir(self.dir.parent)
        if self.dir.exists():
            raise StateError(f"Çalışma zaten var: {self.dir.name}")
        private_dir(self.dir)
        self.ensure_dirs()

    def ensure_dirs(self) -> None:
        for path in (self.logs, self.handoffs, self.revisions, self.results, self.imports, self.quarantine,
                     self.envelopes, self.evidence, self.images, self.backups):
            private_dir(path)

    def envelope_file(self, version: int) -> Path:
        return self.envelopes / f"{version:04d}.json"

    def save(self, state: RunState) -> None:
        old = self.dir / "state.v1.json"
        if self.state_file.exists() and not old.exists():
            text = self.state_file.read_text(encoding="utf-8")
            if '"version": 1,' in text:
                atomic_write(old, text)
        state.updated_at = iso(utcnow())
        atomic_write(self.state_file, json.dumps(state.to_dict(), indent=2, ensure_ascii=False))

    def load(self) -> RunState:
        return RunState.from_dict(self.read_json(self.state_file))

    @staticmethod
    def read_json(path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise StateError(f"Bulunamadı: {path}") from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise StateError(f"Bozuk dosya: {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise StateError(f"Bozuk dosya: {path}")
        return data

    def event(self, name: str, /, **data: Any) -> None:
        line = json.dumps({"time": iso(utcnow()), "event": name, **data}, ensure_ascii=False)
        fd = os.open(self.events_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8", "backslashreplace"))
        finally:
            os.close(fd)

    def events(self) -> list[dict]:
        if not self.events_file.exists():
            return []
        out = []
        for line in self.events_file.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # a torn last line after a crash
        return out

    def lock(self) -> "RunLock":
        return RunLock(self.dir / "lock")


class RunLock:
    """flock-based: the kernel releases it if the controller dies."""

    def __init__(self, path: Path, busy: str = "Bu çalışma başka bir süreç tarafından yürütülüyor."):
        self.path = path
        self.busy = busy
        self._fd: int | None = None

    def __enter__(self) -> "RunLock":
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        for attempt in range(5):  # `status` may hold it for an instant while probing
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fd = fd
                return self
            except OSError:
                time.sleep(0.05)
        os.close(fd)
        raise LockError(self.busy)

    def __exit__(self, *exc: object) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def held_elsewhere(self) -> bool:
        try:
            with self:
                return False
        except LockError:
            return True
