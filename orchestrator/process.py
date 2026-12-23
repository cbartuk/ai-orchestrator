"""Subprocess execution: argv only, own process group, timeout, cancellation, redaction."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .errors import Interrupted

MAX_OUTPUT = 256 * 1024 * 1024

_REDACT = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}|\bglpat-[\w-]{16,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
]
_REDACT_KEEP = [
    re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"(?i)(\b[\w-]*(?:api[_-]?key|secret|passwd|password|access[_-]?token|auth[_-]?token)"
               r"[\w-]*\\?[\"']?\s*[=:]\s*\\?[\"']?)[^\s\"'\\,;]{6,}"),
    re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s/:@]*:)[^\s/@]+(?=@)"),
]


def redact(text: str) -> str:
    for pattern in _REDACT:
        text = pattern.sub("[REDACTED]", text)
    for pattern in _REDACT_KEEP:
        text = pattern.sub(r"\1[REDACTED]", text)
    return text


@dataclass
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str
    duration: float
    timed_out: bool = False
    output_overflow: bool = False


def _kill_group(proc: subprocess.Popen, grace: float = 5.0) -> None:
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        try:
            proc.wait(wait)
        except subprocess.TimeoutExpired:
            continue
        # The leader is gone; make sure no descendant in the group survives it.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        break
    proc.wait()


def run_process(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float,
                log_base: Path, stdin_text: str | None = None,
                should_stop: Callable[[], bool] = lambda: False) -> ProcessResult:
    """Run argv; redacted output is stored at <log_base>.stdout/.stderr.log.

    Raises Interrupted after killing the whole group if should_stop() turns true.
    """
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise TypeError("argv must be a non-empty list of strings")
    raw = {name: log_base.with_name(f"{log_base.name}.{name}.raw") for name in ("stdout", "stderr")}
    started = time.monotonic()
    timed_out = overflow = stopped = False
    proc = None

    def private(path: str, flags: int) -> int:
        return os.open(path, flags, 0o600)

    try:
        with open(raw["stdout"], "wb", opener=private) as out, \
             open(raw["stderr"], "wb", opener=private) as err:
            proc = subprocess.Popen(
                argv, cwd=cwd, env=env, stdout=out, stderr=err, start_new_session=True,
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL)
            try:
                if stdin_text is not None:
                    # A thread, so a child that never reads stdin cannot block the timeout.
                    threading.Thread(target=_feed, args=(proc, stdin_text), daemon=True).start()
                while True:
                    try:
                        proc.wait(0.1)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    if should_stop():
                        stopped = True
                    elif time.monotonic() - started > timeout:
                        timed_out = True
                    elif sum(p.stat().st_size for p in raw.values()) > MAX_OUTPUT:
                        overflow = True
                    else:
                        continue
                    break
            finally:
                # Also on normal exit: no background child may outlive its operation.
                _kill_group(proc)
        texts = {}
        for name, path in raw.items():
            texts[name] = path.read_text(encoding="utf-8", errors="replace")
            final = log_base.with_name(f"{log_base.name}.{name}.log")
            with open(final, "w", encoding="utf-8", opener=private) as handle:
                handle.write(redact(texts[name]))
    finally:
        for path in raw.values():
            path.unlink(missing_ok=True)
    if stopped:
        raise Interrupted("Durdurma istendi")
    return ProcessResult(proc.returncode, texts["stdout"], texts["stderr"],
                         time.monotonic() - started, timed_out, overflow)


def _feed(proc: subprocess.Popen, text: str) -> None:
    try:
        proc.stdin.write(text.encode())
        proc.stdin.close()
    except (BrokenPipeError, ValueError, OSError):
        pass
