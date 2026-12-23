"""bubblewrap isolation for verification and setup commands."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .errors import PolicyError
from .policy import Config


def wrap(argv: list[str], *, worktree: Path, cwd: Path, git_dir: Path, config: Config,
         network: bool = False) -> list[str]:
    """Read-only system, hidden /home, /run and /tmp, writable worktree, no network by default.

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
    return [*args, "--chdir", str(cwd), "--", *argv]


def probe(config: Config, scratch: Path) -> None:
    """Prove the restrictions hold on this machine; raise otherwise."""
    if config.sandbox_mode == "none":
        return
    code = ("import os,socket,sys\n"
            "open('probe','w').close()\n"
            "bad=[]\n"
            f"t={str(scratch / 'outside')!r}\n"
            "try:\n open(t,'w').close(); os.path.exists(t) and bad.append('outside-write')\n"
            "except OSError: pass\n"
            "os.path.exists('/run/docker.sock') and bad.append('docker-socket')\n"
            f"os.path.exists({str(Path.home() / '.claude')!r}) and bad.append('home-visible')\n"
            "len(socket.if_nameindex())>1 and bad.append('network')\n"
            "print(','.join(bad)); sys.exit(1 if bad else 0)\n")
    work, git_dir = scratch / "work", scratch / "git"
    work.mkdir(parents=True)
    git_dir.mkdir()
    argv = wrap(["/usr/bin/python3", "-c", code], worktree=work, cwd=work, git_dir=git_dir,
                config=config)
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=30,
                              env={"PATH": os.environ.get("PATH", "/usr/bin")})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PolicyError(f"Sandbox çalıştırılamadı: {exc}") from exc
    # The write may land in the sandbox's private tmpfs; what matters is the real path.
    leaked = (scratch / "outside").exists()
    problems = [p for p in done.stdout.strip().split(",") if p and p != "outside-write"]
    if leaked or problems or not (work / "probe").exists():
        raise PolicyError(f"Sandbox yalıtımı doğrulanamadı: {problems or done.stderr.strip()[:300]}")
