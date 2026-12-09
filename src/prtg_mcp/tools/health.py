"""Health tools: the problems-first rollup and the alert list."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Final

from node804_mcp_toolkit import FieldsList, Mode, Pagination, Pattern, VerboseFlag
from pydantic import Field

from ..client import PRTGClient, PRTGError
from ..prtg import (
    DOWN,
    DOWN_ACKNOWLEDGED,
    NO_PROBE,
    PAUSED,
    PROBE_COLUMNS,
    PROBE_FILTERS,
    PROBLEM_STATUSES,
    SENSOR_COLUMNS,
    SENSOR_DEFAULT,
    SEVERITY,
    UNUSUAL,
    WARNING,
    normalize_row,
    parse_statuses,
    status_filters,
    sub_filter,
)
from ..v2 import PAUSED_SUMMARY_KEYS, matches
from ._common import ServerParam, ToolContext, call, page, project, select
from ._v2 import attach_last_values, prefer_v2, v2_objects
from .status import system_status

PROBLEM_FETCH_CAP: Final = 2000

_CATEGORIES: Final[dict[str, tuple[int, ...]]] = {
    "down": DOWN,
    "no_probe": NO_PROBE,
    "down_acknowledged": DOWN_ACKNOWLEDGED,
    "warning": WARNING,
    "unusual": UNUSUAL,
}


def _problem_item(row: dict[str, Any]) -> dict[str, Any]:
    code = row.get("status_code")
    _, severity = SEVERITY.get(code if isinstance(code, int) else -1, (9, "other"))
    item = {
        "severity": severity,
        **{
            k: row[k]
            for k in (
                "id",
                "name",
                "device",
                "group",
                "probe",
                "status",
                "down_for",
                "last_value",
                "message_untrusted",
            )
            if k in row
        },
    }
    item["next"] = f"get_sensor(sensor={row.get('id')})"
    return item


def _sort_key(row: dict[str, Any]) -> tuple[int, int]:
    code = row.get("status_code")
    rank, _ = SEVERITY.get(code if isinstance(code, int) else -1, (9, "other"))
    return rank, -int(row.get("down_seconds", 0) or 0)


def _summarize_problems(
    normalized: list[dict[str, Any]], total: int, max_problems: int
) -> dict[str, Any]:
    counts = {
        name: sum(1 for r in normalized if r.get("status_code") in codes)
        for name, codes in _CATEGORIES.items()
    }
    normalized.sort(key=_sort_key)
    out: dict[str, Any] = {
        "counts": counts,
        "problems": [_problem_item(r) for r in normalized[:max_problems]],
    }
    if total > len(normalized):
        out["truncated_note"] = (
            f"{total} problem sensors exist; counts cover the first {len(normalized)}. "
            "Use get_alerts with pagination for the rest."
        )
    if len(normalized) > max_problems:
        out["more_problems"] = len(normalized) - max_problems
    return out


async def _check_sensors(client: PRTGClient, max_problems: int) -> dict[str, Any]:
    async def v2() -> dict[str, Any]:
        rows, total = await v2_objects(client, "sensor", codes=PROBLEM_STATUSES)
        rows.sort(key=_sort_key)
        await attach_last_values(client, rows[:max_problems])
        return _summarize_problems(rows, total, max_problems)

    async def v1() -> dict[str, Any]:
        rows, total = await client.table(
            "sensors",
            SENSOR_COLUMNS,
            filters=status_filters(PROBLEM_STATUSES),
            count=PROBLEM_FETCH_CAP,
        )
        return _summarize_problems([normalize_row(r) for r in rows], total, max_problems)

    return await prefer_v2(client, v2, v1)


async def _check_paused(client: PRTGClient) -> dict[str, Any]:
    async def v2() -> dict[str, Any] | None:
        data, _ = await client.v2_get("/sensor-status-summary")
        if not isinstance(data, dict):
            return None
        breakdown = {k: data[k] for k in PAUSED_SUMMARY_KEYS if isinstance(data.get(k), int)}
        totals = {
            k: v
            for k, v in data.items()
            if isinstance(v, int) and k not in PAUSED_SUMMARY_KEYS and v
        }
        return {
            "paused_sensors": sum(breakdown.values()),
            "paused_breakdown": {k: v for k, v in breakdown.items() if v},
            "sensor_totals": totals,
        }

    async def v1() -> dict[str, Any]:
        _, total = await client.table("sensors", "objid", filters=status_filters(PAUSED), count=1)
        return {"paused_sensors": total}

    return await prefer_v2(client, v2, v1)


async def _check_probes(client: PRTGClient) -> dict[str, Any]:
    async def v2() -> dict[str, Any]:
        rows, total = await v2_objects(client, "probe")
        # v2 reports connectivity separately; the sensor rollup is not a probe fault.
        return _probe_problems(rows, total, connectivity_only=True)

    async def v1() -> dict[str, Any]:
        rows, total = await client.table(
            "probenode", PROBE_COLUMNS, filters=list(PROBE_FILTERS), count=500
        )
        return _probe_problems([normalize_row(r) for r in rows], total)

    return await prefer_v2(client, v2, v1)


def _probe_problems(
    rows: list[dict[str, Any]], total: int, *, connectivity_only: bool = False
) -> dict[str, Any]:
    problems = []
    for row in rows:
        condition = str(row.get("condition", "")).lower()
        bad_status = not connectivity_only and row.get("status_code") not in (3, None)
        if bad_status or "disconnect" in condition:
            problems.append(
                {
                    "severity": "critical",
                    "id": row.get("id"),
                    "name": row.get("name"),
                    "status": row.get("status"),
                    "condition": row.get("condition"),
                    "summary": "Probe is not connected/up; every sensor on it is blind.",
                    "next": f"list_devices(probe={row.get('name')!r})",
                }
            )
    return {"probes_total": total, "probe_problems": problems}


def register_health_tools(ctx: ToolContext) -> None:
    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def get_health_summary(
        server: ServerParam = None,
        max_problems: Annotated[
            int, Field(ge=1, le=200, description="Problem sensors to list (worst first).")
        ] = 25,
    ) -> dict[str, Any]:
        """FIRST call for "is the network/monitoring healthy?" — problems only.

        Rolls up: problem sensors by category (down, no_probe, down_acknowledged,
        warning, unusual), the worst ones listed with how long they have been
        down, probe connectivity, paused-sensor count, and PRTG's own status
        (version, clock, alarm counters).

        status: "healthy" only when every check ran and found nothing;
        "problems_found"; or "incomplete" (a check failed — see checks_failed;
        do not call anything healthy that was not checked). Paused sensors are
        NOT monitored: a large paused count is a blind spot, not health.
        """

        async def run(client: PRTGClient) -> dict[str, Any]:
            checks: dict[str, Callable[[], Awaitable[dict[str, Any]]]] = {
                "sensors": lambda: _check_sensors(client, max_problems),
                "probes": lambda: _check_probes(client),
                "paused": lambda: _check_paused(client),
                "system": lambda: system_status(client),
            }
            results = await asyncio.gather(
                *(fn() for fn in checks.values()), return_exceptions=True
            )
            out: dict[str, Any] = {"server": client.server.name}
            failed: list[dict[str, Any]] = []
            ran: list[str] = []
            apis: dict[str, str] = {}
            for name, result in zip(checks, results, strict=True):
                if isinstance(result, PRTGError):
                    if name == "sensors" and result.kind in ("auth", "transport", "timeout"):
                        return {"reachable": False, **result.as_dict()}
                    failed.append({"check": name, **result.as_dict()})
                elif isinstance(result, BaseException):
                    failed.append({"check": name, "error": result.__class__.__name__})
                else:
                    ran.append(name)
                    apis[name] = result.pop("api", "v1")
                    if "v2_fallback" in result:
                        apis[f"{name}_v2_fallback"] = result.pop("v2_fallback")
                    if name == "system":
                        out["prtg"] = result
                    else:
                        out.update(result)
            problems = list(out.get("probe_problems", [])) + list(out.get("problems", []))
            counts = out.get("counts", {})
            has_problems = bool(problems) or any(counts.values())
            out["status"] = (
                "incomplete" if failed else "problems_found" if has_problems else "healthy"
            )
            out["checks_run"] = ran
            out["api"] = apis
            if failed:
                out["checks_failed"] = failed
            return out

        return await call(ctx, server, run)

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def get_alerts(
        server: ServerParam = None,
        statuses: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Statuses to include: down, down_partial, down_acknowledged, warning, "
                    "unusual, no_probe, paused, up, or 'problems' (default: all problem states)."
                )
            ),
        ] = None,
        group: Annotated[str | None, Field(description="Substring of the group name.")] = None,
        device: Annotated[str | None, Field(description="Substring of the device name.")] = None,
        pattern: Pattern = None,
        verbose: VerboseFlag = False,
        fields: FieldsList = None,
        pagination: Pagination = Pagination(),
    ) -> dict[str, Any]:
        """Sensors in alerting states, one server-side query, paged by PRTG.

        Default covers Down, Down (Partial), Down (Acknowledged), No Probe,
        Warning and Unusual. Use get_health_summary first for the ranked view.
        """
        try:
            codes = parse_statuses(statuses or ["problems"])
        except ValueError as err:
            return {"error": str(err), "error_kind": "invalid_argument"}

        async def run(client: PRTGClient) -> dict[str, Any]:
            async def v2() -> dict[str, Any]:
                rows, _ = await v2_objects(client, "sensor", codes=codes)
                rows = [r for r in rows if matches(r, group=group, device=device, name=pattern)]
                window = rows[pagination.offset : pagination.offset + pagination.limit]
                await attach_last_values(client, window)
                items = select(
                    window, default_fields=SENSOR_DEFAULT, verbose=verbose, fields=fields
                )
                return {"status_codes": codes, **page(items, len(rows), pagination)}

            async def v1() -> dict[str, Any]:
                filters = status_filters(codes)
                if group:
                    filters.append(sub_filter("group", group))
                if device:
                    filters.append(sub_filter("device", device))
                if pattern:
                    filters.append(sub_filter("name", pattern))
                rows, total = await client.table(
                    "sensors",
                    SENSOR_COLUMNS,
                    filters=filters,
                    count=pagination.limit,
                    start=pagination.offset,
                )
                items = project(rows, default_fields=SENSOR_DEFAULT, verbose=verbose, fields=fields)
                return {"status_codes": codes, **page(items, total, pagination)}

            return await prefer_v2(client, v2, v1)

        return await call(ctx, server, run)


__all__ = ["register_health_tools"]
