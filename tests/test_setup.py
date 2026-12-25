"""Setup CLI: servers go to prtg.json, API keys only ever to the OS keychain."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import keyring
import pytest
import respx
from keyring.errors import NoKeyringError

from prtg_mcp import setup
from prtg_mcp.config import servers

from .conftest import API_KEY, BASE

SVC = "prtg-mcp"
Keychain = dict[tuple[str, str], str]


@pytest.fixture
def cfg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "conf" / "prtg.json"
    monkeypatch.setenv("PRTG_CONFIG", str(path))
    return path


def _type(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    """Queue key prompts; an unexpected extra prompt fails the test."""
    queue, prompts = list(answers), []

    def fake(prompt: str = "") -> str:
        prompts.append(prompt)
        return queue.pop(0)

    monkeypatch.setattr(setup.getpass, "getpass", fake)
    return prompts


def _no_keychain(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_a: Any) -> Any:
        raise NoKeyringError("no backend")

    for fn in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring, fn, fail)


def test_add_stores_key_in_keychain_only(
    cfg: Path, keychain: Keychain, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _type(monkeypatch, f"  {API_KEY}\n")
    assert setup.main(["add", "main", "https://prtg.test/index.htm"]) == 0
    assert keychain == {(SVC, "main"): API_KEY}
    assert json.loads(cfg.read_text()) == {"servers": [{"name": "main", "host": "prtg.test"}]}
    out = capsys.readouterr()
    assert API_KEY not in cfg.read_text() + out.out + out.err
    server = servers.resolve_server("main")
    assert server is not None and server.api_key == API_KEY


def test_http_scheme_and_ports_are_kept(
    cfg: Path, keychain: Keychain, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _type(monkeypatch, API_KEY)
    argv = ["add", "lab", "http://lab.test", "--port", "8080", "--v2-port", "1700"]
    assert setup.main(argv) == 0
    assert "unencrypted" in capsys.readouterr().err
    server = servers.resolve_server("lab")
    assert server is not None
    assert (server.base_url, server.v2_port) == ("http://lab.test:8080", 1700)


def test_shared_key_needs_no_prompt_per_server(
    cfg: Path, keychain: Keychain, monkeypatch: pytest.MonkeyPatch
) -> None:
    _type(monkeypatch, "sharedkey")
    assert setup.main(["defaults", "--key"]) == 0
    assert setup.main(["add", "main", "a.test"]) == 0
    assert setup.main(["add", "lab", "b.test"]) == 0
    assert keychain == {(SVC, "__default__"): "sharedkey"}
    lab = servers.resolve_server("lab")
    assert lab is not None and lab.api_key == "sharedkey"


def test_update_keeps_or_replaces_the_stored_key(
    cfg: Path, keychain: Keychain, monkeypatch: pytest.MonkeyPatch
) -> None:
    _type(monkeypatch, "one", "two")
    setup.main(["add", "main", "a.test"])
    assert setup.main(["add", "main", "b.test"]) == 0
    assert keychain[(SVC, "main")] == "one"
    assert setup.main(["add", "main", "b.test", "--key"]) == 0
    assert keychain[(SVC, "main")] == "two"
    assert json.loads(cfg.read_text())["servers"] == [{"name": "main", "host": "b.test"}]


@pytest.mark.parametrize(
    "argv",
    [
        ["add", "bad/name", "a.test"],
        ["add", "__default__", "a.test"],
        ["add", "main", "a.test:8080"],
        ["add", "main", "https://"],
        ["add", "main", "a.test", "--port", "70000"],
        ["add", "main", "a.test", "--v2-port", "0"],
        ["defaults"],
    ],
)
def test_bad_input_changes_nothing(
    cfg: Path, keychain: Keychain, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    _type(monkeypatch)
    assert setup.main(argv) == 2
    assert not cfg.exists() and not keychain


def test_blank_key_is_refused(
    cfg: Path, keychain: Keychain, monkeypatch: pytest.MonkeyPatch
) -> None:
    _type(monkeypatch, "  ")
    assert setup.main(["add", "main", "a.test"]) == 2
    assert not cfg.exists() and not keychain


def test_without_a_keychain_nothing_is_written_in_plaintext(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _no_keychain(monkeypatch)
    _type(monkeypatch, API_KEY)
    assert setup.main(["add", "main", "a.test"]) == 2
    assert not cfg.exists() and "PRTG_API_KEY" in capsys.readouterr().err


def test_a_keychain_that_drops_writes_is_an_error(
    cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keyring, "set_password", lambda s, a, p: None)
    _type(monkeypatch, API_KEY)
    assert setup.main(["add", "main", "a.test"]) == 2
    assert not cfg.exists()


@pytest.mark.parametrize("text", ["{not json", "[]", '{"servers": {}}'])
def test_unreadable_config_is_never_overwritten(
    cfg: Path, keychain: Keychain, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    cfg.parent.mkdir()
    cfg.write_text(text)
    _type(monkeypatch, API_KEY)
    assert setup.main(["add", "main", "a.test"]) == 2
    assert setup.main(["remove", "main"]) == 2
    assert cfg.read_text() == text and not keychain


def test_remove_deletes_server_and_key(
    cfg: Path, keychain: Keychain, monkeypatch: pytest.MonkeyPatch
) -> None:
    _type(monkeypatch, "a", "b")
    setup.main(["add", "main", "a.test"])
    setup.main(["add", "lab", "b.test"])
    assert setup.main(["remove", "main"]) == 0
    assert keychain == {(SVC, "lab"): "b"}
    assert [e["name"] for e in json.loads(cfg.read_text())["servers"]] == ["lab"]
    assert setup.main(["remove", "main"]) == 1


def test_list_reports_sources_not_keys(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _type(monkeypatch, "shared-key", "own-key")
    setup.main(["defaults", "--key"])
    setup.main(["add", "main", "a.test"])
    setup.main(["add", "lab", "b.test", "--key"])
    capsys.readouterr()
    assert setup.main(["list"]) == 0
    text = capsys.readouterr().out
    assert "shared-key" not in text and "own-key" not in text
    listed = {s["name"]: s["key_from"] for s in json.loads(text)["servers"]}
    assert listed == {"main": "keychain (shared default)", "lab": "keychain"}


def _plaintext(cfg: Path) -> None:
    cfg.parent.mkdir()
    entry = {"name": "main", "host": "a.test", "api_key": API_KEY, "site": "kept"}
    cfg.write_text(json.dumps({"note": "kept", "servers": [entry]}))


def test_plaintext_keys_move_to_the_keychain(cfg: Path, keychain: Keychain) -> None:
    _plaintext(cfg)
    servers.load_server_config()
    assert keychain == {(SVC, "main"): API_KEY}
    assert json.loads(cfg.read_text()) == {
        "note": "kept",
        "servers": [{"name": "main", "host": "a.test", "site": "kept"}],
    }


def test_plaintext_still_works_when_there_is_no_keychain(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _plaintext(cfg)
    before = cfg.read_text()
    _no_keychain(monkeypatch)
    servers.load_server_config()
    server = servers.resolve_server("main")
    assert server is not None and server.api_key == API_KEY
    err = capsys.readouterr().err
    assert cfg.read_text() == before and "plain text" in err and API_KEY not in err


@pytest.mark.parametrize(("status", "code"), [(200, 0), (401, 1)])
def test_connection_test_exit_code(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, status: int, code: int
) -> None:
    _type(monkeypatch, API_KEY)
    setup.main(["add", "main", "prtg.test"])
    capsys.readouterr()
    body = {"Version": "26.4", "treesize": 1, "probenode": [], "sensors": []}
    with respx.mock(base_url=BASE) as mock:
        mock.get(url__startswith=BASE).mock(return_value=httpx.Response(status, json=body))
        assert setup.main(["test", "main"]) == code
    text = capsys.readouterr().out
    assert json.loads(text)["reachable"] is (code == 0) and API_KEY not in text


def test_connection_test_without_a_server(cfg: Path) -> None:
    assert setup.main(["test", "nope"]) == 1
