"""Shared fixtures: a clean env with one fake PRTG server, and table-row builders."""

from __future__ import annotations

from typing import Any

import keyring
import pytest

from prtg_mcp import client as client_mod
from prtg_mcp.config import servers

BASE = "https://prtg.test"
API_KEY = "SECRETKEY1234567890"


@pytest.fixture
def keychain() -> dict[tuple[str, str], str]:
    """In-memory OS keychain, so no test can touch the real one."""
    return {}


@pytest.fixture(autouse=True)
def _clean_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, keychain: dict[tuple[str, str], str]
) -> None:
    for var in ("PRTG_HOST", "PRTG_API_KEY", "PRTG_PORT", "PRTG_AUTH", "PRTG_MODE", "PRTG_V2_PORT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PRTG_CONFIG", str(tmp_path / "missing.json"))
    # v1-only by default: these mocks serve v1. v2 tests set PRTG_API=auto/v2.
    monkeypatch.setenv("PRTG_API", "v1")
    monkeypatch.setattr(keyring, "get_password", lambda s, a: keychain.get((s, a)))
    monkeypatch.setattr(keyring, "set_password", lambda s, a, p: keychain.update({(s, a): p}))
    monkeypatch.setattr(keyring, "delete_password", lambda s, a: keychain.pop((s, a)))
    servers.load_server_config()
    client_mod.reset_clients()


@pytest.fixture
def prtg_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRTG_HOST", "prtg.test")
    monkeypatch.setenv("PRTG_API_KEY", API_KEY)


def sensor_row(
    objid: int,
    name: str,
    status: str,
    code: int,
    *,
    device: str = "core-sw-01",
    down_seconds: int = 0,
    message: str = "<div class='status'>OK</div>",
    message_raw: str = "OK",
) -> dict[str, Any]:
    return {
        "objid": objid,
        "objid_raw": objid,
        "name": name,
        "name_raw": name,
        "status": status,
        "status_raw": code,
        "lastvalue": "12 msec",
        "lastvalue_raw": 12.0,
        "device": device,
        "device_raw": device,
        "group": "Core",
        "group_raw": "Core",
        "probe": "Local Probe",
        "type": "Ping",
        "tags": "pingsensor core",
        "message": message,
        "message_raw": message_raw,
        "downtimesince": f"{down_seconds // 60} m" if down_seconds else "",
        "downtimesince_raw": down_seconds if down_seconds else "",
        "active": True,
        "active_raw": -1,
        "parentid": 2001,
        "parentid_raw": 2001,
    }
