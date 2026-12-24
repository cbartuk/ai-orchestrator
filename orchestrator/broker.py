"""Command broker: turns the worker's structured requests into approved argv arrays.

The worker names a profile from the approved envelope and fills in typed parameters. It never supplies a
program, an option or a shell string: every parameter becomes (part of) exactly one argument.
"""
from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from . import android
from .errors import PolicyError
from .gateway import ASSET, host_allowed
from .policy import Command, Config, is_safe_relative, path_violation

_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:@/ -]{0,199}")
# Read-only inspection. Git runs in the same sandbox as every other command.
GIT = {
    "git-status": (["git", "status", "--short"], {}),
    "git-diff": (["git", "diff", "--no-ext-diff", "--no-textconv", "HEAD", "--", "{path}"], {"path": "path?"}),
    "git-log": (["git", "log", "--oneline", "-n", "{count}", "--", "{path}"], {"count": "int", "path": "path?"}),
    "git-show": (["git", "show", "--no-ext-diff", "--no-textconv", "{commit}", "--"], {"commit": "commit"}),
}


def catalogue(config: Config) -> dict[str, Command]:
    commands = {c.id: c for c in config.verification + config.profile}
    commands.update({n: Command(n, argv, 60, params=params, description="salt okunur Git bilgisi")
                     for n, (argv, params) in GIT.items()})
    commands.update(android.profiles(config))
    if config.asset_hosts:
        commands["asset-download"] = Command(
            "asset-download", ["/usr/bin/python3", "-I", "-S", ASSET, "{url}", "{source}", "{licence}", "{out}"], 300,
            params={"url": "url", "source": "url", "licence": "choice:CC0-1.0|CC-BY-4.0|OFL-1.1", "out": "path"},
            description="Download one free asset from an approved site. source = the asset's page, which must state the "
                        "licence; out = target file, or target directory for a ZIP. Stores <out>.license.json",
            hosts=config.asset_hosts, writes=config.asset_paths)
    return commands


def describe(config: Config) -> list[dict]:
    return [{"profile": c.id, "runs": c.argv, "params": c.params, **({"about": c.description} if c.description else {})}
            for c in catalogue(config).values()]


def _value(name: str, kind: str, value: str, root: Path, cwd: Path, config: Config, hosts: list[str] = ()) -> str:
    if "\0" in value or "\n" in value or value.startswith("-") and kind not in ("decimal", "track"):
        raise PolicyError(f"{name}: geçersiz değer {value!r}")
    if kind == "int":
        if not re.fullmatch(r"\d{1,6}", value):
            raise PolicyError(f"{name}: tam sayı bekleniyordu, {value!r} verildi")
    elif kind == "decimal":
        if not re.fullmatch(r"-?\d{1,4}(\.\d{1,8})?", value):
            raise PolicyError(f"{name}: ondalık sayı bekleniyordu, {value!r} verildi")
    elif kind == "track":
        point = r"-?\d{1,3}(\.\d{1,8})?,-?\d{1,3}(\.\d{1,8})?"
        if not re.fullmatch(f"{point}(;{point}){{0,99}}", value):
            raise PolicyError(f"{name}: 'enlem,boylam;enlem,boylam;...' bekleniyordu")
    elif kind == "package":
        if not re.fullmatch(r"(@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*(@[~^]?[0-9A-Za-z][0-9A-Za-z.+-]*)?", value):
            raise PolicyError(f"{name}: kayıt defterindeki bir paket adı bekleniyordu (ad veya ad@sürüm), {value!r} verildi")
    elif kind == "url":
        found = re.fullmatch(r"https://([a-z0-9.-]+)/[!-~]*", value)
        if not found or not host_allowed(found[1], hosts):
            raise PolicyError(f"{name}: yalnızca şu sitelerdeki https adresleri: {', '.join(hosts)}")
    elif kind == "commit":
        if not re.fullmatch(r"[0-9a-f]{7,40}|HEAD(~\d{1,3})?", value):
            raise PolicyError(f"{name}: commit kimliği bekleniyordu, {value!r} verildi")
    elif kind == "name":
        if not _NAME.fullmatch(value):
            raise PolicyError(f"{name}: izin verilmeyen karakterler: {value!r}")
    elif kind.startswith("choice:"):
        if value not in kind.removeprefix("choice:").split("|"):
            raise PolicyError(f"{name}: {value!r} izinli seçeneklerden biri değil ({kind})")
    elif kind == "path":
        if not is_safe_relative(value) or not (cwd / value).resolve().is_relative_to(root.resolve()):
            raise PolicyError(f"{name}: worktree dışına çıkan yol: {value!r}")
        relative = (cwd / value).resolve().relative_to(root.resolve())
        reason = path_violation(str(relative), ["**"], config) if str(relative) != "." else None
        if reason == "gizli bilgi dosyası" or ".git" in relative.parts:
            raise PolicyError(f"{name}: {value!r}: {reason or 'Git verisi'}")
    else:
        raise PolicyError(f"{name}: bilinmeyen parametre türü {kind!r}")
    return value


def resolve(request: dict, config: Config, root: Path) -> Command:
    """The exact command to run, or PolicyError with a reason the worker can act on."""
    commands = catalogue(config)
    profile = commands.get(request["profile"])
    if profile is None:
        raise PolicyError(f"onaylı olmayan komut profili {request['profile']!r}; izinliler: {sorted(commands)}")
    given = {p["name"]: p["value"] for p in request["params"]}
    if len(given) != len(request["params"]) or set(given) - set(profile.params):
        raise PolicyError(f"{profile.id}: beklenen parametreler {profile.params}")
    values: dict[str, str] = {}
    for name, kind in profile.params.items():
        if given.get(name):
            values[name] = _value(name, kind.removesuffix("?"), given[name], root, root / profile.cwd, config,
                                  profile.hosts)
        elif not kind.endswith("?"):
            raise PolicyError(f"{profile.id}: {name!r} parametresi zorunlu")
    argv = []
    for part in profile.argv:
        names = [n for n in re.findall(r"\{([a-z_]+)\}", part) if n in profile.params]
        if all(n in values for n in names):  # an omitted optional parameter drops its argument
            # One pass, so a value that looks like a placeholder is never expanded again.
            argv.append(re.sub(r"\{([a-z_]+)\}", lambda m: values.get(m[1], m[0]), part) if names else part)
    return replace(profile, argv=argv, params={})
