"""Pure analysis over PRTG data: alarm episodes from the message log, flapping
and recurrence detection, and linear trends with time-to-limit projection.

Nothing here talks to PRTG, so every rule is unit-testable.

Episode model
-------------
The message log records state changes per object ("Down", "Up", "Warning",
"Paused", …). Per sensor, sorted by time:

* entering a bad state (down / warning / unusual) opens an episode;
* a different bad state closes the open episode and opens a new one
  (warning → down is two episodes: the warning, then the down);
* "Up" closes it (``ended_by="up"``); a pause closes it (``ended_by="paused"``,
  not counted as a recovery or as a flap);
* an episode still open at the end of the window has no end.

A **flap** ("fast twitch") is a closed episode shorter than ``short_seconds``
that ended in Up — the kind a notification trigger with a delay of at least
that long never fires for. **Recurring** means several episodes on several
distinct days. **Trend** compares the second half of the window with the first.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Final

OLE_EPOCH: Final = datetime(1899, 12, 30)
BAD_KINDS: Final = ("down", "warning", "unusual")
_DISPLAY_FORMATS: Final = (
    "%m/%d/%Y %I:%M:%S %p",
    "%d.%m.%Y %H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%d/%m/%Y %H:%M:%S",
)


def ole_to_datetime(raw: Any) -> datetime | None:
    """PRTG ``*_raw`` timestamps are OLE automation dates (days since 1899-12-30)."""
    if isinstance(raw, bool) or not isinstance(raw, int | float) or not math.isfinite(raw):
        return None
    if raw <= 0:
        return None
    return OLE_EPOCH + timedelta(days=float(raw))


def _parse_display(row: Mapping[str, Any]) -> datetime | None:
    text = str(row.get("datetime") or "").strip()
    # historicdata labels averaged rows as a range: "12/6/2026 6:20:00 PM - 6:25:00 PM".
    text = text.split(" - ", 1)[0].strip()
    for fmt in _DISPLAY_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


_OFFSET_STEP_SECONDS: Final = 900  # time zones are whole quarter hours


def row_clock_offset(row: Mapping[str, Any]) -> timedelta | None:
    """Server-local minus UTC for one log row, from its display text vs ``datetime_raw``.

    PRTG 26.x sends ``datetime_raw`` as UTC but ``datetime`` (and every
    ``filter_dstart``/``filter_dend``) in the server's local time.
    """
    raw = ole_to_datetime(row.get("datetime_raw"))
    shown = _parse_display(row)
    if raw is None or shown is None:
        return None
    seconds = (shown - raw).total_seconds()
    step = _OFFSET_STEP_SECONDS
    return timedelta(seconds=round(seconds / step) * step)


def parse_log_time(row: Mapping[str, Any], offset: timedelta | None = None) -> datetime | None:
    """Log row time in PRTG server-local time, with sub-second precision.

    ``datetime_raw`` (UTC, sub-second) shifted by the row's own clock offset;
    ``offset`` is the fallback when the display text can't be parsed. Sub-second
    precision matters: PRTG often logs Warning and Up within the same second.
    """
    raw = ole_to_datetime(row.get("datetime_raw"))
    if raw is None:
        return _parse_display(row)
    row_offset = row_clock_offset(row)
    if row_offset is not None:
        return raw + row_offset
    return raw + offset if offset is not None else raw


def clock_offset(clock: Any, now_utc: datetime) -> timedelta | None:
    """Server-local minus UTC from ``getstatus.htm``'s ``Clock`` text.

    ``now_utc`` is naive UTC taken when the reply arrived. Rounded to whole
    quarter hours, so a few seconds of request time or clock skew don't matter.
    """
    shown = _parse_display({"datetime": clock})
    if shown is None:
        return None
    step = _OFFSET_STEP_SECONDS
    offset = timedelta(seconds=round((shown - now_utc).total_seconds() / step) * step)
    return offset if abs(offset) <= timedelta(hours=14) else None


def batch_clock_offset(rows: Iterable[Mapping[str, Any]]) -> timedelta | None:
    for row in rows:
        found = row_clock_offset(row)
        if found is not None:
            return found
    return None


def classify(status: Any) -> str:
    """Map a message-log status text onto an event kind."""
    text = re.sub(r"<[^>]+>", " ", str(status or "")).strip().lower()
    if not text:
        return "other"
    if "acknowledg" in text:
        return "acknowledged"
    if "notification" in text:
        return "notification"
    if text.startswith("down") or text == "error":
        return "down"
    if text.startswith("warning"):
        return "warning"
    if text.startswith("unusual"):
        return "unusual"
    if text.startswith("paused") or text == "pause":
        return "paused"
    if text.startswith("resum"):
        return "resumed"
    if text == "up" or text.startswith("up "):
        return "up"
    return "other"


@dataclass
class LogEvent:
    time: datetime
    object_id: int
    name: str
    parent: str
    kind: str


@dataclass
class Episode:
    kind: str
    start: datetime
    end: datetime | None = None
    ended_by: str | None = None

    @property
    def seconds(self) -> float | None:
        return (self.end - self.start).total_seconds() if self.end else None


def events_from_rows(rows: Iterable[Mapping[str, Any]]) -> tuple[list[LogEvent], int]:
    """Parse raw ``messages`` rows; returns (events of interest, unparseable count)."""
    rows = list(rows)
    offset = batch_clock_offset(rows)
    events: list[LogEvent] = []
    unparsed = 0
    for row in rows:
        kind = classify(
            row.get("status_raw") if isinstance(row.get("status_raw"), str) else row.get("status")
        )
        if kind == "other":
            kind = classify(row.get("type"))
        if kind == "other":
            continue
        stamp = parse_log_time(row, offset)
        object_id = row.get("objid")
        if stamp is None or not isinstance(object_id, int):
            unparsed += 1
            continue
        events.append(
            LogEvent(
                time=stamp,
                object_id=object_id,
                name=str(row.get("name") or ""),
                parent=str(row.get("parent") or ""),
                kind=kind,
            )
        )
    return events, unparsed


def build_episodes(events: list[LogEvent]) -> list[Episode]:
    """Episodes for ONE object's events (any order)."""
    episodes: list[Episode] = []
    current: Episode | None = None
    for ev in sorted(events, key=lambda e: e.time):
        if ev.kind in BAD_KINDS:
            if current is not None and current.kind == ev.kind:
                continue
            if current is not None:
                current.end, current.ended_by = ev.time, ev.kind
            current = Episode(kind=ev.kind, start=ev.time)
            episodes.append(current)
        elif ev.kind in ("up", "paused") and current is not None:
            current.end, current.ended_by = ev.time, ev.kind
            current = None
    return episodes


