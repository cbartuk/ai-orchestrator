"""Error classification, reset-time parsing and the wait schedule.

Only provider *error channels* are passed in here, never model prose or tool output: a task
about rate limits must not be able to put the controller to sleep.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from .policy import Config
from .state import ProviderState, iso, parse_iso

QUOTA, AUTH, BILLING, TRANSIENT, PERMISSION, CONFIG, PROTOCOL, TIMEOUT, TURN_LIMIT, UNKNOWN = (
    "QUOTA", "AUTH", "BILLING", "TRANSIENT", "PERMISSION", "CONFIG", "PROTOCOL", "TIMEOUT",
    "TURN_LIMIT", "UNKNOWN")

RESET_MARGIN = 60
MAX_RESET = timedelta(days=32)

# Order matters. Spend limits and credits share words with quota but never renew by themselves
# in a way we may wait for, and server throttling explicitly says it is not the usage limit.
_COMMON = [
    (TRANSIENT, r"not your usage limit|temporarily limiting requests"),
    (BILLING, r"(monthly|channel's|org's)[^.\n]{0,20} (spend|usage) limit|spend(ing)? (limit|cap)"
              r"|credit balance|out of (usage )?credits|credits depleted|usage credits (ran out|required)"
              r"|check your plan and billing|insufficient_quota|billing_error|payment required"),
]
_QUOTA = {
    "codex": r"hit your usage limit|\busage_limit_reached\b",
    "claude": r"hit your (?:[\w.-]+ ){0,3}limit|Claude (?:AI )?usage limit reached"
              r"|(?:5-hour|weekly|session|opus|sonnet) limit reached",
}
_REST = [
    (AUTH, r"this session was started with|not logged in|please run /login|codex login|\b401\b|unauthorized|invalid api key"
           r"|oauth token|login expired|refresh token|authentication[_ ](error|failed)|invalid authentication"),
    (PERMISSION, r"\b403\b|permission[_ ]error|forbidden|access denied"),
    (CONFIG, r"unknown option|unexpected argument|invalid value|invalid[_ ]json[_ ]schema"
             r"|model[^\n]{0,60}(not found|not supported|does not exist|not available)|not_found_error"
             r"|error loading config"),
    (TRANSIENT, r"\b(429|500|502|503|504|529)\b|overloaded|too many requests|timed out|timeout"
                r"|connection|network|stream disconnected|at capacity|high (load|demand)"
                r"|temporarily unavailable|econn|enotfound|no response from api"),
]


@dataclass
class ErrorInfo:
    kind: str
    message: str
    reset_at: datetime | None = None


def classify(provider: str, text: str, now: datetime, *, structured_quota: bool = False,
             reset_epoch: float | None = None, local_tz: tzinfo | None = None) -> ErrorInfo:
    text = text.replace("\u2019", "'").strip()
    brief = text[:600] or "Ayrıntısız hata"
    for kind, pattern in _COMMON:
        # Codex's usage-limit text may mention credits as an alternative to waiting.
        if re.search(pattern, text, re.I) and not (
                kind == BILLING and provider == "codex" and re.search(_QUOTA["codex"], text, re.I)):
            return ErrorInfo(kind, brief)
    if structured_quota or re.search(_QUOTA[provider], text, re.I):
        reset = sane_reset(_from_epoch(reset_epoch), now) or \
            sane_reset(parse_reset(text, now, local_tz), now)
        return ErrorInfo(QUOTA, brief, reset)
    for kind, pattern in _REST:
        if re.search(pattern, text, re.I):
            return ErrorInfo(kind, brief)
    return ErrorInfo(UNKNOWN, brief)


def _from_epoch(value: object) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def sane_reset(reset: datetime | None, now: datetime) -> datetime | None:
    return reset if reset and now < reset <= now + MAX_RESET else None


_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_DAYS = "mon tue wed thu fri sat sun".split()
_TIME = r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap]m)?"
_WHEN = re.compile(
    r"(?:resets?(?:\s+at)?|try again at)\s+"
    r"(?:(?P<mon>[a-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(?P<year>\d{4}))?(?:,|\s+at)?\s+"
    r"|(?P<dow>mon|tue|wed|thu|fri|sat|sun)[a-z]*(?:,|\s+at)?\s+)?"
    + _TIME + r"(?:\s*\((?P<tz>[A-Za-z0-9_+/-]+)\))?", re.I)
_IN = re.compile(r"(?:try again|resets?) in\s+((?:\d+\s*[a-z]+[\s,]*(?:and\s+)?)+)", re.I)


def parse_reset(text: str, now: datetime, local_tz: tzinfo | None = None) -> datetime | None:
    """Reset time stated by the CLI, or None when absent or ambiguous."""
    if match := re.search(r"limit reached\|(\d{10,13})", text):
        return _from_epoch(int(match[1]))
    if match := _IN.search(text):
        total = 0
        for number, unit in re.findall(r"(\d+)\s*([a-z]+)", match[1], re.I):
            scale = {"d": 86400, "h": 3600, "m": 60, "s": 1}.get(unit[0].lower())
            if scale is None or unit.lower().startswith("mo"):
                return None
            total += int(number) * scale
        return now + timedelta(seconds=total) if total else None
    match = _WHEN.search(text)
    if not match:
        return None
    if not match["ap"] and not match["m"]:
        return None
    zone = local_tz or now.astimezone().tzinfo
    if match["tz"]:
        try:
            zone = ZoneInfo(match["tz"])
        except (KeyError, ValueError, OSError):
            return None
    hour, minute = int(match["h"]), int(match["m"] or 0)
    if match["ap"]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if match["ap"].lower() == "pm" else 0)
    local = now.astimezone(zone)
    try:
        when = local.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
        if match["mon"]:
            when = when.replace(day=1).replace(
                year=int(match["year"] or local.year),
                month=_MONTHS.index(match["mon"].lower()) + 1, day=int(match["day"]))
            if not match["year"] and when < local - timedelta(days=180):
                when = when.replace(year=when.year + 1)
        elif match["dow"]:
            when += timedelta(days=(_DAYS.index(match["dow"].lower()) - local.weekday()) % 7)
            if when <= local:
                when += timedelta(days=7)
        elif when <= local:
            if local - when <= timedelta(minutes=15):
                return None  # it has just passed; do not wait a whole day for it
            when += timedelta(days=1)
    except ValueError:
        return None
    return when.astimezone(timezone.utc)


def schedule_wait(provider: ProviderState, error: ErrorInfo, op: str, now: datetime,
                  config: Config, rng: random.Random) -> datetime:
    """Record the wait and return the one moment at which the next probe is allowed."""
    if not provider.waiting or provider.kind != error.kind:
        provider.consecutive = 0
    provider.consecutive += 1
    if error.kind == QUOTA:
        provider.quota_hits += 1
    if error.kind == QUOTA and error.reset_at:
        delay = (error.reset_at - now).total_seconds() + RESET_MARGIN + rng.uniform(0, 60)
    else:
        first, cap = ((config.quota_fallback_probe_initial_seconds,
                       config.quota_fallback_probe_max_seconds) if error.kind == QUOTA else (60, 1800))
        delay = min(cap, first * 2 ** min(provider.consecutive - 1, 20))
        delay = min(cap, delay * rng.uniform(1.0, 1.2))
    retry = now + timedelta(seconds=delay)
    provider.waiting, provider.observed = True, False
    provider.kind, provider.pending_op, provider.message = error.kind, op, error.message
    provider.reset_at = iso(error.reset_at) if error.reset_at else None
    provider.next_retry_at = iso(retry)
    return retry


def adopt_wait(provider: ProviderState, shared: dict) -> None:
    """Another run on the same account already met this limit: wait with it instead of asking again."""
    provider.waiting, provider.observed = True, True
    provider.kind, provider.message = shared["kind"], shared["message"]
    provider.reset_at, provider.next_retry_at = shared["reset_at"], shared["next_retry_at"]
    provider.consecutive = shared["consecutive"]


def available(provider: ProviderState, now: datetime) -> bool:
    return not provider.waiting or now >= parse_iso(provider.next_retry_at)


def clear_wait(provider: ProviderState) -> None:
    provider.waiting = False
    provider.kind = provider.pending_op = provider.reset_at = provider.next_retry_at = None
    provider.message = ""
    provider.consecutive, provider.observed = 0, False
