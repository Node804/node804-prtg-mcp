"""STANDARD-mode actions: pause, resume, acknowledge.

These change what PRTG alerts on, so each one:
  * resolves the target first (an unknown or ambiguous name never acts),
  * refuses no-op calls (resuming an object that is not paused, acknowledging
    a sensor that is not down),
  * reads the object back afterwards and reports ``status_after`` — the HTTP
    reply of PRTG's ``*.htm`` action endpoints is HTML and proves nothing.
"""

from __future__ import annotations

from typing import Annotated, Any, Final

from node804_mcp_toolkit import Mode
from pydantic import Field

from ..client import PRTGClient
from ..prtg import DOWN, DOWN_ACKNOWLEDGED, PAUSED, normalize_row
from ._common import ObjectRef, ServerParam, ToolContext, call, find_objects, resolve_one

PAUSABLE: Final = ["sensor", "device", "group", "probe"]


def _summary(kind: str, raw: dict[str, Any]) -> dict[str, Any]:
    row = normalize_row(raw)
    return {
        "kind": kind,
        **{
            k: row[k]
            for k in ("id", "name", "device", "group", "status", "status_code")
            if k in row
        },
    }


async def _status_after(client: PRTGClient, kind: str, object_id: int) -> dict[str, Any]:
    matches = await find_objects(client, object_id, [kind])
    if not matches:
        return {"status_after": None}
    row = normalize_row(matches[0][1])
    return {"status_after": row.get("status"), "status_code_after": row.get("status_code")}


def register_action_tools(ctx: ToolContext) -> None:
    @ctx.gate.tool(ctx.mcp, required=Mode.STANDARD)
    async def pause_object(
        object: Annotated[
            ObjectRef, Field(description="Sensor/device/group/probe id, or its exact name.")
        ],
        message: Annotated[
            str, Field(min_length=3, description="Reason, shown in PRTG and its log (who/why).")
        ],
        minutes: Annotated[
            int | None,
            Field(
                ge=1,
                le=60 * 24 * 60,
                description="Auto-resume after N minutes. Omit = indefinitely.",
            ),
        ] = None,
        server: ServerParam = None,
    ) -> dict[str, Any]:
        """Pause monitoring of an object (and everything under it) — it stops alerting.

        Prefer a duration: an indefinitely paused sensor is a permanent blind spot.
        Confirm the target and duration with the user before calling.
        """

        async def run(client: PRTGClient) -> dict[str, Any]:
            found = await resolve_one(client, object, PAUSABLE)
            if isinstance(found, dict):
                return found
            kind, raw = found
            target = _summary(kind, raw)
            object_id = int(raw["objid"])
            if minutes:
                endpoint = "pauseobjectfor.htm"
                params: list[tuple[str, str | int | float]] = [
                    ("id", object_id),
                    ("duration", minutes),
                    ("pausemsg", message),
                ]
            else:
                endpoint = "pause.htm"
                params = [("id", object_id), ("action", 0), ("pausemsg", message)]
            reply = await client.action(endpoint, params)
            after = await _status_after(client, kind, object_id)
            out = {
                "action": "paused",
                "target": target,
                "minutes": minutes,
                "indefinite": minutes is None,
                "http_status": reply["http_status"],
                **after,
            }
            out["verified"] = after.get("status_code_after") in PAUSED
            if not out["verified"]:
                out["note"] = (
                    "PRTG accepted the call but the status has not changed yet; re-check shortly."
                )
            return out

        return await call(ctx, server, run)

    @ctx.gate.tool(ctx.mcp, required=Mode.STANDARD)
    async def resume_object(
        object: Annotated[
            ObjectRef, Field(description="Sensor/device/group/probe id, or its exact name.")
        ],
        server: ServerParam = None,
    ) -> dict[str, Any]:
        """Resume a paused object. Refuses objects that are not paused."""

        async def run(client: PRTGClient) -> dict[str, Any]:
            found = await resolve_one(client, object, PAUSABLE)
            if isinstance(found, dict):
                return found
            kind, raw = found
            target = _summary(kind, raw)
            if target.get("status_code") not in PAUSED:
                return {
                    "error": f"{kind} '{target.get('name')}' is not paused (status: {target.get('status')}).",
                    "error_kind": "no_op",
                    "target": target,
                }
            object_id = int(raw["objid"])
            reply = await client.action("pause.htm", [("id", object_id), ("action", 1)])
            after = await _status_after(client, kind, object_id)
            out = {
                "action": "resumed",
                "target": target,
                "http_status": reply["http_status"],
                **after,
            }
            out["verified"] = after.get("status_code_after") not in PAUSED
            if not out["verified"]:
                out["note"] = (
                    "PRTG accepted the call but the object still reads paused; re-check shortly."
                )
            return out

        return await call(ctx, server, run)

    @ctx.gate.tool(ctx.mcp, required=Mode.STANDARD)
    async def acknowledge_alarm(
        sensor: Annotated[ObjectRef, Field(description="Sensor id, or its exact name.")],
        message: Annotated[
            str, Field(min_length=3, description="Who is handling it and why (shown in PRTG).")
        ],
        server: ServerParam = None,
    ) -> dict[str, Any]:
        """Acknowledge a Down sensor: it stays monitored but stops re-notifying.

        Only Down / Down (Partial) sensors can be acknowledged; the
        acknowledgement clears automatically when the sensor recovers.
        """

        async def run(client: PRTGClient) -> dict[str, Any]:
            found = await resolve_one(client, sensor, ["sensor"])
            if isinstance(found, dict):
                return found
            kind, raw = found
            target = _summary(kind, raw)
            code = target.get("status_code")
            if code in DOWN_ACKNOWLEDGED:
                return {
                    "error": "Sensor is already acknowledged.",
                    "error_kind": "no_op",
                    "target": target,
                }
            if code not in DOWN:
                return {
                    "error": f"Only Down sensors can be acknowledged (status: {target.get('status')}).",
                    "error_kind": "no_op",
                    "target": target,
                }
            object_id = int(raw["objid"])
            reply = await client.action(
                "acknowledgealarm.htm", [("id", object_id), ("ackmsg", message)]
            )
            after = await _status_after(client, kind, object_id)
            out = {
                "action": "acknowledged",
                "target": target,
                "http_status": reply["http_status"],
                **after,
            }
            out["verified"] = after.get("status_code_after") in DOWN_ACKNOWLEDGED
            if not out["verified"]:
                out["note"] = (
                    "PRTG accepted the call but the status has not changed yet; re-check shortly."
                )
            return out

        return await call(ctx, server, run)


__all__ = ["register_action_tools"]
