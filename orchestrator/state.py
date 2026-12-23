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

STATE_VERSION = 1

RUN_STATUSES = {"PREFLIGHT", "PLANNING", "WAIT_FOR_HUMAN_APPROVAL", "READY", "IMPLEMENTING",
                "VERIFYING", "MILESTONE_REVIEW", "NEXT_LEVEL", "WAITING_FOR_QUOTA",
                "WAITING_FOR_RETRY", "PAUSED", "BLOCKED", "HUMAN_REQUIRED", "COMPLETE"}
# IMPLEMENTED = the worker claims it; VERIFIED = our checks passed; REVIEWED = Codex passed it.
TASK_STATUSES = {"PENDING", "IMPLEMENTING", "IMPLEMENTED", "VERIFIED", "REVIEWED",
                 "NEEDS_REPAIR", "AWAITING_DECISION", "BLOCKED"}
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
    next_level_done: bool = False
    next_level_summary: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "RunState":
        try:
            if data.get("version") != STATE_VERSION:
                raise StateError(f"Desteklenmeyen state sürümü: {data.get('version')!r}")
            data = dict(data)
            data["tasks"] = {k: _build(TaskState, v) for k, v in data["tasks"].items()}
            data["reviews"] = {k: _build(ReviewState, v) for k, v in data["reviews"].items()}
            data["providers"] = {k: _build(ProviderState, v) for k, v in data["providers"].items()}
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

    def create(self) -> None:
        private_dir(self.dir.parent)
        if self.dir.exists():
            raise StateError(f"Çalışma zaten var: {self.dir.name}")
        for path in (self.dir, self.logs, self.handoffs):
            private_dir(path)

    def save(self, state: RunState) -> None:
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

    def __init__(self, path: Path):
        self.path = path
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
        raise LockError("Bu çalışma başka bir süreç tarafından yürütülüyor.")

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
