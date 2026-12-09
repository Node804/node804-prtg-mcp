"""PRTG API v2 model: status tokens, object normalisation, filters, time series.

API v2 (PRTG application server, default port 1616, ``/api/v2``) returns
objects shaped differently from v1 ``table.json`` rows. :func:`normalize_object`
maps a v2 object to the same normalised row the v1 path produces (``id``,
``name``, ``status``, ``status_code``, ``device``, ``group``, ``probe``, …) so a
tool's output keeps its shape whichever API answered.

Facts this module relies on (checked against PRTG 26.4, application server 0.381):

* Status is an upper-case token in responses (``DOWN``, ``WARNING``,
  ``PAUSED_BY_USER``…) and a lower-case one in filters (``status = down``).
  ``PAUSED_BY_PARENT`` appears in responses but has no filter token, so a
  request that includes paused filters status client-side.
  Probes report ``CONNECTED`` / ``DISCONNECTED`` (v1: Up / No Probe).
* Sensor ``basic.tags`` excludes inherited tags (``basic.parenttags``); v1's
  tags column includes them, so both are merged.
* Filters support ``=``/``!=`` on ``id``, ``name``, ``parentid``, ``status``,
  ``contains`` on ``basic.tags``, and ``and`` / ``or`` / ``not``. There is no
  substring match on names, so substring filters run here, client-side.
* Times are RFC 3339 UTC (``2026-12-07T18:30:09Z``). v1 shows the PRTG
  server's local time, so v2 times are converted to that zone (with the
  offset written out, ``2026-12-07T13:30:09-05:00``) when the offset is known.
* ``include=path`` adds the probe/group/device chain; ``sensor_status_summary``
  adds per-status sensor counts (devices, groups, probes).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Final

from .prtg import STATUS_NAMES, clean_text

# Filter tokens, one per v1 status code (PRTG API v2 overview, "Enumeration").
STATUS_TOKENS: Final[dict[int, str]] = {
    0: "none",
    1: "unknown",
    2: "collecting",
    3: "up",
    4: "warning",
    5: "down",
    6: "disconnected",
    7: "pausedbyuser",
    8: "pausedbydependency",
    9: "pausedbyschedule",
    10: "unusual",
    11: "pausedbylicense",
    12: "pausedbyuseruntil",
    13: "acknowledged",
    14: "partialdown",
}

# Response tokens with separators removed and lower-cased -> v1 status code.
_TOKEN_CODES: Final[dict[str, int]] = {
    **{token: code for code, token in STATUS_TOKENS.items()},
    "downacknowledged": 13,
    "downpartial": 14,
    "probedisconnected": 6,
    "nonprobe": 6,
    "paused": 7,
    "pausedbyparent": 7,
    "connected": 3,
}

DOWN_LIKE: Final = frozenset({5, 6, 13, 14})

_SUMMARY_COUNTS: Final[dict[str, str]] = {
    "total": "sensors_total",
    "up": "sensors_up",
    "down": "sensors_down",
    "down_acknowledged": "sensors_down_acknowledged",
    "down_partial": "sensors_down_partial",
    "warning": "sensors_warning",
    "unusual": "sensors_unusual",
    "unknown": "sensors_unknown",
}
PAUSED_SUMMARY_KEYS: Final = (
    "paused_by_user",
    "paused_by_user_until",
    "paused_by_dependency",
    "paused_by_schedule",
    "paused_by_license",
    "paused_by_parent",
)


def status_code(token: Any) -> int | None:
    """``"PAUSED_BY_USER"`` / ``"down"`` / ``"Down Acknowledged"`` -> v1 status code."""
    if token is None:
        return None
    return _TOKEN_CODES.get(re.sub(r"[^a-z]", "", str(token).lower()))


# v1 code 7 also covers "paused by parent", which v2 cannot filter on.
_NOT_SERVER_FILTERABLE: Final = frozenset({7})


def status_filter(codes: Iterable[int]) -> str | None:
    """``(status = down or status = warning)`` for the given v1 codes.

    None means "no server-side filter": no codes, or a code v2 cannot express
    (paused), in which case the caller filters client-side.
    """
    codes = set(codes)
    if codes & _NOT_SERVER_FILTERABLE:
        return None
    tokens = sorted({STATUS_TOKENS[c] for c in codes if c in STATUS_TOKENS})
    if not tokens:
        return None
    return "(" + " or ".join(f"status = {t}" for t in tokens) + ")"


def quote(value: str) -> str:
    """A v2 filter text literal."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def id_filter(ids: Iterable[int | str], field: str = "id") -> str:
    return "(" + " or ".join(f"{field} = {quote(str(i))}" for i in ids) + ")"


