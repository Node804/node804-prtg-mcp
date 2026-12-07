"""HTTP client: auth placement, secret redaction, error mapping, action handling."""

from __future__ import annotations

import logging

import httpx
import pytest
import respx
from node804_mcp_toolkit import TlsConfig

from prtg_mcp.client import PRTGClient, PRTGError
from prtg_mcp.config.servers import PRTGServer

from .conftest import API_KEY, BASE

SERVER = PRTGServer(name="t", host="prtg.test", api_key=API_KEY)
TLS = TlsConfig(verify=False)


def _client() -> PRTGClient:
    return PRTGClient(SERVER, TLS)


@respx.mock
async def test_header_auth_keeps_key_out_of_url() -> None:
    route = respx.get(f"{BASE}/api/table.json").respond(json={"treesize": 0, "sensors": []})
    rows, total = await _client().table("sensors", "objid")
    assert rows == [] and total == 0
    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert API_KEY not in str(request.url)


@respx.mock
async def test_query_auth_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRTG_AUTH", "query")
    route = respx.get(f"{BASE}/api/table.json").respond(json={"treesize": 0, "sensors": []})
    await _client().table("sensors", "objid")
    request = route.calls.last.request
    assert request.url.params["apitoken"] == API_KEY
    assert "Authorization" not in request.headers


@respx.mock
async def test_auto_auth_falls_back_to_query_on_401(caplog: pytest.LogCaptureFixture) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("apitoken") == API_KEY:
            return httpx.Response(200, json={"treesize": 0, "sensors": []})
        return httpx.Response(401, text="Unauthorized")

    route = respx.get(f"{BASE}/api/table.json").mock(side_effect=reply)
    client = _client()
    await client.table("sensors", "objid")
    assert client.auth == "query"
    assert route.call_count == 2
    first, second = (c.request for c in route.calls)
    assert first.headers["Authorization"] == f"Bearer {API_KEY}"
    assert "Authorization" not in second.headers
    # Remembered: the next call goes straight to the query parameter.
    await client.table("sensors", "objid")
    assert route.call_count == 3
    assert route.calls.last.request.url.params["apitoken"] == API_KEY
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "apitoken=" in warnings[0].getMessage()
    assert API_KEY not in caplog.text


@respx.mock
async def test_header_mode_does_not_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRTG_AUTH", "header")
    route = respx.get(f"{BASE}/api/table.json").respond(401, text="Unauthorized")
    with pytest.raises(PRTGError):
        await _client().table("sensors", "objid")
    assert route.call_count == 1


@respx.mock
async def test_repeated_filters_are_sent_as_repeats() -> None:
    route = respx.get(f"{BASE}/api/table.json").respond(json={"treesize": 0, "sensors": []})
    await _client().table("sensors", "objid", filters=[("filter_status", 5), ("filter_status", 4)])
    assert route.calls.last.request.url.params.get_list("filter_status") == ["5", "4"]


@respx.mock
async def test_401_is_auth_error() -> None:
    respx.get(f"{BASE}/api/table.json").respond(401, text="Unauthorized")
    with pytest.raises(PRTGError) as exc:
        await _client().table("sensors", "objid")
    assert exc.value.kind == "auth" and exc.value.status == 401


@respx.mock
async def test_400_surfaces_prtg_error_text_redacted() -> None:
    body = f"<prtg><error>Bad request apitoken={API_KEY}</error></prtg>"
    respx.get(f"{BASE}/api/table.json").respond(400, text=body)
    with pytest.raises(PRTGError) as exc:
        await _client().table("sensors", "objid")
    assert "Bad request" in exc.value.message
    assert API_KEY not in exc.value.message


@respx.mock
async def test_transport_error_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRTG_AUTH", "query")
    respx.get(f"{BASE}/api/table.json").mock(
        side_effect=httpx.ConnectError(f"failed for {BASE}/api/table.json?apitoken={API_KEY}")
    )
    with pytest.raises(PRTGError) as exc:
        await _client().table("sensors", "objid")
    assert exc.value.kind == "transport"
    assert API_KEY not in exc.value.message


@respx.mock
async def test_non_json_is_error_not_empty() -> None:
    respx.get(f"{BASE}/api/table.json").respond(200, text="<html>login page</html>")
    with pytest.raises(PRTGError) as exc:
        await _client().table("sensors", "objid")
    assert exc.value.kind == "parse"


@respx.mock
async def test_missing_content_array_is_error() -> None:
    respx.get(f"{BASE}/api/table.json").respond(json={"treesize": 3})
    with pytest.raises(PRTGError):
        await _client().table("sensors", "objid")


@respx.mock
async def test_action_html_200_is_success() -> None:
    respx.get(f"{BASE}/api/pause.htm").respond(200, text="<HTML>OK</HTML>")
    out = await _client().action("pause.htm", [("id", 1), ("action", 0)])
    assert out == {"http_status": 200}


@respx.mock
async def test_action_302_returns_new_object_id() -> None:
    respx.get(f"{BASE}/api/duplicateobject.htm").respond(
        302, headers={"Location": "/sensor.htm?id=4321"}
    )
    out = await _client().action("duplicateobject.htm", [("id", 1)])
    assert out["http_status"] == 302 and out["new_object_id"] == 4321


@respx.mock
async def test_historic_rate_limit_is_local() -> None:
    respx.get(f"{BASE}/api/historicdata.json").respond(json={"histdata": []})
    client = _client()
    for _ in range(5):
        await client.historic([("id", 1)])
    with pytest.raises(PRTGError) as exc:
        await client.historic([("id", 1)])
    assert exc.value.kind == "rate_limited"


def test_httpx_logger_is_quiet() -> None:
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
