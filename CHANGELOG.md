# Changelog

## 2.1.0 (unreleased)

- `node804-prtg-setup` manages PRTG servers (`add`, `defaults`, `list`, `test`,
  `remove`), prompts for API keys and stores them in the OS keychain. Existing
  `prtg.json` files and `keyring set` entries keep working.
- An `api_key` found in plain text in `prtg.json` is moved to the keychain on
  load and removed from the file. It was ignored before. Without a keychain it
  is used from the file, with a warning.

## 2.0.0 — 2026-12-09

Rebuilt on the node804 suite layout (hpe-msa / vcenter pattern). Breaking:
package renamed `prtg-mcp` → `node804-prtg`, console script `node804-prtg`,
tool names and shapes changed.

### API v2 first, v1 fallback
- Read tools use PRTG API v2 where it covers the call:
  - `list_sensors`, `list_devices`, `list_groups`, `list_probes` and `get_alerts`.
  - `get_sensor` and `get_device`.
  - The sensor, probe and paused checks in `get_health_summary`.
  - `get_sensor_history`, when no averaging interval is given.
  - The series behind `get_sensor_trend`. Its limits still come from v1,
    because v2 doesn't expose channel limits.

  v1 still serves the message log, triggers, limits, PRTG status and writes.
- v2 times are shown in the PRTG server's zone with the offset written out
  (`…-05:00`), matching v1's local times. The offset is read from PRTG's clock
  and cached for 6 hours. If the clock can't be read, v2 times stay UTC (`…Z`).
  Times given to `get_sensor_history` without a zone are PRTG server time on
  both APIs.
- `get_sensor_trend` reports `limits_error` for a channel whose limits couldn't
  be read, instead of failing the whole call.
- `PRTG_API` (`auto` / `v1` / `v2`); `v2_port` per server, or `PRTG_V2_PORT`
  (default 1616).
- Every v2-capable result carries `api`. `v2_fallback` gives the reason when v2
  failed and v1 answered. After a connection, auth or 5xx failure, v2 is
  skipped for 5 minutes.
- Substring filters run client-side over v2 lists, so results match v1.
  Status is filtered server-side, except paused, because "paused by parent"
  has no v2 filter token.
- `check_connectivity` reports `api_v2`: reachable, versions and object
  counts. `server_status` shows the API mode and the v2 state of each session.
- Checked against live PRTG 26.4.126 (application server 0.381) on 2026-12-07:
  - v2 and v1 return the same totals, ids and order.
  - Probes report CONNECTED where v1 reports Up.
  - Lookup channels show their text.
  - `down_for` counts from `lastup`, as v1 does.
    v2's `status_since` resets when the core restarts.
  - v2 lists answer in about 0.01–0.3 s; v1 takes about 2 s.

### Development checks
- `publish.yml` publishes to PyPI on a `v*` tag through trusted publishing,
  as in the other node804 servers. It refuses a tag that doesn't match
  `__version__`.
- `AGENTS.md` holds the contributor and agent rules; `CLAUDE.md` points to it.
  `docs/current-behavior.md` describes current behaviour, with tests and known
  gaps.
- `python scripts/check.py`: one report-only command for ruff lint, ruff
  format check, strict mypy and pytest; non-zero on any failure (including no
  tests collected). CI runs it on Python 3.13 and 3.14 with read-only
  permissions. Optional pre-commit hook pins the same ruff (0.15.13).

### Fixed (from 1.0.0)
- Server did not import: it used the old `mcp_toolkit` package name, which was
  also missing from the dependencies.
- API key leaked into logs: httpx logged every request URL, which carried
  `apitoken=`. The key now travels in an `Authorization: Bearer` header, httpx
  logging is pinned to WARNING, and every error string is redacted.
- Every write tool reported failure even when PRTG applied the change: action
  endpoints return HTML / 302 and were parsed as JSON. Clone lost the new id.
- Timed pause was silently indefinite (`duration` sent to `pause.htm`); now
  uses `pauseobjectfor.htm`.
- `get_alerts` / tag search made one call per status/tag and broke paging; now
  one query with repeated filters (PRTG ORs them).
- History claimed a 24 h default it did not apply; now defaults the window,
  picks an averaging interval, enforces the 40-day raw limit and the
  5-per-minute historic-data limit, and adds per-channel stats.
- Missing env vars crashed the server at import instead of reporting through
  `server_status` / tool errors.

### Added
- `get_health_summary` (problems-only, `healthy` / `problems_found` / `incomplete`),
  `check_connectivity`, `list_servers`, `list_probes`, `get_device` with its
  problem sensors, `query_logs` with relative or absolute windows.
- Server instructions (status meanings, paused ≠ healthy, untrusted text, limits).
- Multi-server config file with API keys in the OS keychain; env fallback.
- Lean row shaping (one value per column, friendly names, `*_untrusted`).
- Name-or-id object references with `ambiguous` candidates.
- Write tools verify the result (`status_after`, `verified`) and refuse no-ops.
- Tests (respx), ruff, strict mypy, the `prtg-engineer` skill.

- Noise and trend analysis: `find_flapping_sensors` (short blips that recover
  before a delayed trigger fires), `find_recurring_alarms` (repeat problems,
  time-of-day pattern, `worsening` list), `get_sensor_trend` (linear fit and
  time-to-limit).
- Notification coverage: `list_notification_templates`,
  `get_notification_triggers` (own and inherited, Down verdict and delay),
  `find_unnotified_sensors`, `find_sensors_without_limits`.
- `PRTG_MAX_CONCURRENCY` caps in-flight requests per server (default 6).

### Removed
- `create_sensor`, `delete_sensor`, `clone_sensor`, `set_sensor_property`
  (unverified v2 endpoints; read-first until a write surface is designed),
  `clear_cache` (no response cache any more), `smithery.yaml`.

### Verified against a live PRTG (26.4.126, 2026-12-06)
`scripts/live_check.py` (read-only) passes every probe and READ tool. What the
live core showed, and the fixes made for it:
- **Auth:** the v1 API (`/api/*.htm|json` on the web server) rejects the Bearer
  header with 401 and takes the key as `apitoken=` — Bearer belongs to the
  separate v2 API on the application server (port 1616). New default
  `PRTG_AUTH=auto` tries the header, falls back to `apitoken=` on 401 and
  remembers per server.
- **Probes:** `content=probenode` returns the whole object tree (system nodes,
  users, reports, sensors). Probe queries now filter `filter_basetype=probe`;
  object lookup dedupes by id (an id was reported "ambiguous").
- **Message log:** `datetime_raw` is an OLE date in **UTC**; the display text and
  `filter_dstart`/`filter_dend` are server-local. Log times are now shifted to
  server-local per row and keep sub-second precision (Warning and Up are often
  logged in the same second). `treesize` ignores date filters and caps at
  1,000,000, so truncation is now "stopped at max_events", not a treesize compare.
  Status text is `Up` / `Down` / `Warning` / `Notification Info` / … as assumed.
- **Triggers:** `content` is a JSON object while `content_raw` is `""`; the
  row `objid` is not the defining object — `objectlink` is. Template refs carry
  a third field (`1234|Name|exe:EXE`).
- **Limits:** `limitmode` is text ("Enable alerting based on limits" /
  "Disable limits"), not 0/1. Channel names can be double-escaped (`&amp;amp;`).
- **History:** averaged `historicdata` rows label time as a range
  (`6:20:00 PM - 6:25:00 PM`); the trend tool now parses the start.
- `getstatus.htm`: unresolved tags such as `(Tag histcalc unknown)` are dropped.
