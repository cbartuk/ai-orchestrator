"""Narrow exits from the command sandbox, one gateway per command.

A sandboxed command has no network at all. For approved commands the controller listens on Unix sockets that
are mounted into that one sandbox and connects them to

* a named local [[service]], e.g. the guarded test database. For PostgreSQL the database name in the start
  message is checked, so the same server's other databases stay closed;
* an HTTPS proxy that only opens connections to the command's approved host names on port 443, and never to
  private, loopback or link-local addresses.

Everything that was opened or refused is recorded for the audit log.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
from dataclasses import replace
from pathlib import Path

from ._relay import join
from .errors import PolicyError
from .policy import Command, Config, Service
from .sandbox import wrap

PROXY_PORT = 3128
MOUNT = "/run/orchestrator"
RELAY, ASSET, IMAGE = f"{MOUNT}-relay.py", f"{MOUNT}-asset.py", f"{MOUNT}-image.py"
_SSL, _GSS, _CANCEL = 80877103, 80877104, 80877102


def host_allowed(host: str, allowed: list[str]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == a or a.startswith("*.") and host.endswith(a[1:]) for a in allowed)


def _exactly(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise OSError("connection closed")
        data += chunk
    return data


class Gateway:
    """Context manager. Without services and hosts it does nothing."""

    def __init__(self, command: Command, config: Config):
        known = {s.id: s for s in config.service}
        self.services: list[Service] = [known[name] for name in command.services]
        self.hosts = command.hosts
        self.opened: set[str] = set()
        self.refused: set[str] = set()
        self.dir: Path | None = None
        self._listeners: list[socket.socket] = []

    @property
    def active(self) -> bool:
        return bool(self.services or self.hosts)

    def __enter__(self) -> "Gateway":
        if self.active:
            self.dir = Path(tempfile.mkdtemp(prefix="orch-gate-"))
            for service in self.services:
                self._listen(service.id, lambda client, s=service: self._service(client, s))
            if self.hosts:
                self._listen("https-proxy", self._proxy)
        return self

    def __exit__(self, *exc: object) -> None:
        for listener in self._listeners:
            try:
                listener.shutdown(socket.SHUT_RDWR)  # wakes the thread in accept()
            except OSError:
                pass
            listener.close()
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)

    # --- what the sandbox gets ----------------------------------------------------------------

    def argv(self, argv: list[str]) -> list[str]:
        if not self.active:
            return argv
        forwards = [[s.port, f"{MOUNT}/{s.id}"] for s in self.services]
        if self.hosts:
            forwards.append([PROXY_PORT, f"{MOUNT}/https-proxy"])
        return ["/usr/bin/python3", "-I", "-S", RELAY, json.dumps(forwards), "--", *argv]

    def mounts(self) -> list[str]:
        if not self.active:
            return []
        return ["--ro-bind", str(self.dir or "/GATEWAY"), MOUNT,
                "--ro-bind", str(Path(__file__).with_name("_relay.py")), RELAY,
                "--ro-bind", str(Path(__file__).with_name("_asset.py")), ASSET]

    def env(self) -> dict[str, str]:
        if not self.hosts:
            return {}
        proxy = f"http://127.0.0.1:{PROXY_PORT}"
        java = f"-Dhttps.proxyHost=127.0.0.1 -Dhttps.proxyPort={PROXY_PORT}"
        return {"HTTPS_PROXY": proxy, "https_proxy": proxy, "NODE_USE_ENV_PROXY": "1", "JAVA_TOOL_OPTIONS": java,
                "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}

    # --- controller side ------------------------------------------------------------------------

    def _listen(self, name: str, handler) -> None:
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(self.dir / name))
        listener.listen(64)
        self._listeners.append(listener)

        def guarded(client: socket.socket) -> None:
            try:
                handler(client)
            except OSError:
                pass
            finally:
                client.close()

        def accept() -> None:
            while True:
                try:
                    client, _ = listener.accept()
                except OSError:
                    return
                threading.Thread(target=guarded, args=(client,), daemon=True).start()
        threading.Thread(target=accept, daemon=True).start()

    def _service(self, client: socket.socket, service: Service) -> None:
        first = b""
        if service.postgres_database:
            client.settimeout(30)
            first = self._postgres_start(client, service)
            if not first:
                return
            client.settimeout(None)
        upstream = socket.create_connection((service.host, service.port), 10)
        upstream.settimeout(None)
        self.opened.add(service.id)
        upstream.sendall(first)
        join(client, upstream)

    def _postgres_start(self, client: socket.socket, service: Service) -> bytes:
        """The start message if it names the approved database; otherwise answer with an error and b''."""
        while True:
            head = _exactly(client, 8)
            size, code = struct.unpack("!II", head)
            if not 8 <= size <= 10_000:
                return b""
            body = _exactly(client, size - 8)
            if code in (_SSL, _GSS):
                client.sendall(b"N")  # plain text: the connection never leaves this machine
                continue
            if code == _CANCEL:
                return head + body
            break
        parts = body.rstrip(b"\0").split(b"\0")
        options = {k.decode("utf-8", "replace"): v.decode("utf-8", "replace") for k, v in zip(parts[::2], parts[1::2])}
        name = options.get("database") or options.get("user", "")
        if code >> 16 == 3 and name == service.postgres_database and "replication" not in options:
            return head + body
        self.refused.add(f"{service.id}: database {name!r}")
        text = f"orchestrator gateway: only database {service.postgres_database} is approved"
        fields = b"SFATAL\0VFATAL\0C28000\0M" + text.encode() + b"\0\0"
        client.sendall(b"E" + struct.pack("!I", len(fields) + 4) + fields)
        return b""

    def _proxy(self, client: socket.socket) -> None:
        client.settimeout(30)
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = client.recv(4096)
            if not chunk or len(head) > 16_384:
                return
            head += chunk
        request, rest = head.split(b"\r\n\r\n", 1)
        line = request.split(b"\r\n")[0].decode("latin-1")
        found = re.fullmatch(r"CONNECT ([A-Za-z0-9.-]{1,253}):(\d{1,5}) HTTP/1\.[01]", line)
        if not found or found[2] != "443" or not host_allowed(found[1], self.hosts):
            self.refused.add(f"{found[1]}:{found[2]}" if found else line.split("?")[0][:120])
            client.sendall(b"HTTP/1.1 403 Forbidden\r\nX-Orchestrator: host not approved\r\nContent-Length: 0\r\n"
                           b"Connection: close\r\n\r\n")
            return
        upstream = self._connect(found[1])
        if upstream is None:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        self.opened.add(found[1].lower())
        client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        client.settimeout(None)
        upstream.sendall(rest)
        join(client, upstream)

    def _connect(self, host: str) -> socket.socket | None:
        """An approved name must not lead back into this machine or its networks."""
        try:
            found = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError:
            return None
        for family, kind, proto, _, address in found:
            if not ipaddress.ip_address(address[0]).is_global:
                self.refused.add(f"{host}: {address[0]}")
                continue
            sock = socket.socket(family, kind, proto)
            sock.settimeout(15)
            try:
                sock.connect(address)
            except OSError:
                sock.close()
                continue
            sock.settimeout(None)
            return sock
        return None


_PROBE = """
import os, socket, sys
port, other = int(sys.argv[1]), int(sys.argv[2])
def talk(where, data):
    try:
        with socket.create_connection(('127.0.0.1', where), 5) as s:
            s.settimeout(5); s.sendall(data); return s.recv(200)
    except OSError:
        return b''
