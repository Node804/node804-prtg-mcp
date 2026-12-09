"""History tools: sensor time series and the PRTG message log."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta, timezone
from typing import Annotated, Any, Final, Literal

from node804_mcp_toolkit import FieldsList, Mode, Pagination, Pattern, VerboseFlag
from pydantic import Field

from ..client import PRTGClient
from ..prtg import MESSAGE_COLUMNS, MESSAGE_DEFAULT, sub_filter
from ..v2 import format_time, pick_dataset, series_stats, shape_timeseries
from ._common import (
    ObjectRef,
    ServerParam,
    ToolContext,
    as_object_id,
    call,
    page,
    project,
    resolve_one,
)
from ._v2 import prefer_v2, resolve_one_v2, sensor_channels_v2

PRTG_DATE: Final = "%Y-%m-%d-%H-%M-%S"
RAW_MAX_DAYS: Final = 40
_INPUT_FORMATS: Final = (
    PRTG_DATE,
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)
TIME_NOTE: Final = (
    "Times are interpreted and returned in the PRTG server's local time zone "
    "(naive timestamps; this MCP host's clock sets defaults)."
)


def time_note_v2(offset: timedelta | None) -> str:
    """How to read times on a v2 result, given the PRTG clock offset (or None)."""
    if offset is None:
        return (
            "Times are UTC (API v2; the PRTG server's clock could not be read). start/end "
            "given without a zone were read as this MCP host's local time."
        )
    return (
        "Times are the PRTG server's local time, as on v1, with the UTC offset written on "
        "each time (API v2 data converted with the server's current offset). start/end "
        "given without a zone were read as PRTG server time."
    )


def as_utc(stamp: datetime, offset: timedelta | None) -> datetime:
    """A naive input time read as PRTG server time (this host's time if unknown), in UTC."""
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone(offset)) if offset is not None else stamp.astimezone()
    return stamp.astimezone(UTC)


def parse_time(value: str) -> datetime:
    """Accept PRTG ``YYYY-MM-DD-HH-MM-SS`` or ISO-ish forms. Raises ``ValueError``."""
    text = value.strip().replace("Z", "")
    for fmt in _INPUT_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).replace(tzinfo=None)
    except ValueError:
        raise ValueError(
            f"Unrecognised time '{value}'. Use ISO 8601 (2026-12-01T08:00) or PRTG "
            "format (2026-12-01-08-00-00)."
        ) from None


def auto_average(span: timedelta) -> int:
    """Averaging interval (s) that keeps a window to a few hundred rows."""
    hours = span.total_seconds() / 3600
    if hours <= 6:
        return 0
    if hours <= 48:
        return 300
    if hours <= 24 * 14:
        return 3600
    return 86400


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float) and math.isfinite(value):
        return float(value)
    return None


