"""v2-first plumbing for tools: try API v2, fall back to v1, label which answered.

A tool passes two zero-argument coroutines to :func:`prefer_v2`: the v2 way and
the v1 way. The v2 way may return ``None`` to say "v2 cannot express this
request" (the v1 way then runs without a fallback note). Any ``PRTGError`` from
v2 makes the call fall back to v1 (unless ``PRTG_API=v2``) and the result carries
``v2_fallback`` with the reason. Every result carries ``api``: ``"v2"`` or ``"v1"``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from typing import Any, Final

from ..client import PRTGClient, PRTGError
from ..v2 import channel_unit, channel_value, id_filter, normalize_object, quote, status_filter
from ._common import ObjectRef, as_object_id

V2_PATHS: Final[dict[str, str]] = {
    "sensor": "/experimental/sensors",
    "device": "/experimental/devices",
    "group": "/experimental/groups",
    "probe": "/experimental/probes",
}
V2_INCLUDE: Final[dict[str, str]] = {
    "sensor": "path",
    "device": "path,sensor_status_summary",
    "group": "path,sensor_status_summary",
    "probe": "sensor_status_summary",
}
_ID_CHUNK: Final = 50


async def prefer_v2(
    client: PRTGClient,
    v2_fn: Callable[[], Awaitable[dict[str, Any] | None]],
    v1_fn: Callable[[], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    reason: str | None = None
    if client.v2_usable():
        try:
            result = await v2_fn()
        except PRTGError as err:
            if client.api == "v2":
                raise
            reason = f"{err.kind}: {err.message}"
        else:
            if result is not None:
                return {"api": "v2", **result}
    result = await v1_fn()
    out = {"api": "v1", **result}
    if reason:
        out["v2_fallback"] = reason
    return out


async def v2_objects(
    client: PRTGClient,
    kind: str,
    *,
    codes: Iterable[int] | None = None,
    extra: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Normalised v2 objects of one kind, sorted by id (as v1 lists are). ``(rows, total)``.

    Status is filtered server-side where v2 can express it, else client-side.
    """
    codes = list(codes) if codes is not None else None
    server_status = status_filter(codes) if codes else None
    parts = [p for p in (server_status, extra) if p]
    items, total = await client.v2_list(
        V2_PATHS[kind], filter=" and ".join(parts) or None, include=V2_INCLUDE[kind]
    )
    now = datetime.now(UTC)
    offset = await client.server_offset()
    rows = [normalize_object(o, kind, now=now, offset=offset) for o in items]
    if codes and server_status:
        # The server filtered; drop only rows whose known status disagrees.
        rows = [r for r in rows if r.get("status_code") is None or r["status_code"] in codes]
    elif codes:
        rows = [r for r in rows if r.get("status_code") in codes]
    rows.sort(key=lambda r: r["id"] if isinstance(r.get("id"), int) else -1)
    return rows, len(rows) if codes and not server_status else total


async def attach_last_values(client: PRTGClient, rows: list[dict[str, Any]]) -> None:
    """Fill ``last_value`` on sensor rows from each sensor's primary channel."""
    ids = [r["id"] for r in rows if isinstance(r.get("id"), int)]
    values: dict[int, str] = {}
    lookups: dict[int, str] = {}  # sensor id -> primary channel id (lookup channels)
    for i in range(0, len(ids), _ID_CHUNK):
        chunk = ids[i : i + _ID_CHUNK]
        channels, _ = await client.v2_list(
            "/experimental/channels",
            filter=f"primary = true and {id_filter(chunk, 'parentid')}",
        )
        for channel in channels:
            parent = channel.get("parent")
            sensor_id = parent.get("id") if isinstance(parent, dict) else None
            if sensor_id is None or not str(sensor_id).isdigit():
                continue
            basic = channel.get("basic")
            if isinstance(basic, dict) and basic.get("unittype") == "LOOKUP":
                # The list has only the number; the lookup text ("Failed") is on
                # the sensor's data endpoint.
                lookups[int(sensor_id)] = str(channel.get("id"))
                continue
            text = channel_value(channel)
            if text is not None:
                values[int(sensor_id)] = text

    async def lookup_text(sensor_id: int, channel_id: str) -> None:
        data, _ = await client.v2_get(f"/sensors/{sensor_id}/data", [("limit", 3000)])
        for entry in data if isinstance(data, list) else []:
            channel = entry.get("channel") if isinstance(entry, dict) else None
            if isinstance(channel, dict) and str(channel.get("id")) == channel_id:
                text = channel_value(entry)
                if text is not None:
                    values[sensor_id] = text

    await asyncio.gather(*(lookup_text(s, c) for s, c in lookups.items()))
    for row in rows:
        if row.get("id") in values:
            row["last_value"] = values[row["id"]]


async def resolve_one_v2(
    client: PRTGClient, ref: ObjectRef, kind: str
) -> dict[str, Any] | tuple[str, dict[str, Any]]:
    """One normalised v2 object by id or exact name; error / ``ambiguous`` dict otherwise.

    Mirrors ``resolve_one`` (v1). Returns ``(kind, row)`` on success.
    """
    object_id = as_object_id(ref)
    extra = (
        f"id = {quote(str(object_id))}"
        if object_id is not None
        else f"name = {quote(str(ref).strip())}"
    )
    rows, _ = await v2_objects(client, kind, extra=extra)
    if len(rows) == 1:
        return kind, rows[0]
    if not rows:
        hint = (
            ""
            if object_id is not None
            else " Names must match exactly; use list_sensors / list_devices with pattern= to search."
        )
        return {"error": f"No {kind} found for '{ref}'.{hint}", "error_kind": "not_found"}
    return {
        "error": f"'{ref}' matches {len(rows)} objects; ask the user which one and retry with its id.",
        "error_kind": "ambiguous",
        "candidates": [
            {
                "kind": kind,
                **{
                    k: v
                    for k, v in r.items()
                    if k in ("id", "name", "device", "group", "probe", "host", "status")
                },
            }
            for r in rows[:20]
        ],
    }


async def sensor_channels_v2(client: PRTGClient, sensor_id: int) -> list[dict[str, Any]]:
    """A sensor's channels with current values (``/sensors/{id}/data``).

    ``lookup`` marks channels whose value is a lookup state ("Failed"), not a
    measurement.
    """
    data, _ = await client.v2_get(f"/sensors/{sensor_id}/data", [("limit", 3000)])
    out: list[dict[str, Any]] = []
    for entry in data if isinstance(data, list) else []:
        if not isinstance(entry, dict):
            continue
        channel = entry.get("channel") if isinstance(entry.get("channel"), dict) else {}
        assert isinstance(channel, dict)
        raw_id = str(channel.get("id", ""))
        suffix = raw_id.rsplit(".", 1)[-1]
        last = entry.get("last_measurement")
        lookup = isinstance(last, dict) and bool(last.get("lookup_text"))
        item: dict[str, Any] = {
            "id": int(suffix) if suffix.lstrip("-").isdigit() else raw_id,
            "name": channel.get("name"),
            "last_value": channel_value(entry),
            "unit": channel_unit(entry),
            "lookup": lookup or None,
        }
        out.append({k: v for k, v in item.items() if v not in (None, "")})
    return out


__all__ = [
    "V2_INCLUDE",
    "V2_PATHS",
    "attach_last_values",
    "prefer_v2",
    "resolve_one_v2",
    "sensor_channels_v2",
    "v2_objects",
]
