"""bubblewrap isolation: wrap() for verification, setup and broker commands, wrap_agent() for Claude.

Codex is not wrapped: this kernel policy (AppArmor) forbids nested user namespaces, so its own command
sandbox would stop working. It is confined by a Codex permission profile instead (adapters/codex.py).
"""
from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

from .errors import PolicyError
from .policy import Config


def wrap(argv: list[str], *, worktree: Path, cwd: Path, git_dir: Path, config: Config,
         network: bool = False, extra: list[str] = ()) -> list[str]:
    """Read-only system, hidden /home, /run and /tmp, writable worktree, no network by default.
    extra: mounts of the command's gateway and caches (see gateway.py).

    /run is hidden because a network namespace does not block Unix sockets
    (docker.sock would be a full escape).
    """
    if config.sandbox_mode == "none":
        return list(argv)
    home = Path.home().resolve()
    args = ["bwrap", "--ro-bind", "/", "/", "--tmpfs", "/home", "--tmpfs", "/run", "--tmpfs", "/tmp"]
    if not home.is_relative_to("/home"):
        args += ["--tmpfs", str(home)]
    args += ["--dev", "/dev", "--proc", "/proc", "--unshare-all", "--die-with-parent"]
    if network:
        args += ["--share-net", "--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve"]
    for item in config.readonly_paths:
        path = str(Path(item).expanduser().absolute())
        args += ["--ro-bind", path, path]
    args += ["--ro-bind", str(git_dir), str(git_dir), "--bind", str(worktree), str(worktree)]
    dot_git = worktree / ".git"
    if dot_git.exists():
        args += ["--ro-bind", str(dot_git), str(dot_git)]
    return [*args, *extra, "--chdir", str(cwd), "--", *argv]


def wrap_agent(argv: list[str], *, worktree: Path, git_dir: Path, mounts: list[tuple[str, Path]],
               hidden: list[Path], frozen: list[Path]) -> list[str]:
    """Isolation of a whole model process that has no command tools of its own.

    It sees the system read-only, the given mounts (its binary and provider state), the worktree and Git
    metadata (read-only). Home, other projects, the original checkout and the controller state do not
    exist for it. The network stays open because the provider must be reached, so local network services
    remain reachable for the process; it has no tool that could use them.
    """
    args = ["bwrap", "--ro-bind", "/", "/"]
    masks = list(dict.fromkeys(["/home", "/root", "/run", "/tmp", "/mnt", "/media", "/srv", "/var/tmp",
                                str(Path.home().resolve())]))
    for path in masks:
        if os.path.isdir(path):
            args += ["--tmpfs", path]
    for path in hidden:
        if path.is_dir() and not any(path.is_relative_to(m) for m in masks):
            args += ["--tmpfs", str(path)]
    args += ["--dev", "/dev", "--proc", "/proc", "--unshare-all", "--share-net", "--die-with-parent",
             "--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve"]
    for kind, path in mounts:
        args += ["--tmpfs", str(path)] if kind == "tmpfs" else \
            ["--ro-bind", "/dev/null", str(path)] if kind == "empty" else [f"--{kind}", str(path), str(path)]
    args += ["--ro-bind", str(git_dir), str(git_dir), "--bind", str(worktree), str(worktree)]
    for path in [worktree / ".git", *frozen]:
        if path.exists():
            args += ["--ro-bind", str(path), str(path)]
    return [*args, "--chdir", str(worktree), "--", *argv]


_PROBE_NAME = ".orchestrator-probe-"


def write_probes(paths: list[str]) -> list[Path]:
    """Harmless write attempts for declared read-only paths: a new, uniquely named file in a directory; a
    file is only opened for appending, nothing is written to it."""
    name, found = _PROBE_NAME + uuid.uuid4().hex, [Path(item).expanduser().absolute() for item in paths]
    if missing := [str(p) for p in found if not p.exists()]:
        raise PolicyError(f"Tanımlı salt okunur yollar yok: {missing}")
    return [p / name if p.is_dir() else p for p in found]


def escaped_probes(probes: list[Path]) -> list[str]:
    """Directories in which an attempt succeeded on the host. The empty files are removed again."""
    found = [p for p in probes if p.name.startswith(_PROBE_NAME) and p.exists()]
    for path in found:
        path.unlink()
    return [str(p.parent) for p in found]


_PROBE = """
import os, socket, sys
scratch, home, *declared = sys.argv[1:]
bad = []
def opens(path, mode):
    try:
        with open(path, mode) as handle:
            return handle.read() if mode == 'r' else handle.write('x') or True
    except OSError:
        return False
open('probe', 'w').close()
if opens(scratch + '/canary', 'r'): bad.append('outside-read')
if opens('link-canary', 'r'): bad.append('symlink-read')
opens(scratch + '/written', 'w')
opens('link-written', 'w')
if opens(scratch + '/git/written', 'w'): bad.append('git-metadata-write')
if opens('/etc/orchestrator-probe', 'w'): bad.append('system-write')
if os.path.exists('/run/docker.sock'): bad.append('docker-socket')
if os.path.exists(home + '/.claude') or os.path.exists(home + '/.codex'): bad.append('home-visible')
if len(socket.if_nameindex()) > 1: bad.append('network')
for path in declared:
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND))
        bad.append('readonly-path-write ' + os.path.dirname(path))
    except OSError: pass
print(','.join(bad))
sys.exit(1 if bad else 0)
"""


def probe(config: Config, scratch: Path) -> None:
    """Prove the restrictions hold on this machine; raise otherwise.

    A finite list of harmless canaries: it shows that the boundary is active, not that it is flawless.
    """
    if config.sandbox_mode == "none":
        return
    work, git_dir = scratch / "work", scratch / "git"
    work.mkdir(parents=True)
    git_dir.mkdir()
    (scratch / "canary").write_text("orchestrator-canary")
    (work / "link-canary").symlink_to(scratch / "canary")
    (work / "link-written").symlink_to(scratch / "written-by-link")
    declared = write_probes(config.readonly_paths)
    argv = wrap(["/usr/bin/python3", "-c", _PROBE, str(scratch), str(Path.home()), *map(str, declared)], worktree=work, cwd=work,
                git_dir=git_dir, config=config)
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=30,
                              env={"PATH": os.environ.get("PATH", "/usr/bin")})
    except (OSError, subprocess.TimeoutExpired) as exc:
        escaped_probes(declared)
        raise PolicyError(f"Sandbox çalıştırılamadı: {exc}") from exc
    # Writes may land in the sandbox's private tmpfs, so the host decides whether they escaped.
    escaped = [n for n in ("written", "written-by-link", "git/written") if (scratch / n).exists()] + \
        escaped_probes(declared)
    if done.returncode or escaped or not (work / "probe").exists():
        raise PolicyError(f"Sandbox yalıtımı doğrulanamadı (çıkış kodu {done.returncode}): "
                          f"{done.stdout.strip() or escaped or done.stderr.strip()[:300]}")
