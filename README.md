# node804-prtg

[![CI](https://github.com/Node804/node804-prtg-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/Node804/node804-prtg-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/node804-prtg)](https://pypi.org/project/node804-prtg/)
[![Python](https://img.shields.io/pypi/pyversions/node804-prtg)](https://pypi.org/project/node804-prtg/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Token-efficient, read-first MCP server for **Paessler PRTG Network Monitor**.
Part of the node804 suite (panos, hpe-msa, vcenter, switch, vbr): same
toolkit, same parameter conventions, same "an error is never an empty list"
rule.

- **Problems first.** `get_health_summary` answers "is everything OK?" in one
  call: problem sensors ranked worst first, probe connectivity, paused-sensor
  blind spots and PRTG's own status. It says `incomplete` when a check failed.
- **Lean rows.** PRTG returns most columns twice (display text + `*_raw`) and
  wraps messages in HTML. Rows are reduced to one value per field with friendly
  names (`id`, `status`, `status_code`, `last_value`, `down_for`, …).
- **Untrusted text is labelled.** Sensor messages, comments and log messages
  come back as `*_untrusted`.
- **Safe secrets.** The API key goes in an `Authorization: Bearer` header, the
  httpx request log is silenced, and every error string is redacted. The key is
  kept in the OS keychain, not in a config file.
- **API v2 first, v1 fallback.** Inventory, sensor and device detail, health
  counts and history come from PRTG API v2 when it answers (one fast call
  instead of many); the message log, triggers, limits and writes use v1. Every
  result says which API answered (`api`), and a failed v2 call is retried on v1
  with the reason in `v2_fallback`.
- **Writes are opt-in and verified.** `PRTG_MODE=standard` adds pause, resume
  and acknowledge. Each one resolves its target first, refuses no-ops, and
  reads the object back (`status_after`, `verified`).

## Tools

| Tool | Mode | Use for |
|---|---|---|
| `server_status` | read | Mode, TLS, auth mode, audit, session counters (no network) |
| `list_servers` | read | Configured PRTG servers (names for `server=`) |
| `check_connectivity` | read | Key accepted, version, clock, alarm counters, probes, visible sensors |
| `get_health_summary` | read | **First call.** Problems-only rollup |
| `get_alerts` | read | Alerting sensors, one server-side query, paged by PRTG |
| `list_sensors` | read | Filter by status, group, device, probe, type, tags (OR), name |
| `get_sensor` | read | One sensor (id or exact name) with channels |
| `list_devices` / `get_device` | read | Devices with sensor counts; one device with its problem (or all) sensors |
| `list_groups` / `list_probes` | read | Tree folders / probes with sensor counts |
| `get_sensor_history` | read | Time series + per-channel min/max/avg; auto averaging; downsampled |
| `query_logs` | read | Message log (state changes, acks, pauses) for an object or the server |
| `find_flapping_sensors` | read | "Fast twitch" sensors: short Down/Warning blips that recover before any notification fires |
| `find_recurring_alarms` | read | Problems that keep coming back across days, typical hour of failure, and a `worsening` (trending) list |
| `get_sensor_trend` | read | Linear trend per channel and projected time until the nearest limit is crossed |
| `list_notification_templates` | read | Notification templates and whether each is active or paused |
| `get_notification_triggers` | read | Own and inherited triggers on an object; would a Down notify anyone, and after how long |
| `find_unnotified_sensors` | read | Sensors whose Down notifies nobody, or only after a long delay |
| `find_sensors_without_limits` | read | Sensors with no channel limits, which alarm only when a scan fails |
| `pause_object` | standard | Pause a sensor/device/group/probe, timed (`minutes`) or indefinite |
| `resume_object` | standard | Resume a paused object |
| `acknowledge_alarm` | standard | Acknowledge a Down sensor |

Shared params: `server`, `verbose`, `fields`, `pattern`, `pagination`
(`limit`/`offset`; `next_offset` appears when more rows exist). Objects can be
referenced by id or exact name; a name that matches several objects returns
`error_kind: "ambiguous"` with candidates.

Sensor creation, deletion, cloning and property edits from v1 of this server
are intentionally **not** included.

## Install

Requires Python 3.13 or newer.

**Option A: uv (recommended).** There is no install step. `uvx` fetches the
package from PyPI on first run and caches it. Pin the version, so upgrades
happen only when you choose:

```powershell
uvx node804-prtg==2.1.0
```

**Option B: pip.**

```powershell
pip install node804-prtg
```

**Option C: from source (development).**

```powershell
git clone https://github.com/Node804/node804-prtg-mcp.git
cd node804-prtg-mcp
uv pip install -e ".[dev]"
```

To develop against a local checkout of the toolkit, use
`uv pip install -e ..\mcp-toolkit-py -e ".[dev]"`. On OneDrive-synced folders,
set `UV_LINK_MODE=copy` first, because OneDrive refuses uv's hardlinks.

Each option provides the `node804-prtg` command and the `prtg_mcp` module
(`python -m prtg_mcp`). The package pulls in
[`node804-mcp-toolkit`](https://pypi.org/project/node804-mcp-toolkit/)
automatically, and bundles the prtg-engineer skill.

On Windows, a pip or venv install puts the command at
`.venv\Scripts\node804-prtg.exe`; on Linux and macOS, at
`.venv/bin/node804-prtg`. When you configure an MCP host, use that absolute
path or run it through `uvx`:

```powershell
claude mcp add prtg -- uvx node804-prtg==2.1.0
```

## Configure

Create a read-only PRTG user, then an API key for it (PRTG: *Setup > Account
Settings > API Keys*).

**Single server (env):**

```powershell
claude mcp add prtg -e PRTG_HOST=prtg.example.local -e PRTG_API_KEY=<key> -- node804-prtg
```

**Setup command (recommended):** it asks for the API key and stores it in the
OS keychain (Windows Credential Manager, macOS Keychain, or Linux Secret
Service), never in a file:

```powershell
node804-prtg-setup add main prtg.example.local
node804-prtg-setup test main
```

With `uvx`, run it as
`uvx --from node804-prtg==2.1.0 node804-prtg-setup add main prtg.example.local`.
If the command isn't found, use `python -m prtg_mcp.setup`.

`list` shows the servers and where each key comes from; `remove <name>`
deletes a server and its stored key; `add <name> <host> --key` replaces a key;
`defaults --key` stores one key shared by every server without its own. `--key`
takes no value: it always prompts. Restart the server after a change.

Servers are saved in `~/.config/prtg-mcp/prtg.json`, which you can also edit by
hand:

```json
{ "servers": [ { "name": "main", "host": "prtg.example.local" } ] }
```

Keys use the keychain service `prtg-mcp`, with the server name (or
`__default__` for the shared one) as the account, so `keyring set prtg-mcp main`
still works. For each server the order is its own key, the shared key, then
`PRTG_API_KEY`. An `api_key` placed in `prtg.json` is moved to the keychain the
next time the server starts. On a machine with no keychain, use `PRTG_API_KEY`;
the setup command will not save a key in plain text.

`host` may be `http://…` for a PRTG core without HTTPS (not
recommended), and `port` is optional. `v2_port` (default 1616) is where PRTG
API v2 listens on the same host; it is always HTTPS.

### API v1 and v2

The same API key works for both: v1 takes it as `apitoken=`, v2 as a Bearer
header. With `PRTG_API=auto` (default) the server tries v2 first for:

| Uses v2 | Stays on v1 |
|---|---|
| `list_sensors`, `list_devices`, `list_groups`, `list_probes`, `get_alerts` | `query_logs`, flapping / recurring analysis |
| `get_sensor`, `get_device` | Notification triggers and audits, channel limits |
| `get_health_summary` (sensors, probes, paused counts) | Channel limits in `get_sensor_trend` (v2 has none) |
| `get_sensor_history` when `average_seconds` is unset | `get_sensor_history` with `average_seconds`; PRTG's own status |
| `get_sensor_trend` (the series) | |
| `check_connectivity` reports `api_v2` | pause, resume, acknowledge |

v2 filters can't match substrings, so the server fetches a list from v2
(status filtered by PRTG) and applies the name, group, device, probe, type
and tag filters itself. The results match v1's `@sub` filters.

v2 sends times in UTC; v1 shows the PRTG server's local time. So the two read
the same, v2 times are converted to the PRTG server's zone and written with
the offset (`2026-12-07T09:45:09-05:00`). The offset comes from PRTG's own
clock (`getstatus.htm`), read once and cached for 6 hours. If it can't be
read, v2 times stay UTC (`…Z`) and `time_note` says so. Times given to
`get_sensor_history` without a zone are PRTG server time on both APIs.

`get_sensor_history` and `get_sensor_trend` on v2 read the smallest
predefined dataset that reaches back far enough: 4 hours, 2 days, 60 days or
365 days. Neither uses v1's 5-per-minute historic-data allowance.

If v2 can't be reached, rejects the key or returns 5xx, the server uses v1
and skips v2 for 5 minutes. A v2 error caused by the request (HTTP 400) falls
back for that call only.

| Variable | Purpose |
|---|---|
| `PRTG_MODE` | `read` (default) or `standard` |
| `PRTG_AUTH` | `auto` (default: Bearer header, falls back to `apitoken=` on 401 and remembers), `header`, or `query`. PRTG 26.4 accepts only `apitoken=` |
| `PRTG_API` | `auto` (default: API v2 first, v1 fallback), `v1` (never use v2), `v2` (no fallback; for testing) |
| `PRTG_V2_PORT` | API v2 port when not set per server (default 1616) |
| `PRTG_TLS_VERIFY` / `PRTG_TLS_CA` | Verify on by default; point `PRTG_TLS_CA` at your internal CA (PEM) instead of disabling. On Windows, export it from the machine store, e.g. `~/.config/prtg-mcp/internal-ca.pem` |
| `PRTG_AUDIT_LOG` | JSON-lines audit log path |
| `PRTG_CONFIG` | Override path for `prtg.json` |
| `PRTG_HOST` / `PRTG_API_KEY` / `PRTG_PORT` | Single-server fallback |
| `PRTG_API_TIMEOUT` | Seconds per request (default 30) |
| `PRTG_MAX_CONCURRENCY` | In-flight requests per PRTG server (default 6); the coverage audits fan out per sensor |

### Cost of the analysis tools

- The flapping and recurring tools read the message log (paged, `max_events`
  cap). Their cost depends on log volume, not on how many sensors you have.
  They report `truncated` and `retention_note` when the log did not cover the
  whole window.
- `find_unnotified_sensors` makes one request per sensor.
  `find_sensors_without_limits` makes one request per sensor plus one per
  channel. PRTG v1 has no bulk query for either, so scope them with `scope`
  (a group or device) and `sensor_type`.
- `get_sensor_trend` uses one of PRTG's five historic-data calls per minute
  when it runs on v1. On v2 it has no such limit, but it still reads each
  channel's limits from v1 (one request per channel, plus four more when
  limits are on).

## Develop

```powershell
python scripts/check.py
```

This runs ruff, mypy and pytest. The tests mock PRTG (v1 and v2) with respx,
so none of them need a live server. `scripts/live_check.py` runs a read-only
check against a real PRTG.

## Skill

`skills/prtg-engineer/` teaches an agent the status model, the playbooks
(morning check, sensor-down triage, maintenance pause) and how to join PRTG
to the other node804 servers. It is bundled into the wheel.
