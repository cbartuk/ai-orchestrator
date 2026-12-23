"""Operator configuration and the execution policy derived from it."""
from __future__ import annotations

import fnmatch
import os
import re
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path, PurePosixPath

from .errors import ConfigError, PolicyError

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

# Commands that publish, deploy, escalate, fetch or hide what they run. The sandbox is the real
# barrier; this rejects obvious mistakes before a human is asked to approve them.
_DENIED_BINARIES = {
    "sudo", "su", "doas", "pkexec", "ssh", "scp", "sftp", "rsync", "curl", "wget", "nc", "ncat",
    "gh", "glab", "kubectl", "helm", "terraform", "tofu", "ansible", "ansible-playbook", "pulumi",
    "aws", "gcloud", "az", "flyctl", "vercel", "netlify", "heroku", "twine", "docker", "podman",
    "systemctl", "env", "xargs", "nohup", "setsid", "eval", "codex", "claude",
}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
_DENIED_TOKENS = {"push", "publish", "deploy", "release"}

DEPENDENCY_FILES = [
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
    "pnpm-workspace.yaml", "bun.lock", "bun.lockb", "requirements*.txt", "requirements*.in",
    "constraints*.txt", "pyproject.toml", "setup.py", "setup.cfg", "poetry.lock", "uv.lock",
    "Pipfile", "Pipfile.lock", "Cargo.toml", "Cargo.lock", "go.mod", "go.sum", "Gemfile",
    "Gemfile.lock", "composer.json", "composer.lock", "pom.xml", "build.gradle",
    "build.gradle.kts", "pubspec.yaml", "pubspec.lock", "Package.swift",
]
SECRET_GLOBS = [".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*",
                ".netrc", ".npmrc", ".pypirc", "credentials.json"]
PROTECTED_NAMES = [".git", ".claude", ".codex", "AGENTS.md", "CLAUDE.md", ".gitmodules",
                   ".gitattributes", ".mcp.json"]
PROTECTED_PREFIXES = [".github/workflows/", ".gitlab-ci.yml", ".circleci/"]


@dataclass
class Command:
    id: str
    argv: list[str]
    timeout_seconds: int = 900
    cwd: str = "."
    always: bool = False
    network: bool = False


@dataclass
class Config:
    enable_real_adapters: bool = False
    max_worker_attempts_per_task: int = 3
    max_review_repair_rounds: int = 1
    claude_max_turns_per_call: int = 20
    worker_timeout_seconds: int = 1800
    review_timeout_seconds: int = 600
    plan_timeout_seconds: int = 1800
    max_transient_retries: int = 5
    require_human_plan_approval: bool = True
    allow_remote_push: bool = False
    allow_deploy: bool = False
    allow_dependency_changes: bool = False
    allow_extra_usage: bool = False
    consult_codex_on_blocker: bool = True
    propose_next_level: bool = True
    quota_fallback_probe_initial_seconds: int = 1800
    quota_fallback_probe_max_seconds: int = 21600
    worktree_root: str = ""
    codex_bin: str = "codex"
    codex_model: str = ""
    codex_ignore_user_config: bool = True
    claude_bin: str = "claude"
    claude_model: str = ""
    sandbox_mode: str = "bwrap"
    allow_unsandboxed: bool = False
    readonly_paths: list[str] = field(default_factory=list)
    env_passthrough: list[str] = field(default_factory=list)
    protected_paths: list[str] = field(default_factory=list)
    verification: list[Command] = field(default_factory=list)
    setup: list[Command] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Config":
        data = dict(data)
        known = {f.name: f for f in fields(cls)}
        extra = set(data) - set(known)
        if extra:
            raise ConfigError(f"Bilinmeyen yapılandırma alanları: {sorted(extra)}")
        defaults = cls()
        for key, value in data.items():
            expected = type(getattr(defaults, key))
            if type(value) is not expected:
                raise ConfigError(f"{key}: {expected.__name__} bekleniyordu")
        for key in ("verification", "setup"):
            data[key] = [_command(key, c) for c in data.get(key, [])]
        config = cls(**data)
        config.check()
        return config

    def check(self) -> None:
        for name in ("allow_remote_push", "allow_deploy"):
            if getattr(self, name):
                raise ConfigError(f"{name}=true desteklenmiyor; push/deploy insan tarafından yapılır.")
        if not self.require_human_plan_approval:
            raise ConfigError("require_human_plan_approval=false desteklenmiyor.")
        for f in fields(self):
            value = getattr(self, f.name)
            if isinstance(value, int) and not isinstance(value, bool):
                floor = 0 if f.name in ("max_review_repair_rounds", "max_transient_retries") else 1
                if value < floor:
                    raise ConfigError(f"{f.name} en az {floor} olmalı")
        if self.quota_fallback_probe_initial_seconds < 60:
            raise ConfigError("quota_fallback_probe_initial_seconds en az 60 olmalı")
        if self.quota_fallback_probe_max_seconds < self.quota_fallback_probe_initial_seconds:
            raise ConfigError("quota_fallback_probe_max_seconds başlangıç değerinden küçük olamaz")
        if self.sandbox_mode not in ("bwrap", "none"):
            raise ConfigError("sandbox_mode 'bwrap' veya 'none' olmalı")
        if self.sandbox_mode == "none" and not self.allow_unsandboxed:
            raise ConfigError("sandbox_mode='none' için allow_unsandboxed=true gerekir "
                              "(yalnızca tek kullanımlık VM/kullanıcı hesabında).")
        for key in ("readonly_paths", "env_passthrough", "protected_paths"):
            if not all(isinstance(v, str) and v for v in getattr(self, key)):
                raise ConfigError(f"{key} boş olmayan metinlerden oluşmalı")
        ids = [c.id for c in self.verification]
        if len(ids) != len(set(ids)):
            raise ConfigError("Doğrulama komutu kimlikleri benzersiz olmalı")
        for command in self.verification + self.setup:
            check_command(command)
        if any(c.network for c in self.verification):
            raise ConfigError("network=true yalnızca [[setup]] komutlarında kullanılabilir")


