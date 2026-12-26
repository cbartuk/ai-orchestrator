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
    "CREDENTIALS": "gerçek kimlik bilgisi, gizli anahtar veya hesap",
}
# Of these the operator may hand over the ones that the envelope itself enforces: a command, host or file
# that is not approved stays impossible, whatever the architect decides.
DELEGABLE = ("NEW_DEPENDENCY", "NETWORK", "PERMISSION")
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
class Service:
    """One TCP service on this machine that approved commands may reach from inside the sandbox."""
    id: str
    address: str                                           # 127.0.0.1:PORT
    postgres_database: str = ""                            # the only database that may be opened there
    backup: list[str] = field(default_factory=list)        # run by the controller before every use; output = the backup

    @property
    def host(self) -> str:
        return self.address.rpartition(":")[0]

    @property
    def port(self) -> int:
        return int(self.address.rpartition(":")[2])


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
    services: list[str] = field(default_factory=list)      # [[service]] ids reachable on the sandbox's loopback
    hosts: list[str] = field(default_factory=list)         # host names reachable through the filtering proxy
    caches: list[str] = field(default_factory=list)        # persistent private directories at /run/cache/NAME
    env: dict[str, str] = field(default_factory=dict)
    on_change: list[str] = field(default_factory=list)     # [[setup]]: run again when one of these files changed
    device: str = ""                                       # [[verification]]: built-in device check, not a program
    committed: list[str] = field(default_factory=list)     # [[profile]]: refused while these paths differ from HEAD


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
    # --- delegated authority and controlled capabilities (added by an approved envelope version) ---
    product_authority: str = "operator"                    # operator | delegated
    delegated_requires: list[str] = field(default_factory=list)
    max_autonomy_rounds: int = 12
    service: list[Service] = field(default_factory=list)
    host_generated: list[str] = field(default_factory=list)   # ignored files written by the operator's dev servers
    web_domains: list[str] = field(default_factory=list)      # official documentation the developer may fetch
    codex_web_search: str = "disabled"
    claude_web_search: bool = False
    reference_skills: list[str] = field(default_factory=list)  # skill directories, readable as plain instructions
    asset_hosts: list[str] = field(default_factory=list)      # sites with free assets, see _asset.py
    asset_paths: list[str] = field(default_factory=list)      # where downloaded assets may be stored
    image_paths: list[str] = field(default_factory=list)      # where images generated by Codex may be stored, see images.py
    android_serial: str = ""                               # an emulator; physical devices are not supported
    android_package: str = ""
    android_activity: str = ".MainActivity"
    android_sdk: str = ""
    android_reverse_ports: list[int] = field(default_factory=list)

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
        data["service"] = [_service(x) for x in data.get("service", [])]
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
                    "allowed_paths", "allowed_generated", "allowed_registries", "agent_readonly_paths",
                    "host_generated", "web_domains", "reference_skills", "asset_hosts", "asset_paths", "image_paths"):
            if not all(isinstance(v, str) and v for v in getattr(self, key)):
                raise ConfigError(f"{key} boş olmayan metinlerden oluşmalı")
        for name, choices in (("agent_isolation", ("strict", "none")), ("on_overage", ("stop", "wait")),
                              ("autonomous_risk", RISKS), ("product_authority", ("operator", "delegated")),
                              ("codex_web_search", ("disabled", "cached", "live"))):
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
        if len(names) != len(set(names)) or any(
                n.startswith(("git-", "device-", "asset-", "image-")) for n in names):
            raise ConfigError("Komut kimlikleri benzersiz olmalı ve 'git-', 'device-', 'asset-' veya 'image-' ile "
                              "başlamamalı")
        for command in self.verification + self.setup + self.profile:
            check_command(command)
            check_installer(command, command in self.setup, self.allow_unlocked_install, self.allow_dependency_changes)
            if command.params and command not in self.profile:
                raise ConfigError(f"{command.id}: params yalnızca [[profile]] komutlarında kullanılabilir")
            check_params(command)
            self._check_reach(command)
        self._check_gates(set(ids))
        self._check_capabilities()
        if any(c.network for c in self.verification + self.profile):
            raise ConfigError("network=true yalnızca [[setup]] komutlarında kullanılabilir")

    def _check_reach(self, command: Command) -> None:
        if unknown := set(command.services) - {s.id for s in self.service}:
            raise ConfigError(f"{command.id}: tanımsız [[service]] kimlikleri {sorted(unknown)}")
        if bad := [h for h in command.hosts if not is_host(h)]:
            raise ConfigError(f"{command.id}: geçersiz alan adları {bad}")
        if command.network and (command.services or command.hosts):
            raise ConfigError(f"{command.id}: network=true ile services/hosts birlikte kullanılamaz")
        if bad := [c for c in command.caches if not ID_RE.fullmatch(c)]:
            raise ConfigError(f"{command.id}: geçersiz önbellek adları {bad}")
        if command.on_change and command not in self.setup:
            raise ConfigError(f"{command.id}: on_change yalnızca [[setup]] komutlarında kullanılabilir")
        if command.committed and command not in self.profile:
            raise ConfigError(f"{command.id}: committed yalnızca [[profile]] komutlarında kullanılabilir")
        if command.device and (command.device not in DEVICE_CHECKS or command not in self.verification
                               or not self.android_serial):
            raise ConfigError(f"{command.id}: device yalnızca [[verification]] içinde, android_serial ile ve şu "
                              f"değerlerle kullanılabilir: {', '.join(DEVICE_CHECKS)}")

    def _check_capabilities(self) -> None:
        for service in self.service:
            check_service(service)
        if len({s.id for s in self.service}) != len(self.service):
            raise ConfigError("[[service]] kimlikleri benzersiz olmalı")
        if bad := set(self.delegated_requires) - set(DELEGABLE):
            raise ConfigError(f"delegated_requires yalnızca şunları içerebilir: {', '.join(DELEGABLE)}; {sorted(bad)} "
                              "her zaman insan kararıdır")
        if bad := [d for d in self.web_domains if not is_host(d) or "*" in d]:
            raise ConfigError(f"web_domains: geçersiz alan adları {bad}")
        if bad := [d for d in self.asset_hosts if not is_host(d)]:
            raise ConfigError(f"asset_hosts: geçersiz alan adları {bad}")
        if bool(self.asset_hosts) != bool(self.asset_paths) or not all(is_safe_relative(p) for p in self.asset_paths):
            raise ConfigError("asset_hosts ve asset_paths birlikte tanımlanmalı; yollar worktree içinde göreli olmalı")
        if not all(is_safe_relative(p) for p in self.image_paths):
            raise ConfigError("image_paths worktree içinde göreli yollar olmalı")
        if self.android_serial:
            if not re.fullmatch(r"emulator-\d{4,5}", self.android_serial):
                raise ConfigError("android_serial yalnızca bir emülatör olabilir (emulator-5554 gibi)")
            if not re.fullmatch(r"[A-Za-z]\w*(\.\w+)+", self.android_package) or \
                    not re.fullmatch(r"\.?\w+(\.\w+)*", self.android_activity):
                raise ConfigError("android_package ve android_activity geçerli adlar olmalı")
            if not all(type(p) is int and 1024 <= p < 65536 for p in self.android_reverse_ports):
                raise ConfigError("android_reverse_ports 1024-65535 arasında portlar olmalı")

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

    def agent_visible(self) -> list[str]:
        """Directories outside the worktree that both models may read."""
        return [*self.agent_readonly_paths, *self.reference_skills]

    def generated_globs(self) -> list[str]:
        return [*self.allowed_generated, *self.host_generated, *(w for c in self.verification + self.setup + self.profile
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
            or type(command.committed) is not list \
            or not all(isinstance(w, str) and is_safe_relative(w) for w in command.writes + command.committed) \
            or not all(type(v) is list and all(isinstance(i, str) for i in v) for v in (
                command.services, command.hosts, command.caches, command.on_change)) \
            or type(command.device) is not str or type(command.env) is not dict or not all(
                re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", k) and isinstance(v, str) for k, v in command.env.items()):
        raise ConfigError(f"[[{section}]] {command.id!r}: alan türleri geçersiz")
    return command


# Ports that would hand over the machine or a phone instead of one service.
_CONTROL_PORTS = {22, 2375, 2376, 5037, 5554, 5555}
DEVICE_CHECKS = ("android-smoke",)


def is_host(name: str) -> bool:
    return re.fullmatch(r"(\*\.)?([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]", name) is not None \
        and not name.endswith((".local", ".localhost", ".internal", ".lan"))


def _service(data: object) -> Service:
    if isinstance(data, Service):
        return data
    try:
        return Service(**data)
    except TypeError as exc:
        raise ConfigError(f"[[service]] geçersiz: {exc}") from exc


def check_service(service: Service) -> None:
    if not all(isinstance(v, str) for v in (service.id, service.address, service.postgres_database)) \
            or not ID_RE.fullmatch(service.id) or not re.fullmatch(r"127\.0\.0\.1:\d{4,5}", service.address) \
            or not 1024 <= service.port < 65536 or service.port in _CONTROL_PORTS:
        raise ConfigError(f"[[service]] {service.id!r}: address 127.0.0.1:PORT olmalı; adb, SSH ve Docker portları "
                          "verilemez")
    if not isinstance(service.backup, list) or not all(isinstance(a, str) and a for a in service.backup):
        raise ConfigError(f"[[service]] {service.id!r}: backup boş olmayan metinlerden oluşan bir argv dizisi olmalı")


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


def check_installer(command: Command, setup: bool, allow_unlocked: bool, may_change: bool = False) -> None:
    name = os.path.basename(command.argv[0])
    rest = command.argv[1:]
    if name in ("python", "python3") and rest[:1] == ["-m"] and len(rest) > 1:
        name, rest = rest[1], rest[2:]
    verb = next((a for a in rest if not a.startswith("-")), "")
    if name not in _INSTALLERS or not (verb in _INSTALLERS[name] or name == "yarn" and not verb):
        return
    if may_change and command.hosts:
        return  # approved dependency changes: only the listed registries are reachable
    if not setup:
        raise PolicyError(f"{command.id}: bağımlılık kurulumu yalnızca [[setup]] bölümünde tanımlanabilir (ya da "
                          "allow_dependency_changes=true ve hosts ile)")
    locked = any(name == tool and need <= set(rest) for tool, need in _LOCKED)
    if (command.network or command.hosts) and not locked and not allow_unlocked:
        raise PolicyError(f"{command.id}: ağ açık kurulum kilit dosyasına bağlı olmalı (npm ci, yarn install "
                          "--immutable, pnpm install --frozen-lockfile …) ya da allow_unlocked_install=true")


PARAM_TYPES = ("path", "name", "slug", "int", "decimal", "package", "url", "track")


def check_params(command: Command) -> None:
    used = {n for a in command.argv for n in re.findall(r"\{([a-z_]+)\}", a)} if command.params else set()
    for name, kind in command.params.items():
        if not isinstance(kind, str) or not re.fullmatch(r"[a-z_]+", name) or \
                kind.removesuffix("?") not in PARAM_TYPES and not re.fullmatch(r"choice:[\w.:@/-]+(\|[\w.:@/-]+)*\??", kind):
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


def brokered(path: str, config: Config) -> bool:
    """A protected file that an approved command profile names literally as its output. The worker itself cannot
    write it (it is mounted read-only for its process), so a change can only come from that command."""
    return config.agent_isolation == "strict" and any(path == w for c in config.profile for w in c.writes)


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
    if any(matches(path, p) for p in [*config.protected_paths, *extra_protected]) and not brokered(path, config):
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
    env.update(HOME="/tmp", TMPDIR="/tmp", CI="1", EXPO_NO_TELEMETRY="1")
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