def _iso(stamp: datetime) -> str:
    return stamp.isoformat(timespec="seconds")


@dataclass
class SensorPattern:
    object_id: int
    name: str
    parent: str
    episodes: list[Episode] = field(default_factory=list)
    notifications_logged: int = 0
    acknowledgements: int = 0

    def summary(
        self, *, window_start: datetime, window_end: datetime, short_seconds: float
    ) -> dict[str, Any]:
        closed = [e for e in self.episodes if e.seconds is not None]
        flaps = [e for e in closed if e.ended_by == "up" and (e.seconds or 0) < short_seconds]
        durations = [e.seconds for e in closed if e.seconds is not None]
        days = {e.start.date() for e in self.episodes}
        hours = Counter(e.start.hour for e in self.episodes)
        by_kind = Counter(e.kind for e in self.episodes)
        midpoint = window_start + (window_end - window_start) / 2
        first_half = sum(1 for e in self.episodes if e.start < midpoint)
        second_half = len(self.episodes) - first_half
        out: dict[str, Any] = {
            "id": self.object_id,
            "name": self.name,
            "device": self.parent,
            "episodes": len(self.episodes),
            "by_kind": dict(by_kind),
            "flaps": len(flaps),
            "distinct_days": len(days),
            "first": _iso(min(e.start for e in self.episodes)) if self.episodes else None,
            "last": _iso(max(e.start for e in self.episodes)) if self.episodes else None,
            "trend": trend_label(first_half, second_half),
            "first_half_episodes": first_half,
            "second_half_episodes": second_half,
        }
        if durations:
            out["median_seconds"] = round(median(durations))
            out["max_seconds"] = round(max(durations))
            out["total_bad_seconds"] = round(sum(durations))
        if flaps:
            out["median_flap_seconds"] = round(median(e.seconds or 0 for e in flaps))
        if self.episodes and len(self.episodes) >= 3:
            top = hours.most_common(3)
            # Only call it a time-of-day pattern when one hour clearly dominates.
            if top[0][1] >= max(2, len(self.episodes) // 2):
                out["typical_hours"] = [{"hour": h, "episodes": n} for h, n in top]
        if self.episodes and self.episodes[-1].end is None:
            out["open_now"] = self.episodes[-1].kind
        if self.notifications_logged:
            out["notifications_logged"] = self.notifications_logged
        if self.acknowledgements:
            out["acknowledgements"] = self.acknowledgements
        return out


def trend_label(first_half: int, second_half: int) -> str:
    if first_half + second_half < 3:
        return "too_few"
    if second_half >= max(3, 2 * first_half):
        return "worsening"
    if first_half >= max(3, 2 * second_half):
        return "improving"
    return "steady"


def patterns_by_object(events: list[LogEvent]) -> dict[int, SensorPattern]:
    grouped: dict[int, list[LogEvent]] = {}
    for ev in events:
        grouped.setdefault(ev.object_id, []).append(ev)
    out: dict[int, SensorPattern] = {}
    for object_id, evs in grouped.items():
        latest = max(evs, key=lambda e: e.time)
        pattern = SensorPattern(object_id=object_id, name=latest.name, parent=latest.parent)
        pattern.episodes = build_episodes(evs)
        pattern.notifications_logged = sum(1 for e in evs if e.kind == "notification")
        pattern.acknowledgements = sum(1 for e in evs if e.kind == "acknowledged")
        if pattern.episodes:
            out[object_id] = pattern
    return out


# --- Value trends ----------------------------------------------------------------

_NUM_RE = re.compile(r"^\s*([<>]?\s*-?[\d.,\s]*\d)")


def parse_display_number(text: Any) -> float | None:
    """Leading number of a PRTG display value ("1,234.5 kbit/s", "87 %").

    Handles "1,234.5" and "1.234,5"; a lone separator followed by exactly three
    digits is read as a thousands separator.
    """
    if isinstance(text, int | float) and not isinstance(text, bool):
        return float(text)
    match = _NUM_RE.match(str(text or ""))
    if not match:
        return None
    s = re.sub(r"[<>\s]", "", match.group(1))
    if "," in s and "." in s:
        decimal = "," if s.rfind(",") > s.rfind(".") else "."
        thousands = "." if decimal == "," else ","
        s = s.replace(thousands, "").replace(decimal, ".")
    elif "," in s or "." in s:
        sep = "," if "," in s else "."
        head, _, tail = s.rpartition(sep)
        bare_head = head.replace(sep, "").lstrip("-")
        if len(tail) == 3 and bare_head.isdigit() and int(bare_head) != 0:
            s = s.replace(sep, "")
        else:
            s = s.replace(sep, ".") if s.count(sep) == 1 else s.replace(sep, "")
    try:
        return float(s)
    except ValueError:
        return None


@dataclass(frozen=True)
class Fit:
    slope_per_hour: float
    intercept: float
    r2: float
    n: int
    last_x: float
    last_y: float


def linear_fit(points: list[tuple[float, float]]) -> Fit | None:
    """Least-squares line through (hours, value) points."""
    if len(points) < 6:
        return None
    n = len(points)
    mx = sum(x for x, _ in points) / n
    my = sum(y for _, y in points) / n
    sxx = sum((x - mx) ** 2 for x, _ in points)
    if sxx == 0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in points)
    slope = sxy / sxx
    intercept = my - slope * mx
    ss_tot = sum((y - my) ** 2 for _, y in points)
    ss_res = sum((y - (intercept + slope * x)) ** 2 for x, y in points)
    r2 = 1.0 if ss_tot == 0 else max(0.0, 1 - ss_res / ss_tot)
    last_x, last_y = max(points, key=lambda p: p[0])
    return Fit(slope, intercept, r2, n, last_x, last_y)


