"""Subprocess execution: argv only, supervised process tree, timeout, cancellation, redaction."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .errors import Interrupted

MAX_OUTPUT = 256 * 1024 * 1024
_SUPERVISOR = str(Path(__file__).with_name("_supervise.py"))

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


def process_identity(pid: int) -> dict | None:
    """PID plus kernel start time and boot id, so a recycled PID is never mistaken for our child."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None
    fields = stat.rpartition(")")[2].split()
    return None if fields[0] in "ZX" else {"pid": pid, "start": int(fields[19]), "boot": boot}


def is_running(identity: dict | None) -> bool:
    return bool(identity) and process_identity(identity["pid"]) == \
        {k: identity.get(k) for k in ("pid", "start", "boot")}


def terminate(identity: dict, timeout: float = 10) -> bool:
    """Stop a process group we started earlier. Does nothing unless the identity still matches."""
    if not is_running(identity):
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(identity["pid"], sig)
        except ProcessLookupError:
            return True
        deadline = time.monotonic() + timeout
        while is_running(identity):
            if time.monotonic() > deadline:
                break
            time.sleep(0.05)
        else:
            return True
    return False


def _raw_paths(log_base: Path) -> dict[str, Path]:
    return {name: log_base.with_name(f"{log_base.name}.{name}.raw") for name in ("stdout", "stderr")}


def _private(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def _finish_logs(log_base: Path) -> dict[str, str]:
    """Replace the raw output files by redacted logs and return the raw text."""
    texts = {}
    for name, path in _raw_paths(log_base).items():
        try:
            texts[name] = path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            texts[name] = ""
            continue
        with open(log_base.with_name(f"{log_base.name}.{name}.log"), "w", encoding="utf-8",
                  opener=_private) as handle:
            handle.write(redact(texts[name]))
        path.unlink(missing_ok=True)
    return texts


def recover_output(log_base: Path) -> tuple[str, str] | None:
    """Output of a call whose controller was killed, or None if it finished normally."""
    if not any(p.exists() for p in _raw_paths(log_base).values()):
        return None
    texts = _finish_logs(log_base)
    return texts["stdout"], texts["stderr"]


class _Tail:
    """Feeds complete new lines of a growing file to a callback."""

    def __init__(self, path: Path, on_line: Callable[[str], None]):
        self.handle = open(path, "rb")
        self.on_line, self.rest = on_line, b""

    def poll(self) -> None:
        while chunk := self.handle.read(1 << 20):
            *lines, self.rest = (self.rest + chunk).split(b"\n")
            for line in lines:
                self.on_line(line.decode("utf-8", "replace"))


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
                should_stop: Callable[[], bool] = lambda: False,
                on_line: Callable[[str], None] | None = None,
                on_spawn: Callable[[dict], None] | None = None,
                limits: dict[str, int] | None = None) -> ProcessResult:
    """Run argv; redacted output is stored at <log_base>.stdout/.stderr.log.

    on_line sees every stdout line while the command runs; if it raises, the command is killed and the
    exception is passed on. Raises Interrupted after killing everything if should_stop() turns true.
    """
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise TypeError("argv must be a non-empty list of strings")
    if not (os.path.exists(os.path.join(cwd, argv[0])) if "/" in argv[0]
            else shutil.which(argv[0], path=env.get("PATH", os.defpath))):
        raise FileNotFoundError(f"Komut bulunamadı: {argv[0]}")
    raw = _raw_paths(log_base)
    options = json.dumps({"parent": os.getpid(), "limits": limits or {}})
    started = time.monotonic()
    timed_out = overflow = stopped = False
    failure: Exception | None = None
    tail = None
    with open(raw["stdout"], "wb", opener=_private) as out, open(raw["stderr"], "wb", opener=_private) as err:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-S", _SUPERVISOR, options, "--", *argv], cwd=cwd, env=env, stdout=out,
            stderr=err, start_new_session=True,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL)
        try:
            if on_spawn and (identity := process_identity(proc.pid)):
                on_spawn(identity)
            if stdin_text is not None:
                # A thread, so a child that never reads stdin cannot block the timeout.
                threading.Thread(target=_feed, args=(proc, stdin_text), daemon=True).start()
            tail = _Tail(raw["stdout"], on_line) if on_line else None
            while True:
                try:
                    proc.wait(0.1)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if tail:
                    tail.poll()
                if should_stop():
                    stopped = True
                elif time.monotonic() - started > timeout:
                    timed_out = True
                elif sum(p.stat().st_size for p in raw.values()) > MAX_OUTPUT:
                    overflow = True
                else:
                    continue
                break
        except Exception as exc:
            failure = exc
        finally:
            # Also on normal exit: no background child may outlive its operation.
            _kill_group(proc)
    if tail:
        try:
            if failure is None:
                tail.poll()
        except Exception as exc:
            failure = exc
        finally:
            tail.handle.close()
    texts = _finish_logs(log_base)
    if failure:
        raise failure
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
