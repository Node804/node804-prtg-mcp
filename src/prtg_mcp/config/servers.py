"""PRTG server registry.

Two configuration sources, in priority order:

1. ``prtg.json`` (``$PRTG_CONFIG`` or ``~/.config/prtg-mcp/prtg.json``)::

       {
         "servers": [
           {"name": "main", "host": "prtg.example.local"},
           {"name": "lab", "host": "http://prtg-lab.example.local", "port": 8080,
            "v2_port": 1616}
         ]
       }

   API keys live in the OS keychain (service ``prtg-mcp``; account = server
   name, else ``__default__``), else ``PRTG_API_KEY``. Manage both with the
   ``node804-prtg-setup`` CLI. A plaintext ``api_key`` found in the file is
   moved to the keychain on load and stripped; it is only used from the file
   when the machine has no keychain.

2. ``PRTG_HOST`` + ``PRTG_API_KEY`` (+ optional ``PRTG_PORT``) env vars —
   single-server fallback when no file is present.

Most shops run one PRTG core; with one server the ``server`` tool parameter is
optional. With several, tools require it so nothing silently hits the wrong one.

``v2_port`` (default ``$PRTG_V2_PORT`` or 1616) is where PRTG API v2 listens;
it is always HTTPS on the same host.

``host`` may carry a scheme: ``http://`` selects plain HTTP (PRTG's default
install listens on 80 until a certificate is configured); otherwise HTTPS.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

KEYRING_SERVICE: Final = "prtg-mcp"
DEFAULT_KEYRING_ACCOUNT: Final = "__default__"
_NAME_RE = re.compile(r"^[A-Za-z0-9._\- ]+$")


class PRTGServer(BaseModel):
    """A resolved PRTG target (API key populated)."""

    name: str = Field(min_length=1, max_length=63)
    host: str = Field(min_length=1)
    scheme: Literal["https", "http"] = "https"
    port: int | None = Field(default=None, ge=1, le=65535)
    v2_port: int = Field(default=1616, ge=1, le=65535)
    api_key: str = Field(min_length=1, repr=False)

    model_config = ConfigDict(frozen=True)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if not _NAME_RE.match(v) or v == DEFAULT_KEYRING_ACCOUNT:
            raise ValueError("Invalid PRTG server name.")
        return v

    @property
    def base_url(self) -> str:
        default_port = 443 if self.scheme == "https" else 80
        port = "" if self.port in (None, default_port) else f":{self.port}"
        return f"{self.scheme}://{self.host}{port}"

    @property
    def v2_base_url(self) -> str:
        """PRTG API v2 lives on the application server (always HTTPS, port 1616 by default)."""
        return f"https://{self.host}:{self.v2_port}/api/v2"


class _FileEntry(BaseModel):
    name: str
    host: str
    port: int | None = None
    v2_port: int | None = None
    api_key: str | None = Field(default=None, repr=False)
    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)


class _FileSchema(BaseModel):
    servers: list[_FileEntry] = Field(default_factory=list)
    model_config = ConfigDict(extra="ignore")


_servers: list[PRTGServer] = []
_skipped: list[dict[str, str]] = []


def get_config_path() -> Path:
    raw = os.environ.get("PRTG_CONFIG", "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".config" / "prtg-mcp" / "prtg.json"


def load_server_config() -> None:
    """Load servers from file + keychain. Idempotent; never raises."""
    global _servers, _skipped
    _servers, _skipped = [], []
    path = get_config_path()
    text: str | None = None
    with suppress(OSError):
        text = path.read_text(encoding="utf-8")
    if not text or not text.strip():
        return
    try:
        data = json.loads(text)
        parsed = _FileSchema.model_validate(data)
    except (json.JSONDecodeError, ValueError) as err:
        print(
            f"[prtg-mcp] WARNING: could not parse {path} ({err.__class__.__name__}). "
            "Ignoring it; using env fallback if set.",
            file=sys.stderr,
        )
        return
    _migrate_plaintext(path, data, parsed)

    for fe in parsed.servers:
        key, _source = _resolve_api_key(fe)
        if not key:
            _skipped.append({"name": fe.name, "reason": "no API key configured"})
            print(
                f"[prtg-mcp] WARNING: server '{fe.name}' has no API key; skipping.", file=sys.stderr
            )
            continue
        try:
            scheme, host = _split_host(fe.host)
            _servers.append(
                PRTGServer(
                    name=fe.name,
                    host=host,
                    scheme=scheme,
                    port=fe.port,
                    v2_port=fe.v2_port or _default_v2_port(),
                    api_key=key,
                )
            )
        except ValueError:
            _skipped.append({"name": fe.name, "reason": "invalid entry"})


def resolve_server(name: str | None = None) -> PRTGServer | None:
    """Resolve a server by name, the single configured server, or env fallback."""
    if name is not None:
        for s in _servers:
            if s.name == name:
                return s
        if not _servers and name == "env":
            return _env_server()
        return None
    if len(_servers) == 1:
        return _servers[0]
    if len(_servers) > 1:
        return None
    return _env_server()


def _env_server() -> PRTGServer | None:
    raw_host = os.environ.get("PRTG_HOST", "").strip()
    key = os.environ.get("PRTG_API_KEY", "").strip() or _keyring_get(DEFAULT_KEYRING_ACCOUNT)
    if not (raw_host and key):
        return None
    port: int | None = None
    with suppress(ValueError):
        raw_port = os.environ.get("PRTG_PORT", "").strip()
        port = int(raw_port) if raw_port else None
    scheme, host = _split_host(raw_host)
    try:
        return PRTGServer(
            name="env",
            host=host,
            scheme=scheme,
            port=port,
            v2_port=_default_v2_port(),
            api_key=key,
        )
    except ValueError:
        return None


def _default_v2_port() -> int:
    raw = os.environ.get("PRTG_V2_PORT", "").strip()
    if raw.isdigit() and 0 < int(raw) < 65536:
        return int(raw)
    return 1616


def is_multi_server() -> bool:
    return len(_servers) > 1


def list_servers() -> list[dict[str, object]]:
    """API-key-free view of configured servers (plus env fallback when used)."""
    out: list[dict[str, object]] = [{"name": s.name, "url": s.base_url} for s in _servers]
    if not _servers:
        env = _env_server()
        if env is not None:
            out.append({"name": env.name, "url": env.base_url, "source": "env"})
    return out


def skipped_servers() -> list[dict[str, str]]:
    return list(_skipped)


def no_server_message() -> str:
    if len(_servers) > 1:
        names = ", ".join(s.name for s in _servers)
        return f"Several PRTG servers are configured ({names}); pass server=<name>."
    return (
        "No PRTG server configured. Run 'node804-prtg-setup add <name> <host>', or set "
        "PRTG_HOST and PRTG_API_KEY."
    )


# --- Setup CLI support (never exposed as MCP tools) ---------------------------


def validate_server(*, name: str, host: str, port: int | None, v2_port: int | None) -> str:
    """Check an entry before anything is saved. Returns the host as stored in the file."""
    try:
        scheme, clean = _split_host(host)
    except ValueError:
        clean, scheme = "", "https"
    if not clean or re.search(r"[\s@:]", clean):
        raise ValueError(f"invalid host '{host}' (give a hostname or IP; use --port for a port).")
    for label, value in (("port", port), ("v2 port", v2_port)):
        if value is not None and not 1 <= value <= 65535:
            raise ValueError(f"invalid {label} {value}.")
    try:
        PRTGServer(name=name, host=clean, api_key="unused")
    except ValueError:
        raise ValueError(
            f"invalid name '{name}' (letters, digits, space, '.', '_' and '-'; 63 at most)."
        ) from None
    return f"http://{clean}" if scheme == "http" else clean


def stored_key_exists(account: str) -> bool:
    return _keyring_get(account) is not None


def save_server(
    *, name: str, host: str, port: int | None, v2_port: int | None, api_key: str | None
) -> None:
    """Add or update a server; ``api_key`` (when given) goes to the keychain only."""
    data = read_config()
    entries = data.setdefault("servers", [])
    record = next((e for e in entries if e["name"] == name), None)
    if record is None:
        record = {"name": name}
        entries.append(record)
    record["host"] = host
    for field, value in (("port", port), ("v2_port", v2_port)):
        if value is None:
            record.pop(field, None)
        else:
            record[field] = value
    if api_key:
        _keyring_set(name, api_key)
    _write(get_config_path(), data)
    load_server_config()


def save_default_key(api_key: str) -> None:
    """Store the key shared by every server without its own."""
    _keyring_set(DEFAULT_KEYRING_ACCOUNT, api_key)
    load_server_config()


def remove_server(name: str) -> bool:
    """Remove a server and its keychain key. False when neither existed."""
    if name == DEFAULT_KEYRING_ACCOUNT:
        return False
    data = read_config()
    entries = data.get("servers") or []
    kept = [e for e in entries if e["name"] != name]
    removed = len(kept) != len(entries)
    if removed:
        data["servers"] = kept
        _write(get_config_path(), data)
    if stored_key_exists(name):
        import keyring

        keyring.delete_password(KEYRING_SERVICE, name)
        removed = True
    load_server_config()
    return removed


def describe_config() -> dict[str, Any]:
    """Key-free view of the file for the setup CLI, with each key's source."""
    parsed = _FileSchema.model_validate(read_config())
    return {
        "config": str(get_config_path()),
        "shared_key_set": stored_key_exists(DEFAULT_KEYRING_ACCOUNT),
        "servers": [
            {
                "name": e.name,
                "host": e.host,
                "port": e.port,
                "v2_port": e.v2_port or _default_v2_port(),
                "key_from": _resolve_api_key(e)[1],
            }
            for e in parsed.servers
        ],
    }


