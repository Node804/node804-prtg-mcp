"""Inventory tools: sensors, devices, groups, probes.

API v2 first (``PRTG_API``): v2 lists are fetched whole (status filtered
server-side), substring filters and paging run here so results match v1's
``@sub`` filters. v1 answers when v2 is off, down, or fails.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from node804_mcp_toolkit import FieldsList, Mode, Pagination, Pattern, VerboseFlag
from pydantic import Field

from ..client import PRTGClient
from ..prtg import (
    CHANNEL_COLUMNS,
    DEVICE_COLUMNS,
    DEVICE_DEFAULT,
    GROUP_COLUMNS,
    GROUP_DEFAULT,
    PROBE_COLUMNS,
    PROBE_DEFAULT,
    PROBE_FILTERS,
    PROBLEM_STATUSES,
    SENSOR_COLUMNS,
    SENSOR_DEFAULT,
    normalize_row,
    parse_statuses,
    status_filters,
    sub_filter,
)
from ..v2 import matches, quote
from ._common import (
    ObjectRef,
    ServerParam,
    ToolContext,
    call,
    page,
    project,
    resolve_one,
    select,
)
from ._v2 import (
    attach_last_values,
    prefer_v2,
    resolve_one_v2,
    sensor_channels_v2,
    v2_objects,
)

StatusesParam = Annotated[
    list[str] | None,
    Field(
        description=(
            "Only these statuses: up, down, down_partial, down_acknowledged, warning, "
            "unusual, no_probe, paused, not_licensed, unknown, problems (or numeric codes)."
        )
    ),
]
TagsParam = Annotated[
    list[str] | None,
    Field(description="PRTG tags; an object matching ANY of them is returned."),
]


def _filters(
    *,
    statuses: list[str] | None = None,
    pattern: str | None = None,
    tags: list[str] | None = None,
    **subs: str | None,
) -> list[tuple[str, str | int | float]]:
    filters: list[tuple[str, str | int | float]] = []
    if statuses:
        filters.extend(status_filters(parse_statuses(statuses)))
    if pattern:
        filters.append(sub_filter("name", pattern))
    for tag in tags or []:
        filters.append(sub_filter("tags", tag))
    for field, value in subs.items():
        if value:
            filters.append(sub_filter(field, value))
    return filters


def _v2_match(
    row: dict[str, Any], pattern: str | None, tags: list[str] | None, subs: dict[str, str | None]
) -> bool:
    if not matches(row, name=pattern, **subs):
        return False
    # Repeated v1 tag filters OR together: any one tag substring is enough.
    return not tags or any(matches(row, tags=t) for t in tags)


def register_inventory_tools(ctx: ToolContext) -> None:
    async def _list(
        server: str | None,
        kind: str,
        content: str,
        columns: str,
        default_fields: tuple[str, ...],
        *,
        statuses: list[str] | None,
        pattern: str | None,
        tags: list[str] | None,
        subs: dict[str, str | None],
        verbose: bool,
        fields: list[str] | None,
        pagination: Pagination,
        v1_filters: list[tuple[str, str | int | float]] | None = None,
    ) -> dict[str, Any]:
        try:
            codes = parse_statuses(statuses) if statuses else None
            filters = (
                v1_filters
                if v1_filters is not None
                else _filters(statuses=statuses, pattern=pattern, tags=tags, **subs)
            )
        except ValueError as err:
            return {"error": str(err), "error_kind": "invalid_argument"}

        async def run(client: PRTGClient) -> dict[str, Any]:
            async def v2() -> dict[str, Any]:
                rows, _ = await v2_objects(client, kind, codes=codes)
                rows = [r for r in rows if _v2_match(r, pattern, tags, subs)]
                window = rows[pagination.offset : pagination.offset + pagination.limit]
                if kind == "sensor":
                    await attach_last_values(client, window)
                items = select(
                    window, default_fields=default_fields, verbose=verbose, fields=fields
                )
                return page(items, len(rows), pagination)

            async def v1() -> dict[str, Any]:
                rows, total = await client.table(
                    content,
                    columns,
                    filters=filters,
                    count=pagination.limit,
                    start=pagination.offset,
                )
                items = project(rows, default_fields=default_fields, verbose=verbose, fields=fields)
                return page(items, total, pagination)

            return await prefer_v2(client, v2, v1)

        return await call(ctx, server, run)

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def list_sensors(
        server: ServerParam = None,
        statuses: StatusesParam = None,
        group: Annotated[str | None, Field(description="Substring of the group name.")] = None,
        device: Annotated[str | None, Field(description="Substring of the device name.")] = None,
        probe: Annotated[str | None, Field(description="Substring of the probe name.")] = None,
        sensor_type: Annotated[
            str | None, Field(description="Substring of the sensor type (ping, snmp, http, wmi…).")
        ] = None,
        tags: TagsParam = None,
        pattern: Pattern = None,
        verbose: VerboseFlag = False,
        fields: FieldsList = None,
        pagination: Pagination = Pagination(),
    ) -> dict[str, Any]:
        """Sensors with filters (status, group, device, probe, type, tags, name).

        Rows carry id, status, last value and how long the sensor has been down.
        """
        return await _list(
            server,
            "sensor",
            "sensors",
            SENSOR_COLUMNS,
            SENSOR_DEFAULT,
            statuses=statuses,
            pattern=pattern,
            tags=tags,
            subs={"group": group, "device": device, "probe": probe, "type": sensor_type},
            verbose=verbose,
            fields=fields,
            pagination=pagination,
        )

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def get_sensor(
        sensor: Annotated[ObjectRef, Field(description="Sensor id, or its exact name.")],
        server: ServerParam = None,
        include_channels: bool = True,
    ) -> dict[str, Any]:
        """One sensor in full: status, message, last up/down, uptime %, channels.

        A name that matches several sensors returns ``ambiguous`` with candidates;
        ask the user which one and retry with the id.
        """

        def _next(sensor_id: Any) -> list[str]:
            return [
                f"get_sensor_history(sensor={sensor_id})",
                f"query_logs(object={sensor_id})",
            ]

        async def run(client: PRTGClient) -> dict[str, Any]:
            async def v2() -> dict[str, Any]:
                found = await resolve_one_v2(client, sensor, "sensor")
                if isinstance(found, dict):
                    return found
                row = found[1]
                await attach_last_values(client, [row])
                out: dict[str, Any] = {"sensor": row}
                if include_channels:
                    out["channels"] = await sensor_channels_v2(client, row["id"])
                out["next"] = _next(row["id"])
                return out

            async def v1() -> dict[str, Any]:
                found = await resolve_one(client, sensor, ["sensor"])
                if isinstance(found, dict):
                    return found
                row = normalize_row(found[1])
                out: dict[str, Any] = {"sensor": row}
                if include_channels:
                    channels, _ = await client.table(
                        "channels", CHANNEL_COLUMNS, object_id=row["id"], count=200
                    )
                    out["channels"] = [
                        {
                            k: v
                            for k, v in normalize_row(c).items()
                            if k in ("id", "name", "last_value")
                        }
                        for c in channels
                    ]
                out["next"] = _next(row["id"])
                return out

            return await prefer_v2(client, v2, v1)

        return await call(ctx, server, run)

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def list_devices(
        server: ServerParam = None,
        statuses: StatusesParam = None,
        group: Annotated[str | None, Field(description="Substring of the group name.")] = None,
        probe: Annotated[str | None, Field(description="Substring of the probe name.")] = None,
        host: Annotated[
            str | None, Field(description="Substring of the device address (IP or DNS name).")
        ] = None,
        tags: TagsParam = None,
        pattern: Pattern = None,
        verbose: VerboseFlag = False,
        fields: FieldsList = None,
        pagination: Pagination = Pagination(),
    ) -> dict[str, Any]:
        """Devices with sensor counts by state. Filter by group, probe, host/IP, tags, name."""
        return await _list(
            server,
            "device",
            "devices",
            DEVICE_COLUMNS,
            DEVICE_DEFAULT,
            statuses=statuses,
            pattern=pattern,
            tags=tags,
            subs={"group": group, "probe": probe, "host": host},
            verbose=verbose,
            fields=fields,
            pagination=pagination,
        )

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def get_device(
        device: Annotated[ObjectRef, Field(description="Device id, or its exact name.")],
        server: ServerParam = None,
        sensors: Annotated[
            Literal["problems", "all", "none"],
            Field(description="Which of the device's sensors to include."),
        ] = "problems",
    ) -> dict[str, Any]:
        """One device: address, sensor counts, and its problem (or all) sensors."""

        async def run(client: PRTGClient) -> dict[str, Any]:
            async def v2() -> dict[str, Any]:
                found = await resolve_one_v2(client, device, "device")
                if isinstance(found, dict):
                    return found
                row = found[1]
                out: dict[str, Any] = {"device": row}
                if sensors != "none":
                    codes = PROBLEM_STATUSES if sensors == "problems" else None
                    rows, _ = await v2_objects(
                        client, "sensor", codes=codes, extra=f"parentid = {quote(str(row['id']))}"
                    )
                    window = rows[:500]
                    await attach_last_values(client, window)
                    out["sensors"] = select(window, default_fields=SENSOR_DEFAULT)
                    out["sensors_scope"] = sensors
                    if len(rows) > len(window):
                        out["sensors_truncated"] = len(rows)
                return out

            async def v1() -> dict[str, Any]:
                found = await resolve_one(client, device, ["device"])
                if isinstance(found, dict):
                    return found
                row = normalize_row(found[1])
                out: dict[str, Any] = {"device": row}
                if sensors != "none":
                    filters = status_filters(PROBLEM_STATUSES) if sensors == "problems" else []
                    rows, total = await client.table(
                        "sensors", SENSOR_COLUMNS, object_id=row["id"], filters=filters, count=500
                    )
                    out["sensors"] = project(rows, default_fields=SENSOR_DEFAULT)
                    out["sensors_scope"] = sensors
                    if total > len(rows):
                        out["sensors_truncated"] = total
                return out

            return await prefer_v2(client, v2, v1)

        return await call(ctx, server, run)

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def list_groups(
        server: ServerParam = None,
        statuses: StatusesParam = None,
        probe: Annotated[str | None, Field(description="Substring of the probe name.")] = None,
        tags: TagsParam = None,
        pattern: Pattern = None,
        verbose: VerboseFlag = False,
        fields: FieldsList = None,
        pagination: Pagination = Pagination(),
    ) -> dict[str, Any]:
        """Groups (the PRTG tree's folders) with sensor counts by state."""
        return await _list(
            server,
            "group",
            "groups",
            GROUP_COLUMNS,
            GROUP_DEFAULT,
            statuses=statuses,
            pattern=pattern,
            tags=tags,
            subs={"probe": probe},
            verbose=verbose,
            fields=fields,
            pagination=pagination,
        )

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def list_probes(
        server: ServerParam = None,
        verbose: VerboseFlag = False,
        fields: FieldsList = None,
        pagination: Pagination = Pagination(),
    ) -> dict[str, Any]:
        """Probes (local and remote) with status and sensor counts. A disconnected
        probe makes every sensor under it blind."""
        return await _list(
            server,
            "probe",
            "probenode",
            PROBE_COLUMNS,
            PROBE_DEFAULT,
            statuses=None,
            pattern=None,
            tags=None,
            subs={},
            verbose=verbose,
            fields=fields,
            pagination=pagination,
            v1_filters=list(PROBE_FILTERS),
        )


__all__ = ["register_inventory_tools"]
