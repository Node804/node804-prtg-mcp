"""PRTG API v2: the pure model (prtg_mcp.v2) and v2-first tools with v1 fallback.

Object shapes are taken from a live PRTG 26.4 (application server 0.381),
anonymised.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
import respx
from node804_mcp_toolkit import Mode, ModeGate, TlsConfig, open_sink

from prtg_mcp import v2
from prtg_mcp.analysis import clock_offset
from prtg_mcp.client import PRTGClient, get_client
from prtg_mcp.server import build_server

from .conftest import API_KEY, BASE, sensor_row

V2 = "https://prtg.test:1616/api/v2"
NOW = datetime(2026, 12, 7, 18, 0, tzinfo=UTC)
EST = timedelta(hours=-5)


def v2_sensor(
    sid: int,
    name: str,
    status: str = "UP",
    *,
    device: str = "core-sw-01",
    lastup: str | None = "2026-12-07T17:00:00Z",
    since: str = "2026-12-07T17:01:00Z",
    message: str = "OK",
    kind: str = "ping",
    kind_name: str = "Ping",
) -> dict[str, Any]:
    return {
        "basic": {
            "name": name,
            "parenttags": ["core"],
            "priority": "3",
            "tags": ["pingsensor"],
        },
        "downtimetotal": 100,
        "id": str(sid),
        "kind": kind,
        "kind_name": kind_name,
        "lastdown": "2026-12-07T17:59:00Z",
        "lastup": lastup,
        "message": message,
        "name": name,
        "parent": {"id": "2001", "name": device, "type": "REFERENCED_DEVICE"},
        "path": [
            {"id": "0", "name": "Root", "type": "REFERENCED_ROOT"},
            {"id": "1", "name": "Local Probe", "type": "REFERENCED_PROBE"},
            {"id": "50", "name": "Core", "type": "REFERENCED_GROUP"},
            {"id": "2001", "name": device, "type": "REFERENCED_DEVICE"},
        ],
        "status": status,
        "status_since": since,
        "uptimetotal": 9900,
    }


def v2_channel(sid: int, value: float | int, unit: str = "msec", lookup: bool = False) -> Any:
    return {
        "basic": {
            "displayunit": unit,
            "name": "Ping Time",
            "unittype": "LOOKUP" if lookup else "TIME",
        },
        "id": f"{sid}.0",
        "last_measurement": {"display_value": value, "value": value},
        "parent": {"id": str(sid), "type": "REFERENCED_SENSOR"},
        "primary": True,
    }


def _app(mode: Mode = Mode.READ) -> Any:
    return build_server(
        ModeGate(mode=mode, env_var="PRTG_MODE"), TlsConfig(verify=False), open_sink(env={})
    )


async def _call(name: str, **kwargs: Any) -> Any:
    _content, structured = await _app().call_tool(name, kwargs)
    return structured.get("result", structured) if isinstance(structured, dict) else structured


@pytest.fixture
def v2_env(prtg_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRTG_API", "auto")

    async def est(self: PRTGClient) -> timedelta:
        return EST  # the PRTG server's clock; tested on its own below

    monkeypatch.setattr(PRTGClient, "server_offset", est)


# --- model -------------------------------------------------------------------


def test_status_tokens_map_to_v1_codes() -> None:
    assert v2.status_code("DOWN") == 5
    assert v2.status_code("PAUSED_BY_USER") == 7
    assert v2.status_code("PAUSED_BY_PARENT") == 7
    assert v2.status_code("CONNECTED") == 3
    assert v2.status_code("partialdown") == 14
    assert v2.status_code("NOT_A_STATE") is None


def test_status_filter_and_paused_is_client_side() -> None:
    assert v2.status_filter([5, 4]) == "(status = down or status = warning)"
    # "paused by parent" has no filter token: no server-side filter at all.
    assert v2.status_filter([7, 8, 9, 12]) is None
    assert v2.status_filter([]) is None


def test_quote_escapes() -> None:
    assert v2.quote('a "b" \\c') == '"a \\"b\\" \\\\c"'
    assert v2.id_filter([1, 2], "parentid") == '(parentid = "1" or parentid = "2")'


def test_normalize_sensor_matches_v1_shape() -> None:
    row = v2.normalize_object(
        v2_sensor(9, "Ping", "DOWN", lastup="2026-12-07T15:00:00Z", message="<b>timeout</b>"),
        "sensor",
        now=NOW,
    )
    assert row["id"] == 9 and row["status"] == "Down" and row["status_code"] == 5
    assert (
        row["device"] == "core-sw-01" and row["group"] == "Core" and row["probe"] == "Local Probe"
    )
    assert row["tags"] == ["pingsensor", "core"]  # inherited tags merged, as in v1
    # Down since the last time it was up (not status_since).
    assert row["down_seconds"] == 3 * 3600 and row["down_for"] == "3 h"
    assert row["message_untrusted"] == "timeout"
    assert row["uptime_pct"] == 99.0
    assert row["last_up"] == "2026-12-07T15:00:00Z"  # no offset known: UTC


def test_times_in_prtg_server_zone() -> None:
    row = v2.normalize_object(v2_sensor(9, "Ping"), "sensor", now=NOW, offset=EST)
    assert row["last_up"] == "2026-12-07T12:00:00-05:00"
    assert row["last_down"] == "2026-12-07T12:59:00-05:00"
    assert v2.local_time("not a time", EST) == "not a time"
    india = timedelta(hours=5, minutes=30)
    assert v2.format_time(NOW, india) == "2026-12-07T23:30:00+05:30"


def test_clock_offset_from_prtg_clock() -> None:
    utc = datetime(2026, 12, 7, 18, 45, 3)
    assert clock_offset("12/7/2026 1:45:00 PM", utc) == EST
    assert clock_offset("07.12.2026 19:45:01", utc) == timedelta(hours=1)
    assert clock_offset("garbage", utc) is None
    assert clock_offset(None, utc) is None


def test_normalize_group_falls_back_to_probe_and_probe_status() -> None:
    sensor = v2_sensor(9, "Ping")
    sensor["path"] = [p for p in sensor["path"] if p["type"] != "REFERENCED_GROUP"]
    assert v2.normalize_object(sensor, "sensor", now=NOW)["group"] == "Local Probe"
    probe = v2.normalize_object(
        {"id": "1", "name": "Local Probe", "status": "CONNECTED", "basic": {"active": "1"}},
        "probe",
    )
    assert probe["status"] == "Up" and probe["condition"] == "Connected" and probe["active"] is True
    gone = v2.normalize_object({"id": "2", "name": "Remote", "status": "DISCONNECTED"}, "probe")
    assert gone["status_code"] == 6 and gone["condition"] == "Disconnected"


def test_paused_by_parent_wording() -> None:
    row = v2.normalize_object(v2_sensor(9, "x", "PAUSED_BY_PARENT"), "sensor", now=NOW)
    assert row["status"] == "Paused (paused by parent)" and row["status_code"] == 7
    assert "down_seconds" not in row


def test_device_counts_from_summary() -> None:
    row = v2.normalize_object(
        {
            "id": "2001",
            "name": "sw",
            "status": "UP",
            "basic": {"host": "10.0.0.1"},
            "sensor_status_summary": {
                "calculated_status": "DOWN",
                "total": 5,
                "down": 1,
                "paused_by_user": 1,
                "paused_by_parent": 2,
            },
        },
        "device",
    )
    # The device's own status (as v1), not the sensor rollup.
    assert row["status"] == "Up" and row["host"] == "10.0.0.1"
    assert row["sensors_total"] == 5 and row["sensors_down"] == 1 and row["sensors_paused"] == 3


def test_matches_is_substring_and_case_insensitive() -> None:
    row = v2.normalize_object(v2_sensor(9, "Disk Free C:"), "sensor", now=NOW)
    assert v2.matches(row, name="disk", group="cor", type="PING")
    assert v2.matches(row, tags="core")
    assert not v2.matches(row, device="nas")


def test_channel_value_lookup_and_rounding() -> None:
    assert (
        v2.channel_value(
            {"last_measurement": {"display_value": 84.60054}, "basic": {"displayunit": "%"}}
        )
        == "84.6 %"
    )
    assert (
        v2.channel_value(
            {
                "last_measurement": {"value": 3, "lookup_text": ["Failed"]},
                "unit": {"display_unit": ""},
            }
        )
        == "Failed"
    )
    assert v2.channel_value({}) is None


def test_shape_timeseries_window_and_names() -> None:
    table = [
        ["Time UTC±0", "9.0", "9.1"],
        ["2026-12-07T16:00:00Z", 1, 2.5],
        ["2026-12-07T17:00:00Z", 3, None],
        ["2026-12-07T19:00:00Z", 9, 9],
    ]
    rows = v2.shape_timeseries(
        table,
        {"9.0": "Ping Time"},
        start=NOW - timedelta(hours=1, minutes=30),
        end=NOW,
    )
    assert rows == [{"datetime": "2026-12-07T17:00:00Z", "Ping Time": 3.0, "9.1": None}]
    local = v2.shape_timeseries(table, {}, start=NOW - timedelta(hours=2), end=NOW, offset=EST)
    assert local[0]["datetime"] == "2026-12-07T11:00:00-05:00"  # 16:00Z
    stats = v2.series_stats(v2.shape_timeseries(table, {}, start=NOW - timedelta(days=1), end=NOW))
    assert stats["9.0"] == {"min": 1.0, "max": 3.0, "avg": 2.0, "samples": 2}


def test_timeseries_points_hours_since_start() -> None:
    table = [
        ["Time UTC±0", "9.0", "9.1"],
        ["2026-12-07T15:00:00Z", 1, "x"],
        ["2026-12-07T16:00:00Z", 2, 4],
        ["2026-12-07T18:00:00Z", 3, None],
    ]
    points = v2.timeseries_points(table, NOW - timedelta(hours=2))
    assert points == {"9.0": [(0.0, 2.0), (2.0, 3.0)], "9.1": [(0.0, 4.0)]}
    assert v2.timeseries_points([], NOW) == {}


def test_pick_dataset() -> None:
    assert v2.pick_dataset(NOW - timedelta(hours=3), NOW) == "live"
    assert v2.pick_dataset(NOW - timedelta(days=1), NOW) == "short"
    assert v2.pick_dataset(NOW - timedelta(days=30), NOW) == "medium"
    assert v2.pick_dataset(NOW - timedelta(days=400), NOW) is None


def test_human_duration() -> None:
    assert v2.human_duration(45) == "45 s"
    assert v2.human_duration(3 * 86400 + 4 * 3600 + 5) == "3 d 4 h"


# --- tools: v2 first -----------------------------------------------------------


def _mock_sensor_list(sensors: list[dict[str, Any]], channels: list[dict[str, Any]]) -> Any:
    route = respx.get(f"{V2}/experimental/sensors").mock(
        return_value=httpx.Response(200, json=sensors, headers={"X-Total-Count": str(len(sensors))})
    )
    respx.get(f"{V2}/experimental/channels").mock(
        return_value=httpx.Response(
            200, json=channels, headers={"X-Total-Count": str(len(channels))}
        )
    )
    return route


@respx.mock
async def test_list_sensors_uses_v2_with_client_side_filters(v2_env: None) -> None:
    route = _mock_sensor_list(
        [v2_sensor(12, "Ping b"), v2_sensor(11, "Ping a"), v2_sensor(13, "HTTP", device="web")],
        [v2_channel(11, 4), v2_channel(12, 7)],
    )
    v1 = respx.get(f"{BASE}/api/table.json")
    out = await _call("list_sensors", statuses=["down", "up"], pattern="ping")
    assert out["api"] == "v2" and not v1.called
    assert out["total"] == 2 and [i["id"] for i in out["items"]] == [11, 12]  # sorted by id
    assert out["items"][0]["last_value"] == "4 msec"
    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert "apitoken" not in str(request.url)
    assert request.url.params["filter"] == "(status = down or status = partialdown or status = up)"
    assert request.url.params["include"] == "path"


@respx.mock
async def test_paused_filters_client_side(v2_env: None) -> None:
    route = _mock_sensor_list(
        [
            v2_sensor(1, "a", "PAUSED_BY_PARENT"),
            v2_sensor(2, "b", "UP"),
            v2_sensor(3, "c", "PAUSED_BY_USER"),
        ],
        [],
    )
    out = await _call("list_sensors", statuses=["paused"])
    assert out["api"] == "v2" and [i["id"] for i in out["items"]] == [1, 3]
    assert "filter" not in route.calls.last.request.url.params


@respx.mock
async def test_lookup_channel_value_comes_from_sensor_data(v2_env: None) -> None:
    _mock_sensor_list([v2_sensor(9, "Disk", "DOWN")], [v2_channel(9, 3, unit="", lookup=True)])
    respx.get(f"{V2}/sensors/9/data").respond(
        json=[
            {
                "channel": {"id": "9.0", "name": "Disk Status"},
                "last_measurement": {"value": 3, "lookup_text": ["Failed"]},
                "unit": {"display_unit": ""},
            }
        ]
    )
    out = await _call("list_sensors")
    assert out["items"][0]["last_value"] == "Failed"


@respx.mock
async def test_v2_down_falls_back_to_v1_and_cools_down(v2_env: None) -> None:
    route = respx.get(f"{V2}/experimental/sensors").mock(side_effect=httpx.ConnectError("refused"))
    respx.get(f"{BASE}/api/table.json").respond(
        json={"treesize": 1, "sensors": [sensor_row(7, "Ping", "Up", 3)]}
    )
    app = _app()
    _c, first = await app.call_tool("list_sensors", {})
    first = first.get("result", first)
    assert first["api"] == "v1" and first["total"] == 1
    assert first["v2_fallback"].startswith("transport:") and API_KEY not in first["v2_fallback"]
    _c, second = await app.call_tool("list_sensors", {})
    second = second.get("result", second)
    # v2 marked down: the second call goes straight to v1 without trying v2 again.
    assert second["api"] == "v1" and "v2_fallback" not in second
    assert route.call_count == 1


@respx.mock
async def test_bad_v2_filter_falls_back_without_cooldown(v2_env: None) -> None:
    route = respx.get(f"{V2}/experimental/sensors").respond(
        400, json={"code": "INVALID_FILTER", "message": "bad filter"}
    )
    respx.get(f"{BASE}/api/table.json").respond(json={"treesize": 0, "sensors": []})
    app = _app()
    for _ in range(2):
        _c, out = await app.call_tool("list_sensors", {})
        out = out.get("result", out)
        assert out["api"] == "v1" and "INVALID_FILTER" in out["v2_fallback"]
    assert route.call_count == 2  # a request problem, not an outage: v2 is tried again


@respx.mock
async def test_v2_only_mode_reports_the_error(
    prtg_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRTG_API", "v2")
    respx.get(f"{V2}/experimental/sensors").respond(
        401, json={"code": "AUTH_FAILED", "message": "no"}
    )
    v1 = respx.get(f"{BASE}/api/table.json")
    out = await _call("list_sensors")
    assert out["error_kind"] == "auth" and not v1.called


@respx.mock
async def test_v1_mode_never_calls_v2(prtg_env: None) -> None:
    v2_route = respx.get(f"{V2}/experimental/sensors")
    respx.get(f"{BASE}/api/table.json").respond(json={"treesize": 0, "sensors": []})
    out = await _call("list_sensors")
    assert out["api"] == "v1" and not v2_route.called


@respx.mock
async def test_get_sensor_v2_with_channels(v2_env: None) -> None:
    route = _mock_sensor_list([v2_sensor(9, "Ping", "DOWN")], [v2_channel(9, 12)])
    respx.get(f"{V2}/sensors/9/data").respond(
        json=[
            {
                "channel": {"id": "9.0", "name": "Ping Time"},
                "last_measurement": {"display_value": 12},
                "unit": {"display_unit": "msec"},
            }
        ]
    )
    out = await _call("get_sensor", sensor="9")
    assert out["api"] == "v2" and out["sensor"]["last_value"] == "12 msec"
    assert out["channels"] == [
        {"id": 0, "name": "Ping Time", "last_value": "12 msec", "unit": "msec"}
    ]
    assert route.calls[0].request.url.params["filter"] == 'id = "9"'


@respx.mock
async def test_get_sensor_v2_ambiguous_name(v2_env: None) -> None:
    _mock_sensor_list([v2_sensor(1, "Ping"), v2_sensor(2, "Ping", device="b")], [])
    out = await _call("get_sensor", sensor="Ping")
    assert out["error_kind"] == "ambiguous" and len(out["candidates"]) == 2


@respx.mock
async def test_history_v2_dataset_and_explicit_average_uses_v1(v2_env: None) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    at = now - timedelta(minutes=30)
    stamp = at.isoformat().replace("+00:00", "Z")
    respx.get(f"{V2}/sensors/9/data").respond(
        json=[{"channel": {"id": "9.0", "name": "Ping Time"}, "unit": {"display_unit": "msec"}}]
    )
    ts = respx.get(f"{V2}/experimental/timeseries/9/live").respond(
        json=[["Time UTC±0", "9.0"], [stamp, 5]]
    )
    out = await _call("get_sensor_history", sensor=9, hours=2)
    assert out["api"] == "v2" and out["dataset"] == "live" and ts.called
    local = at.astimezone(timezone(EST)).isoformat()
    assert out["rows"] == [{"datetime": local, "Ping Time": 5.0}]
    assert out["stats"]["_units"] == {"Ping Time": "msec"}
    assert out["end"].endswith("-05:00") and "PRTG server's local time" in out["time_note"]

    # A naive start/end is PRTG server time: 13:00 EST is 18:00 UTC.
    end_local = (now - timedelta(minutes=10)).astimezone(timezone(EST)).replace(tzinfo=None)
    out = await _call(
        "get_sensor_history",
        sensor=9,
        start=(end_local - timedelta(hours=1)).isoformat(),
        end=end_local.isoformat(),
    )
    assert out["api"] == "v2" and out["rows"] == [{"datetime": local, "Ping Time": 5.0}]

    historic = respx.get(f"{BASE}/api/historicdata.json").respond(json={"histdata": []})
    out = await _call("get_sensor_history", sensor=9, hours=2, average_seconds=60)
    assert out["api"] == "v1" and historic.called and "v2_fallback" not in out


@respx.mock
async def test_sensor_trend_v2_series_with_v1_limits(v2_env: None) -> None:
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    table: list[Any] = [["Time UTC±0", "5.2", "5.3"]]
    for h in range(96):
        stamp = (now - timedelta(hours=95 - h)).isoformat().replace("+00:00", "Z")
        table.append([stamp, 60 + 0.25 * h, 1])  # +6 %/day; 5.3 is a lookup state
    respx.get(f"{V2}/sensors/5/data").respond(
        json=[
            {"channel": {"id": "5.2", "name": "Free Space"}, "unit": {"display_unit": "%"}},
            {
                "channel": {"id": "5.3", "name": "Health"},
                "last_measurement": {"value": 1, "lookup_text": ["OK"]},
            },
        ]
    )
    ts = respx.get(f"{V2}/experimental/timeseries/5/medium").respond(json=table)
    historic = respx.get(f"{BASE}/api/historicdata.json").respond(json={"histdata": []})
    props = {"limitmode": "1", "limitmaxwarning": "90", "limitmaxerror": "95"}

    def prop(request: httpx.Request) -> httpx.Response:
        value = props.get(request.url.params["name"], "(Property not found)")
        return httpx.Response(200, text=f"<prtg><result>{value}</result></prtg>")

    respx.get(f"{BASE}/api/getobjectproperty.htm").mock(side_effect=prop)
    out = await _call("get_sensor_trend", sensor=5, days=14)
    assert out["api"] == "v2" and out["dataset"] == "medium" and ts.called
    assert not historic.called  # no v1 historic-data call (5 per minute limit)
    assert [c["channel"] for c in out["channels"]] == ["Free Space"]  # lookup skipped
    ch = out["channels"][0]
    assert ch["unit"] == "%" and ch["direction"] == "rising" and ch["slope_per_day"] == 6.0
    assert ch["limits"] == {"max_warning": 90.0, "max_error": 95.0}
    assert abs(ch["projected_crossing"]["hours"] - 25) < 0.5
    assert out["window"]["end"].endswith("-05:00")

    short = respx.get(f"{V2}/experimental/timeseries/5/short").respond(json=table)
    out = await _call("get_sensor_trend", sensor=5, days=2, channel="free")
    assert out["dataset"] == "short" and short.called


@respx.mock
async def test_server_offset_reads_prtg_clock_and_caches(prtg_env: None) -> None:
    utc = datetime.now(UTC) + timedelta(hours=-5)
    clock = f"{utc.month}/{utc.day}/{utc.year} {utc.strftime('%I:%M:%S %p').lstrip('0')}"
    status = respx.get(f"{BASE}/api/getstatus.htm").respond(json={"Clock": clock})
    client = get_client(None, tls=TlsConfig(verify=False))
    assert isinstance(client, PRTGClient)
    assert await client.server_offset() == EST
    assert await client.server_offset() == EST
    assert status.call_count == 1  # cached
    await client.aclose()


@respx.mock
async def test_server_offset_unreadable_keeps_utc(prtg_env: None) -> None:
    respx.get(f"{BASE}/api/getstatus.htm").respond(status_code=500)
    client = get_client(None, tls=TlsConfig(verify=False))
    assert isinstance(client, PRTGClient)
    assert await client.server_offset() is None
    await client.aclose()


@respx.mock
async def test_health_summary_v2_checks(v2_env: None) -> None:
    respx.get(f"{V2}/experimental/sensors").respond(
        json=[
            v2_sensor(3, "Ping", "DOWN", lastup="2026-12-07T10:00:00Z"),
            v2_sensor(4, "HTTP", "WARNING"),
        ],
        headers={"X-Total-Count": "2"},
    )
    respx.get(f"{V2}/experimental/channels").respond(json=[], headers={"X-Total-Count": "0"})
    respx.get(f"{V2}/experimental/probes").respond(
        json=[
            {"id": "1", "name": "Local Probe", "status": "CONNECTED"},
            {"id": "2", "name": "Branch", "status": "DISCONNECTED"},
        ],
        headers={"X-Total-Count": "2"},
    )
    respx.get(f"{V2}/sensor-status-summary").respond(
        json={
            "total": 10,
            "up": 6,
            "down": 1,
            "warning": 1,
            "paused_by_user": 1,
            "paused_by_parent": 1,
        }
    )
    respx.get(f"{BASE}/api/getstatus.htm").respond(json={"Version": "26.4"})
    out = await _call("get_health_summary")
    assert out["api"] == {"sensors": "v2", "probes": "v2", "paused": "v2", "system": "v1"}
    assert out["counts"]["down"] == 1 and out["counts"]["warning"] == 1
    assert out["paused_sensors"] == 2 and out["sensor_totals"]["total"] == 10
    assert [p["name"] for p in out["probe_problems"]] == ["Branch"]
    assert out["problems"][0]["id"] == 3


@respx.mock
async def test_check_connectivity_reports_v2(v2_env: None) -> None:
    respx.get(f"{BASE}/api/getstatus.htm").respond(json={"Version": "26.4", "ReadOnlyUser": "true"})
    respx.get(f"{BASE}/api/table.json").respond(
        json={"treesize": 1, "probenode": [], "sensors": []}
    )
    respx.get(f"{V2}/version").respond(
        json={"prtg_version": "26.4.126", "application_server_version": "0.381"}
    )
    respx.get(f"{V2}/objects/count").respond(json={"sensors": 5, "devices": 2})
    out = await _call("check_connectivity")
    assert out["api_v2"]["reachable"] is True and out["api_v2"]["objects"]["sensors"] == 5


@respx.mock
async def test_check_connectivity_v2_unreachable(v2_env: None) -> None:
    respx.get(f"{BASE}/api/getstatus.htm").respond(json={"Version": "26.4"})
    respx.get(f"{BASE}/api/table.json").respond(
        json={"treesize": 1, "probenode": [], "sensors": []}
    )
    respx.get(f"{V2}/version").mock(side_effect=httpx.ConnectError("reset"))
    out = await _call("check_connectivity")
    assert out["reachable"] is True
    assert out["api_v2"]["reachable"] is False and out["api_v2"]["error_kind"] == "transport"


async def test_server_status_shows_api_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRTG_API", "auto")
    out = await _call("server_status")
    assert out["api"] == "auto"