def _command(section: str, data: object) -> Command:
    if isinstance(data, Command):
        return data
    try:
        command = Command(**data)
    except TypeError as exc:
        raise ConfigError(f"[[{section}]] geçersiz: {exc}") from exc
    if type(command.timeout_seconds) is not int or command.timeout_seconds < 1 \
            or type(command.always) is not bool or type(command.network) is not bool:
        raise ConfigError(f"[[{section}]] {command.id!r}: alan türleri geçersiz")
    return command


def load_config(path: Path) -> Config:
    try:
        with open(path, "rb") as handle:
            return Config.from_dict(tomllib.load(handle))
    except FileNotFoundError as exc:
        raise ConfigError(f"Yapılandırma dosyası yok: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Geçersiz TOML: {path}: {exc}") from exc


def check_command(command: Command) -> None:
    argv = command.argv
    if not isinstance(command.id, str) or not ID_RE.fullmatch(command.id):
        raise PolicyError(f"Geçersiz komut kimliği: {command.id!r}")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        raise PolicyError(f"{command.id}: argv boş olmayan metin dizisi olmalı")
    names = [os.path.basename(a) for a in argv]
    if names[0] in _DENIED_BINARIES:
        raise PolicyError(f"{command.id}: '{names[0]}' yasak bir komut")
    if names[0] in _SHELLS and any(re.fullmatch(r"-[a-zA-Z]*c", a) for a in argv[1:]):
        raise PolicyError(f"{command.id}: satır içi kabuk komutu (-c) yasak; argv dizisi kullanın")
    # Flags are skipped: `cargo build --release` is fine, `npm run deploy:prod` is not.
    bad = {re.split(r"[:=]", a)[0].lower() for a in argv[1:] if a[0] != "-"} & _DENIED_TOKENS
    if bad:
        raise PolicyError(f"{command.id}: yasak işlem: {sorted(bad)}")
    if not isinstance(command.cwd, str) or not is_safe_relative(command.cwd):
        raise PolicyError(f"{command.id}: cwd worktree içinde göreli bir yol olmalı")


def is_safe_relative(path: str) -> bool:
    pure = PurePosixPath(path)
    return bool(path) and not pure.is_absolute() and ".." not in pure.parts and "\0" not in path


def matches(path: str, pattern: str) -> bool:
    """Glob where '*' stays inside a segment and '**' crosses them; 'dir/' or 'dir' covers a tree."""
    pattern = pattern.removeprefix("./").rstrip("/")
    if pattern in ("", ".", "**"):
        return True
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.fullmatch(out + "(?:/.*)?", path, re.S) is not None


def path_violation(path: str, allowed: list[str], config: Config,
                   extra_protected: list[str] = ()) -> str | None:
    """Reason why the worker may not change this path, or None."""
    parts = PurePosixPath(path).parts
    if not is_safe_relative(path):
        return "worktree dışı yol"
    if any(part in PROTECTED_NAMES for part in parts):
        return "korunan dosya"
    if any(path.startswith(prefix) for prefix in PROTECTED_PREFIXES):
        return "korunan CI/deploy dosyası"
    if any(matches(path, p) for p in [*config.protected_paths, *extra_protected]):
        return "operatör tarafından korunan yol"
    if any(fnmatch.fnmatchcase(parts[-1], glob) for glob in SECRET_GLOBS):
        return "gizli bilgi dosyası"
    if not config.allow_dependency_changes and \
            any(fnmatch.fnmatchcase(parts[-1], glob) for glob in DEPENDENCY_FILES):
        return "bağımlılık dosyası (allow_dependency_changes=false)"
    if not any(matches(path, pattern) for pattern in allowed):
        return "görevin izin verilen kapsamı dışında"
    return None


_AGENT_ENV = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TZ", "TMPDIR",
              "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
              "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
              "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
              "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS"}


def agent_env() -> dict[str, str]:
    """Allowlist, so API keys and provider overrides can never cause API billing."""
    return {k: v for k, v in os.environ.items() if k in _AGENT_ENV or k.startswith("LC_")}


def command_env(config: Config) -> dict[str, str]:
    keep = {"PATH", "LANG", "TZ", "TERM", *config.env_passthrough}
    env = {k: v for k, v in os.environ.items() if k in keep or k.startswith("LC_")}
    env.update(HOME="/tmp", TMPDIR="/tmp", CI="1")
    return env
