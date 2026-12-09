"""Pattern tools: flapping ("fast twitch") sensors, recurring / worsening alarms,
and value trends with time-to-limit.

The first two mine the PRTG message log (state changes), so they cost a few
paged ``table.json`` calls, not one call per sensor. The trend tool reads one
sensor's history: API v2's predefined datasets when v2 answers, else v1
historic data (subject to PRTG's 5-per-minute limit).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final

from node804_mcp_toolkit import Mode
from pydantic import Field

from ..analysis import (
    batch_clock_offset,
    events_from_rows,
    linear_fit,
    parse_display_number,
    parse_log_time,
    patterns_by_object,
    time_to_limit,
)
from ..client import PRTGClient, PRTGError
from ..prtg import CHANNEL_COLUMNS
from ..v2 import format_time, pick_dataset, timeseries_points
from ._common import (
    ObjectRef,
    ServerParam,
    ToolContext,
    as_object_id,
    call,
    channel_limits,
    resolve_one,
)
from ._v2 import prefer_v2, resolve_one_v2, sensor_channels_v2
from .history import PRTG_DATE, TIME_NOTE, time_note_v2

LOG_PAGE: Final = 2500
LOG_COLUMNS: Final = "objid,datetime,parent,type,name,status"
SCOPE_KINDS: Final = ["group", "device", "probe", "sensor"]

ScopeParam = Annotated[
    ObjectRef | None,
    Field(
        description=(
            "Limit to a group/device/probe/sensor (id or exact name) and everything "
            "under it. Default: the whole server."
        )
    ),
]
MaxEventsParam = Annotated[
    int,
    Field(
        ge=500,
        le=100_000,
        description="Upper bound on log rows read; the result says when it was reached.",
    ),
]


async def _scope_id(client: PRTGClient, scope: ObjectRef | None) -> int | dict[str, Any] | None:
    if scope is None:
        return None
    object_id = as_object_id(scope)
    if object_id is not None:
        return object_id
    found = await resolve_one(client, scope, SCOPE_KINDS)
    if isinstance(found, dict):
        return found
    return int(found[1]["objid"])


async def read_log(
    client: PRTGClient,
    *,
    start: datetime,
    end: datetime,
    object_id: int | None,
    max_events: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Page through the message log for a window. Returns (rows, coverage info)."""
    rows: list[dict[str, Any]] = []
    offset = 0
    exhausted = False
    filters: list[tuple[str, str | int | float]] = [
        ("filter_dstart", start.strftime(PRTG_DATE)),
        ("filter_dend", end.strftime(PRTG_DATE)),
    ]
    while len(rows) < max_events:
        count = min(LOG_PAGE, max_events - len(rows))
        page, _treesize = await client.table(
            "messages",
            LOG_COLUMNS,
            filters=filters,
            object_id=object_id,
            count=count,
            start=offset,
        )
        rows.extend(page)
        offset += len(page)
        if len(page) < count:
            exhausted = True
            break
    # PRTG's message-log treesize ignores the date filters (and is capped at
    # 1,000,000), so it can't say how many rows the window holds. The window is
    # complete only when a short page shows the filtered log ran out.
    info: dict[str, Any] = {"log_rows_read": len(rows)}
    if not exhausted:
        info["truncated"] = True
        info["truncated_note"] = (
            f"Stopped at max_events={max_events}; the window holds more log rows, so results "
            "cover only the newest part (see oldest_event_read). Narrow the scope or the "
            "window, or raise max_events."
        )
    offset_hint = batch_clock_offset(rows)
    stamps = [t for r in rows if (t := parse_log_time(r, offset_hint)) is not None]
    if stamps:
        oldest = min(stamps)
        info["oldest_event_read"] = oldest.isoformat(timespec="seconds")
        if not info.get("truncated") and oldest - start > timedelta(days=1):
            info["retention_note"] = (
                "No log rows before oldest_event_read: PRTG log retention may be shorter "
                "than the window. Do not claim nothing happened before then."
            )
    return rows, info


