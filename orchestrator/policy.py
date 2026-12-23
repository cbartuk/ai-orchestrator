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

# Package managers run project scripts and dependency hooks and fetch code. Installing is therefore an
# operator decision ([[setup]]), and with network access only from a lockfile.
_INSTALLERS = {
    "npm": {"install", "i", "add", "ci", "update", "up", "uninstall", "remove", "exec", "link", "init", "create"},
    "yarn": {"install", "add", "up", "upgrade", "remove", "dlx", "link", "create", "init", "set", "plugin"},
    "pnpm": {"install", "i", "add", "update", "up", "remove", "dlx", "link", "create", "import"},
    "bun": {"install", "i", "add", "update", "remove", "x", "link", "create"},
    "pip": {"install", "download", "uninstall"}, "pip3": {"install", "download", "uninstall"},
    "uv": {"sync", "add", "remove", "pip", "tool", "lock"}, "poetry": {"install", "add", "update", "remove", "lock"},
    "cargo": {"install", "add", "update", "fetch"}, "go": {"get", "install"}, "gem": {"install", "update"},
    "bundle": {"install", "update", "add"}, "composer": {"install", "update", "require"},
}
_LOCKED = [("npm", {"ci"}), ("yarn", {"--immutable"}), ("yarn", {"--frozen-lockfile"}),
           ("pnpm", {"--frozen-lockfile"}), ("bun", {"--frozen-lockfile"}), ("pip", {"--require-hashes"}),
           ("pip3", {"--require-hashes"}), ("uv", {"sync", "--locked"}), ("uv", {"sync", "--frozen"}),
           ("poetry", {"install"}), ("cargo", {"fetch", "--locked"}), ("bundle", {"install", "--frozen"}),
           ("composer", {"install"})]

RISKS = ("low", "medium", "high")
# Never available to the models, whatever the plan says.
HUMAN_ONLY = {
    "NEW_PRODUCT_FEATURE": "onaylı hedeflerin dışında yeni ürün özelliği",
    "PAID_SERVICE": "ücretli servis veya ek kullanım",
    "PRODUCTION": "üretim verisi veya üretime dağıtım",
    "DESTRUCTIVE": "yıkıcı ya da geri alınamaz işlem",
    "REMOTE_PUSH": "uzak depoya push / merge",
    "NEW_DEPENDENCY": "yeni bağımlılık (allow_dependency_changes=true değilse)",
    "NETWORK": "komutlara ağ erişimi",
    "PERMISSION": "yeni komut, yol veya izin",
}
# A project must say for each of these how it is checked, or why it does not apply.
GATE_CATEGORIES = ("functional", "build", "typecheck", "lint", "unit", "integration", "e2e", "security",
                   "performance")
DEFAULT_GENERATED = [
    "**/node_modules", "**/.venv", "**/venv", "**/__pycache__", "**/*.pyc", "**/.pytest_cache", "**/.mypy_cache",
    "**/.ruff_cache", "**/*.egg-info", "**/dist", "**/build", "**/out", "**/target", "**/.next", "**/.nuxt",
    "**/.turbo", "**/.cache", "**/.parcel-cache", "**/coverage", "**/.nyc_output", "**/.coverage",
    "**/*.tsbuildinfo", "**/test-results", "**/playwright-report", "**/.yarn/cache", "**/.yarn/install-state.gz",
    "**/.pnp.*", "**/.gradle", "**/.dart_tool"]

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
    description: str = ""
    params: dict[str, str] = field(default_factory=dict)   # [[profile]] only: placeholder -> type
    writes: list[str] = field(default_factory=list)        # outputs that may stay in the worktree


