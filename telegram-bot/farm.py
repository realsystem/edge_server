"""/farm: what the Field Station cell last saw (Autonomy M10). Read only, standard library only.

The cell (autonomy-core, ``autonomy station run``) writes a small ``status.json`` next to its event
log and can also serve it read-only (``GET /status.json``, the Home Assistant add-on does). This
module reads that file or URL and formats it for Telegram. It never opens the event log, never
talks to Home Assistant and has no way to change anything: if the file is missing, old or broken
it says so instead of guessing.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

STALE_AFTER_S = 120.0  # the cell writes at least every heartbeat (30 s by default)
HYSTERESIS_PERCENT = (
    5.0  # a threshold alert ends only when the value is this far back (of the limit)
)


def ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{seconds // 60} min"
    if seconds < 172800:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} d"


def _num(state: str) -> str:
    try:
        v = float(state)
    except ValueError:
        return state
    return f"{v:.0f}" if v == int(v) and abs(v) >= 100 else f"{v:g}"


MAX_STATUS_BYTES = 1_000_000
FETCH_TIMEOUT_S = 3.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002
        return None  # the station never redirects; following one could reach somewhere else


def is_url(source: Path | str) -> bool:
    return isinstance(source, str) and source.lower().startswith(("http://", "https://"))


def _fetch(url: str) -> str:
    """GET the cell's status document. http and https only, no redirects, small, short timeout."""
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(url, timeout=FETCH_TIMEOUT_S) as r:
        raw: bytes = r.read(MAX_STATUS_BYTES + 1)
    if len(raw) > MAX_STATUS_BYTES:
        raise ValueError("status document too large")
    return raw.decode("utf-8")


def load(source: Path | str) -> dict[str, Any] | None:
    """Read the status document from a file, or from an http(s) URL. None when unreadable."""
    try:
        if isinstance(source, str):
            if not is_url(source):
                return None  # only a URL may be a string: never open an arbitrary scheme
            text = _fetch(source)
        else:
            text = source.read_text(encoding="utf-8")
        doc = json.loads(text)
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return doc if isinstance(doc, dict) and isinstance(doc.get("entities"), dict) else None


def farm_text(
    path: Path | str, now: Callable[[], float] = time.time, stale_after: float = STALE_AFTER_S
) -> str:
    doc = load(path)
    if doc is None:
        return (
            "The Field Station cell has not reported: no readable status file or endpoint. "
            "Is the cell running? (autonomy station run)"
        )
    t = now()
    age = t - float(doc.get("updated_at", 0) or 0)
    entities: dict[str, dict[str, Any]] = doc["entities"]
    if age > stale_after:
        head = f"Field Station: NOT REPORTING (last word {ago(age)} ago). Last known values:"
    elif doc.get("connected"):
        head = f"Field Station: connected to Home Assistant, {len(entities)} entities, up {ago(doc.get('uptime_s', 0))}."
    else:
        head = "Field Station: running, but Home Assistant is unreachable. Last known values:"
    if not entities:
        return head + "\nNo allowlisted entity has been seen yet."
    lines = [head]
    for entity_id in sorted(entities):
        e = entities[entity_id]
        name = str(e.get("name") or entity_id)
        unit = str(e.get("unit") or "")
        value = _num(str(e.get("state", "?")))
        seen = ago(t - float(e.get("observed_at", t) or t))
        lines.append(f"{name}: {value}{(' ' + unit) if unit else ''}  ({seen} ago)")
    return "\n".join(lines)


def station_line(doc: dict[str, Any], now: float, stale_after: float = STALE_AFTER_S) -> str:
    """One /status line about the cell: reporting or not, and how many readings it has."""
    age = now - float(doc.get("updated_at", 0) or 0)
    count = len(doc.get("entities") or {})
    if age > stale_after:
        return f"Station: not reporting for {ago(age)}"
    if not doc.get("connected"):
        return f"Station: running, cannot reach Home Assistant   Readings: {count}"
    return f"Station: connected   Readings: {count}"


# -- alerts ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    entity: str
    op: str  # "<" or ">"
    limit: float

    @property
    def text(self) -> str:
        return f"{self.entity}{self.op}{self.limit:g}"


_RULE = re.compile(r"^\s*([a-z0-9_]+\.[a-z0-9_]+)\s*([<>])\s*(-?[0-9]+(?:\.[0-9]+)?)\s*$")


def parse_rules(spec: str) -> tuple[list[Rule], list[str]]:
    """``sensor.wh51_ch1_soil_moisture<20, sensor.ws90_temperature>40`` -> rules and the entries
    that could not be read (reported once in the log; they never stop the bot)."""
    rules: list[Rule] = []
    bad: list[str] = []
    for part in re.split(r"[,;\n]", spec):
        if not part.strip():
            continue
        m = _RULE.match(part)
        if m is None:
            bad.append(part.strip())
        else:
            rules.append(Rule(m.group(1), m.group(2), float(m.group(3))))
    return rules, bad


def station_problem(
    doc: dict[str, Any] | None, now: float, stale_after: float = STALE_AFTER_S
) -> str | None:
    """Why the Field Station cell is not doing its job, or None."""
    if doc is None:
        return "Field Station: no readable status file. Is the cell running?"
    age = now - float(doc.get("updated_at", 0) or 0)
    if age > stale_after:
        return f"Field Station: not reporting for {ago(age)}. Is the cell running?"
    if not doc.get("connected"):
        return (
            "Field Station: running, but it cannot reach Home Assistant. Readings are not updating."
        )
    return None


def label(doc: dict[str, Any], entity: str) -> str:
    return str((doc["entities"].get(entity) or {}).get("name") or entity)


def rule_state(rule: Rule, doc: dict[str, Any]) -> tuple[str, str]:
    """("bad", why) / ("ok", "") / ("band", "") for one rule: band is the hysteresis zone, where
    an alert that is on stays on and one that is off stays off."""
    e = doc["entities"].get(rule.entity)
    if e is None:
        return (
            "bad",
            f"{rule.entity}: no reading (not on the allowlist, or Home Assistant does not have it)",
        )
    name = label(doc, rule.entity)
    unit = str(e.get("unit") or "")
    try:
        value = float(e["state"])
    except (KeyError, TypeError, ValueError):
        return "bad", f"{name}: no usable reading ({e.get('state', '?')})"
    shown = f"{_num(str(e['state']))}{(' ' + unit) if unit else ''}"
    margin = abs(rule.limit) * HYSTERESIS_PERCENT / 100.0
    if rule.op == "<":
        if value < rule.limit:
            return "bad", f"{name} is low: {shown} (alert below {rule.limit:g})."
        return ("ok", "") if value >= rule.limit + margin else ("band", "")
    if value > rule.limit:
        return "bad", f"{name} is high: {shown} (alert above {rule.limit:g})."
    return ("ok", "") if value <= rule.limit - margin else ("band", "")
