# node804-prtg (prtg-mcp): agent instructions

Read-first MCP server for Paessler PRTG. It uses PRTG API v2 where v2 covers the
call and falls back to the v1 HTTP API, built like `hpe-msa-mcp` and
`vcenter-mcp` (node804-mcp-toolkit, `register_*_tools(ctx)`, server
instructions, lean shaping, respx tests). Network engineers and AI assistants
use it to answer "is monitoring healthy?" questions. If it breaks, they get
wrong or missing alarms. The worst cases are a failure reported as "nothing
found", or a write tool changing the wrong object.

## Check

```powershell
python scripts/check.py                              # everything CI runs; green before a task is done
.venv\Scripts\python -m pytest tests/test_v2.py -q   # one test file
uv pip install -e ..\mcp-toolkit-py -e ".[dev]"      # fresh clone; safe to rerun (OneDrive: UV_LINK_MODE=copy)
.venv\Scripts\node804-prtg                           # run the server (stdio)
```

`scripts/check.py` runs ruff lint, ruff format check, mypy (strict) and pytest.
It runs every check even after one fails and exits non-zero if any failed. CI
(`.github/workflows/ci.yml`) runs the same command on Python 3.13 and 3.14.
To fix lint and format: `ruff check --fix .`, then `ruff format .`, then
re-run. Tests mock PRTG (v1 and v2) with respx; none need a live server.
`scripts/live_check.py` is a separate, read-only check against a real PRTG. It
needs config and a key, never runs in CI, and writes `prtg_live_report.json`,
which is gitignored and must never be committed. Optional git hook:
`pre-commit install` (ruff pinned to the same 0.15.13).

## Layout

| File | Purpose |
|---|---|
| `server.py` | `SERVER_INSTRUCTIONS`, `build_server(gate, tls, audit_sink)`, `main()` |
| `client.py` | `PRTGClient` (async httpx): v1 `table()`, `get_json()`, `historic()`, `action()`; v2 `v2_get()`, `v2_list()`, `v2_usable()`; `server_offset()` (PRTG clock); `PRTGError(kind)` |
| `v2.py` | Pure v2 rules: status tokens, `normalize_object()` (v2 object → v1-shaped row), substring `matches()`, time series, `format_time()` (PRTG server zone) |
| `tools/_v2.py` | `prefer_v2(client, v2_fn, v1_fn)` (try v2, fall back, label `api`), v2 lookup, last values, sensor channels |
| `config/servers.py` | `prtg.json` + keyring (`prtg-mcp` service) + env fallback; writers used only by the setup CLI |
| `setup.py` | `node804-prtg-setup`: operator CLI for servers and keys. Never exposed as MCP tools |
| `prtg.py` | Status codes/aliases, column lists, `normalize_row()` |
| `_redact.py` | Scrubs `apitoken=`, Bearer headers, the literal key |
| `tools/_common.py` | `ToolContext`, `call()`, `project()`, `page()`, `resolve_one()`, `channel_limits()` |
| `analysis.py` | Pure rules: log → episodes, flaps, recurrence, trend fit, time-to-limit, clock offsets |
| `notifications.py` | Pure rules: trigger parsing, Down-notification coverage |
| `tools/status.py` · `health.py` · `inventory.py` · `history.py` · `actions.py` | Tools by area |
| `tools/patterns.py` · `tools/notifications.py` | Flapping/recurring/trend tools; notification + coverage audits |

Keep analysis logic in the pure modules (`analysis.py`, `notifications.py`,
`v2.py`, unit-tested in `tests/test_analysis.py` and `tests/test_v2.py`). Tool
modules only fetch data, call the rules and shape the output.

## Rules

- Errors are dicts with `error` + `error_kind`. Never return an empty list for
  a failure.
- Filter and page on the server where the API allows it (`filter_*`, `count`,
  `start` on v1; `filter`, `limit`, `offset` on v2). Repeated filters OR.
  v2 has no substring match, so substring filters run client-side over v2
  lists.
- Rows go through `normalize_row` (v1) or `v2.normalize_object` (v2) and keep
  the same field names. Device and user text ends in `_untrusted`.
- A read tool that v2 can serve wraps both ways in `prefer_v2`. The v2 way
  returns `None` when it can't express the request. Results carry `api`, and
  `v2_fallback` when v1 answered after a v2 error.
- v2 times are shown in the PRTG server's zone with the offset
  (`format_time(stamp, await client.server_offset())`), never as bare UTC,
  unless the offset is unknown.
- Tests default to `PRTG_API=v1` (conftest). v2 tests use the `v2_env`
  fixture: `PRTG_API=auto`, a fixed -05:00 PRTG clock, mocks at
  `https://prtg.test:1616/api/v2`.
- Write tools are `Mode.STANDARD`. They resolve the target first, refuse no-ops
  and read back `status_after`. Nothing above STANDARD is registered.
- Never log or return the API key. Route error text through `_redact`.
- Keep site-specific details (hostnames, sensor names, live data) out of the
  repo. Tests use anonymised shapes.
- Formatting and lint follow `pyproject.toml` (ruff, line length 100). Don't
  reformat files the task doesn't touch.

## Adding a tool

1. Write it inside the module's `register_*_tools(ctx)` with
   `@ctx.gate.tool(ctx.mcp, required=Mode.READ)`.
2. Use `await call(ctx, server, run)` with `run(client)` doing the PRTG calls.
   If v2 can answer it, use `prefer_v2(client, v2, v1)`.
3. Add it to `READ_TOOLS` / `WRITE_TOOLS` in `tests/test_tools.py` and test it
   with respx (both APIs when it uses `prefer_v2`).
4. Update the README table, `skills/prtg-engineer/references/tool-map.md`
   and `docs/current-behavior.md`.

## Working here

- Current behaviour: `docs/current-behavior.md`. Start there, then verify the
  sources it cites. Before review, update it to the verified outcome, with
  tests and gaps.
- Before a behaviour change, agree 1–2 acceptance criteria for a small fix,
  or write them out for anything larger. Write the tests, see them fail, then
  implement.
- Work on a branch. Never commit, push or publish unless asked in chat. A
  green check is not approval.
- Never skip, weaken or delete a failing test to get green. If a test looks
  wrong, ask.
- Never put a real API key in a test, a fixture, a log or chat. The key lives in
  the OS keychain (`prtg-mcp` service).
- Changes to `scripts/check.py`, CI, the pre-commit config or this file need a
  person's review.
- High-risk areas: ask before changing behaviour in
  - write tools (`tools/actions.py`)
  - key handling and redaction (`_redact.py`, `client.py` auth)
  - TLS settings
  - the v2 → v1 fallback rules (`tools/_v2.py`, `client._v2_fail`).
- **Done** means:
  - the criteria are met;
  - `python scripts/check.py` is green;
  - `docs/current-behavior.md` and the README match the change;
  - there is a `CHANGELOG.md` entry;
  - this file is updated if the rules changed.

  Report the commands you ran and their results. A live check that couldn't
  run is reported as not run.

## Decisions

There are no separate decision records. The reasons for past choices are in
`CHANGELOG.md` (for example, API v2 first with v1 fallback) and in the
README's "API v1 and v2" section. Follow them, or propose a change in the PR.
