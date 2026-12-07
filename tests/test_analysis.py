"""Pure rules: log parsing, episodes, flaps, recurrence, trends, trigger coverage."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from prtg_mcp.analysis import (
    OLE_EPOCH,
    LogEvent,
    build_episodes,
    classify,
    events_from_rows,
    linear_fit,
    ole_to_datetime,
    parse_display_number,
    parse_log_time,
    patterns_by_object,
    row_clock_offset,
    time_to_limit,
    trend_label,
)
from prtg_mcp.notifications import down_coverage, parse_notification_ref, parse_trigger

T0 = datetime(2026, 11, 1, 0, 0, 0)


def ole(dt: datetime) -> float:
    return (dt - OLE_EPOCH).total_seconds() / 86400


def log_row(objid: int, at: datetime, status: str, name: str = "Ping") -> dict[str, Any]:
    return {
        "objid": objid,
        "datetime": at.strftime("%m/%d/%Y %I:%M:%S %p"),
        "datetime_raw": ole(at),
        "parent": "core-sw-01",
        "name": name,
        "status": status,
        "status_raw": 1,
        "type": "Sensor",
    }


def ev(minutes: float, kind: str, objid: int = 1) -> LogEvent:
    return LogEvent(T0 + timedelta(minutes=minutes), objid, "Ping", "dev", kind)


def test_ole_round_trip() -> None:
    stamp = datetime(2026, 12, 2, 8, 30)
    back = ole_to_datetime(ole(stamp))
    assert back is not None and abs((back - stamp).total_seconds()) < 1
    assert ole_to_datetime("x") is None and ole_to_datetime(0) is None


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("Down", "down"),
        ("Down (Partial)", "down"),
        ("Down (Acknowledged)", "acknowledged"),
        ("Warning", "warning"),
        ("Unusual", "unusual"),
        ("Up", "up"),
        ("Paused", "paused"),
        ("Resumed", "resumed"),
        ("Notification Info", "notification"),
        ("System Info", "other"),
        ("", "other"),
    ],
)
def test_classify(text: str, kind: str) -> None:
    assert classify(text) == kind


def test_episodes_warning_then_down_then_up() -> None:
    eps = build_episodes([ev(10, "up"), ev(0, "warning"), ev(3, "down"), ev(3.5, "down")])
    assert [(e.kind, e.seconds, e.ended_by) for e in eps] == [
        ("warning", 180.0, "down"),
        ("down", 420.0, "up"),
    ]


def test_pause_closes_without_recovery_and_open_episode() -> None:
    eps = build_episodes([ev(0, "down"), ev(1, "paused"), ev(60, "down")])
    assert eps[0].ended_by == "paused" and eps[1].end is None


def test_flaps_counted_only_for_short_recoveries() -> None:
    events = []
    for i in range(4):  # four 1-minute blips
        events += [ev(i * 60, "down"), ev(i * 60 + 1, "up")]
    events += [ev(500, "down"), ev(560, "up")]  # one 60-minute outage
    events += [ev(600, "down"), ev(601, "paused")]  # paused, not a flap
    pattern = patterns_by_object(events)[1]
    s = pattern.summary(window_start=T0, window_end=T0 + timedelta(hours=24), short_seconds=300)
    assert s["episodes"] == 6 and s["flaps"] == 4
    assert s["median_flap_seconds"] == 60 and s["max_seconds"] == 3600


def test_recurring_days_hours_and_trend() -> None:
    events = []
    for day in (1, 2, 3, 20, 25, 26, 27, 28):  # 3 early, 5 late — at 02:00 every time
        start = T0 + timedelta(days=day, hours=2)
        events += [
            LogEvent(start, 7, "Backup share", "nas", "down"),
            LogEvent(start + timedelta(minutes=20), 7, "Backup share", "nas", "up"),
        ]
    s = patterns_by_object(events)[7].summary(
        window_start=T0, window_end=T0 + timedelta(days=30), short_seconds=300
    )
    assert s["distinct_days"] == 8
    assert s["typical_hours"][0] == {"hour": 2, "episodes": 8}
    assert s["trend"] == "steady"  # 3 vs 5 is not 2x
    assert trend_label(2, 6) == "worsening" and trend_label(6, 1) == "improving"
    assert trend_label(1, 1) == "too_few"


def test_events_from_rows_parses_ole_and_skips_noise() -> None:
    rows = [
        log_row(1, T0, "Down"),
        log_row(1, T0 + timedelta(minutes=1), "Up"),
        log_row(2, T0, "System Info"),
        {**log_row(3, T0, "Down"), "datetime_raw": None, "datetime": "garbage"},
    ]
    events, unparsed = events_from_rows(rows)
    assert [(e.object_id, e.kind) for e in events] == [(1, "down"), (1, "up")]
    assert unparsed == 1


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("87 %", 87.0),
        ("1,234.5 kbit/s", 1234.5),
        ("1.234,5 kbit/s", 1234.5),
        ("1,234 MB", 1234.0),
        ("0.123 s", 0.123),
        ("12,5 msec", 12.5),
        ("< 0.01 %", 0.01),
        ("-3 °C", -3.0),
        ("No data", None),
        (42, 42.0),
    ],
)
def test_parse_display_number(text: Any, value: float | None) -> None:
    assert parse_display_number(text) == value


def test_linear_fit_and_time_to_limit() -> None:
    points = [(float(h), 50 + 0.5 * h) for h in range(48)]  # +12/day from 50
    fit = linear_fit(points)
    assert fit is not None and fit.r2 > 0.99
    assert round(fit.slope_per_hour * 24, 3) == 12.0
    projection = time_to_limit(fit, {"max_warning": 85.0, "max_error": 95.0})
    assert projection is not None and projection["limit"] == "max_warning"
    assert projection["hours"] == pytest.approx((85 - 73.5) / 0.5, abs=0.2)
    assert time_to_limit(fit, {"min_error": 10.0}) is None
    assert linear_fit([(0, 1), (1, 2)]) is None


def _trigger(**content: Any) -> dict[str, Any]:
    return {"objid": 100, "content": json.dumps(content)}


def test_parse_trigger_and_inheritance() -> None:
    t = parse_trigger(
        _trigger(
            type="state",
            nodest="Down",
            latency="60",
            objid="50",
            onnotificationid="301|Email admins",
            offnotificationid="-1|None",
        ),
        queried_id=100,
    )
    assert t is not None
    assert t["inherited"] is True and t["defined_on"] == 50
    assert t["on"] == {"id": 301, "name": "Email admins"} and "off" not in t
    assert t["delay_seconds"] == 60
    assert parse_notification_ref("-1|None") is None
    assert parse_trigger({"content": "not json"}, 1) is None


def test_down_coverage() -> None:
    down = parse_trigger(
        _trigger(type="state", nodest="Down", latency="600", onnotificationid="301|Email"), 100
    )
    warn = parse_trigger(
        _trigger(type="state", nodest="Warning", latency="0", onnotificationid="302|SMS"), 100
    )
    assert down and warn
    assert down_coverage([down, warn]) == {
        "notifies_on_down": True,
        "min_delay_seconds": 600,
        "templates": [301],
    }
    assert down_coverage([warn])["notifies_on_down"] is False
    paused_only = down_coverage([down], inactive_templates={301})
    assert paused_only["notifies_on_down"] is False and "inactive" in paused_only["reason"]


# --- Formats seen on a live PRTG 26.4 -----------------------------------------


def utc_row(objid: int, local: datetime, status: str, utc_offset_hours: int = -5) -> dict[str, Any]:
    """PRTG 26.4: datetime_raw is UTC, the display text is server-local."""
    row = log_row(objid, local, status)
    row["datetime_raw"] = ole(local - timedelta(hours=utc_offset_hours))
    return row


def test_log_time_is_server_local_when_raw_is_utc() -> None:
    local = datetime(2026, 12, 6, 21, 3, 28)
    row = utc_row(1, local, "Up")
    assert row_clock_offset(row) == timedelta(hours=-5)
    assert parse_log_time(row) == local


def test_log_time_falls_back_to_batch_offset_without_display() -> None:
    local = datetime(2026, 12, 6, 21, 3, 28)
    good = utc_row(1, local, "Up")
    bare = utc_row(2, local, "Down")
    bare["datetime"] = "6 déc. 2026 21:03"  # unparseable locale
    events, unparsed = events_from_rows([good, bare])
    assert unparsed == 0 and {e.time for e in events} == {local}


def test_same_second_warning_then_up_keeps_order() -> None:
    """Warning and Up in the same second, log newest-first: must be a closed flap."""
    base = datetime(2026, 12, 6, 20, 58, 59)
    warn = utc_row(1, base, "Warning")
    up = utc_row(1, base, "Up")
    warn["datetime_raw"] += 0.2 / 86400
    up["datetime_raw"] += 0.7 / 86400
    events, _ = events_from_rows([up, warn])  # newest first, as PRTG returns them
    episodes = build_episodes(events)
    assert len(episodes) == 1 and episodes[0].ended_by == "up"
    assert episodes[0].seconds is not None and episodes[0].seconds < 1


def test_historicdata_range_label_parses() -> None:
    row = {"datetime": "12/6/2026 6:20:00 PM - 6:25:00 PM", "Ping Time": 0.0}
    assert parse_log_time(row) == datetime(2026, 12, 6, 18, 20)


def test_trigger_live_shape_dict_content_empty_raw() -> None:
    row = {
        "content": {
            "type": "state",
            "latency": "180",
            "esclatency": "3600",
            "repeatival": "720",
            "offnotificationid": "1234|Ticket Notification|exe:EXE",
            "escnotificationid": "1234|Ticket Notification|exe:EXE",
            "nodest": "Down",
            "typename": "State Trigger",
            "onnotificationid": "-1|None|",
            "objectlink": '<a  dependency="-1000"  thisid="0" class="rootgroupmenu" '
            'id="0" href="group.htm?id=0">Root </a>',
        },
        "content_raw": "",
        "objid": 1,
    }
    trigger = parse_trigger(row, queried_id=1001)
    assert trigger is not None
    assert trigger["defined_on"] == 0 and trigger["inherited"] is True
    assert "on" not in trigger
    assert trigger["escalation"] == {"id": 1234, "name": "Ticket Notification"}
    coverage = down_coverage([trigger])
    assert coverage == {"notifies_on_down": True, "min_delay_seconds": 3600, "templates": [1234]}