def shape_histdata(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compact rows (raw numbers instead of display strings) + per-channel stats."""
    shaped: list[dict[str, Any]] = []
    for row in rows:
        out: dict[str, Any] = {}
        for key, value in row.items():
            if key.endswith("_raw"):
                continue
            raw = row.get(f"{key}_raw")
            if key == "datetime":
                out["datetime"] = value
                continue
            number = _num(raw)
            out[key] = round(number, 4) if number is not None else (value if value != "" else None)
        shaped.append(out)

    stats: dict[str, Any] = {}
    channels = {k for r in shaped for k in r if k not in ("datetime", "coverage")}
    for channel in sorted(channels):
        values = [v for r in shaped if (v := _num(r.get(channel))) is not None]
        if values:
            stats[channel] = {
                "min": round(min(values), 4),
                "max": round(max(values), 4),
                "avg": round(sum(values) / len(values), 4),
                "samples": len(values),
            }
    units = {}
    if rows:
        for key, value in rows[0].items():
            if key.endswith("_raw") or key in ("datetime", "coverage"):
                continue
            if isinstance(value, str) and " " in value:
                units[key] = value.split(" ", 1)[1]
    if units:
        stats["_units"] = units
    return shaped, stats


def downsample(rows: list[dict[str, Any]], max_rows: int) -> list[dict[str, Any]]:
    if len(rows) <= max_rows:
        return rows
    step = len(rows) / max_rows
    return [rows[int(i * step)] for i in range(max_rows)]


def register_history_tools(ctx: ToolContext) -> None:
    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def get_sensor_history(
        sensor: Annotated[ObjectRef, Field(description="Sensor id, or its exact name.")],
        server: ServerParam = None,
        start: Annotated[
            str | None,
            Field(description="Window start (ISO 8601 or PRTG format). Default: end - hours."),
        ] = None,
        end: Annotated[str | None, Field(description="Window end. Default: now.")] = None,
        hours: Annotated[
            float, Field(gt=0, le=24 * 400, description="Window length when start is omitted.")
        ] = 24,
        average_seconds: Annotated[
            int | None,
            Field(
                ge=0, description="Averaging interval; 0 = raw. Default picks one from the window."
            ),
        ] = None,
        max_rows: Annotated[int, Field(ge=1, le=2000)] = 300,
        summary_only: Annotated[
            bool, Field(description="Return only per-channel min/max/avg, no rows.")
        ] = False,
    ) -> dict[str, Any]:
        """Time series for every channel of a sensor, plus per-channel min/max/avg.

        With API v2 available and average_seconds left unset, data comes from
        v2's predefined datasets (last 4 h / 2 days / 60 days / 365 days, the
        smallest that reaches back to start), with no rate limit. Times are in
        the PRTG server's zone either way.
        Otherwise v1: raw data (average_seconds=0) covers at most 40 days per
        request, and historic-data calls are capped at 5 per minute — ask for
        summary_only or a wider average before looping over many sensors.
        Rows above max_rows are evenly downsampled (stats use every row).
        """
        try:
            end_dt = parse_time(end) if end else datetime.now().replace(microsecond=0)
            start_dt = parse_time(start) if start else end_dt - timedelta(hours=hours)
        except ValueError as err:
            return {"error": str(err), "error_kind": "invalid_argument"}
        if start_dt >= end_dt:
            return {"error": "start must be before end.", "error_kind": "invalid_argument"}
        span = end_dt - start_dt
        avg = auto_average(span) if average_seconds is None else average_seconds
        if avg == 0 and span > timedelta(days=RAW_MAX_DAYS):
            return {
                "error": f"PRTG serves raw data for at most {RAW_MAX_DAYS} days per request; "
                "set average_seconds (e.g. 3600) or shorten the window.",
                "error_kind": "invalid_argument",
            }

        def _finish(out: dict[str, Any], rows: list[dict[str, Any]], name: Any) -> dict[str, Any]:
            if name:
                out["sensor_name"] = name
            if not summary_only:
                sampled = downsample(rows, max_rows)
                out["rows"] = sampled
                if len(sampled) < len(rows):
                    out["downsampled"] = True
            if not rows:
                out["note"] = (
                    "No data in this window. The sensor may be new, paused, or the window "
                    "may predate its history — this is not proof the metric was zero."
                )
            return out

        async def run(client: PRTGClient) -> dict[str, Any]:
            async def v2() -> dict[str, Any] | None:
                if average_seconds is not None:
                    return None  # v2 has fixed resolutions; an explicit average needs v1
                offset = await client.server_offset()
                now_utc = datetime.now(UTC).replace(microsecond=0)
                end_utc = as_utc(end_dt, offset) if end else now_utc
                start_utc = as_utc(start_dt, offset) if start else end_utc - timedelta(hours=hours)
                if start_utc >= end_utc:
                    return None
                dataset = pick_dataset(start_utc, now_utc)
                if dataset is None:
                    return None
                sensor_id = as_object_id(sensor)
                name = None
                if sensor_id is None:
                    found = await resolve_one_v2(client, sensor, "sensor")
                    if isinstance(found, dict):
                        return found
                    sensor_id, name = found[1]["id"], found[1].get("name")
                channels = await sensor_channels_v2(client, sensor_id)
                names = {f"{sensor_id}.{c['id']}": str(c.get("name", c["id"])) for c in channels}
                data, _ = await client.v2_get(f"/experimental/timeseries/{sensor_id}/{dataset}")
                rows = shape_timeseries(
                    data if isinstance(data, list) else [],
                    names,
                    start=start_utc,
                    end=end_utc,
                    offset=offset,
                )
                stats = series_stats(rows)
                units = {str(c.get("name")): c["unit"] for c in channels if c.get("unit")}
                if units:
                    stats["_units"] = units
                out: dict[str, Any] = {
                    "sensor_id": sensor_id,
                    "start": format_time(start_utc, offset),
                    "end": format_time(end_utc, offset),
                    "dataset": dataset,
                    "source_rows": len(rows),
                    "stats": stats,
                    "time_note": time_note_v2(offset),
                }
                return _finish(out, rows, name)

            return await prefer_v2(client, v2, lambda: v1(client))

        async def v1(client: PRTGClient) -> dict[str, Any]:
            sensor_id = as_object_id(sensor)
            name = None
            if sensor_id is None:
                found = await resolve_one(client, sensor, ["sensor"])
                if isinstance(found, dict):
                    return found
                sensor_id, name = int(found[1]["objid"]), found[1].get("name")
            data = await client.historic(
                [
                    ("id", sensor_id),
                    ("avg", avg),
                    ("sdate", start_dt.strftime(PRTG_DATE)),
                    ("edate", end_dt.strftime(PRTG_DATE)),
                    ("usecaption", 1),
                ]
            )
            raw_rows = data.get("histdata")
            if not isinstance(raw_rows, list):
                return {
                    "error": "historicdata reply has no 'histdata' array.",
                    "error_kind": "parse",
                }
            rows, stats = shape_histdata([r for r in raw_rows if isinstance(r, dict)])
            out: dict[str, Any] = {
                "sensor_id": sensor_id,
                "start": start_dt.isoformat(),
                "end": end_dt.isoformat(),
                "average_seconds": avg,
                "source_rows": len(rows),
                "stats": stats,
                "time_note": TIME_NOTE,
            }
            return _finish(out, rows, name)

        return await call(ctx, server, run)

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def query_logs(
        server: ServerParam = None,
        object: Annotated[
            ObjectRef | None,
            Field(
                description=(
                    "Scope to a sensor/device/group/probe (id or exact name); its children "
                    "are included. Default: whole server."
                )
            ),
        ] = None,
        since: Annotated[
            Literal["today", "yesterday", "7days", "30days", "6months", "12months"] | None,
            Field(description="Relative window. Ignored when start/end are given."),
        ] = "7days",
        start: Annotated[
            str | None, Field(description="Window start (ISO 8601 or PRTG format).")
        ] = None,
        end: Annotated[
            str | None, Field(description="Window end (default now when start is set).")
        ] = None,
        pattern: Pattern = None,
        verbose: VerboseFlag = False,
        fields: FieldsList = None,
        pagination: Pagination = Pagination(),
    ) -> dict[str, Any]:
        """PRTG message log: state changes (Up/Down/Warning), acknowledgements, pauses,
        setting changes and system events, newest first.

        Log retention is configured in PRTG; an empty result for an old window is
        not proof that nothing happened.
        """
        filters: list[tuple[str, str | int | float]] = []
        try:
            if start or end:
                end_dt = parse_time(end) if end else datetime.now().replace(microsecond=0)
                start_dt = parse_time(start) if start else end_dt - timedelta(days=7)
                filters += [
                    ("filter_dstart", start_dt.strftime(PRTG_DATE)),
                    ("filter_dend", end_dt.strftime(PRTG_DATE)),
                ]
            elif since:
                filters.append(("filter_drel", since))
        except ValueError as err:
            return {"error": str(err), "error_kind": "invalid_argument"}
        if pattern:
            filters.append(sub_filter("name", pattern))

        async def run(client: PRTGClient) -> dict[str, Any]:
            object_id: int | None = None
            scope = "server"
            if object is not None:
                object_id = as_object_id(object)
                if object_id is None:
                    found = await resolve_one(
                        client, object, ["sensor", "device", "group", "probe"]
                    )
                    if isinstance(found, dict):
                        return found
                    object_id = int(found[1]["objid"])
                    scope = f"{found[0]}:{object_id}"
                else:
                    scope = f"object:{object_id}"
            rows, total = await client.table(
                "messages",
                MESSAGE_COLUMNS,
                filters=filters,
                object_id=object_id,
                count=pagination.limit,
                start=pagination.offset,
            )
            items = project(rows, default_fields=MESSAGE_DEFAULT, verbose=verbose, fields=fields)
            return {"scope": scope, "time_note": TIME_NOTE, **page(items, total, pagination)}

        return await call(ctx, server, run)


__all__ = ["auto_average", "downsample", "parse_time", "register_history_tools", "shape_histdata"]