def read_config() -> dict[str, Any]:
    """Raw config for editing. Raises on a damaged file, so it is never overwritten."""
    path = get_config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
        _FileSchema.model_validate(data)
    except ValueError:
        raise ValueError(f"{path} is not a valid config file; fix or move it first.") from None
    return dict(data)


def _write(path: Path, data: dict[str, Any]) -> None:
    """Replace the config atomically, readable only by the owner."""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")  # mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2) + "\n")
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


# --- API keys -----------------------------------------------------------------


def _resolve_api_key(entry: _FileEntry) -> tuple[str | None, str | None]:
    """``(key, source)``: the server's own, then the shared default, then the env var.

    A key in the file only survives loading when there is no keychain to move it to.
    """
    for key, source in (
        (_keyring_get(entry.name), "keychain"),
        (entry.api_key, "prtg.json (plain text)"),
        (_keyring_get(DEFAULT_KEYRING_ACCOUNT), "keychain (shared default)"),
        (os.environ.get("PRTG_API_KEY", "").strip(), "PRTG_API_KEY"),
    ):
        if key:
            return key, source
    return None, None


def _migrate_plaintext(path: Path, data: dict[str, Any], parsed: _FileSchema) -> None:
    """Move API keys found in the file to the keychain, then strip them from the file."""
    pending = {e.name: e.api_key for e in parsed.servers if e.api_key}
    if not pending:
        return
    try:
        for account, key in pending.items():
            _keyring_set(account, key)
        for entry in data["servers"]:
            entry.pop("api_key", None)
        _write(path, data)
    except (ValueError, OSError) as err:
        print(
            f"[prtg-mcp] WARNING: {path} holds an API key in plain text and it could not be "
            f"moved to the OS keychain ({err.__class__.__name__}).",
            file=sys.stderr,
        )
        return
    print(
        f"[prtg-mcp] Moved {len(pending)} API key(s) from {path} to the OS keychain.",
        file=sys.stderr,
    )


