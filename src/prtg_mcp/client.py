"""Async HTTP client for the PRTG v1 HTTP API and API v2.

``PRTG_API`` picks which API read tools use:

* ``auto`` (default) — API v2 first for what it covers (inventory, status
  counts, channels, time series), v1 for everything else and whenever a v2
  call fails. After a connection, timeout or auth failure v2 is skipped for
  ``V2_RETRY_SECONDS`` before it is tried again.
* ``v1`` — never touch v2. ``v2`` — v2 where covered, errors not hidden (testing).

API v2 is on the application server (``https://<host>:1616/api/v2``) and takes
the key only as ``Authorization: Bearer <key>``. Write actions always use v1.

v1 notes:

Auth is a long-lived **API key** (PRTG: Setup > Account Settings > API Keys).
``PRTG_AUTH`` picks how it is sent:

* ``auto`` (default) — try ``Authorization: Bearer <key>`` first (keeps the key
  out of URLs, proxy logs and exception text); on HTTP 401 retry once with the
  ``apitoken=<key>`` query parameter and keep using whichever worked. The v1
  API on PRTG 26.4 takes the key only as ``apitoken=`` (Bearer is for API v2).
* ``header`` — Bearer header only. ``query`` — ``apitoken=`` only.

In query mode every error string is still scrubbed by :mod:`._redact`.

httpx logs every request URL at INFO. This module pins the ``httpx`` and
``httpcore`` loggers to WARNING so no request URL is ever logged.

Response handling:

* JSON endpoints (``table.json``, ``historicdata.json``, ``getstatus.htm``)
  must parse as JSON; anything else is an error, never an empty result.
* Action endpoints (``pause.htm``, ``pauseobjectfor.htm``,
  ``acknowledgealarm.htm``) return HTML on success, or a 302 redirect when an
  object is created. Neither is parsed as JSON; success is the HTTP status.
* 400 carries PRTG's own error text (XML ``<error>``) — surfaced verbatim
  (redacted). 401 is reported as an auth problem with a hint.

``historicdata`` is limited by PRTG to 5 requests per minute; the client keeps
a sliding window and refuses locally (``kind="rate_limited"``) rather than
letting PRTG reject the call.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import ssl
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from node804_mcp_toolkit import TlsConfig

from ._redact import redact_exception, redact_secrets
from .analysis import clock_offset
from .config.servers import PRTGServer, no_server_message, resolve_server

# Never let httpx/httpcore write request URLs to the log.
_log = logging.getLogger("prtg_mcp")

for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

_DEFAULT_TIMEOUT = 30.0
HISTORIC_LIMIT_PER_MINUTE = 5
V2_RETRY_SECONDS = 300.0
V2_PAGE = 3000  # PRTG API v2 maximum page size
OFFSET_TTL_SECONDS = 6 * 3600.0  # re-read the PRTG clock this often (DST changes)

Params = Sequence[tuple[str, str | int | float | bool | None]]


def _timeout() -> float:
    raw = os.environ.get("PRTG_API_TIMEOUT", "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return _DEFAULT_TIMEOUT


def max_concurrency() -> int:
    """In-flight request cap per PRTG server (``PRTG_MAX_CONCURRENCY``, default 6)."""
    raw = os.environ.get("PRTG_MAX_CONCURRENCY", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return min(int(raw), 32)
    return 6


def auth_mode() -> str:
    """``auto`` (default), ``header`` (Bearer only) or ``query`` (``apitoken=`` only)."""
    raw = os.environ.get("PRTG_AUTH", "auto").strip().lower()
    return raw if raw in ("header", "query") else "auto"


def api_mode() -> str:
    """``auto`` (default: v2 first, v1 fallback), ``v1`` (never v2) or ``v2`` (no fallback)."""
    raw = os.environ.get("PRTG_API", "auto").strip().lower()
    return raw if raw in ("v1", "v2") else "auto"


@dataclass(frozen=True)
class ResolveError:
    message: str


class PRTGError(Exception):
    """A PRTG call that failed. ``kind`` is a stable machine-readable category."""

    def __init__(self, message: str, *, kind: str = "error", status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.status = status

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.message, "error_kind": self.kind}
        if self.status is not None:
            out["http_status"] = self.status
        return out


_XML_ERROR_RE = re.compile(r"<error>(.*?)</error>", re.IGNORECASE | re.DOTALL)
_XML_RESULT_RE = re.compile(r"<result>(.*?)</result>", re.IGNORECASE | re.DOTALL)
PROPERTY_NOT_FOUND = "(Property not found)"
_TAG_RE = re.compile(r"<[^>]+>")
_OBJID_RE = re.compile(r"[?&]id=(\d+)")


def _verify_arg(tls: TlsConfig) -> bool | ssl.SSLContext:
    if not tls.verify:
        return False
    if tls.ca_bundle is not None:
        return ssl.create_default_context(cadata=tls.ca_bundle.decode("utf-8", errors="replace"))
    return True


class PRTGClient:
    """One PRTG server. Holds a pooled ``httpx.AsyncClient`` for the process lifetime."""

    def __init__(
        self,
        server: PRTGServer,
        tls: TlsConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.server = server
        self._tls = tls
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._historic_calls: deque[float] = deque()
        # PRTG's web server is easy to overload; audits fan out per sensor, so
        # cap in-flight requests per server.
        self._limit = asyncio.Semaphore(max_concurrency())
        self.requests = 0
        self.errors = 0
        self.last_error: str | None = None
        configured = auth_mode()
        # Mode actually in use; "auto" starts on the header and may fall back.
        self.auth = "query" if configured == "query" else "header"
        self._auth_fallback = configured == "auto"
        # API v2: "off" (v1 mode), "unknown" until first used, then "ok" or "down".
        self.api = api_mode()
        self._v2_http: httpx.AsyncClient | None = None
        self.v2_state = "off" if self.api == "v1" else "unknown"
        self._v2_retry_at = 0.0
        self.v2_requests = 0
        self.v2_errors = 0
        self.v2_last_error: str | None = None
        self._offset: timedelta | None = None
        self._offset_until = 0.0

    # -- plumbing -------------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                base_url=self.server.base_url,
                headers={"Accept": "application/json"},
                verify=_verify_arg(self._tls),
                timeout=_timeout(),
                follow_redirects=False,
                transport=self._transport,
            )
        return self._http

    def _redact(self, text: str) -> str:
        return redact_secrets(text, self.server.api_key)

    async def _send(self, endpoint: str, params: Params) -> httpx.Response:
        query: list[tuple[str, str | int | float | bool | None]] = list(params)
        headers: dict[str, str] = {}
        if self.auth == "query":
            query.append(("apitoken", self.server.api_key))
        else:
            headers["Authorization"] = f"Bearer {self.server.api_key}"
        self.requests += 1
        async with self._limit:
            return await self._client().get(f"/api/{endpoint}", params=query, headers=headers)

    async def _get(self, endpoint: str, params: Params) -> httpx.Response:
        try:
            response = await self._send(endpoint, params)
            if response.status_code == 401 and self._auth_fallback and self.auth == "header":
                # A 401 means PRTG did nothing, so a retry is safe even for actions.
                # Same host, same verified TLS session: only the key's position
                # changes. Say so loudly — the key will now appear in PRTG's (and
                # any proxy's) request logs. PRTG_AUTH=header forbids the fallback.
                self.auth = "query"
                self._auth_fallback = False
                _log.warning(
                    "PRTG %s rejected the Bearer header (401); falling back to the "
                    "apitoken= query parameter. The API key will appear in PRTG web-server "
                    "request logs. Set PRTG_AUTH=query to make this explicit, or "
                    "PRTG_AUTH=header to forbid it.",
                    self.server.name,
                )
                response = await self._send(endpoint, params)
            elif response.status_code < 400:
                self._auth_fallback = False  # header works; stop probing
        except httpx.TimeoutException as exc:
            raise self._fail(
                f"PRTG did not answer within {_timeout():.0f}s ({exc.__class__.__name__}).",
                kind="timeout",
            ) from None
        except httpx.HTTPError as exc:
            raise self._fail(
                f"Could not reach PRTG at {self.server.base_url}: "
                f"{redact_exception(exc, self.server.api_key)}",
                kind="transport",
            ) from None
        if response.status_code == 401:
            raise self._fail(
                f"PRTG rejected the API key (HTTP 401, auth={self.auth}). Check the key is "
                "valid, not expired, and that its user can see this object.",
                kind="auth",
                status=401,
            )
        if response.status_code == 400:
            raise self._fail(
                f"PRTG refused the request: {self._error_text(response)}",
                kind="api",
                status=400,
            )
        if response.status_code >= 400:
            raise self._fail(
                f"PRTG returned HTTP {response.status_code} for {endpoint}: "
                f"{self._error_text(response)}",
                kind="http",
                status=response.status_code,
            )
        return response

    def _error_text(self, response: httpx.Response) -> str:
        body = response.text or ""
        match = _XML_ERROR_RE.search(body)
        text = match.group(1) if match else _TAG_RE.sub(" ", body)
        text = " ".join(text.split())[:300] or "(no message)"
        return self._redact(text)

    def _fail(self, message: str, *, kind: str, status: int | None = None) -> PRTGError:
        message = self._redact(message)
        self.errors += 1
        self.last_error = message
        return PRTGError(message, kind=kind, status=status)

    # -- public API -----------------------------------------------------------

    async def get_json(self, endpoint: str, params: Params | None = None) -> dict[str, Any]:
        """GET a JSON endpoint. Non-JSON or non-object bodies raise ``PRTGError``."""
        response = await self._get(endpoint, params or [])
        if response.status_code != 200:
            raise self._fail(
                f"Unexpected HTTP {response.status_code} from {endpoint}.",
                kind="http",
                status=response.status_code,
            )
        try:
            data = response.json()
        except ValueError:
            raise self._fail(
                f"PRTG returned non-JSON content for {endpoint} "
                f"(starts: {self._redact(response.text[:80])!r}). Is this a PRTG server?",
                kind="parse",
            ) from None
        if not isinstance(data, dict):
            raise self._fail(f"Unexpected JSON shape from {endpoint}.", kind="parse")
        return data

    async def table(
        self,
        content: str,
        columns: str,
        *,
        filters: Params | None = None,
        object_id: int | None = None,
        count: int = 500,
        start: int = 0,
        sortby: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Query ``table.json``. Returns ``(rows, treesize)``.

        Repeating a filter key (``filter_status=5&filter_status=4``) ORs the values.
        """
        params: list[tuple[str, str | int | float | bool | None]] = [
            ("content", content),
            ("columns", columns),
            ("count", count),
        ]
        if start:
            params.append(("start", start))
        if object_id is not None:
            params.append(("id", object_id))
        if sortby:
            params.append(("sortby", sortby))
        params.extend(filters or [])
        data = await self.get_json("table.json", params)
        rows = data.get(content)
        if rows is None:
            # PRTG names the array after the content type; a missing key means
            # an unexpected reply, which must not read as "no rows".
            raise self._fail(
                f"table.json reply has no '{content}' array (keys: {sorted(data)[:8]}).",
                kind="parse",
            )
        if not isinstance(rows, list):
            rows = []
        try:
            total = int(data.get("treesize", len(rows)))
        except (TypeError, ValueError):
            total = len(rows)
        return [r for r in rows if isinstance(r, dict)], total

    async def historic(self, params: Params) -> dict[str, Any]:
        """``historicdata.json`` with a local 5-per-minute guard."""
        now = time.monotonic()
        while self._historic_calls and now - self._historic_calls[0] > 60:
            self._historic_calls.popleft()
        if len(self._historic_calls) >= HISTORIC_LIMIT_PER_MINUTE:
            wait = 60 - (now - self._historic_calls[0])
            raise PRTGError(
                f"PRTG allows {HISTORIC_LIMIT_PER_MINUTE} historic-data requests per minute; "
                f"retry in {wait:.0f}s.",
                kind="rate_limited",
            )
        self._historic_calls.append(now)
        return await self.get_json("historicdata.json", params)

    async def get_property(
        self,
        object_id: int,
        name: str,
        *,
        channel_id: int | None = None,
    ) -> str | None:
        """One object (or channel) setting via ``getobjectproperty.htm``.

        Returns the value text, or ``None`` when PRTG says the property does not
        exist. The reply is XML ``<prtg><result>…</result></prtg>``.
        """
        params: list[tuple[str, str | int | float | bool | None]] = [
            ("id", object_id),
            ("name", name),
            ("show", "nohtml"),
        ]
        if channel_id is not None:
            params += [("subtype", "channel"), ("subid", channel_id)]
        response = await self._get("getobjectproperty.htm", params)
        match = _XML_RESULT_RE.search(response.text or "")
        if match is None:
            raise self._fail(
                f"getobjectproperty.htm reply for {name!r} has no <result>.", kind="parse"
            )
        value = match.group(1).strip()
        return None if value == PROPERTY_NOT_FOUND else value

    async def action(self, endpoint: str, params: Params) -> dict[str, Any]:
        """Call an action endpoint (``*.htm``). Success = HTTP 200 or 302; body ignored."""
        response = await self._get(endpoint, params)
        if response.status_code not in (200, 302):
            raise self._fail(
                f"Unexpected HTTP {response.status_code} from {endpoint}.",
                kind="http",
                status=response.status_code,
            )
        out: dict[str, Any] = {"http_status": response.status_code}
        location = response.headers.get("location")
        if location:
            out["location"] = self._redact(location)
            match = _OBJID_RE.search(location)
            if match:
                out["new_object_id"] = int(match.group(1))
        return out

    async def server_offset(self) -> timedelta | None:
        """PRTG server local time minus UTC, from ``getstatus.htm``'s clock.

        v1 shows times in the PRTG server's zone and v2 in UTC; this offset puts
        v2 times in the same zone. Cached for 6 hours (5 minutes after a failure).
        ``None`` when the clock can't be read; callers then keep UTC.
        """
        now = time.monotonic()
        if now < self._offset_until:
            return self._offset
        try:
            data = await self.get_json("getstatus.htm", [("id", 0)])
        except PRTGError:
            self._offset, self._offset_until = None, now + V2_RETRY_SECONDS
            return None
        utc_now = datetime.now(UTC).replace(tzinfo=None)
        self._offset = clock_offset(data.get("Clock"), utc_now)
        ttl = OFFSET_TTL_SECONDS if self._offset is not None else V2_RETRY_SECONDS
        self._offset_until = now + ttl
        return self._offset

    # -- API v2 ---------------------------------------------------------------

    def v2_usable(self) -> bool:
        """Should the next read try v2? False in v1 mode or during a failure cooldown."""
        if self.api == "v1":
            return False
        if self.api == "v2" or self.v2_state != "down":
            return True
        return time.monotonic() >= self._v2_retry_at

    def _v2_client(self) -> httpx.AsyncClient:
        if self._v2_http is None or self._v2_http.is_closed:
            self._v2_http = httpx.AsyncClient(
                base_url=self.server.v2_base_url,
                headers={"Accept": "application/json"},
                verify=_verify_arg(self._tls),
                timeout=_timeout(),
                follow_redirects=False,
                transport=self._transport,
            )
        return self._v2_http

    def _v2_fail(self, message: str, *, kind: str, status: int | None = None) -> PRTGError:
        message = self._redact(message)
        self.v2_errors += 1
        self.v2_last_error = message
        if kind in ("transport", "timeout", "auth") or (status is not None and status >= 500):
            # v2 is not usable from here (port closed, app server down, key not
            # accepted): skip it for a while instead of paying for it every call.
            self.v2_state = "down"
            self._v2_retry_at = time.monotonic() + V2_RETRY_SECONDS
        return PRTGError(message, kind=kind, status=status)

    async def v2_get(self, path: str, params: Params | None = None) -> tuple[Any, int | None]:
        """GET ``/api/v2{path}``. Returns ``(json, X-Total-Count)``; raises ``PRTGError``."""
        self.v2_requests += 1
        try:
            async with self._limit:
                response = await self._v2_client().get(
                    path,
                    params=list(params or []),
                    headers={"Authorization": f"Bearer {self.server.api_key}"},
                )
        except httpx.TimeoutException as exc:
            raise self._v2_fail(
                f"PRTG API v2 did not answer within {_timeout():.0f}s ({exc.__class__.__name__}).",
                kind="timeout",
            ) from None
        except httpx.HTTPError as exc:
            raise self._v2_fail(
                f"Could not reach PRTG API v2 at {self.server.v2_base_url}: "
                f"{redact_exception(exc, self.server.api_key)}",
                kind="transport",
            ) from None
        status = response.status_code
        if status >= 400:
            kinds = {400: "api", 401: "auth", 403: "auth", 404: "not_found"}
            raise self._v2_fail(
                f"PRTG API v2 returned HTTP {status} for {path}: {self._v2_error_text(response)}",
                kind=kinds.get(status, "http"),
                status=status,
            )
        data: Any = None
        if response.content:
            try:
                data = response.json()
            except ValueError:
                raise self._v2_fail(
                    f"PRTG API v2 returned non-JSON content for {path}.", kind="parse"
                ) from None
        self.v2_state = "ok"
        total_raw = response.headers.get("X-Total-Count", "")
        return data, int(total_raw) if total_raw.isdigit() else None

    def _v2_error_text(self, response: httpx.Response) -> str:
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("message"):
            text = f"{body.get('code', '')} {body['message']}".strip()
        else:
            text = _TAG_RE.sub(" ", response.text or "")
        return self._redact(" ".join(text.split())[:300] or "(no message)")

    async def v2_list(
        self,
        path: str,
        *,
        filter: str | None = None,
        include: str | None = None,
        cap: int = 15000,
    ) -> tuple[list[dict[str, Any]], int]:
        """Every object of a v2 list endpoint (paged by 3000). ``(items, total)``.

        More than ``cap`` matching objects raises ``PRTGError(kind="too_large")``
        so the caller falls back to v1's server-side paging.
        """
        items: list[dict[str, Any]] = []
        offset = 0
        while True:
            params: list[tuple[str, str | int | float | bool | None]] = [
                ("limit", V2_PAGE),
                ("offset", offset),
            ]
            if filter:
                params.append(("filter", filter))
            if include:
                params.append(("include", include))
            data, header_total = await self.v2_get(path, params)
            if not isinstance(data, list):
                raise self._v2_fail(f"PRTG API v2 {path} did not return a list.", kind="parse")
            total = header_total if header_total is not None else offset + len(data)
            if total > cap:
                raise PRTGError(
                    f"{total} objects match; more than this server reads from API v2 at once.",
                    kind="too_large",
                )
            items.extend(d for d in data if isinstance(d, dict))
            offset += len(data)
            if not data or offset >= total:
                return items, total

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "url": self.server.base_url,
            "auth": self.auth,
            "requests": self.requests,
            "errors": self.errors,
            "last_error": self.last_error,
        }
        if self.api != "v1":
            out["v2"] = {
                "url": self.server.v2_base_url,
                "state": self.v2_state,
                "requests": self.v2_requests,
                "errors": self.v2_errors,
                "last_error": self.v2_last_error,
            }
        return out

    async def aclose(self) -> None:
        for http in (self._http, self._v2_http):
            if http is not None:
                await http.aclose()


_clients: dict[str, PRTGClient] = {}


def get_client(name: str | None, *, tls: TlsConfig) -> PRTGClient | ResolveError:
    """Return the cached client for ``name`` (or the single/env server)."""
    server = resolve_server(name)
    if server is None:
        if name is not None:
            return ResolveError(f"Unknown PRTG server '{name}'. Use list_servers to see names.")
        return ResolveError(no_server_message())
    client = _clients.get(server.name)
    if client is None or client.server != server:
        client = PRTGClient(server, tls)
        _clients[server.name] = client
    return client


def cached_clients() -> dict[str, PRTGClient]:
    return dict(_clients)


def reset_clients() -> None:
    """Drop cached clients (tests)."""
    _clients.clear()


__all__ = [
    "HISTORIC_LIMIT_PER_MINUTE",
    "V2_PAGE",
    "V2_RETRY_SECONDS",
    "PRTGClient",
    "PRTGError",
    "ResolveError",
    "api_mode",
    "auth_mode",
    "cached_clients",
    "get_client",
    "reset_clients",
]