def register_pattern_tools(ctx: ToolContext) -> None:
    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def find_flapping_sensors(
        server: ServerParam = None,
        scope: ScopeParam = None,
        hours: Annotated[float, Field(gt=0, le=24 * 31, description="Look-back window.")] = 24,
        short_minutes: Annotated[
            float,
            Field(
                gt=0,
                le=240,
                description=(
                    "An outage shorter than this that recovered counts as a flap. Match it to "
                    "your notification trigger delay: shorter flaps never notify."
                ),
            ),
        ] = 5,
        min_flaps: Annotated[int, Field(ge=1, le=1000)] = 3,
        max_results: Annotated[int, Field(ge=1, le=200)] = 25,
        max_events: MaxEventsParam = 20_000,
    ) -> dict[str, Any]:
        """ "Fast twitch" sensors: short Down/Warning blips that recover on their own.

        These usually never reach a notification (state triggers wait 'for at
        least N seconds'), so nobody sees them — yet they mark flaky links,
        overloaded devices or bad thresholds. Ranked by flap count. Built from the
        message log, so cost scales with log volume, not sensor count.
        """
        end = datetime.now().replace(microsecond=0)
        start = end - timedelta(hours=hours)
        short_seconds = short_minutes * 60

        async def run(client: PRTGClient) -> dict[str, Any]:
            object_id = await _scope_id(client, scope)
            if isinstance(object_id, dict):
                return object_id
            rows, info = await read_log(
                client, start=start, end=end, object_id=object_id, max_events=max_events
            )
            events, unparsed = events_from_rows(rows)
            patterns = patterns_by_object(events)
            summaries = [
                p.summary(window_start=start, window_end=end, short_seconds=short_seconds)
                for p in patterns.values()
            ]
            flappers = [s for s in summaries if s["flaps"] >= min_flaps]
            flappers.sort(key=lambda s: (-s["flaps"], -s["episodes"]))
            for s in flappers:
                s["next"] = [
                    f"get_notification_triggers(object={s['id']})",
                    f"get_sensor_history(sensor={s['id']}, hours={min(hours, 48):g})",
                ]
            out: dict[str, Any] = {
                "window": {"start": start.isoformat(), "end": end.isoformat()},
                "short_minutes": short_minutes,
                "sensors_with_episodes": len(summaries),
                "flapping": len(flappers),
                "sensors": flappers[:max_results],
                "time_note": TIME_NOTE,
                **info,
            }
            if len(flappers) > max_results:
                out["more"] = len(flappers) - max_results
            if unparsed:
                out["unparsed_rows"] = unparsed
            return out

        return await call(ctx, server, run)

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def find_recurring_alarms(
        server: ServerParam = None,
        scope: ScopeParam = None,
        days: Annotated[float, Field(gt=0, le=90, description="Look-back window.")] = 30,
        min_episodes: Annotated[int, Field(ge=2, le=1000)] = 3,
        min_days: Annotated[
            int, Field(ge=1, le=90, description="Distinct days the problem must appear on.")
        ] = 2,
        include_warnings: Annotated[
            bool, Field(description="Count Warning/Unusual episodes, not just Down.")
        ] = True,
        max_results: Annotated[int, Field(ge=1, le=200)] = 25,
        max_events: MaxEventsParam = 50_000,
    ) -> dict[str, Any]:
        """Sensors that keep coming back: repeated alarms across several days.

        Each sensor carries episode counts, total time in a bad state, the hours
        of day it tends to fail at (e.g. nightly backup windows), whether it is
        open now, and a trend (second half of the window vs first). The separate
        ``worsening`` list is the "trending problems" view: sensors failing
        noticeably more often lately.
        """
        end = datetime.now().replace(microsecond=0)
        start = end - timedelta(days=days)

        async def run(client: PRTGClient) -> dict[str, Any]:
            object_id = await _scope_id(client, scope)
            if isinstance(object_id, dict):
                return object_id
            rows, info = await read_log(
                client, start=start, end=end, object_id=object_id, max_events=max_events
            )
            events, unparsed = events_from_rows(rows)
            if not include_warnings:
                events = [e for e in events if e.kind not in ("warning", "unusual")]
            patterns = patterns_by_object(events)
            summaries = [
                p.summary(window_start=start, window_end=end, short_seconds=300)
                for p in patterns.values()
            ]
            recurring = [
                s
                for s in summaries
                if s["episodes"] >= min_episodes and s["distinct_days"] >= min_days
            ]
            recurring.sort(key=lambda s: (-s["episodes"], -s.get("total_bad_seconds", 0)))
            for s in recurring:
                s["next"] = [
                    f"query_logs(object={s['id']}, since='30days')",
                    f"get_sensor_trend(sensor={s['id']})",
                ]
            worsening = [
                {
                    k: s[k]
                    for k in ("id", "name", "device", "first_half_episodes", "second_half_episodes")
                    if k in s
                }
                for s in summaries
                if s["trend"] == "worsening"
            ]
            worsening.sort(key=lambda s: -s["second_half_episodes"])
            out: dict[str, Any] = {
                "window": {"start": start.isoformat(), "end": end.isoformat()},
                "sensors_with_episodes": len(summaries),
                "recurring": len(recurring),
                "sensors": recurring[:max_results],
                "worsening": worsening[:max_results],
                "time_note": TIME_NOTE,
                **info,
            }
            if len(recurring) > max_results:
                out["more"] = len(recurring) - max_results
            if unparsed:
                out["unparsed_rows"] = unparsed
            return out

        return await call(ctx, server, run)

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def get_sensor_trend(
        sensor: Annotated[ObjectRef, Field(description="Sensor id, or its exact name.")],
        server: ServerParam = None,
        days: Annotated[float, Field(ge=1, le=365)] = 14,
        channel: Annotated[
            str | None, Field(description="Only channels whose name contains this text.")
        ] = None,
    ) -> dict[str, Any]:
        """Is a metric drifting toward its limit? Linear trend per channel, with
        projected time until the nearest limit is crossed.

        Use for disk/memory filling, rising response time, growing traffic.
        A projection is only given when the fit is decent (r² ≥ 0.5) and the
        line is heading toward a configured limit. Values are in PRTG's display
        units, the same units channel limits are set in. With API v2 the series
        is v2's predefined dataset that covers the window (2 days / 60 days /
        365 days; no rate limit); on v1 it is hourly averages (historic-data
        calls are capped at 5 per minute). Limits always come from v1.
        """

        async def run(client: PRTGClient) -> dict[str, Any]:
            async def v2() -> dict[str, Any] | None:
                now = datetime.now(UTC).replace(microsecond=0)
                start = now - timedelta(days=days)
                dataset = pick_dataset(start, now)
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
                data, _ = await client.v2_get(f"/experimental/timeseries/{sensor_id}/{dataset}")
                points = timeseries_points(data if isinstance(data, list) else [], start)
                series: dict[str, list[tuple[float, float]]] = {}
                units: dict[str, str] = {}
                ids: dict[str, int] = {}
                for ch in channels:
                    caption = str(ch.get("name") or ch["id"])
                    if ch.get("lookup") or (channel and channel.lower() not in caption.lower()):
                        continue
                    found_points = points.get(f"{sensor_id}.{ch['id']}")
                    if not found_points:
                        continue
                    series[caption] = found_points
                    if ch.get("unit"):
                        units[caption] = str(ch["unit"])
                    if isinstance(ch["id"], int):
                        ids[caption] = ch["id"]
                offset = await client.server_offset()
                out: dict[str, Any] = {
                    "sensor_id": sensor_id,
                    "window": {
                        "start": format_time(start, offset),
                        "end": format_time(now, offset),
                    },
                    "dataset": dataset,
                    "channels": await _trend_channels(client, sensor_id, series, units, ids.get),
                    "time_note": time_note_v2(offset),
                }
                if name:
                    out["sensor_name"] = name
                if not points:
                    out["note"] = "No history in this window (new, paused, or retention)."
                return out

            return await prefer_v2(client, v2, lambda: v1(client))

        async def v1(client: PRTGClient) -> dict[str, Any]:
            end = datetime.now().replace(minute=0, second=0, microsecond=0)
            start = end - timedelta(days=days)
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
                    ("avg", 3600),
                    ("sdate", start.strftime(PRTG_DATE)),
                    ("edate", end.strftime(PRTG_DATE)),
                    ("usecaption", 1),
                ]
            )
            hist = [r for r in data.get("histdata") or [] if isinstance(r, dict)]
            channels, _ = await client.table(
                "channels", CHANNEL_COLUMNS, object_id=sensor_id, count=200
            )
            series: dict[str, list[tuple[float, float]]] = {}
            units: dict[str, str] = {}
            for row in hist:
                stamp = parse_log_time(row)
                if stamp is None:
                    continue
                x = (stamp - start).total_seconds() / 3600
                for key, value in row.items():
                    if key.endswith("_raw") or key in ("datetime", "coverage"):
                        continue
                    if channel and channel.lower() not in key.lower():
                        continue
                    number = parse_display_number(value)
                    if number is None:
                        continue
                    series.setdefault(key, []).append((x, number))
                    if isinstance(value, str) and " " in value.strip():
                        units.setdefault(key, value.strip().split(" ", 1)[1])

            def channel_id_for(caption: str) -> int | None:
                best = None
                for ch in channels:
                    ch_name = str(ch.get("name") or "")
                    longer = best is None or len(ch_name) > len(str(best.get("name")))
                    if ch_name and caption.lower().startswith(ch_name.lower()) and longer:
                        best = ch
                return best.get("objid") if best and isinstance(best.get("objid"), int) else None

            out: dict[str, Any] = {
                "sensor_id": sensor_id,
                "window": {"start": start.isoformat(), "end": end.isoformat()},
                "channels": await _trend_channels(client, sensor_id, series, units, channel_id_for),
                "time_note": TIME_NOTE,
            }
            if name:
                out["sensor_name"] = name
            if not hist:
                out["note"] = "No history in this window (new, paused, or retention)."
            return out

        return await call(ctx, server, run)