def _keyring_set(account: str, api_key: str) -> None:
    """Store a key and confirm it reads back (some backends silently drop writes)."""
    try:
        import keyring

        keyring.set_password(KEYRING_SERVICE, account, api_key)
    except Exception as exc:
        raise ValueError(
            f"the OS keychain is not usable here ({exc.__class__.__name__}); nothing was saved. "
            "Set PRTG_API_KEY in the server's environment instead."
        ) from None
    if _keyring_get(account) != api_key:
        raise ValueError(
            "the OS keychain did not keep the API key; nothing was saved to the config. "
            "Set PRTG_API_KEY in the server's environment instead."
        )


def _keyring_get(account: str) -> str | None:
    try:
        import keyring

        value = keyring.get_password(KEYRING_SERVICE, account)
        return str(value) if value else None
    except Exception:
        return None


def _split_host(raw: str) -> tuple[Literal["https", "http"], str]:
    h = raw.strip()
    scheme: Literal["https", "http"] = "https"
    if h.lower().startswith("http://"):
        scheme = "http"
    h = re.sub(r"^https?://", "", h, flags=re.IGNORECASE)
    h = h.split("/", 1)[0].strip()
    if not h:
        raise ValueError("empty host")
    return scheme, h


__all__ = [
    "DEFAULT_KEYRING_ACCOUNT",
    "PRTGServer",
    "describe_config",
    "get_config_path",
    "is_multi_server",
    "list_servers",
    "load_server_config",
    "no_server_message",
    "read_config",
    "remove_server",
    "resolve_server",
    "save_default_key",
    "save_server",
    "skipped_servers",
    "stored_key_exists",
    "validate_server",
]
