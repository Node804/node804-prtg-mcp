"""Pattern, notification and coverage tools end to end with a mocked PRTG."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import httpx
import respx
from node804_mcp_toolkit import Mode

from .conftest import BASE, sensor_row
from .test_analysis import log_row
from .test_tools import _app, _call, _table_router


def _prop_router(values: dict[tuple[int, int | None, str], str]) -> Any:
    def route(request: httpx.Request) -> httpx.Response:
        p = request.url.params
        sub = int(p["subid"]) if "subid" in p else None
        value = values.get((int(p["id"]), sub, p["name"]), "(Property not found)")
        return httpx.Response(
            200, text=f"<?xml version='1.0'?><prtg><result>{value}</result></prtg>"
        )

    return route


# --- flapping / recurring ---------------------------------------------------------


@respx.mock
async def test_find_flapping_sensors_pages_log_and_ranks(prtg_env: None) -> None:
    now = datetime.now().replace(microsecond=0)
    rows: list[dict[str, Any]] = []
    for i in range(5):  # sensor 11: five 30-second blips
        t = now - timedelta(hours=10) + timedelta(minutes=30 * i)
        rows += [
            log_row(11, t, "Down", "WAN ping"),
            log_row(11, t + timedelta(seconds=30), "Up", "WAN ping"),
        ]
    for i in range(3):  # sensor 12: three 1-minute warning blips
        t = now - timedelta(hours=5) + timedelta(minutes=20 * i)
        rows += [
            log_row(12, t, "Warning", "CPU"),
            log_row(12, t + timedelta(minutes=1), "Up", "CPU"),
        ]
    # sensor 13: one long outage (not a flap)
    rows += [
        log_row(13, now - timedelta(hours=3), "Down", "Disk"),
        log_row(13, now - timedelta(hours=1), "Up", "Disk"),
    ]
    rows.sort(key=lambda r: -r["datetime_raw"])  # PRTG returns newest first

    def messages(request: httpx.Request) -> Any:
        start = int(request.url.params.get("start", 0))
        count = int(request.url.params["count"])
        return rows[start : start + count], len(rows)

    route = respx.get(f"{BASE}/api/table.json").mock(
        side_effect=_table_router({"messages": messages})
    )
    out = await _call(_app(Mode.READ), "find_flapping_sensors", hours=24, max_events=500)
    assert [s["id"] for s in out["sensors"]] == [11, 12]
    assert out["sensors"][0]["flaps"] == 5 and out["sensors"][0]["median_flap_seconds"] == 30
    assert "get_notification_triggers(object=11)" in out["sensors"][0]["next"]
    assert out["log_rows_read"] == len(rows) and "truncated" not in out
    params = route.calls.last.request.url.params
    assert params["filter_dstart"] and params["filter_dend"]


@respx.mock
async def test_find_flapping_reports_truncation(prtg_env: None) -> None:
    now = datetime.now()
    rows = [log_row(1, now - timedelta(minutes=i), "Down" if i % 2 else "Up") for i in range(600)]
    respx.get(f"{BASE}/api/table.json").mock(
        side_effect=_table_router(
            {"messages": lambda r: (rows[: int(r.url.params["count"])], 9999)}
        )
    )
    out = await _call(_app(Mode.READ), "find_flapping_sensors", max_events=500)
    # treesize (9999) is ignored: PRTG doesn't filter it by date. A full last
    # page at max_events is what marks the read as truncated.
    assert out["truncated"] is True and out["log_rows_read"] == 500
    assert "log_rows_in_window" not in out


@respx.mock
async def test_find_recurring_alarms_and_worsening(prtg_env: None) -> None:
    now = datetime.now().replace(microsecond=0)
    rows: list[dict[str, Any]] = []
    for day in (2, 3, 4, 5, 6, 7):  # recent: 6 nightly outages at the same hour
        t = (now - timedelta(days=day)).replace(hour=2, minute=0, second=0)
        rows += [
            log_row(21, t, "Down", "Backup NAS"),
            log_row(21, t + timedelta(minutes=15), "Up", "Backup NAS"),
        ]
    t = now - timedelta(days=25)
    rows += [log_row(22, t, "Down", "Once"), log_row(22, t + timedelta(minutes=5), "Up", "Once")]
    respx.get(f"{BASE}/api/table.json").mock(
        side_effect=_table_router({"messages": lambda r: (rows, len(rows))})
    )
    out = await _call(_app(Mode.READ), "find_recurring_alarms", days=30)
    assert [s["id"] for s in out["sensors"]] == [21]
    top = out["sensors"][0]
    assert top["distinct_days"] == 6 and top["typical_hours"][0]["hour"] == 2
    assert [w["id"] for w in out["worsening"]] == [21]


# --- trend --------------------------------------------------------------------------


@respx.mock
async def test_get_sensor_trend_projects_to_limit(prtg_env: None) -> None:
    from .test_analysis import ole

    start = datetime.now().replace(minute=0, second=0, microsecond=0) - timedelta(days=4)
    hist = []
    for h in range(96):
        value = 60 + 0.25 * h  # +6 %/day
        hist.append(
            {
                "datetime": "x",
                "datetime_raw": ole(start + timedelta(hours=h)),
                "Free Space (%)": f"{value:.2f} %",
                "Free Space (%)_raw": value * 1000,
                "coverage": "100 %",
            }
        )
    respx.get(f"{BASE}/api/historicdata.json").respond(json={"histdata": hist})
    respx.get(f"{BASE}/api/table.json").mock(
        side_effect=_table_router(
            {
                "channels": lambda r: (
                    [{"objid": 2, "name": "Free Space"}, {"objid": -4, "name": "Downtime"}],
                    2,
                )
            }
        )
    )
    respx.get(f"{BASE}/api/getobjectproperty.htm").mock(
        side_effect=_prop_router(
            {
                (5, 2, "limitmode"): "1",
                (5, 2, "limitmaxwarning"): "90",
                (5, 2, "limitmaxerror"): "95",
            }
        )
    )
    out = await _call(_app(Mode.READ), "get_sensor_trend", sensor=5, days=4)
    ch = out["channels"][0]
    assert ch["channel"] == "Free Space (%)" and ch["unit"] == "%"
    assert ch["direction"] == "rising" and ch["slope_per_day"] == 6.0
    assert ch["limits"] == {"max_warning": 90.0, "max_error": 95.0}
    assert ch["projected_crossing"]["limit"] == "max_warning"
    # Last point 83.75 %, rising 0.25 %/h → 90 % in 25 h.
    assert abs(ch["projected_crossing"]["hours"] - 25) < 0.5


# --- notifications --------------------------------------------------------------------

TEMPLATES = (
    [
        {"objid": 301, "name": "Email NOC", "active": "Yes", "active_raw": 1},
        {"objid": 302, "name": "Old SMS", "active": "No", "active_raw": 0},
    ],
    2,
)


def _trig(defined_on: int, state: str, latency: int, on: str) -> dict[str, Any]:
    content = {
        "type": "state",
        "nodest": state,
        "latency": str(latency),
        "onnotificationid": on,
        "objid": str(defined_on),
    }
    return {"objid": defined_on, "content": json.dumps(content)}


@respx.mock
async def test_get_notification_triggers_verdict(prtg_env: None) -> None:
    respx.get(f"{BASE}/api/table.json").mock(
        side_effect=_table_router(
            {
                "sensors": lambda r: ([sensor_row(40, "Ping", "Up", 3)], 1),
                "notifications": lambda r: TEMPLATES,
                "triggers": lambda r: ([_trig(1, "Down", 300, "301|Email NOC")], 1),
            }
        )
    )
    out = await _call(_app(Mode.READ), "get_notification_triggers", object=40)
    assert out["object"]["kind"] == "sensor"
    assert out["triggers"][0]["inherited"] is True
    assert out["down"] == {"notifies_on_down": True, "min_delay_seconds": 300, "templates": [301]}


@respx.mock
async def test_find_unnotified_sensors(prtg_env: None) -> None:
    sensors = [sensor_row(i, f"S{i}", "Up", 3) for i in (1, 2, 3, 4)]
    sensors.append(sensor_row(5, "Paused one", "Paused by User", 7))
    per_sensor = {
        1: [_trig(1, "Down", 0, "301|Email NOC")],  # fine
        2: [_trig(2, "Warning", 0, "301|Email NOC")],  # no Down trigger
        3: [_trig(3, "Down", 0, "302|Old SMS")],  # only a paused template
        4: [_trig(4, "Down", 1800, "301|Email NOC")],  # slow: 30 min
    }

    def triggers(request: httpx.Request) -> Any:
        return per_sensor[int(request.url.params["id"])], 1

    respx.get(f"{BASE}/api/table.json").mock(
        side_effect=_table_router(
            {
                "sensors": lambda r: (sensors, 5),
                "notifications": lambda r: TEMPLATES,
                "triggers": triggers,
            }
        )
    )
    out = await _call(_app(Mode.READ), "find_unnotified_sensors", slow_delay_minutes=10)
    assert out["audited"] == 4  # paused sensor excluded
    assert {s["id"] for s in out["unnotified"]} == {2, 3}
    assert [s["id"] for s in out["slow"]] == [4]
    assert out["inactive_templates"] == [302]


@respx.mock
async def test_find_sensors_without_limits(prtg_env: None) -> None:
    sensors = [sensor_row(i, f"S{i}", "Up", 3) for i in (1, 2, 3)]
    channels = {
        1: [
            {"objid": 0, "name": "Traffic In"},
            {"objid": 1, "name": "Traffic Out"},
            {"objid": -4, "name": "Downtime"},
        ],
        2: [{"objid": 0, "name": "Disk Free"}],
        3: [{"objid": 0, "name": "CPU"}, {"objid": 1, "name": "Memory"}],
    }
    respx.get(f"{BASE}/api/table.json").mock(
        side_effect=_table_router(
            {
                "sensors": lambda r: (sensors, 3),
                "channels": lambda r: (channels[int(r.url.params["id"])], 2),
            }
        )
    )
    prop = respx.get(f"{BASE}/api/getobjectproperty.htm").mock(
        side_effect=_prop_router(
            {
                (1, 0, "limitmode"): "0",
                (1, 1, "limitmode"): "0",  # none limited
                (2, 0, "limitmode"): "1",  # fully limited
                (3, 0, "limitmode"): "1",
                (3, 1, "limitmode"): "0",  # partial
            }
        )
    )
    out = await _call(_app(Mode.READ), "find_sensors_without_limits")
    assert [s["id"] for s in out["no_limits"]] == [1]
    assert out["no_limits"][0]["unlimited"] == ["Traffic In", "Traffic Out"]
    assert [s["id"] for s in out["partial"]] == [3] and out["partial"][0]["unlimited"] == ["Memory"]
    assert out["fully_limited"] == 1
    assert all(int(c.request.url.params["subid"]) >= 0 for c in prop.calls)  # Downtime skipped


@respx.mock
async def test_without_limits_channel_budget(prtg_env: None) -> None:
    sensors = [sensor_row(i, f"S{i}", "Up", 3) for i in (1, 2)]
    respx.get(f"{BASE}/api/table.json").mock(
        side_effect=_table_router(
            {
                "sensors": lambda r: (sensors, 2),
                "channels": lambda r: ([{"objid": c, "name": f"c{c}"} for c in range(3)], 3),
            }
        )
    )
    respx.get(f"{BASE}/api/getobjectproperty.htm").mock(side_effect=_prop_router({}))
    out = await _call(_app(Mode.READ), "find_sensors_without_limits", max_channel_checks=4)
    assert out["status"] == "incomplete" and len(out["not_checked"]) == 1
