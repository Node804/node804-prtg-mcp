"""Row normalisation, status parsing, redaction, config, history shaping."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from prtg_mcp._redact import REDACTED, redact_secrets
from prtg_mcp.config import servers
from prtg_mcp.prtg import normalize_row, parse_statuses
from prtg_mcp.tools.history import auto_average, downsample, parse_time, shape_histdata

from .conftest import sensor_row


def test_normalize_row_dedupes_raw_twins_and_marks_untrusted() -> None:
    row = normalize_row(
        sensor_row(
            1001,
            "Ping",
            "Down",
            5,
            down_seconds=3600,
            message="<div class='status'>Destination unreachable</div>",
            message_raw="Destination unreachable",
        )
    )
    assert row["id"] == 1001
    assert row["status"] == "Down" and row["status_code"] == 5
    assert row["message_untrusted"] == "Destination unreachable"
    assert row["down_seconds"] == 3600 and row["down_for"] == "60 m"
    assert row["tags"] == ["pingsensor", "core"]
    assert row["last_value"] == "12 msec"
    assert not any(k.endswith("_raw") for k in row)
    assert "message" not in row


def test_ok_message_and_empty_downtime_dropped() -> None:
    row = normalize_row(sensor_row(1, "Ping", "Up", 3))
    assert "message_untrusted" not in row and "down_for" not in row


def test_parse_statuses() -> None:
    assert parse_statuses(["down"]) == [5, 14]
    assert parse_statuses(["Warning", 10, "13"]) == [4, 10, 13]
    assert 7 in parse_statuses(["paused"])
    with pytest.raises(ValueError):
        parse_statuses(["broken"])


def test_redaction() -> None:
    text = "GET /api/table.json?apitoken=abcd1234&x=1 Authorization: Bearer zzzz9999"
    out = redact_secrets(text)
    assert "abcd1234" not in out and "zzzz9999" not in out and REDACTED in out
    assert redact_secrets("key KEYVALUE99 here", "KEYVALUE99") == f"key {REDACTED} here"


def test_env_fallback_and_scheme(monkeypatch: pytest.MonkeyPatch) -> None:
    assert servers.resolve_server() is None
    monkeypatch.setenv("PRTG_HOST", "http://prtg.local:8080/index.htm")
    monkeypatch.setenv("PRTG_API_KEY", "k" * 20)
    s = servers.resolve_server()
    assert s is not None and s.base_url == "http://prtg.local:8080"


def test_file_config_with_keyring(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    path = tmp_path / "prtg.json"
    path.write_text(
        json.dumps(
            {"servers": [{"name": "main", "host": "prtg-a"}, {"name": "lab", "host": "prtg-b"}]}
        )
    )
    monkeypatch.setenv("PRTG_CONFIG", str(path))
    keys = {"main": "mainkey123", "__default__": "defaultkey"}
    monkeypatch.setattr(servers, "_keyring_get", lambda account: keys.get(account))
    servers.load_server_config()
    assert servers.is_multi_server()
    assert servers.resolve_server() is None  # ambiguous: must name one
    main = servers.resolve_server("main")
    lab = servers.resolve_server("lab")
    assert main is not None and main.api_key == "mainkey123"
    assert lab is not None and lab.api_key == "defaultkey"
    assert all("api_key" not in s for s in servers.list_servers())


def test_parse_time_and_auto_average() -> None:
    assert parse_time("2026-12-01T08:30") == datetime(2026, 12, 1, 8, 30)
    assert parse_time("2026-12-01-08-30-00") == datetime(2026, 12, 1, 8, 30)
    with pytest.raises(ValueError):
        parse_time("yesterday-ish")
    assert auto_average(timedelta(hours=2)) == 0
    assert auto_average(timedelta(hours=24)) == 300
    assert auto_average(timedelta(days=7)) == 3600
    assert auto_average(timedelta(days=90)) == 86400


def test_shape_histdata_stats_and_downsample() -> None:
    rows = [
        {
            "datetime": f"t{i}",
            "datetime_raw": 1.0 * i,
            "Ping Time": f"{i} msec",
            "Ping Time_raw": float(i),
            "coverage": "100 %",
            "coverage_raw": 10000,
        }
        for i in range(1, 11)
    ]
    shaped, stats = shape_histdata(rows)
    assert shaped[0] == {"datetime": "t1", "Ping Time": 1.0, "coverage": 10000.0}
    assert stats["Ping Time"] == {"min": 1.0, "max": 10.0, "avg": 5.5, "samples": 10}
    assert stats["_units"]["Ping Time"] == "msec"
    assert len(downsample(shaped, 3)) == 3


def test_clean_text_unescapes_double_escaped_names() -> None:
    from prtg_mcp.prtg import clean_text

    assert clean_text("Probe Interval Delay non-WMI&amp;amp;SNMP") == (
        "Probe Interval Delay non-WMI&SNMP"
    )


def test_limit_mode_text_and_numeric() -> None:
    from prtg_mcp.tools._common import limit_mode_enabled

    assert limit_mode_enabled("Enable alerting based on limits") is True
    assert limit_mode_enabled("Disable limits") is False
    assert limit_mode_enabled("1") is True and limit_mode_enabled("0") is False
    assert limit_mode_enabled(None) is None and limit_mode_enabled("???") is None
