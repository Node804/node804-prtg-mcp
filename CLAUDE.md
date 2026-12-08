# CLAUDE.md — prtg-mcp (node804-prtg)

Read-first MCP server for PRTG's API v2 (where it covers the call) and v1 HTTP API, built like `hpe-msa-mcp` and
`vcenter-mcp` in this repo (node804-mcp-toolkit, `register_*_tools(ctx)`,
server instructions, lean shaping, respx tests).

## Checks — run before calling work done

```
python scripts/check.py
```

Runs ruff lint, ruff format check, mypy (strict) and pytest; report-only, runs
every check even after a failure, exits non-zero if any fails. CI
(`.github/workflows/ci.yml`) runs the same command on Python 3.13 and 3.14.
To fix lint/format: `ruff check --fix .` then `ruff format .` and re-run.
Tests are mocked — no PRTG needed. `scripts/live_check.py` is the separate,
read-only check against a real PRTG (needs config and a key; never in CI).
Optional git hook: `pre-commit install` (ruff pinned to the same 0.15.13).

## Layout

| File | Purpose |
|---|---|
| `server.py` | `SERVER_INSTRUCTIONS`, `build_server(gate, tls, audit_sink)`, `main()` |
| `client.py` | `PRTGClient` (async httpx): v1 `table()`, `get_json()`, `historic()`, `action()`; v2 `v2_get()`, `v2_list()`, `v2_usable()`; `PRTGError(kind)` |
| `v2.py` | Pure v2 rules: status tokens, `normalize_object()` (v2 object → v1-shaped row), substring `matches()`, time series |
| `tools/_v2.py` | `prefer_v2(client, v2_fn, v1_fn)` (try v2, fall back, label `api`), v2 lookup, last values |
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
- Rows go through `normalize_row` (v1) or `v2.normalize_object` (v2) and keep
  the same field names; device/user text ends in `_untrusted`.
- A read tool that v2 can serve wraps both ways in `prefer_v2`; the v2 way
  returns `None` when it can't express the request. Tests default to
  `PRTG_API=v1` (conftest); v2 tests set `auto`/`v2` and mock
  `https://prtg.test:1616/api/v2`.
- Write tools are `Mode.STANDARD`, resolve the target first, refuse no-ops, and
  read back `status_after`. Nothing above STANDARD is registered.
- Never log or return the API key; route error text through `_redact`.

## Adding a tool

1. Write it inside the module's `register_*_tools(ctx)` with
   `@ctx.gate.tool(ctx.mcp, required=Mode.READ)`.
2. Use `await call(ctx, server, run)` with `run(client)` doing the PRTG calls.
3. Add it to `READ_TOOLS` / `WRITE_TOOLS` in `tests/test_tools.py` and test it with respx.
4. Update the README table and `skills/prtg-engineer/references/tool-map.md`.

