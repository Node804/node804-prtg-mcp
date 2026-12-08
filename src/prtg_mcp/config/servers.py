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

   API keys never live in the file. They come from the OS keychain (service
   ``prtg-mcp``; account = server name, else ``__default__``), else
   ``PRTG_API_KEY``. Set one with the keyring CLI::

       keyring set prtg-mcp main
       keyring set prtg-mcp __default__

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
from contextlib import suppress
from pathlib import Path
from typing import Final, Literal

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
    model_config = ConfigDict(extra="ignore")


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
        parsed = _FileSchema.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValueError) as err:
        print(
            f"[prtg-mcp] WARNING: could not parse {path} ({err.__class__.__name__}). "
            "Ignoring it; using env fallback if set.",
            file=sys.stderr,
        )
        return

    for fe in parsed.servers:
        key = _resolve_api_key(fe.name)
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
        "No PRTG server configured. Set PRTG_HOST and PRTG_API_KEY, or create "
        f"{get_config_path()} and store the API key with 'keyring set {KEYRING_SERVICE} <name>'."
    )


def _resolve_api_key(name: str) -> str | None:
    for account in (name, DEFAULT_KEYRING_ACCOUNT):
        key = _keyring_get(account)
        if key:
            return key
    return os.environ.get("PRTG_API_KEY", "").strip() or None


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
    "PRTGServer",
    "get_config_path",
    "is_multi_server",
    "list_servers",
    "load_server_config",
    "no_server_message",
    "resolve_server",
    "skipped_servers",
]
