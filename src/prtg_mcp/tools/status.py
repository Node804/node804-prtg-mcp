"""Diagnostic tools: server_status, list_servers, check_connectivity."""

from __future__ import annotations

from typing import Any, Final

from node804_mcp_toolkit import AuditSink, Mode, describe_tls

from .. import __version__
from ..client import PRTGClient, PRTGError, api_mode, auth_mode, cached_clients
from ..config.servers import is_multi_server, list_servers, skipped_servers
from ..prtg import PROBE_FILTERS
from ._common import ServerParam, ToolContext, call

# Fields of /api/getstatus.htm?id=0 worth showing; anything else is noise.
STATUS_FIELDS: Final = (
    "Version",
    "Clock",
    "NewAlarms",
    "Alarms",
    "AckAlarms",
    "NewMessages",
    "PRTGUpdateAvailable",
    "IsCluster",
    "ClusterNodeName",
    "LowMem",
    "BackgroundTasks",
    "ActivationStatusMessage",
    "ReadOnlyUser",
)


async def system_status(client: PRTGClient) -> dict[str, Any]:
    """Selected fields of ``getstatus.htm?id=0`` (version, clock, alarm counters)."""
    data = await client.get_json("getstatus.htm", [("id", 0)])
    # Unresolved template tags come back as text, e.g. "(Tag histcalc unknown)".
    return {
        k: data[k]
        for k in STATUS_FIELDS
        if k in data and data[k] not in ("", None) and not str(data[k]).startswith("(Tag ")
    }


async def probe_connectivity(client: PRTGClient) -> dict[str, Any]:
    """Read-only connection test, shared by ``check_connectivity`` and the setup CLI."""
    result: dict[str, Any] = {"server": client.server.name, "url": client.server.base_url}
    try:
        result["status"] = await system_status(client)
    except PRTGError as err:
        if err.kind in ("auth", "transport", "timeout"):
            return {"reachable": False, **result, **err.as_dict()}
        result["status_error"] = err.message
    try:
        rows, total = await client.table(
            "probenode", "objid,name,status", filters=list(PROBE_FILTERS), count=50
        )
        result["probes"] = {"total": total, "names": [r.get("name") for r in rows][:20]}
        _, sensors = await client.table("sensors", "objid", count=1)
        result["visible_sensors"] = sensors
    except PRTGError as err:
        return {"reachable": False, **result, **err.as_dict()}
    result["reachable"] = True
    if client.api != "v1":
        result["api_v2"] = await _probe_v2(client)
    if result.get("visible_sensors") == 0:
        result["warning"] = (
            "Login worked but no sensors are visible. The API key's user probably has no "
            "read access to the device tree."
        )
    if result.get("status", {}).get("ReadOnlyUser") in (False, "false"):
        result["note"] = "The API key's user is not read-only; consider a read-only PRTG user."
    return result


async def _probe_v2(client: PRTGClient) -> dict[str, Any]:
    """Is API v2 answering with this key? Version and object counts if so."""
    out: dict[str, Any] = {"url": client.server.v2_base_url}
    try:
        version, _ = await client.v2_get("/version")
        counts, _ = await client.v2_get("/objects/count")
    except PRTGError as err:
        return {
            **out,
            "reachable": False,
            **err.as_dict(),
            "note": "Read tools use API v1 while v2 is unavailable.",
        }
    out["reachable"] = True
    if isinstance(version, dict):
        out["prtg_version"] = version.get("prtg_version")
        out["application_server_version"] = version.get("application_server_version")
    if isinstance(counts, dict):
        out["objects"] = {k: v for k, v in counts.items() if isinstance(v, int)}
    return out


def register_status_tools(ctx: ToolContext, *, audit_sink: AuditSink) -> None:
    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def server_status() -> dict[str, Any]:
        """This MCP server's own posture: mode, tools, TLS, auth mode, audit, servers.

        Makes no network call. Use check_connectivity to test a PRTG server.
        """
        summary = ctx.gate.summary()
        return {
            "version": __version__,
            "mode": summary["mode"],
            "tools_enabled": summary["tools_enabled"],
            "tools_blocked": summary["tools_blocked"],
            "blocked_tools": summary["blocked_tools"],
            "writes_available": ctx.gate.allows(Mode.STANDARD),
            "tls": describe_tls(ctx.tls),
            "auth": auth_mode(),
            "api": api_mode(),
            "audit": audit_sink.describe(),
            "multi_server": is_multi_server(),
            "skipped_servers": skipped_servers() or None,
            "sessions": {name: c.status() for name, c in cached_clients().items()},
        }

    # Python name differs so it does not shadow the imported helper.
    @ctx.gate.tool(ctx.mcp, required=Mode.READ, tool_name="list_servers")
    async def list_servers_tool() -> dict[str, Any]:
        """Configured PRTG servers (no API keys). Use a name as the 'server' parameter."""
        servers = list_servers()
        return {
            "count": len(servers),
            "multi_server": is_multi_server(),
            "servers": servers,
            "skipped": skipped_servers() or None,
        }

    @ctx.gate.tool(ctx.mcp, required=Mode.READ)
    async def check_connectivity(server: ServerParam = None) -> dict[str, Any]:
        """Live test: API key accepted, PRTG version/clock/alarm counters, probes, sensor count,
        and whether API v2 answers (api_v2).

        Zero visible sensors with a working key means the key's PRTG user lacks
        read rights on the device tree.
        """
        result = await call(ctx, server, probe_connectivity)
        if isinstance(result, dict) and "error" in result and "reachable" not in result:
            return {"reachable": False, **result}
        return result
