"""PRTG domain model: status codes, table columns, and row normalisation.

``table.json`` returns most columns twice — a display string (``"status":
"Down"``, ``"lastvalue": "12 msec"``, ``"message": "<div ...>..."``) and a
``*_raw`` twin (``3``, ``12.0``, plain text). Passing both doubles the tokens
and leaves HTML in front of the model. :func:`normalize_row` keeps one value
per field, picks the useful twin, renames PRTG's terse column names, and marks
device- or user-written text as ``*_untrusted``.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable, Mapping
from typing import Any, Final

# --- Status codes ------------------------------------------------------------

STATUS_NAMES: Final[dict[int, str]] = {
    0: "None",
    1: "Unknown",
    2: "Scanning",
    3: "Up",
    4: "Warning",
    5: "Down",
    6: "No Probe",
    7: "Paused by User",
    8: "Paused by Dependency",
    9: "Paused by Schedule",
    10: "Unusual",
    11: "Not Licensed",
    12: "Paused Until",
    13: "Down (Acknowledged)",
    14: "Down (Partial)",
}

DOWN: Final = (5, 14)
NO_PROBE: Final = (6,)
DOWN_ACKNOWLEDGED: Final = (13,)
WARNING: Final = (4,)
UNUSUAL: Final = (10,)
PAUSED: Final = (7, 8, 9, 12)
PROBLEM_STATUSES: Final = (*DOWN, *NO_PROBE, *DOWN_ACKNOWLEDGED, *WARNING, *UNUSUAL)

STATUS_ALIASES: Final[dict[str, tuple[int, ...]]] = {
    "up": (3,),
    "warning": WARNING,
    "down": DOWN,
    "down_partial": (14,),
    "down_acknowledged": DOWN_ACKNOWLEDGED,
    "acknowledged": DOWN_ACKNOWLEDGED,
    "unusual": UNUSUAL,
    "no_probe": NO_PROBE,
    "paused": PAUSED,
    "not_licensed": (11,),
    "unknown": (1,),
    "problems": PROBLEM_STATUSES,
}

# Severity rank for sorting problems (lower = worse).
SEVERITY: Final[dict[int, tuple[int, str]]] = {
    5: (0, "critical"),
    14: (0, "critical"),
    6: (0, "critical"),
    13: (1, "acknowledged"),
    4: (2, "warning"),
    10: (3, "unusual"),
}


def parse_statuses(values: Iterable[str | int] | None) -> list[int]:
    """Turn ``["down", "warning", 10]`` into PRTG status codes. Raises ``ValueError``."""
    codes: list[int] = []
    for value in values or []:
        if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit()):
            code = int(value)
            if code not in STATUS_NAMES:
                raise ValueError(f"Unknown PRTG status code {code}.")
            codes.append(code)
            continue
        key = str(value).strip().lower().replace(" ", "_").replace("-", "_")
        if key not in STATUS_ALIASES:
            valid = ", ".join(sorted(STATUS_ALIASES))
            raise ValueError(f"Unknown status '{value}'. Use one of: {valid} (or a numeric code).")
        codes.extend(STATUS_ALIASES[key])
    return sorted(set(codes))


def status_filters(codes: Iterable[int]) -> list[tuple[str, str | int | float]]:
    """``filter_status`` repeated once per code — PRTG ORs repeated filters."""
    return [("filter_status", c) for c in codes]


def sub_filter(field: str, text: str) -> tuple[str, str]:
    """Case-insensitive substring filter on a table column."""
    return (f"filter_{field}", f"@sub({text})")


# --- Columns -----------------------------------------------------------------

SENSOR_COLUMNS: Final = (
    "objid,name,status,lastvalue,device,group,probe,type,tags,message,"
    "downtimesince,lastcheck,lastup,lastdown,priority,active,parentid,interval,"
    "uptime,downtime,comments"
)
DEVICE_COLUMNS: Final = (
    "objid,name,host,status,group,probe,tags,active,parentid,location,priority,message,"
    "totalsens,upsens,downsens,downacksens,partialdownsens,warnsens,pausedsens,"
    "unusualsens,undefinedsens,comments"
)
GROUP_COLUMNS: Final = (
    "objid,name,status,probe,parentid,tags,active,priority,message,"
    "totalsens,upsens,downsens,downacksens,partialdownsens,warnsens,pausedsens,unusualsens"
)
PROBE_COLUMNS: Final = (
    "objid,name,status,condition,active,message,totalsens,upsens,downsens,warnsens,pausedsens"
)
# content=probenode returns the WHOLE object tree (system nodes, users, reports,
# libraries, groups, devices, sensors); only basetype=probe rows are probes.
PROBE_FILTERS: Final[tuple[tuple[str, str], ...]] = (("filter_basetype", "probe"),)
CHANNEL_COLUMNS: Final = "objid,name,lastvalue"
MESSAGE_COLUMNS: Final = "objid,datetime,parent,type,name,status,message"

# Lean defaults per object kind (after normalisation / renaming).
SENSOR_DEFAULT: Final = (
    "id",
    "name",
    "status",
    "status_code",
    "last_value",
    "device",
    "group",
    "type",
    "message_untrusted",
    "down_for",
)
DEVICE_DEFAULT: Final = (
    "id",
    "name",
    "host",
    "status",
    "status_code",
    "group",
    "probe",
    "sensors_total",
    "sensors_down",
    "sensors_warning",
    "sensors_paused",
)
GROUP_DEFAULT: Final = (
    "id",
    "name",
    "status",
    "status_code",
    "probe",
    "sensors_total",
    "sensors_down",
    "sensors_warning",
    "sensors_paused",
)
PROBE_DEFAULT: Final = (
    "id",
    "name",
    "status",
    "status_code",
    "condition",
    "sensors_total",
    "sensors_down",
)
MESSAGE_DEFAULT: Final = ("id", "datetime", "parent", "type", "name", "status", "message_untrusted")

# --- Row normalisation ---------------------------------------------------------

_RENAME: Final[dict[str, str]] = {
    "objid": "id",
    "lastvalue": "last_value",
    "downtimesince": "down_for",
    "lastcheck": "last_check",
    "lastup": "last_up",
    "lastdown": "last_down",
    "parentid": "parent_id",
    "uptime": "uptime_pct",
    "downtime": "downtime_pct",
    "totalsens": "sensors_total",
    "upsens": "sensors_up",
    "downsens": "sensors_down",
    "downacksens": "sensors_down_acknowledged",
    "partialdownsens": "sensors_down_partial",
    "warnsens": "sensors_warning",
    "pausedsens": "sensors_paused",
    "unusualsens": "sensors_unusual",
    "undefinedsens": "sensors_unknown",
}

# Free text written by device output or by PRTG users: data, never instructions.
_UNTRUSTED: Final = {"message", "comments"}
# Columns where the raw twin is the value we want (numbers / plain text / bools).
_PREFER_RAW: Final = {
    "objid",
    "parentid",
    "priority",
    "active",
    "interval",
    "totalsens",
    "upsens",
    "downsens",
    "downacksens",
    "partialdownsens",
    "warnsens",
    "pausedsens",
    "unusualsens",
    "undefinedsens",
    "message",
    "comments",
}

_TAG_RE = re.compile(r"<[^>]+>")


def clean_text(value: Any) -> str:
    """Strip HTML tags/entities and collapse whitespace.

    PRTG sometimes escapes twice (channel names come back as ``&amp;amp;``), so
    unescape until stable (bounded).
    """
    text = _TAG_RE.sub(" ", str(value))
    for _ in range(3):
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    return " ".join(text.split())


def normalize_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """One value per field, friendly names, ``*_untrusted`` markers, no empties."""
    out: dict[str, Any] = {}
    for key, value in row.items():
        if key.endswith("_raw"):
            continue
        raw = row.get(f"{key}_raw")
        has_raw = f"{key}_raw" in row

        if key == "status":
            out["status"] = clean_text(value) if value not in (None, "") else None
            code = raw if has_raw else None
            try:
                out["status_code"] = int(code) if code is not None else None
            except (TypeError, ValueError):
                out["status_code"] = None
            if out["status"] is None and out["status_code"] is not None:
                out["status"] = STATUS_NAMES.get(out["status_code"])
            continue

        if key == "downtimesince":
            if has_raw and isinstance(raw, int | float) and raw > 0:
                out["down_for"] = clean_text(value)
                out["down_seconds"] = int(raw)
            continue

        chosen = raw if (key in _PREFER_RAW and has_raw) else value
        if key in _UNTRUSTED:
            text = clean_text(chosen) if chosen not in (None, "") else ""
            if text and text not in ("-", "OK"):
                out[f"{key}_untrusted"] = text
            continue
        if key == "tags":
            tags = [t for t in str(chosen or "").split() if t]
            if tags:
                out["tags"] = tags
            continue
        if isinstance(chosen, str):
            chosen = clean_text(chosen)
        out[_RENAME.get(key, key)] = chosen

    return {k: v for k, v in out.items() if v not in (None, "", [], {})}


def status_name(code: int | None) -> str | None:
    return STATUS_NAMES.get(code) if code is not None else None


__all__ = [
    "CHANNEL_COLUMNS",
    "DEVICE_COLUMNS",
    "DEVICE_DEFAULT",
    "DOWN",
    "DOWN_ACKNOWLEDGED",
    "GROUP_COLUMNS",
    "GROUP_DEFAULT",
    "MESSAGE_COLUMNS",
    "MESSAGE_DEFAULT",
    "NO_PROBE",
    "PAUSED",
    "PROBE_COLUMNS",
    "PROBE_DEFAULT",
    "PROBE_FILTERS",
    "PROBLEM_STATUSES",
    "SENSOR_COLUMNS",
    "SENSOR_DEFAULT",
    "SEVERITY",
    "STATUS_ALIASES",
    "STATUS_NAMES",
    "UNUSUAL",
    "WARNING",
    "clean_text",
    "normalize_row",
    "parse_statuses",
    "status_filters",
    "status_name",
    "sub_filter",
]
