"""Read-only live check against a real PRTG server.

Two parts:

1. **Format probes** — raw API replies for every assumption the unit tests
   could only mock (Bearer auth, getstatus fields, message-log status text and
   timestamps, trigger JSON, notification templates, probe ``condition``,
   ``getobjectproperty`` channel limits, ``filter_drel`` / ``filter_dstart``).
2. **Tool run** — every READ tool through FastMCP with small parameters,
   recording ok / error, timing and the shape of the answer.

It always builds the server in READ mode: no pause/resume/acknowledge tool
exists in the process, so nothing in PRTG can change.

Credentials come from the normal server config (``prtg.json`` + keychain, or
``PRTG_HOST`` + ``PRTG_API_KEY``). The key is never printed or written.

Usage::

    python scripts/live_check.py [report.json] [--server NAME]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from node804_mcp_toolkit import Mode, ModeGate, open_sink, resolve_tls_config

from prtg_mcp.client import PRTGClient, PRTGError, auth_mode, get_client
from prtg_mcp.config.servers import load_server_config
from prtg_mcp.server import build_server


def short(value: Any, limit: int = 300) -> Any:
    text = json.dumps(value, default=str)
    return value if len(text) <= limit else text[:limit] + "…"


async def probe(name: str, coro: Any, report: dict[str, Any]) -> Any:
    started = time.monotonic()
    try:
        result = await coro
        report[name] = {"ok": True, "ms": round((time.monotonic() - started) * 1000), **result}
        return result
    except PRTGError as err:
        report[name] = {"ok": False, **err.as_dict()}
    except Exception as err:  # report, don't crash the whole check
        report[name] = {"ok": False, "error": f"{err.__class__.__name__}: {err}"}
    return None


async def format_probes(client: PRTGClient) -> dict[str, Any]:
    out: dict[str, Any] = {"auth_mode": auth_mode()}

    async def getstatus() -> dict[str, Any]:
        data = await client.get_json("getstatus.htm", [("id", 0)])
        return {
            "keys": sorted(data),
            "Version": data.get("Version"),
            "ReadOnlyUser": data.get("ReadOnlyUser"),
        }

    async def messages() -> dict[str, Any]:
        rows, total = await client.table(
            "messages",
            "objid,datetime,parent,type,name,status,message",
            filters=[("filter_drel", "7days")],
            count=500,
        )
        statuses: dict[str, int] = {}
        types: dict[str, int] = {}
        for r in rows:
            statuses[str(r.get("status"))] = statuses.get(str(r.get("status")), 0) + 1
            types[str(r.get("type"))] = types.get(str(r.get("type")), 0) + 1
        sample = rows[0] if rows else {}
        return {
            "total_7days": total,
            "row_keys": sorted(sample),
            "datetime": sample.get("datetime"),
            "datetime_raw": sample.get("datetime_raw"),
            "datetime_raw_type": type(sample.get("datetime_raw")).__name__,
            "status_raw_example": sample.get("status_raw"),
            "status_values": dict(sorted(statuses.items(), key=lambda kv: -kv[1])[:25]),
            "type_values": dict(sorted(types.items(), key=lambda kv: -kv[1])[:15]),
        }

    async def messages_abs() -> dict[str, Any]:
        end = datetime.now()
        start = end - timedelta(hours=2)
        fmt = "%Y-%m-%d-%H-%M-%S"
        rows, total = await client.table(
            "messages",
            "objid,datetime,status",
            filters=[("filter_dstart", start.strftime(fmt)), ("filter_dend", end.strftime(fmt))],
            count=5,
        )
        _, total_all = await client.table("messages", "objid", count=1)
        return {
            "total_last_2h": total,
            "total_unfiltered": total_all,
            "filter_applied": total < total_all,
            "first": short(rows[:2]),
        }

    async def notifications() -> dict[str, Any]:
        rows, total = await client.table("notifications", "objid,name,active,tags", count=5)
        return {"total": total, "sample": short(rows[:2], 600)}

    async def probes() -> dict[str, Any]:
        rows, total = await client.table(
            "probenode",
            "objid,name,status,condition,active",
            filters=[("filter_basetype", "probe")],
            count=10,
        )
        return {"total": total, "sample": short(rows[:3], 600)}

    async def triggers() -> dict[str, Any]:
        # Root group (id 0) normally carries the default state triggers.
        rows, total = await client.table("triggers", "content,objid", object_id=0, count=10)
        first = rows[0] if rows else {}
        content = first.get("content") or first.get("content_raw")
        return {
            "total_on_root": total,
            "row_keys": sorted(first),
            "content_type": type(content).__name__,
            "content_sample": short(content, 800),
        }

    async def channel_limit() -> dict[str, Any]:
        rows, _ = await client.table(
            "sensors", "objid,name,type", filters=[("filter_type", "@sub(ping)")], count=1
        )
        if not rows:
            rows, _ = await client.table("sensors", "objid,name,type", count=1)
        sensor = rows[0]
        channels, _ = await client.table(
            "channels", "objid,name,lastvalue", object_id=sensor["objid"], count=20
        )
        real = [c for c in channels if isinstance(c.get("objid"), int) and c["objid"] >= 0]
        result: dict[str, Any] = {
            "sensor": {"id": sensor["objid"], "type": sensor.get("type")},
            "channels": short(channels[:4], 500),
        }
        if real:
            cid = real[0]["objid"]
            for prop in ("limitmode", "limitmaxerror", "limitmaxwarning"):
                result[prop] = await client.get_property(sensor["objid"], prop, channel_id=cid)
        return result

    async def historic() -> dict[str, Any]:
        rows, _ = await client.table(
            "sensors", "objid", filters=[("filter_type", "@sub(ping)")], count=1
        )
        if not rows:
            return {"skipped": "no ping sensor"}
        end = datetime.now()
        start = end - timedelta(hours=3)
        fmt = "%Y-%m-%d-%H-%M-%S"
        data = await client.historic(
            [
                ("id", rows[0]["objid"]),
                ("avg", 300),
                ("sdate", start.strftime(fmt)),
                ("edate", end.strftime(fmt)),
                ("usecaption", 1),
            ]
        )
        hist = data.get("histdata") or []
        return {"rows": len(hist), "first": short(hist[:1], 600)}

    for name, coro in (
        ("getstatus", getstatus()),
        ("messages_relative", messages()),
        ("messages_absolute", messages_abs()),
        ("notifications", notifications()),
        ("probes", probes()),
        ("triggers_root", triggers()),
        ("channel_limits", channel_limit()),
        ("historicdata", historic()),
    ):
        await probe(name, coro, out)
    return out


TOOL_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("server_status", {}),
    ("list_servers", {}),
    ("check_connectivity", {}),
    ("get_health_summary", {"max_problems": 10}),
    ("get_alerts", {"pagination": {"limit": 10, "offset": 0}}),
    ("list_sensors", {"pagination": {"limit": 5, "offset": 0}}),
    ("list_devices", {"pagination": {"limit": 5, "offset": 0}}),
    ("list_groups", {"pagination": {"limit": 5, "offset": 0}}),
    ("list_probes", {}),
    ("query_logs", {"since": "today", "pagination": {"limit": 5, "offset": 0}}),
    ("list_notification_templates", {}),
    ("find_flapping_sensors", {"hours": 24, "max_events": 10000}),
    ("find_recurring_alarms", {"days": 14, "max_events": 20000}),
]


def shape(result: Any) -> Any:
    """Keys and list lengths only, plus the first item of lists, trimmed."""
    if isinstance(result, dict):
        out: dict[str, Any] = {}
        for k, v in result.items():
            if isinstance(v, list):
                out[k] = {"len": len(v), "first": short(v[0], 400) if v else None}
            elif isinstance(v, dict):
                out[k] = short(v, 400)
            else:
                out[k] = v
        return out
    return short(result, 400)


async def run_tools(server_name: str | None) -> dict[str, Any]:
    gate = ModeGate(mode=Mode.READ, env_var="PRTG_MODE")
    app = build_server(gate, resolve_tls_config(dict(os.environ), prefix="PRTG"), open_sink(env={}))
    names = {t.name for t in await app.list_tools()}
    assert not names & {"pause_object", "resume_object", "acknowledge_alarm"}, "write tools present"
    results: dict[str, Any] = {}
    first_sensor: Any = None
    first_device: Any = None
    calls = list(TOOL_CALLS)
    for name, args in calls:
        if server_name and name not in ("server_status", "list_servers"):
            args = {**args, "server": server_name}
        started = time.monotonic()
        try:
            _c, structured = await app.call_tool(name, args)
            result = (
                structured.get("result", structured) if isinstance(structured, dict) else structured
            )
            ok = not (isinstance(result, dict) and "error" in result)
            results[name] = {
                "ok": ok,
                "ms": round((time.monotonic() - started) * 1000),
                "shape": shape(result),
            }
            if name == "list_sensors" and ok and result.get("items"):
                first_sensor = result["items"][0]["id"]
            if name == "list_devices" and ok and result.get("items"):
                first_device = result["items"][0]["id"]
        except Exception as err:
            results[name] = {"ok": False, "exception": f"{err.__class__.__name__}: {err}"}

    follow_ups: list[tuple[str, dict[str, Any]]] = []
    if first_sensor is not None:
        follow_ups += [
            ("get_sensor", {"sensor": first_sensor}),
            ("get_sensor_history", {"sensor": first_sensor, "hours": 6, "summary_only": True}),
            ("get_sensor_trend", {"sensor": first_sensor, "days": 3}),
            ("get_notification_triggers", {"object": first_sensor}),
        ]
    if first_device is not None:
        follow_ups += [
            ("get_device", {"device": first_device}),
            ("find_unnotified_sensors", {"scope": first_device, "max_sensors": 25}),
            ("find_sensors_without_limits", {"scope": first_device, "max_sensors": 5}),
        ]
    for name, args in follow_ups:
        if server_name:
            args = {**args, "server": server_name}
        started = time.monotonic()
        try:
            _c, structured = await app.call_tool(name, args)
            result = (
                structured.get("result", structured) if isinstance(structured, dict) else structured
            )
            ok = not (isinstance(result, dict) and "error" in result)
            results[name] = {
                "ok": ok,
                "ms": round((time.monotonic() - started) * 1000),
                "args": args,
                "shape": shape(result),
            }
        except Exception as err:
            results[name] = {"ok": False, "exception": f"{err.__class__.__name__}: {err}"}
    return results


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("report", nargs="?", default="prtg_live_report.json")
    parser.add_argument("--server", default=None)
    args = parser.parse_args()

    load_server_config()
    tls = resolve_tls_config(dict(os.environ), prefix="PRTG")
    client = get_client(args.server, tls=tls)
    if not isinstance(client, PRTGClient):
        print(f"No PRTG server: {client.message}", file=sys.stderr)
        return 2
    print(f"PRTG: {client.server.base_url} (auth={auth_mode()})")

    report: dict[str, Any] = {"server": client.server.base_url, "when": datetime.now().isoformat()}
    report["probes"] = await format_probes(client)
    report["probes"]["auth_used"] = client.auth
    report["tools"] = await run_tools(args.server)

    Path(args.report).write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    for section in ("probes", "tools"):
        print(f"\n== {section}")
        for name, value in report[section].items():
            if not isinstance(value, dict):
                continue
            status = "ok " if value.get("ok") else "ERR"
            detail = "" if value.get("ok") else f"  {value.get('error') or value.get('exception')}"
            print(f"  {status} {name}{detail}")
    print(f"\nAuth used: {client.auth}")
    print(f"Report: {Path(args.report).resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
