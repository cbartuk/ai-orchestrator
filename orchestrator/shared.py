"""Coordination between runs of the same operator: session ownership, exclusive use and account quota.

Lives in <state root>/.shared, so all runs that should see each other must use one state root.
Interactive `codex` and `claude` terminals know nothing about these files: ownership can only be
confirmed by the operator, never detected.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .errors import LockError, StateError
from .state import ProviderState, RunLock, atomic_write, iso, private_dir, utcnow

PROBE_BUSY_SECONDS = 60


class Shared:
    def __init__(self, root: Path):
        self.dir = Path(root) / ".shared"

    def _file(self, kind: str, key: str, suffix: str) -> Path:
        private_dir(self.dir.parent)
        digest = hashlib.sha256(key.encode()).hexdigest()[:24]
        return private_dir(self.dir) / f"{kind}-{digest}.{suffix}"

    @staticmethod
    def _read(path: Path) -> dict | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise StateError(f"Bozuk ortak dosya: {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise StateError(f"Bozuk ortak dosya: {path}")
        return data

    def lock(self, kind: str, key: str, busy: str) -> RunLock:
        return RunLock(self._file(kind, key, "lock"), busy)

    # --- session ownership (outlives the controller process) -------------------------------

    def owner(self, provider: str, session_id: str) -> dict | None:
        return self._read(self._file("owner", f"{provider}:{session_id}", "json"))

    def claim(self, provider: str, session_id: str, run_id: str, by: str) -> None:
        with self.lock("claim", f"{provider}:{session_id}", "Oturum sahipliği şu anda değiştiriliyor."):
            current = self.owner(provider, session_id)
            if current and current["run_id"] != run_id:
                raise LockError(
                    f"{provider} oturumu {session_id} zaten {current['run_id']} çalışmasına ait. Önce: "
                    f"python -m orchestrator release --run {current['run_id']}")
            atomic_write(self._file("owner", f"{provider}:{session_id}", "json"), json.dumps(
                {"provider": provider, "session_id": session_id, "run_id": run_id, "by": by,
                 "at": iso(utcnow())}, indent=1))

    def release(self, provider: str, session_id: str, run_id: str) -> None:
        current = self.owner(provider, session_id)
        if current and current["run_id"] == run_id:
            self._file("owner", f"{provider}:{session_id}", "json").unlink(missing_ok=True)

    # --- quota state per provider account --------------------------------------------------

    def quota(self, account: str) -> dict | None:
        return self._read(self._file("quota", account, "json")) if account else None

    def set_quota(self, account: str, provider: ProviderState, run_id: str) -> None:
        if account:
            atomic_write(self._file("quota", account, "json"), json.dumps(
                {"account": account, "kind": provider.kind, "message": provider.message,
                 "reset_at": provider.reset_at, "next_retry_at": provider.next_retry_at,
                 "consecutive": provider.consecutive, "run_id": run_id, "updated_at": iso(utcnow())}, indent=1))

    def clear_quota(self, account: str) -> None:
        if account:
            self._file("quota", account, "json").unlink(missing_ok=True)

    def probe_lock(self, account: str) -> RunLock:
        return self.lock("probe", account, "Bu hesabın kotasını şu anda başka bir çalışma yokluyor.")

    # --- evidence that this CLI version was checked with this security configuration ----------

    def receipt(self, kind: str, provider: str, fingerprint: str) -> dict | None:
        found = self._read(self._file(f"receipt-{kind}", f"{provider}:{fingerprint}", "json"))
        return found if found and found.get("fingerprint") == fingerprint else None

    def add_receipt(self, kind: str, provider: str, fingerprint: str, data: dict) -> None:
        atomic_write(self._file(f"receipt-{kind}", f"{provider}:{fingerprint}", "json"), json.dumps(
            {**data, "provider": provider, "fingerprint": fingerprint, "at": iso(utcnow())}, indent=1,
            ensure_ascii=False))
