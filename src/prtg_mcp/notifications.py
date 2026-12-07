"""Notification triggers: parsing and coverage rules (pure; no PRTG calls).

``table.json?content=triggers&columns=content,objid&id=<object>`` returns every
trigger that applies to the object — its own and those inherited from parents.
Each row's ``content`` is a JSON object (sometimes JSON-encoded as a string)
with keys such as::

    type          state | threshold | speed | volume | change
    typename      "State Trigger"
    nodest        state that fires a state trigger: Down, Warning, Unusual, Down (Partial)
    latency       seconds the state must persist before the ON notification
    onnotificationid / offnotificationid / escnotificationid
                  "<template id>|<template name>", "-1|None" when unset
    esclatency    seconds before escalation;  repeatival  escalation repeat (min)
    objectlink    HTML link to the object the trigger is defined on
                  (``id="0"`` = Root); ≠ queried id → inherited
    channel, condition, threshold, unit, period   (threshold/speed/volume)

Seen on PRTG 26.4: ``content`` is already a JSON object while ``content_raw`` is
an empty string, and the row's ``objid`` is NOT the defining object — only
``objectlink`` says where the trigger lives.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any, Final

DOWN_STATES: Final = ("down", "down (partial)")
# The defining object's id: the link's own id="N" attribute (not thisid=), else ?id=N.
_LINK_ID_RE: Final = re.compile(r'\sid="(-?\d+)"|[?&]id=(-?\d+)')


def _int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def parse_notification_ref(value: Any) -> dict[str, Any] | None:
    """``"301|Email admins"`` → ``{"id": 301, "name": "Email admins"}``; unset → None.

    PRTG 26.x appends the action kind: ``"1234|Ticket Notification|exe:EXE"``.
    """
    if value in (None, ""):
        return None
    ident, _, rest = str(value).partition("|")
    name = rest.split("|", 1)[0]
    template_id = _int(ident)
    if template_id is None or template_id < 0:
        return None
    return {"id": template_id, "name": name.strip() or None}


def _link_id(link: Any) -> int | None:
    match = _LINK_ID_RE.search(str(link or ""))
    if match is None:
        return None
    return int(match.group(1) or match.group(2))


def parse_trigger(row: Mapping[str, Any], queried_id: int) -> dict[str, Any] | None:
    """Normalise one ``triggers`` row. Returns None when the content is unreadable."""
    content: Any = None
    for candidate in (row.get("content"), row.get("content_raw")):
        if isinstance(candidate, Mapping):
            content = candidate
            break
        if isinstance(candidate, str) and candidate.strip():
            try:
                parsed = json.loads(candidate)
            except ValueError:
                continue
            if isinstance(parsed, Mapping):
                content = parsed
                break
    if content is None:
        return None
    defined_on = _link_id(content.get("objectlink"))
    if defined_on is None:
        defined_on = _int(content.get("objid"))
    trigger: dict[str, Any] = {
        "type": str(content.get("type") or "").lower() or None,
        "typename": content.get("typename"),
        "defined_on": defined_on,
        "inherited": defined_on is not None and defined_on != queried_id,
        "on": parse_notification_ref(content.get("onnotificationid")),
        "off": parse_notification_ref(content.get("offnotificationid")),
        "escalation": parse_notification_ref(content.get("escnotificationid")),
    }
    state = content.get("nodest")
    if state:
        trigger["state"] = str(state)
    for key, out_key in (
        ("latency", "delay_seconds"),
        ("esclatency", "escalation_delay_seconds"),
        ("repeatival", "repeat_minutes"),
    ):
        number = _int(content.get(key))
        if number is not None:
            trigger[out_key] = number
    for key in ("channel", "condition", "threshold", "unit", "period"):
        if content.get(key) not in (None, ""):
            trigger[key] = content.get(key)
    return {k: v for k, v in trigger.items() if v is not None}


def down_coverage(
    triggers: Iterable[Mapping[str, Any]],
    *,
    inactive_templates: set[int] | None = None,
) -> dict[str, Any]:
    """Would a Down on this object notify anyone, and after how long?

    A Down notification exists when a state trigger for Down (or Down (Partial))
    has an ON or ESCALATION template that is not known to be inactive.
    """
    inactive = inactive_templates or set()
    delays: list[int] = []
    templates: set[int] = set()
    inactive_only = False
    for t in triggers:
        if t.get("type") != "state":
            continue
        if str(t.get("state", "")).lower() not in DOWN_STATES:
            continue
        refs = [
            (t.get("on"), t.get("delay_seconds", 0)),
            (t.get("escalation"), t.get("escalation_delay_seconds", 0)),
        ]
        for ref, delay in refs:
            if not ref:
                continue
            if ref["id"] in inactive:
                inactive_only = True
                continue
            templates.add(ref["id"])
            delays.append(int(delay or 0))
    if delays:
        return {
            "notifies_on_down": True,
            "min_delay_seconds": min(delays),
            "templates": sorted(templates),
        }
    out: dict[str, Any] = {"notifies_on_down": False}
    if inactive_only:
        out["reason"] = (
            "Down triggers exist but only point at paused/inactive notification templates."
        )
    else:
        out["reason"] = "No state trigger for Down with a notification (own or inherited)."
    return out


__all__ = ["down_coverage", "parse_notification_ref", "parse_trigger"]
