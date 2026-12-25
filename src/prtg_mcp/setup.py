"""``node804-prtg-setup``: operator-run CLI to manage prtg.json + keychain.

    node804-prtg-setup add main prtg.example.local
    node804-prtg-setup add lab http://prtg-lab.example.local --port 8080
    node804-prtg-setup defaults --key          # one key shared by every server
    node804-prtg-setup list
    node804-prtg-setup test main
    node804-prtg-setup remove lab

API keys are always prompted (never taken from argv, which lands in shell
history and process listings) and stored in the OS keychain. ``--key`` is a
switch that asks for the prompt; it takes no value.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys
from typing import Any

from node804_mcp_toolkit import resolve_tls_config

from .client import PRTGClient, ResolveError, get_client
from .config.servers import (
    DEFAULT_KEYRING_ACCOUNT,
    describe_config,
    get_config_path,
    load_server_config,
    read_config,
    remove_server,
    save_default_key,
    save_server,
    stored_key_exists,
    validate_server,
)
from .tools.status import probe_connectivity


def _prompt_key(label: str) -> str:
    key = getpass.getpass(label).strip()
    if not key:
        raise ValueError("no API key entered; nothing was saved.")
    return key


def _report_saved(what: str, key: str | None) -> None:
    print(f"Saved {what}.")
    if key:
        print("API key stored in the OS keychain.")
    print("Restart the MCP server to pick up the change.")


def _cmd_add(a: argparse.Namespace) -> int:
    read_config()  # refuse a damaged file before asking for a key
    host = validate_server(name=a.name, host=a.host, port=a.port, v2_port=a.v2_port)
    if host.startswith("http://"):
        print("WARNING: http:// sends the API key unencrypted; prefer HTTPS.", file=sys.stderr)
    key: str | None = None
    if a.key:
        key = _prompt_key(f"API key for {host}: ")
    elif stored_key_exists(a.name):
        print(f"Keeping the API key already stored for '{a.name}' (use --key to replace it).")
    elif stored_key_exists(DEFAULT_KEYRING_ACCOUNT):
        print("Using the shared default API key.")
    else:
        key = _prompt_key(f"API key for {host}: ")
    save_server(name=a.name, host=host, port=a.port, v2_port=a.v2_port, api_key=key)
    _report_saved(f"'{a.name}' to {get_config_path()}", key)
    return 0


def _cmd_defaults(a: argparse.Namespace) -> int:
    if not a.key:
        raise ValueError("give --key to set the shared API key.")
    key = _prompt_key("Shared API key: ")
    save_default_key(key)
    _report_saved("the shared default", key)
    return 0


def _cmd_list(_a: argparse.Namespace) -> int:
    print(json.dumps(describe_config(), indent=2))
    return 0


def _cmd_remove(a: argparse.Namespace) -> int:
    if remove_server(a.name):
        print(f"Removed '{a.name}' and its stored API key.")
        return 0
    print(f"No PRTG server named '{a.name}'.", file=sys.stderr)
    return 1


async def _probe(client: PRTGClient) -> dict[str, Any]:
    try:
        return await probe_connectivity(client)
    finally:
        await client.aclose()


def _cmd_test(a: argparse.Namespace) -> int:
    client = get_client(a.name, tls=resolve_tls_config(dict(os.environ), prefix="PRTG"))
    if isinstance(client, ResolveError):
        print(f"Error: {client.message}", file=sys.stderr)
        return 1
    result = asyncio.run(_probe(client))
    print(json.dumps(result, indent=2, default=str))
    return 0 if result["reachable"] else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="node804-prtg-setup",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    add = sub.add_parser("add", help="Add or update a PRTG server")
    add.add_argument("name", help="Short name used as the 'server' tool parameter")
    add.add_argument("host", help="Hostname or IP; an http:// prefix selects plain HTTP")
    add.add_argument("--port", type=int, help="Web/API v1 port (default 443, or 80 for http://)")
    add.add_argument("--v2-port", type=int, help="API v2 port (default 1616)")
    add.add_argument(
        "--key", action="store_true", help="Prompt for an API key even if one is stored"
    )
    add.set_defaults(fn=_cmd_add)

    d = sub.add_parser("defaults", help="Set the API key shared by servers without their own")
    d.add_argument("--key", action="store_true", help="Prompt for the shared API key")
    d.set_defaults(fn=_cmd_defaults)

    sub.add_parser("list", help="Show configured servers (no keys)").set_defaults(fn=_cmd_list)

    r = sub.add_parser("remove", help="Remove a server and its stored API key")
    r.add_argument("name")
    r.set_defaults(fn=_cmd_remove)

    t = sub.add_parser("test", help="Live, read-only connection test")
    t.add_argument("name", nargs="?", help="Optional with a single server")
    t.set_defaults(fn=_cmd_test)
    return p


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``node804-prtg-setup`` console script."""
    args = build_parser().parse_args(argv)
    load_server_config()
    try:
        return int(args.fn(args))
    except (ValueError, OSError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nAborted; nothing further was saved.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
