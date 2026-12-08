"""Shared plumbing for tool modules: context, client calls, shaping, object lookup."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Final

from mcp.server.fastmcp import FastMCP
from node804_mcp_toolkit import ModeGate, Pagination, TlsConfig
from pydantic import Field

from ..client import PRTGClient, PRTGError, ResolveError, get_client
from ..prtg import (
    DEVICE_COLUMNS,
    GROUP_COLUMNS,
    PROBE_COLUMNS,
    PROBE_FILTERS,
    SENSOR_COLUMNS,
    normalize_row,
)

ServerParam = Annotated[
    str | None,
    Field(
        default=None,
        description=(
            "Configured PRTG server to target. Optional with one server; REQUIRED when "
            "several are configured (see list_servers)."
        ),
    ),
]

ObjectRef = int | str
"""A PRTG object ID (int or digit string) or an exact object name."""

ALWAYS_KEEP: Final = frozenset({"id", "name"})


@dataclass(frozen=True)
class ToolContext:
    mcp: FastMCP
    gate: ModeGate
    tls: TlsConfig
    audit_sink: Any = None

    def resolve(self, server: str | None) -> PRTGClient | dict[str, Any]:
        result = get_client(server, tls=self.tls)
        if isinstance(result, ResolveError):
            return {"error": result.message, "error_kind": "config"}
        return result


async def call[T](
    ctx: ToolContext,
    server: str | None,
    fn: Callable[[PRTGClient], Awaitable[T]],
) -> T | dict[str, Any]:
    """Resolve the client and await ``fn(client)``; ``PRTGError`` becomes an error dict."""
    client = ctx.resolve(server)
    if isinstance(client, dict):
        return client
    try:
        return await fn(client)
    except PRTGError as err:
        return err.as_dict()


def is_error(value: Any) -> bool:
    return isinstance(value, dict) and "error" in value


def project(
    rows: Iterable[Mapping[str, Any]],
    *,
    default_fields: Iterable[str],
    verbose: bool = False,
    fields: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Normalise raw PRTG rows and keep the lean default fields (or ``fields`` / all)."""
    return select(
        (normalize_row(raw) for raw in rows),
        default_fields=default_fields,
        verbose=verbose,
        fields=fields,
    )