def parse_time(value: Any) -> datetime | None:
    """RFC 3339 UTC text -> aware datetime; anything else -> None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def format_time(stamp: datetime, offset: timedelta | None) -> str:
    """ISO 8601 in the PRTG server's zone (``…-05:00``), or UTC (``…Z``) if unknown."""
    if offset is None:
        return stamp.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return stamp.astimezone(timezone(offset)).isoformat()


def local_time(value: Any, offset: timedelta | None) -> Any:
    """A v2 time string re-expressed by :func:`format_time`; other values unchanged."""
    stamp = parse_time(value)
    return format_time(stamp, offset) if stamp is not None else value


def human_duration(seconds: int) -> str:
    """``3 d 4 h`` / ``2 h 5 m`` / ``45 s`` — two units, like PRTG's own display."""
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [(days, "d"), (hours, "h"), (minutes, "m"), (secs, "s")]
    shown = [f"{n} {u}" for n, u in parts if n][:2]
    return " ".join(shown) or "0 s"


def _int(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _path(obj: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """(probe, nearest group) names from ``include=path``.

    Like v1's ``group`` column, the nearest container is the probe itself when
    the object sits directly under a probe.
    """
    probe = group = None
    for node in obj.get("path") or []:
        if not isinstance(node, Mapping):
            continue
        kind = str(node.get("type", ""))
        if kind == "REFERENCED_PROBE":
            probe = group = clean_text(node.get("name", ""))
        elif kind == "REFERENCED_GROUP" and str(node.get("id")) != "0":
            group = clean_text(node.get("name", ""))
    return probe, group


def _status_name(token: Any, code: int | None) -> str | None:
    """v1's wording where one exists (probe ``CONNECTED`` -> ``Up``)."""
    if token in (None, ""):
        return None
    if re.sub(r"[^a-z]", "", str(token).lower()) == "pausedbyparent":
        return "Paused (paused by parent)"
    if code is not None:
        return STATUS_NAMES.get(code)
    return str(token).replace("_", " ").title()


def normalize_object(
    obj: Mapping[str, Any],
    kind: str,
    *,
    now: datetime | None = None,
    offset: timedelta | None = None,
) -> dict[str, Any]:
    """A v2 sensor/device/group/probe as the normalised row the v1 path returns.

    ``kind`` is ``sensor``, ``device``, ``group`` or ``probe``. Free text from
    devices or users (``message``) is marked ``*_untrusted``. Times are given
    in the PRTG server's zone when ``offset`` (local minus UTC) is known.
    """
    basic = obj.get("basic") if isinstance(obj.get("basic"), Mapping) else {}
    assert isinstance(basic, Mapping)
    summary = obj.get("sensor_status_summary")
    summary = summary if isinstance(summary, Mapping) else None
    out: dict[str, Any] = {
        "id": _int(obj.get("id")),
        "name": clean_text(obj.get("name") or basic.get("name") or ""),
    }

    # The object's own status, as v1 reports it; the sensor rollup
    # (sensor_status_summary.calculated_status) is not used.
    raw_status = obj.get("status")
    if kind == "probe":
        out["condition"] = str(raw_status or "").replace("_", " ").title() or None
    code = status_code(raw_status)
    out["status"] = _status_name(raw_status, code)
    out["status_code"] = code

    parent = obj.get("parent") if isinstance(obj.get("parent"), Mapping) else {}
    assert isinstance(parent, Mapping)
    out["parent_id"] = _int(parent.get("id"))
    probe, group = _path(obj)
    if kind == "sensor":
        if parent.get("type") == "REFERENCED_DEVICE":
            out["device"] = clean_text(parent.get("name", ""))
        out["type"] = obj.get("kind_name") or obj.get("kind")
        out["type_id"] = obj.get("kind")
    if kind in ("sensor", "device", "group"):
        out["probe"] = probe
    if kind in ("sensor", "device"):
        out["group"] = group
    if kind == "device":
        out["host"] = basic.get("host") or None

    tags: list[str] = []
    for source in (basic.get("tags"), basic.get("parenttags")):
        if isinstance(source, list):
            tags.extend(str(t) for t in source if str(t) not in tags)
    if tags:
        out["tags"] = tags
    out["priority"] = _int(basic.get("priority"))
    if "active" in basic:
        out["active"] = str(basic.get("active")) in ("1", "true", "True")

    message = clean_text(obj.get("message") or "")
    if message and message not in ("-", "OK"):
        out["message_untrusted"] = message

    if kind == "sensor":
        out["last_up"] = local_time(obj.get("lastup"), offset)
        out["last_down"] = local_time(obj.get("lastdown"), offset)
        out["status_since"] = local_time(obj.get("status_since"), offset)
        # v1's "down since" counts from the last time the sensor was up;
        # status_since resets on a core restart, so it is only the fallback.
        since = parse_time(obj.get("lastup")) or parse_time(obj.get("status_since"))
        if code in DOWN_LIKE and since is not None:
            seconds = int(((now or datetime.now(UTC)) - since).total_seconds())
            if seconds > 0:
                out["down_seconds"] = seconds
                out["down_for"] = human_duration(seconds)
        up, down = obj.get("uptimetotal"), obj.get("downtimetotal")
        if isinstance(up, int | float) and isinstance(down, int | float) and up + down > 0:
            out["uptime_pct"] = round(100 * up / (up + down), 4)
            out["downtime_pct"] = round(100 * down / (up + down), 4)

    if summary:
        for key, name in _SUMMARY_COUNTS.items():
            if isinstance(summary.get(key), int):
                out[name] = summary[key]
        paused = [summary.get(k) for k in PAUSED_SUMMARY_KEYS]
        out["sensors_paused"] = sum(v for v in paused if isinstance(v, int))

    return {k: v for k, v in out.items() if v not in (None, "", [], {})}


def matches(row: Mapping[str, Any], **subs: str | None) -> bool:
    """Case-insensitive substring filters on a normalised row (v1 ``@sub`` semantics).

    ``type`` also matches the sensor-type id; ``tags`` matches any tag.
    """
    for field, text in subs.items():
        if not text:
            continue
        needle = text.lower()
        if field == "tags":
            haystack = " ".join(row.get("tags") or [])
        elif field == "type":
            haystack = f"{row.get('type', '')} {row.get('type_id', '')}"
        else:
            haystack = str(row.get(field) or "")
        if needle not in haystack.lower():
            return False
    return True


def channel_value(entry: Mapping[str, Any]) -> str | None:
    """Display text of a channel's last value: lookup text, else value + unit."""
    last = entry.get("last_measurement")
    if not isinstance(last, Mapping):
        return None
    lookup = last.get("lookup_text")
    if isinstance(lookup, list) and lookup:
        return ", ".join(str(t) for t in lookup)
    value = last.get("display_value", last.get("value"))
    if value is None:
        return None
    if isinstance(value, float):
        value = f"{value:.2f}".rstrip("0").rstrip(".")
    unit = ""
    unit_info = entry.get("unit")
    if isinstance(unit_info, Mapping):
        unit = str(unit_info.get("display_unit") or "")
    basic = entry.get("basic")
    if not unit and isinstance(basic, Mapping):
        unit = str(basic.get("displayunit") or "")
    return f"{value} {unit}".strip()


def channel_unit(entry: Mapping[str, Any]) -> str | None:
    unit_info = entry.get("unit")
    if isinstance(unit_info, Mapping) and unit_info.get("display_unit"):
        return str(unit_info["display_unit"])
    return None


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float) and math.isfinite(value):
        return float(value)
    return None


def shape_timeseries(
    table: list[Any],
    names: Mapping[str, str],
    *,
    start: datetime,
    end: datetime,
    offset: timedelta | None = None,
) -> list[dict[str, Any]]:
    """v2 time series ``[[header…], [time, v1, v2…]…]`` -> rows in ``[start, end]``.

    The header row names the columns by channel id (``"9412.6"``); ``names``
    maps those ids to channel names. Rows carry ``datetime`` (ISO, see
    :func:`format_time`) and one key per channel.
    """
    if not table or not isinstance(table[0], list):
        return []
    header = [str(h) for h in table[0]]
    keys = ["datetime"] + [names.get(h, h) for h in header[1:]]
    rows: list[dict[str, Any]] = []
    for raw in table[1:]:
        if not isinstance(raw, list) or not raw:
            continue
        stamp = parse_time(raw[0])
        if stamp is None or stamp < start or stamp > end:
            continue
        row: dict[str, Any] = {"datetime": format_time(stamp, offset)}
        for key, value in zip(keys[1:], raw[1:], strict=False):
            number = _num(value)
            row[key] = round(number, 4) if number is not None else value
        rows.append(row)
    return rows


def timeseries_points(table: list[Any], start: datetime) -> dict[str, list[tuple[float, float]]]:
    """v2 time series -> ``{channel id: [(hours since start, value)…]}``, numbers only."""
    if not table or not isinstance(table[0], list):
        return {}
    header = [str(h) for h in table[0]][1:]
    points: dict[str, list[tuple[float, float]]] = {}
    for raw in table[1:]:
        if not isinstance(raw, list) or not raw:
            continue
        stamp = parse_time(raw[0])
        if stamp is None or stamp < start:
            continue
        x = (stamp - start).total_seconds() / 3600
        for key, value in zip(header, raw[1:], strict=False):
            number = _num(value)
            if number is not None:
                points.setdefault(key, []).append((x, number))
    return points


def series_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    stats: dict[str, Any] = {}
    channels = {k for r in rows for k in r if k != "datetime"}
    for channel in sorted(channels):
        values = [v for r in rows if (v := _num(r.get(channel))) is not None]
        if values:
            stats[channel] = {
                "min": round(min(values), 4),
                "max": round(max(values), 4),
                "avg": round(sum(values) / len(values), 4),
                "samples": len(values),
            }
    return stats


# Predefined datasets of /experimental/timeseries/{id}/{type}: how far back each reaches.
DATASETS: Final[tuple[tuple[str, float], ...]] = (
    ("live", 4 * 3600),
    ("short", 2 * 86400),
    ("medium", 60 * 86400),
    ("long", 365 * 86400),
)


def pick_dataset(start: datetime, now: datetime) -> str | None:
    """Smallest predefined dataset that reaches back to ``start``; None if none does."""
    age = (now - start).total_seconds()
    for name, reach in DATASETS:
        if age <= reach:
            return name
    return None


__all__ = [
    "DATASETS",
    "DOWN_LIKE",
    "PAUSED_SUMMARY_KEYS",
    "STATUS_TOKENS",
    "channel_unit",
    "channel_value",
    "format_time",
    "human_duration",
    "id_filter",
    "local_time",
    "matches",
    "normalize_object",
    "parse_time",
    "pick_dataset",
    "quote",
    "series_stats",
    "shape_timeseries",
    "status_code",
    "status_filter",
    "timeseries_points",
]