@dataclass
class Gate:
    """One measurable release condition, defined by the operator before the run."""
    id: str
    category: str
    checks: list[str] = field(default_factory=list)        # [[verification]] ids
    required: bool = True
    not_applicable: str = ""                               # rationale; replaces checks
    expected_exit_code: int = 0
    metric: str = ""                                       # regex with one group on the check's stdout
    minimum: float | None = None
    maximum: float | None = None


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
    # --- V3: authority envelope ---
    product_acceptance: list[str] = field(default_factory=list)
    out_of_scope: list[str] = field(default_factory=list)
    allowed_paths: list[str] = field(default_factory=lambda: ["**"])
    autonomous_risk: str = "high"
    dynamic_planning: bool = True
    roadmap_trace_strict: bool = True
    profile: list[Command] = field(default_factory=list)
    gate: list[Gate] = field(default_factory=list)
    allowed_generated: list[str] = field(default_factory=lambda: list(DEFAULT_GENERATED))
    allowed_registries: list[str] = field(default_factory=list)
    allow_unlocked_install: bool = False
    # --- V3: bounds on fruitless work, not on provider usage ---
    max_command_rounds_per_attempt: int = 12
    max_replans_per_task: int = 2
    max_quality_cycles: int = 3
    command_memory_mb: int = 8192
    command_file_mb: int = 4096
    # --- V3: model processes ---
    agent_isolation: str = "strict"
    agent_readonly_paths: list[str] = field(default_factory=list)
    on_overage: str = "stop"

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
        for key in ("verification", "setup", "profile"):
            data[key] = [_command(key, c) for c in data.get(key, [])]
        data["gate"] = [_gate(g) for g in data.get("gate", [])]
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
                floor = 0 if f.name in ("max_review_repair_rounds", "max_transient_retries", "max_replans_per_task",
                                        "command_memory_mb", "command_file_mb") else 1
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
        for key in ("readonly_paths", "env_passthrough", "protected_paths", "product_acceptance", "out_of_scope",
                    "allowed_paths", "allowed_generated", "allowed_registries", "agent_readonly_paths"):
            if not all(isinstance(v, str) and v for v in getattr(self, key)):
                raise ConfigError(f"{key} boş olmayan metinlerden oluşmalı")
        for name, choices in (("agent_isolation", ("strict", "none")), ("on_overage", ("stop", "wait")),
                              ("autonomous_risk", RISKS)):
            if getattr(self, name) not in choices:
                raise ConfigError(f"{name} şunlardan biri olmalı: {', '.join(choices)}")
        if self.agent_isolation == "none" and not self.allow_unsandboxed:
            raise ConfigError("agent_isolation='none' için allow_unsandboxed=true gerekir "
                              "(yalnızca tek kullanımlık VM/kullanıcı hesabında).")
        if not self.allowed_paths or not all(is_safe_relative(p) for p in self.allowed_paths):
            raise ConfigError("allowed_paths worktree içinde göreli yollar olmalı")
        ids = [c.id for c in self.verification]
        if len(ids) != len(set(ids)):
            raise ConfigError("Doğrulama komutu kimlikleri benzersiz olmalı")
        names = ids + [c.id for c in self.profile]
        if len(names) != len(set(names)) or any(n.startswith("git-") for n in names):
            raise ConfigError("Komut kimlikleri benzersiz olmalı ve 'git-' ile başlamamalı")
        for command in self.verification + self.setup + self.profile:
            check_command(command)
            check_installer(command, command in self.setup, self.allow_unlocked_install)
            if command.params and command not in self.profile:
                raise ConfigError(f"{command.id}: params yalnızca [[profile]] komutlarında kullanılabilir")
            check_params(command)
        self._check_gates(set(ids))
        if any(c.network for c in self.verification + self.profile):
            raise ConfigError("network=true yalnızca [[setup]] komutlarında kullanılabilir")

    def _check_gates(self, checks: set[str]) -> None:
        if len({g.id for g in self.gate}) != len(self.gate):
            raise ConfigError("Kapı (gate) kimlikleri benzersiz olmalı")
        for gate in self.gate:
            if not isinstance(gate.id, str) or not ID_RE.fullmatch(gate.id):
                raise ConfigError(f"Geçersiz kapı kimliği: {gate.id!r}")
            if gate.category not in (*GATE_CATEGORIES, "other"):
                raise ConfigError(f"[[gate]] {gate.id}: bilinmeyen kategori {gate.category!r}")
            if unknown := set(gate.checks) - checks:
                raise ConfigError(f"[[gate]] {gate.id}: tanımsız [[verification]] kimlikleri {sorted(unknown)}")
            if bool(gate.checks) == bool(gate.not_applicable.strip()):
                raise ConfigError(f"[[gate]] {gate.id}: ya checks ya da not_applicable gerekçesi verin")
            if gate.metric:
                try:
                    groups = re.compile(gate.metric).groups
                except re.error as exc:
                    raise ConfigError(f"[[gate]] {gate.id}: metric geçersiz: {exc}") from exc
                if groups != 1 or gate.minimum is None and gate.maximum is None:
                    raise ConfigError(f"[[gate]] {gate.id}: metric tek yakalama grubu ve minimum/maximum ister")
            elif gate.minimum is not None or gate.maximum is not None:
                raise ConfigError(f"[[gate]] {gate.id}: minimum/maximum için metric gerekir")

    def missing_gates(self) -> list[str]:
        """Categories the operator has neither configured nor declared inapplicable."""
        return [c for c in GATE_CATEGORIES if c not in {g.category for g in self.gate}]

    def generated_globs(self) -> list[str]:
        return [*self.allowed_generated, *(w for c in self.verification + self.setup + self.profile
                                           for w in c.writes)]


def _command(section: str, data: object) -> Command:
    if isinstance(data, Command):
        return data
    try:
        command = Command(**data)
    except TypeError as exc:
        raise ConfigError(f"[[{section}]] geçersiz: {exc}") from exc
    if type(command.timeout_seconds) is not int or command.timeout_seconds < 1 \
            or type(command.always) is not bool or type(command.network) is not bool \
            or type(command.description) is not str or type(command.params) is not dict \
            or type(command.writes) is not list \
            or not all(isinstance(w, str) and is_safe_relative(w) for w in command.writes):
        raise ConfigError(f"[[{section}]] {command.id!r}: alan türleri geçersiz")
    return command