def time_to_limit(fit: Fit, limits: Mapping[str, float]) -> dict[str, Any] | None:
    """Projected hours until the fitted line crosses the nearest limit ahead of it."""
    if fit.slope_per_hour == 0 or fit.r2 < 0.5:
        return None
    current = fit.intercept + fit.slope_per_hour * fit.last_x
    rising = fit.slope_per_hour > 0
    candidates = []
    for name, value in limits.items():
        if rising and name.startswith("max") and value > current:
            candidates.append((name, value))
        if not rising and name.startswith("min") and value < current:
            candidates.append((name, value))
    if not candidates:
        return None
    name, value = min(candidates, key=lambda c: abs(c[1] - current))
    hours = (value - current) / fit.slope_per_hour
    return {
        "limit": name,
        "limit_value": value,
        "hours": round(hours, 1),
        "days": round(hours / 24, 1),
    }


__all__ = [
    "BAD_KINDS",
    "Episode",
    "Fit",
    "LogEvent",
    "SensorPattern",
    "batch_clock_offset",
    "build_episodes",
    "classify",
    "clock_offset",
    "events_from_rows",
    "linear_fit",
    "ole_to_datetime",
    "parse_display_number",
    "parse_log_time",
    "patterns_by_object",
    "row_clock_offset",
    "time_to_limit",
    "trend_label",
]