def select(
    rows: Iterable[Mapping[str, Any]],
    *,
    default_fields: Iterable[str],
    verbose: bool = False,
    fields: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Keep the lean default fields (or ``fields`` / all) of already-normalised rows."""
    keep: set[str] | None
    if fields is not None:
        keep = set(fields) | ALWAYS_KEEP
    elif verbose:
        keep = None
    else:
        keep = set(default_fields) | ALWAYS_KEEP
    return [
        dict(row) if keep is None else {k: v for k, v in row.items() if k in keep} for row in rows
    ]


def page(items: list[dict[str, Any]], total: int, pagination: Pagination) -> dict[str, Any]:
    """``{total, count, items[, next_offset]}`` for a server-side-paged PRTG table."""
    out: dict[str, Any] = {"total": total, "count": len(items), "items": items}
    if total > pagination.offset + len(items) and items:
        out["next_offset"] = pagination.offset + len(items)
    return out


# --- Object lookup -----------------------------------------------------------

_KIND_TABLES: Final[dict[str, tuple[str, str]]] = {
    "sensor": ("sensors", SENSOR_COLUMNS),
    "device": ("devices", DEVICE_COLUMNS),
    "group": ("groups", GROUP_COLUMNS),
    "probe": ("probenode", PROBE_COLUMNS),
}


def as_object_id(ref: ObjectRef) -> int | None:
    if isinstance(ref, int):
        return ref
    text = ref.strip()
    return int(text) if text.isdigit() else None


async def find_objects(
    client: PRTGClient, ref: ObjectRef, kinds: Iterable[str]
) -> list[tuple[str, dict[str, Any]]]:
    """All objects of ``kinds`` matching ``ref`` (ID, else exact name). Raw rows."""
    object_id = as_object_id(ref)
    filt = (
        ("filter_objid", object_id) if object_id is not None else ("filter_name", str(ref).strip())
    )
    kinds = list(kinds)

    async def one(kind: str) -> list[tuple[str, dict[str, Any]]]:
        content, columns = _KIND_TABLES[kind]
        filters: list[tuple[str, str | int]] = [filt]
        if kind == "probe":
            filters += PROBE_FILTERS  # different filter names AND together
        rows, _ = await client.table(content, columns, filters=filters, count=50)
        return [(kind, r) for r in rows]

    results = await asyncio.gather(*(one(k) for k in kinds))
    # An object id is unique in PRTG: never report the same object twice.
    seen: set[object] = set()
    out: list[tuple[str, dict[str, Any]]] = []
    for kind, row in (item for group in results for item in group):
        key = row.get("objid")
        if key is not None and key in seen:
            continue
        seen.add(key)
        out.append((kind, row))
    return out


async def resolve_one(
    client: PRTGClient, ref: ObjectRef, kinds: Iterable[str]
) -> tuple[str, dict[str, Any]] | dict[str, Any]:
    """Exactly one object, or an error / ``ambiguous`` dict listing candidates."""
    kinds = list(kinds)
    matches = await find_objects(client, ref, kinds)
    if len(matches) == 1:
        return matches[0]
    label = "/".join(kinds)
    if not matches:
        hint = (
            ""
            if as_object_id(ref) is not None
            else (
                " Names must match exactly; use list_sensors / list_devices with pattern= to search."
            )
        )
        return {"error": f"No {label} found for '{ref}'.{hint}", "error_kind": "not_found"}
    return {
        "error": f"'{ref}' matches {len(matches)} objects; ask the user which one and retry with its id.",
        "error_kind": "ambiguous",
        "candidates": [
            {
                "kind": kind,
                **{
                    k: v
                    for k, v in normalize_row(r).items()
                    if k in ("id", "name", "device", "group", "probe", "host", "status")
                },
            }
            for kind, r in matches[:20]
        ],
    }


__all__ = [
    "ObjectRef",
    "ServerParam",
    "ToolContext",
    "as_object_id",
    "call",
    "channel_limits",
    "find_objects",
    "is_error",
    "page",
    "project",
    "resolve_one",
    "select",
]


# --- Channel limits --------------------------------------------------------------

LIMIT_PROPERTIES: Final = {
    "max_error": "limitmaxerror",
    "max_warning": "limitmaxwarning",
    "min_warning": "limitminwarning",
    "min_error": "limitminerror",
}


def limit_mode_enabled(mode: str | None) -> bool | None:
    """PRTG's ``limitmode``: ``1``/``0`` on older builds; on 26.x the option text,
    "Enable alerting based on limits" / "Disable limits". None = unknown."""
    if mode is None:
        return None
    text = mode.strip().lower()
    if text in ("1", "true"):
        return True
    if text in ("0", "false"):
        return False
    if text.startswith("enable"):
        return True
    if text.startswith("disable"):
        return False
    return None


def _to_float(value: str | None) -> float | None:
    if value is None or value.strip() == "":
        return None
    try:
        return float(value.strip().replace(",", "."))
    except ValueError:
        return None


async def channel_limits(
    client: PRTGClient, sensor_id: int, channel_id: int, *, values: bool = True
) -> dict[str, Any]:
    """``{"enabled": bool | None, "max_error": …}`` for one channel.

    ``enabled`` is PRTG's ``limitmode`` (see :func:`limit_mode_enabled`). ``None``
    means PRTG did not report a recognisable setting (unknown, not "off"). With ``values=False`` only the
    mode is read (one request instead of five).
    """
    mode = await client.get_property(sensor_id, "limitmode", channel_id=channel_id)
    out: dict[str, Any] = {"enabled": limit_mode_enabled(mode)}
    if values and out["enabled"]:
        results = await asyncio.gather(
            *(
                client.get_property(sensor_id, prop, channel_id=channel_id)
                for prop in LIMIT_PROPERTIES.values()
            )
        )
        for key, raw in zip(LIMIT_PROPERTIES, results, strict=True):
            number = _to_float(raw)
            if number is not None:
                out[key] = number
    return out
