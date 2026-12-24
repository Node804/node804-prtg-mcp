# node804-prtg: current behaviour

- **Scope:** behaviour of the code on branch `v2-first` as of 2026-12-07. This
  describes the repository, not any particular deployment.
- **Verification basis:**
  - `python scripts/check.py` passed: ruff, ruff format, mypy (strict) and 121
    pytest tests.
  - Read-only live checks against PRTG 26.4.126 (application server 0.381) on
    2026-12-07:
    - `scripts/live_check.py`.
    - A v2-vs-v1 comparison of the inventory, health, sensor and history
      tools.
    - A fallback run with v2 unreachable.
- **Coverage and gaps:**
  - Not yet verified live: the v2 path of `get_sensor_trend` and the
    conversion of v2 times to the PRTG server's zone. Port 1616 was
    unreachable at the time of the later live run. Mocked tests cover both,
    and that run confirmed both fall back to v1 cleanly.
  - Write tools are covered only by mocked tests; none were run live.

## Purpose and boundaries

An MCP server that answers monitoring questions about one or more PRTG cores.
It lists objects, checks health and alerts, reads history, trends and the log,
finds flapping and recurring alarms, and audits notifications and limits.

It reads by default. With `PRTG_MODE=standard`, it adds three writes:
`pause_object` (optionally for a set time), `resume_object` and
`acknowledge_alarm`. It never creates, deletes, clones or edits
objects.

It talks only to the PRTG hosts configured in `prtg.json` or the environment.
Text from devices and PRTG users is returned as data (`*_untrusted`), never as
instructions.

## Behaviour