async def _trend_channels(
    client: PRTGClient,
    sensor_id: int,
    series: dict[str, list[tuple[float, float]]],
    units: dict[str, str],
    channel_id_for: Callable[[str], int | None],
) -> list[dict[str, Any]]:
    """Fit each channel's series and project time to its nearest limit (limits via v1)."""
    results = []
    for caption, points in sorted(series.items()):
        fit = linear_fit(points)
        entry: dict[str, Any] = {"channel": caption, "samples": len(points)}
        if caption in units:
            entry["unit"] = units[caption]
        if fit is None:
            entry["note"] = "Too few samples for a trend."
            results.append(entry)
            continue
        entry.update(
            {
                "latest": round(fit.last_y, 3),
                "slope_per_day": round(fit.slope_per_hour * 24, 4),
                "r2": round(fit.r2, 3),
                "direction": "rising"
                if fit.slope_per_hour > 0
                else "falling"
                if fit.slope_per_hour < 0
                else "flat",
            }
        )
        ch_id = channel_id_for(caption)
        if ch_id is not None and ch_id >= 0:
            try:
                limits = await channel_limits(client, sensor_id, ch_id)
            except PRTGError as err:
                entry["limits_error"] = f"{err.kind}: {err.message}"
            else:
                entry["limits_enabled"] = limits.get("enabled")
                numeric = {k: v for k, v in limits.items() if isinstance(v, float)}
                if numeric:
                    entry["limits"] = numeric
                    projection = time_to_limit(fit, numeric)
                    if projection:
                        entry["projected_crossing"] = projection
        results.append(entry)
    results.sort(key=lambda e: e.get("projected_crossing", {}).get("hours", 1e12))
    return results


__all__ = ["read_log", "register_pattern_tools"]
