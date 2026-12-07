# CLAUDE.md — prtg-mcp (node804-prtg)

Read-first MCP server for PRTG's v1 HTTP API, built like `hpe-msa-mcp` and
`vcenter-mcp` in this repo (node804-mcp-toolkit, `register_*_tools(ctx)`,
server instructions, lean shaping, respx tests).

## Layout

| File | Purpose |
|---|---|
| `server.py` | `SERVER_INSTRUCTIONS`, `build_server(gate, tls, audit_sink)`, `main()` |
| `client.py` | `PRTGClient` (async httpx): `table()`, `get_json()`, `historic()`, `action()`; `PRTGError(kind)` |
| `config/servers.py` | `prtg.json` + keyring (`prtg-mcp` service) + env fallback |
| `prtg.py` | Status codes/aliases, column lists, `normalize_row()` |
| `_redact.py` | Scrubs `apitoken=`, Bearer headers, the literal key |
| `tools/_common.py` | `ToolContext`, `call()`, `project()`, `page()`, `resolve_one()` |
| `analysis.py` | Pure rules: log → episodes, flaps, recurrence, trend fit, time-to-limit |
| `notifications.py` | Pure rules: trigger parsing, Down-notification coverage |
| `tools/status.py` · `health.py` · `inventory.py` · `history.py` · `actions.py` | Tools by area |
| `tools/patterns.py` · `tools/notifications.py` | Flapping/recurring/trend tools; notification + coverage audits |

Keep analysis logic in the pure modules (unit-tested in `tests/test_analysis.py`);
tool modules only fetch, call the rules, and shape the output.

## Rules

- Errors are dicts with `error` + `error_kind`; never return an empty list for a failure.
- Server-side filtering/paging (`filter_*`, `count`, `start`) — repeated filters OR.
- Rows go through `normalize_row`; device/user text ends in `_untrusted`.
- Write tools are `Mode.STANDARD`, resolve the target first, refuse no-ops, and
  read back `status_after`. Nothing above STANDARD is registered.
- Never log or return the API key; route error text through `_redact`.

## Adding a tool

1. Write it inside the module's `register_*_tools(ctx)` with
   `@ctx.gate.tool(ctx.mcp, required=Mode.READ)`.
2. Use `await call(ctx, server, run)` with `run(client)` doing the PRTG calls.
3. Add it to `READ_TOOLS` / `WRITE_TOOLS` in `tests/test_tools.py` and test it with respx.
4. Update the README table and `skills/prtg-engineer/references/tool-map.md`.

## Checks

`ruff check src tests` · `mypy src` (strict) · `pytest -q`