| Behaviour | Outcome and limits | Implementation and tests |
|---|---|---|
| API choice | `PRTG_API=auto` (default) tries API v2 for the read tools v2 can serve, then v1. `v1` never calls v2. `v2` reports v2 errors instead of falling back. Every v2-capable result carries `api`. | `tools/_v2.py` `prefer_v2`; `test_v1_mode_never_calls_v2`, `test_v2_only_mode_reports_the_error` |
| v2 fallback | Connection, timeout, auth or 5xx errors make the call use v1 and record `v2_fallback`. v2 is then skipped for 5 minutes. HTTP 400 falls back for that call only. | `client.py` `_v2_fail`, `v2_usable`; `test_v2_down_falls_back_to_v1_and_cools_down`, `test_bad_v2_filter_falls_back_without_cooldown` |
| Served by v2 | `list_sensors/devices/groups/probes`, `get_alerts`, `get_sensor`, `get_device`, the sensor/probe/paused checks in `get_health_summary`, `get_sensor_history` without `average_seconds`, and the series in `get_sensor_trend`. | `tools/inventory.py`, `health.py`, `history.py`, `patterns.py`; `test_list_sensors_uses_v2_with_client_side_filters`, `test_get_sensor_v2_with_channels`, `test_health_summary_v2_checks`, `test_history_v2_dataset_and_explicit_average_uses_v1`, `test_sensor_trend_v2_series_with_v1_limits` |
| Always v1 | Message log and flapping/recurring analysis, notification triggers and audits, channel limits (also inside `get_sensor_trend`), PRTG system status, and all writes. | `tools/patterns.py`, `notifications.py`, `actions.py`, `status.py` |
| Same row shape | v2 objects are normalised to v1's field names. Status is the object's own status, not the sensor rollup. Inherited tags are merged. Lookup channels show their text. `down_for` counts from the last time the sensor was up. | `v2.py` `normalize_object`; `test_normalize_sensor_matches_v1_shape`, `test_device_counts_from_summary`, `test_lookup_channel_value_comes_from_sensor_data` |
| Filters | v2 has no substring match. Status is filtered by PRTG, except paused (paused by parent has no v2 token). Name, group, device, probe, type and tag filters run client-side. Results match v1's `@sub` filters. | `v2.py` `status_filter`, `matches`; `test_paused_filters_client_side`, `test_matches_is_substring_and_case_insensitive` |
| Times | v1 times are the PRTG server's local time. v2 times are converted to that zone with the offset written out (`…-05:00`). The offset comes from PRTG's `getstatus.htm` clock and is cached for 6 hours, or 5 minutes after a failure. If the offset is unknown, v2 times stay UTC (`…Z`) and `time_note` says so. Naive `start`/`end` inputs are PRTG server time on both APIs (this host's zone if the offset is unknown). The offset is the current one, so v2 history that spans a DST change is off by an hour before the change. | `client.py` `server_offset`; `analysis.py` `clock_offset`; `v2.py` `format_time`; `test_times_in_prtg_server_zone`, `test_clock_offset_from_prtg_clock`, `test_server_offset_reads_prtg_clock_and_caches`, `test_server_offset_unreadable_keeps_utc` |
| History and trend datasets | On v2, the smallest predefined dataset that reaches back to the window start: 4 hours, 2 days, 60 days or 365 days. No rate limit. Values are in display units (for example MB). On v1, history follows `average_seconds` (auto-picked when unset; raw data is limited to 40 days), trend uses hourly averages, and historic-data calls are capped locally at 5 per minute. | `v2.py` `pick_dataset`; `history.py`; `patterns.py`; `test_pick_dataset`, `test_history_rejects_long_raw_window`, `test_historic_rate_limit_is_local` |
| Trend limits | Limits are read from v1 per channel. If that fails, the channel gets `limits_error` and the rest of the result is kept. A projection is given only when r² ≥ 0.5 and the line heads toward a limit. | `patterns.py` `_trend_channels`; `analysis.py` `time_to_limit` |
| Errors | Failures are dicts with `error` and `error_kind`, never empty lists. Error text is redacted (key, `apitoken=`, Bearer). | `_redact.py`; `test_no_server_is_error_not_empty`, `test_non_json_is_error_not_empty`, `test_400_surfaces_prtg_error_text_redacted` |
| Auth | v1 sends a Bearer header and falls back to `apitoken=` on 401 (`PRTG_AUTH=auto`), with a warning. v2 always uses the Bearer header. | `client.py`; `test_auto_auth_falls_back_to_query_on_401`, `test_header_auth_keeps_key_out_of_url` |
| Writes | Registered only in `standard` mode. Each write resolves the target, refuses no-ops (resume when not paused, acknowledge when not down) and reads back `status_after`. | `tools/actions.py`; `test_standard_mode_adds_writes_and_nothing_higher`, `test_timed_pause_uses_pauseobjectfor_and_verifies`, `test_resume_refuses_unpaused`, `test_acknowledge_refuses_non_down` |
| Diagnostics | `check_connectivity` reports v1 status and probes, plus `api_v2` (reachable, versions, object counts). `server_status` shows the API mode and each session's v2 state. | `tools/status.py`; `test_check_connectivity_reports_v2`, `test_check_connectivity_v2_unreachable`, `test_server_status_shows_api_mode` |
| Setup command | `node804-prtg-setup` adds, updates, lists, tests and removes servers. Keys are prompted, stored in the OS keychain and read back; without a working keychain nothing is saved. A damaged `prtg.json` is refused, not overwritten. Covered by mocked tests; `test` has not been run against a live PRTG. | `setup.py`, `config/servers.py`; `tests/test_setup.py` |

## Configuration and dependencies

- **PRTG versions:** v1 HTTP API on the core's web port. API v2 on the
  application server, `https://<host>:1616/api/v2` by default (`v2_port` per
  server, or `PRTG_V2_PORT`). Most v2 calls use `/experimental/...`
  endpoints, which PRTG may change in an update. Re-run
  `scripts/live_check.py` after upgrading PRTG.
- **Environment variables:** `PRTG_MODE`, `PRTG_API`, `PRTG_AUTH`,
  `PRTG_TLS_VERIFY` and `PRTG_TLS_CA`, `PRTG_API_TIMEOUT`,
  `PRTG_MAX_CONCURRENCY`, `PRTG_AUDIT_LOG`, `PRTG_CONFIG`. Their defaults are
  listed in the README.
- **API key:** per server, the first found of: its keychain entry (`prtg-mcp`
  service), the shared `__default__` entry, then `PRTG_API_KEY`. An `api_key` in
  `prtg.json` is moved to the keychain on load and removed from the file;
  without a keychain it is used from the file, with a warning.
- **TLS:** verified by default. For an internal CA, set `PRTG_TLS_CA` rather
  than turning verification off. v2 needs the same CA as v1.

## Governing decisions

There are no separate decision records. `CHANGELOG.md` (2.0.0: "API v2 first,
v1 fallback") and the README section "API v1 and v2" record why v2 is used
first and what stays on v1. Contributor rules are in `AGENTS.md`.