def _gate(data: object) -> Gate:
    if isinstance(data, Gate):
        return data
    try:
        gate = Gate(**data)
    except TypeError as exc:
        raise ConfigError(f"[[gate]] geçersiz: {exc}") from exc
    number = (int, float, type(None))
    if type(gate.required) is not bool or type(gate.expected_exit_code) is not int \
            or not all(isinstance(getattr(gate, n), str) for n in ("category", "not_applicable", "metric")) \
            or not isinstance(gate.checks, list) or not all(isinstance(c, str) for c in gate.checks) \
            or not all(isinstance(v, number) and not isinstance(v, bool) for v in (gate.minimum, gate.maximum)):
        raise ConfigError(f"[[gate]] {gate.id!r}: alan türleri geçersiz")
    return gate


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


def check_installer(command: Command, setup: bool, allow_unlocked: bool) -> None:
    name = os.path.basename(command.argv[0])
    rest = command.argv[1:]
    if name in ("python", "python3") and rest[:1] == ["-m"] and len(rest) > 1:
        name, rest = rest[1], rest[2:]
    verb = next((a for a in rest if not a.startswith("-")), "")
    if name not in _INSTALLERS or not (verb in _INSTALLERS[name] or name == "yarn" and not verb):
        return
    if not setup:
        raise PolicyError(f"{command.id}: bağımlılık kurulumu yalnızca [[setup]] bölümünde tanımlanabilir")
    locked = any(name == tool and need <= set(rest) for tool, need in _LOCKED)
    if command.network and not locked and not allow_unlocked:
        raise PolicyError(f"{command.id}: ağ açık kurulum kilit dosyasına bağlı olmalı (npm ci, yarn install "
                          "--immutable, pnpm install --frozen-lockfile …) ya da allow_unlocked_install=true")


PARAM_TYPES = ("path", "name", "int")


def check_params(command: Command) -> None:
    used = {n for a in command.argv for n in re.findall(r"\{([a-z_]+)\}", a)} if command.params else set()
    for name, kind in command.params.items():
        if not isinstance(kind, str) or not re.fullmatch(r"[a-z_]+", name) or \
                kind.removesuffix("?") not in PARAM_TYPES and not re.fullmatch(r"choice:[\w.:-]+(\|[\w.:-]+)*\??", kind):
            raise ConfigError(f"{command.id}: geçersiz parametre {name!r}: {kind!r}")
        if kind.endswith("?") and f"{{{name}}}" not in command.argv:
            raise ConfigError(f"{command.id}: isteğe bağlı {name!r} kendi başına bir argüman olmalı")
    if used != set(command.params):
        raise ConfigError(f"{command.id}: argv yer tutucuları ile params uyuşmuyor")
    if command.params and "{" in command.argv[0]:
        raise ConfigError(f"{command.id}: çalıştırılacak program parametre olamaz")


def within_envelope(pattern: str, envelope: list[str]) -> bool:
    """True if every path a task glob can match lies in the approved area. Unsure means False."""
    if not is_safe_relative(pattern):
        return False
    literal: list[str] = []
    for part in PurePosixPath(pattern).parts:
        if any(c in part for c in "*?["):
            break
        literal.append(part)
    whole = len(literal) == len(PurePosixPath(pattern).parts)
    for allowed in envelope:
        if allowed.strip("./") in ("", "**"):
            return True
        base = "/".join(literal)
        if literal and (whole and matches(base, allowed) or matches(f"{base}/\1any-name\1", allowed)):
            return True
    return pattern in envelope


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
    if not any(matches(path, pattern) for pattern in config.allowed_paths):
        return "onaylanan yetki zarfının (allowed_paths) dışında"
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


def billing_variables() -> list[str]:
    """Names of variables that would switch a CLI to paid API access. They are never passed on."""
    return sorted(k for k in os.environ if k in (
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY", "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"))


def command_env(config: Config) -> dict[str, str]:
    keep = {"PATH", "LANG", "TZ", "TERM", *config.env_passthrough}
    env = {k: v for k, v in os.environ.items() if k in keep or k.startswith("LC_")}
    env.update(HOME="/tmp", TMPDIR="/tmp", CI="1")
    if config.allowed_registries:
        first = config.allowed_registries[0]
        env.update(npm_config_registry=first, YARN_NPM_REGISTRY_SERVER=first, PIP_INDEX_URL=first)
    return env


def command_limits(config: Config) -> dict[str, int]:
    limits = {"RLIMIT_CORE": 0}
    if config.command_memory_mb:
        limits["RLIMIT_DATA"] = config.command_memory_mb << 20
    if config.command_file_mb:
        limits["RLIMIT_FSIZE"] = config.command_file_mb << 20
    return limits