bad = []
if talk(port, b'ping') != b'pong': bad.append('approved-service-unreachable')
if talk(other, b'ping'): bad.append('unapproved-port-open')
if b' 403 ' not in talk(3128, b'CONNECT unapproved.example.org:443 HTTP/1.1\\r\\n\\r\\n'): bad.append('proxy-host')
if b' 403 ' not in talk(3128, b'CONNECT approved.example.org:22 HTTP/1.1\\r\\n\\r\\n'): bad.append('proxy-port')
if b' 403 ' not in talk(3128, b'GET http://approved.example.org/ HTTP/1.1\\r\\n\\r\\n'): bad.append('proxy-plain-http')
if len(socket.if_nameindex()) > 1: bad.append('network')
print(','.join(bad)); sys.exit(1 if bad else 0)
"""


def probe(config: Config, scratch: Path) -> None:
    """Prove with harmless local servers that a command reaches its approved service and nothing else."""
    if config.sandbox_mode == "none" or not any(c.services or c.hosts for c in (
            config.setup + config.verification + config.profile)):
        return
    servers = [socket.create_server(("127.0.0.1", 0)) for _ in range(2)]

    def answer(server: socket.socket) -> None:
        while True:
            try:
                client, _ = server.accept()
                with client:
                    client.sendall(b"pong" if client.recv(4) == b"ping" else b"?")
            except OSError:
                return
    for server in servers:
        threading.Thread(target=answer, args=(server,), daemon=True).start()
    port, other = (s.getsockname()[1] for s in servers)
    work = scratch / "gate-work"
    (work / ".git").mkdir(parents=True)
    trial = replace(config, service=[Service("probe", f"127.0.0.1:{port}")])
    try:
        with Gateway(Command("probe", ["x"], services=["probe"], hosts=["approved.example.org"]), trial) as gate:
            argv = wrap(gate.argv(["/usr/bin/python3", "-c", _PROBE, str(port), str(other)]), worktree=work, cwd=work,
                        git_dir=work / ".git", config=config, extra=gate.mounts())
            done = subprocess.run(argv, capture_output=True, text=True, timeout=60, env={"PATH": "/usr/bin:/bin"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PolicyError(f"Ağ geçidi sınanamadı: {exc}") from exc
    finally:
        for server in servers:
            server.close()
    if done.returncode:
        raise PolicyError(f"Ağ geçidi beklenen sınırı sağlamıyor: {(done.stdout + done.stderr).strip()[-500:]}")


def cache_dir(name: str) -> Path:
    """Persistent private cache of a sandboxed tool, e.g. Gradle. Not shared with the operator's own caches."""
    base = os.environ.get("XDG_CACHE_HOME") or "~/.cache"
    path = Path(base).expanduser().resolve() / "ai-orchestrator" / name
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path
