"""Versions of the approved envelope.

Version 1 is the bundle the operator approved at the start (approved-plan.json); it is never rewritten. Every
later version is a separate file with the complete configuration and the hash of its predecessor. It takes
effect only through a new human approval of exactly that hash, for the same run, branch and conversations.
"""
from __future__ import annotations

from .errors import ApprovalError
from .plan import envelope_lines
from .policy import Config
from .state import RunState, RunStore, canonical_hash


def approved(store: RunStore, state: RunState) -> tuple[str, Config, set[str]]:
    """(hash in force, its configuration, every hash approved so far). Raises if a file was changed."""
    if not state.approved_plan_hash:
        raise ApprovalError("Plan henüz bir insan tarafından onaylanmadı.")
    bundle = store.read_json(store.plan_file)
    if canonical_hash(bundle) != state.approved_plan_hash:
        raise ApprovalError("Onaylanan plan değişmiş; yeni bir plan ve onay gerekir.")
    digest, config, hashes = state.approved_plan_hash, bundle["config"], {state.approved_plan_hash}
    for number, entry in enumerate(state.envelopes, 2):
        record = store.read_json(store.envelope_file(number))
        if canonical_hash(record) != entry["hash"] or \
                (record["version"], record["parent"], record["run_id"]) != (number, digest, state.run_id):
            raise ApprovalError(f"Onaylanan yetki zarfı (sürüm {number}) değişmiş; çalışma durduruldu.")
        digest, config = entry["hash"], record["config"]
        hashes.add(digest)
    return digest, Config.from_dict(config), hashes


def proposal(state: RunState, parent: str, config: Config, reason: str) -> dict:
    return {"run_id": state.run_id, "version": len(state.envelopes) + 2, "parent": parent, "reason": reason,
            "config": config.to_dict()}


def _short(value: object) -> str:
    if isinstance(value, dict):
        return ", ".join(f"{k}={_short(v)}" for k, v in value.items() if v not in ("", [], {}, False, None)) or "-"
    if isinstance(value, list):
        return "[" + ", ".join(map(_short, value)) + "]"
    return repr(value) if isinstance(value, str) and (" " in value or not value) else str(value)


def differences(old: dict, new: dict) -> list[str]:
    """Every changed setting; nothing is summarised away, because this is what the operator approves."""
    out = []
    for key in new:
        before, after = old.get(key), new[key]
        if before == after:
            continue
        if isinstance(after, list) and all(isinstance(i, dict) and "id" in i for i in [*after, *(before or [])]):
            was, now = {i["id"]: i for i in before or []}, {i["id"]: i for i in after}
            out += [f"- [[{key}]] {i}: {_short(was[i])}" for i in was if i not in now]
            out += [f"+ [[{key}]] {i}: {_short(now[i])}" for i in now if i not in was]
            for item in (i for i in now if i in was and was[i] != now[i]):
                out += [f"~ [[{key}]] {item}.{f}: {_short(was[item].get(f))} → {_short(v)}"
                        for f, v in now[item].items() if was[item].get(f) != v]
        elif isinstance(after, list):
            out += [f"- {key}: {_short(i)}" for i in before or [] if i not in after]
            out += [f"+ {key}: {_short(i)}" for i in after if i not in (before or [])]
        else:
            out.append(f"~ {key}: {_short(before)} → {_short(after)}")
    return out


def preview(bundle: dict, record: dict, old: Config) -> str:
    lines = [f"YETKİ ZARFI DEĞİŞİKLİĞİ — {record['run_id']}, sürüm {record['version']}",
             f"Önceki sürümün hash değeri: {record['parent']}", f"Gerekçe: {record['reason']}",
             "Aynı kalanlar: çalışma, dal, worktree, commitler, model oturumları, görev geçmişi ve kota kayıtları.",
             "", "DEĞİŞEN AYARLAR (- kaldırılan, + eklenen, ~ değişen):"]
    lines += [f"  {line}" for line in differences(old.to_dict(), record["config"])]
    return "\n".join([*lines, "", *envelope_lines({**bundle, "config": record["config"]})])
