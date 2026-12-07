"""Notification tools and coverage audits.

* ``list_notification_templates`` — what notifications exist and whether they are active.
* ``get_notification_triggers`` — every trigger that applies to an object
  (own + inherited) and whether a Down there notifies anyone, after how long.
* ``find_unnotified_sensors`` — sensors whose Down would notify nobody, or only
  after a long delay.
* ``find_sensors_without_limits`` — sensors whose channels have no limits, so
  they can only alarm on a failed scan, never on a bad value.

The audits make one or more requests per sensor (PRTG v1 has no bulk trigger
or channel-limit query). They are scoped and capped, and the client limits
concurrent requests (``PRTG_MAX_CONCURRENCY``).
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Final

from node804_mcp_toolkit import Mode, Pattern
from pydantic import Field

from ..client import PRTGClient, PRTGError
from ..notifications import down_coverage, parse_trigger
from ..prtg import (
    CHANNEL_COLUMNS,
    PAUSED,
    SENSOR_COLUMNS,
    clean_text,
    normalize_row,
    sub_filter,
)
from ._common import (
    ObjectRef,
    ServerParam,
    ToolContext,
    call,
    channel_limits,
    resolve_one,
)
from .patterns import ScopeParam, _scope_id

TEMPLATE_COLUMNS: Final = "objid,name,active,tags"
TRIGGER_KINDS: Final = ["sensor", "device", "group", "probe"]

SensorTypeParam = Annotated[
    str | None, Field(description="Only sensor types containing this text (snmp, wmi, http…).")
]
MaxSensorsParam = Annotated[
    int,
    Field(
        ge=1,
        le=2000,
        description="Sensors to audit (one or more requests each). The result says when capped.",
    ),
]


async def _templates(client: PRTGClient) -> list[dict[str, Any]]:
    rows, _ = await client.table("notifications", TEMPLATE_COLUMNS, count=1000)
    out = []
    for row in rows:
        norm = normalize_row(row)
        active = row.get("active_raw", row.get("active"))
        norm["active"] = active not in (False, 0, "0", "false", "False")
        out.append(norm)
    return out


async def _triggers(client: PRTGClient, object_id: int) -> list[dict[str, Any]]:
    rows, _ = await client.table("triggers", "content,objid", object_id=object_id, count=500)
    parsed = [parse_trigger(r, object_id) for r in rows]
    return [t for t in parsed if t is not None]


async def _scope_sensors(
    client: PRTGClient,
    scope_id: int | None,
    sensor_type: str | None,
    pattern: str | None,
    include_paused: bool,
    max_sensors: int,
) -> tuple[list[dict[str, Any]], int]:
    filters: list[tuple[str, str | int | float]] = []
    if sensor_type:
        filters.append(sub_filter("type", sensor_type))
    if pattern:
        filters.append(sub_filter("name", pattern))
    rows, total = await client.table(
        "sensors", SENSOR_COLUMNS, filters=filters, object_id=scope_id, count=max_sensors
    )
    sensors = [normalize_row(r) for r in rows]
    if not include_paused:
        sensors = [s for s in sensors if s.get("status_code") not in PAUSED]
    return sensors, total


def _capped(total: int, audited: int) -> dict[str, Any]:
    if total > audited:
        return {
            "capped": True,
            "capped_note": f"Audited {audited} of {total} sensors in scope; narrow the scope or raise max_sensors.",
        }
    return {}


def register_notification_tools(ctx: ToolContext) -> None:
    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def list_notification_templates(
        server: ServerParam = None,
        pattern: Pattern = None,
    ) -> dict[str, Any]:
        """Notification templates (email, SMS, push, webhook…) with active/paused state.

        A trigger that points only at a paused template notifies nobody.
        """

        async def run(client: PRTGClient) -> dict[str, Any]:
            templates = await _templates(client)
            if pattern:
                templates = [
                    t for t in templates if pattern.lower() in str(t.get("name", "")).lower()
                ]
            return {
                "count": len(templates),
                "inactive": sum(1 for t in templates if not t["active"]),
                "templates": templates,
            }

        return await call(ctx, server, run)

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def get_notification_triggers(
        object: Annotated[
            ObjectRef, Field(description="Sensor/device/group/probe id, or its exact name.")
        ],
        server: ServerParam = None,
    ) -> dict[str, Any]:
        """Every notification trigger that applies to an object (own and inherited),
        plus a verdict: would a Down here notify anyone, and after what delay?

        delay_seconds is how long the state must last before notifying — outages
        shorter than that are never notified (see find_flapping_sensors).
        """

        async def run(client: PRTGClient) -> dict[str, Any]:
            found = await resolve_one(client, object, TRIGGER_KINDS)
            if isinstance(found, dict):
                return found
            kind, raw = found
            object_id = int(raw["objid"])
            triggers, templates = await asyncio.gather(
                _triggers(client, object_id), _templates(client)
            )
            inactive = {t["id"] for t in templates if not t["active"] and "id" in t}
            names = {t["id"]: t.get("name") for t in templates if "id" in t}
            for t in triggers:
                for key in ("on", "off", "escalation"):
                    ref = t.get(key)
                    if ref and ref["id"] in inactive:
                        ref["template_paused"] = True
                    if ref and not ref.get("name"):
                        ref["name"] = names.get(ref["id"])
            row = normalize_row(raw)
            return {
                "object": {"kind": kind, "id": object_id, "name": row.get("name")},
                "triggers": triggers,
                "down": down_coverage(triggers, inactive_templates=inactive),
            }

        return await call(ctx, server, run)

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def find_unnotified_sensors(
        server: ServerParam = None,
        scope: ScopeParam = None,
        sensor_type: SensorTypeParam = None,
        pattern: Pattern = None,
        slow_delay_minutes: Annotated[
            float,
            Field(
                ge=0,
                le=1440,
                description="Also flag sensors whose Down notifies only after this long.",
            ),
        ] = 10,
        include_paused: bool = False,
        max_sensors: MaxSensorsParam = 200,
    ) -> dict[str, Any]:
        """Sensors whose Down would notify nobody (no Down state trigger with an
        active template, own or inherited), and sensors that notify only after a
        long delay. One request per sensor — scope it (group/device) on big installs.
        """

        async def run(client: PRTGClient) -> dict[str, Any]:
            scope_id = await _scope_id(client, scope)
            if isinstance(scope_id, dict):
                return scope_id
            sensors, total = await _scope_sensors(
                client, scope_id, sensor_type, pattern, include_paused, max_sensors
            )
            templates = await _templates(client)
            inactive = {t["id"] for t in templates if not t["active"] and "id" in t}

            async def audit(sensor: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | str]:
                try:
                    triggers = await _triggers(client, sensor["id"])
                except PRTGError as err:
                    return sensor, err.message
                return sensor, down_coverage(triggers, inactive_templates=inactive)

            results = await asyncio.gather(*(audit(s) for s in sensors))
            unnotified, slow, failed = [], [], []
            for sensor, verdict in results:
                base = {
                    k: sensor[k]
                    for k in ("id", "name", "device", "group", "type", "status")
                    if k in sensor
                }
                if isinstance(verdict, str):
                    failed.append({**base, "error": verdict})
                elif not verdict["notifies_on_down"]:
                    unnotified.append({**base, "reason": verdict["reason"]})
                elif verdict["min_delay_seconds"] >= slow_delay_minutes * 60 > 0:
                    slow.append({**base, "min_delay_seconds": verdict["min_delay_seconds"]})
            slow.sort(key=lambda s: -s["min_delay_seconds"])
            out: dict[str, Any] = {
                "audited": len(sensors),
                "unnotified_count": len(unnotified),
                "slow_count": len(slow),
                "unnotified": unnotified,
                "slow": slow,
                "inactive_templates": sorted(inactive),
                **_capped(total, len(sensors)),
            }
            if failed:
                out["failed"] = failed
                out["status"] = "incomplete"
            return out

        return await call(ctx, server, run)

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def find_sensors_without_limits(
        server: ServerParam = None,
        scope: ScopeParam = None,
        sensor_type: SensorTypeParam = None,
        pattern: Pattern = None,
        include_paused: bool = False,
        max_sensors: MaxSensorsParam = 50,
        max_channel_checks: Annotated[
            int, Field(ge=1, le=5000, description="Upper bound on per-channel lookups.")
        ] = 400,
    ) -> dict[str, Any]:
        """Sensors with no channel limits: they go Down only when the scan fails,
        never when a value is bad (disk 99% full, latency 2 s, 0 bps on an uplink).

        Lists sensors with no limited channel, and sensors where only some
        channels are limited. One request per channel (PRTG v1 has no bulk
        query) — scope it and use sensor_type (e.g. snmp, disk, traffic).
        System channels such as Downtime are skipped.
        """

        async def run(client: PRTGClient) -> dict[str, Any]:
            scope_id = await _scope_id(client, scope)
            if isinstance(scope_id, dict):
                return scope_id
            sensors, total = await _scope_sensors(
                client, scope_id, sensor_type, pattern, include_paused, max_sensors
            )
            budget = {"left": max_channel_checks}
            skipped_budget: list[int] = []

            async def audit(sensor: dict[str, Any]) -> dict[str, Any]:
                base = {k: sensor[k] for k in ("id", "name", "device", "type") if k in sensor}
                try:
                    rows, _ = await client.table(
                        "channels", CHANNEL_COLUMNS, object_id=sensor["id"], count=200
                    )
                    channels = [
                        (r["objid"], clean_text(r.get("name") or ""))
                        for r in rows
                        if isinstance(r.get("objid"), int) and r["objid"] >= 0
                    ]
                    if len(channels) > budget["left"]:
                        skipped_budget.append(sensor["id"])
                        return {**base, "skipped": "channel budget exhausted"}
                    budget["left"] -= len(channels)
                    modes = await asyncio.gather(
                        *(
                            channel_limits(client, sensor["id"], cid, values=False)
                            for cid, _ in channels
                        )
                    )
                except PRTGError as err:
                    return {**base, "error": err.message}
                limited = [n for (_, n), m in zip(channels, modes, strict=True) if m["enabled"]]
                unknown = [
                    n for (_, n), m in zip(channels, modes, strict=True) if m["enabled"] is None
                ]
                unlimited = [
                    n for (_, n), m in zip(channels, modes, strict=True) if m["enabled"] is False
                ]
                return {
                    **base,
                    "channels": len(channels),
                    "limited": limited,
                    "unlimited": unlimited,
                    "unknown": unknown,
                }

            results = await asyncio.gather(*(audit(s) for s in sensors))
            none_limited, partial, failed = [], [], []
            fully = 0
            for r in results:
                if "error" in r or "skipped" in r:
                    failed.append(r)
                elif r["channels"] and not r["limited"] and not r["unknown"]:
                    none_limited.append(
                        {k: v for k, v in r.items() if k not in ("limited", "unknown")}
                    )
                elif r["unlimited"]:
                    partial.append({k: v for k, v in r.items() if k != "unknown"})
                else:
                    fully += 1
            out: dict[str, Any] = {
                "audited": len(sensors),
                "no_limits_count": len(none_limited),
                "partial_count": len(partial),
                "fully_limited": fully,
                "no_limits": none_limited,
                "partial": partial,
                "note": (
                    "Not every channel needs a limit (e.g. counters, informational values). "
                    "Prioritise capacity and latency channels."
                ),
                **_capped(total, len(sensors)),
            }
            if failed:
                out["not_checked"] = failed
                out["status"] = "incomplete"
            return out

        return await call(ctx, server, run)


__all__ = ["register_notification_tools"]
