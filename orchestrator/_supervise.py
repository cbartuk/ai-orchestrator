"""Runs one command so that nothing it starts can outlive the controller.

Executed as a stand-alone script (python -I -S _supervise.py OPTIONS_JSON -- argv...), hence no package
imports. The kernel signals this process when the controller dies, even by SIGKILL. As child subreaper it
also finds descendants that left the process group or lost their parent.
"""
import ctypes
import json
import os
import resource
import signal
import sys
import time

PR_SET_PDEATHSIG, PR_SET_CHILD_SUBREAPER = 1, 36
GRACE = 3.0


class Stop(Exception):
    pass


def _stop(*_):
    raise Stop


def descendants() -> list:
    children = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open(f"/proc/{name}/stat") as handle:
                    parent = int(handle.read().rpartition(")")[2].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            children.setdefault(parent, []).append(int(name))
    out, stack = [], [os.getpid()]
    while stack:
        for pid in children.get(stack.pop(), []):
            out.append(pid)
            stack.append(pid)
    return out


def signal_all(sig: int) -> bool:
    alive = False
    for pid in descendants():
        try:
            os.kill(pid, sig)
            alive = True
        except ProcessLookupError:
            pass
    return alive


def reap() -> None:
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass


def kill_everything(grace: float) -> None:
    signal_all(signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        reap()
        if not descendants():
            return
        time.sleep(0.05)
    for _ in range(100):  # a process may fork while we walk /proc
        if not signal_all(signal.SIGKILL):
            return
        time.sleep(0.02)
        reap()


def main() -> int:
    options, argv = json.loads(sys.argv[1]), sys.argv[3:]
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _stop)
    child = 0
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0) or \
                libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0):
            print("supervisor: prctl failed", file=sys.stderr)
            return 126
        if os.getppid() != options["parent"]:
            return 143  # the controller died before we could register
        child = os.fork()
        if not child:
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(sig, signal.SIG_DFL)
            libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
            try:
                for name, value in options.get("limits", {}).items():
                    resource.setrlimit(getattr(resource, name), (value, value))
                os.execvp(argv[0], argv)
            except (OSError, ValueError) as exc:
                print(f"{argv[0]}: {exc}", file=sys.stderr, flush=True)
            os._exit(127)
        while True:
            pid, status = os.waitpid(-1, 0)
            if pid == child:
                break
    except Stop:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        kill_everything(GRACE)
        return 143
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    kill_everything(0)
    code = os.waitstatus_to_exitcode(status)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main())
