# node804-prtg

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

```powershell
uv pip install -e ..\mcp-toolkit-py -e ".[dev]"
```

On OneDrive-synced folders set `UV_LINK_MODE=copy` first (OneDrive refuses uv's
hardlinks).

## Configure

Create a read-only PRTG user, then an API key for it (PRTG: *Setup > Account
Settings > API Keys*).

**Single server (env):**

```powershell
claude mcp add prtg -e PRTG_HOST=prtg.example.local -e PRTG_API_KEY=<key> -- node804-prtg
```

**Keychain (recommended):** `~/.config/prtg-mcp/prtg.json`

```json
{ "servers": [ { "name": "main", "host": "prtg.example.local" } ] }
```

```powershell
keyring set prtg-mcp main
```

`keyring set prtg-mcp __default__` stores one key shared by every server
entry. `host` may be `http://…` for a PRTG core without HTTPS (not
recommended), and `port` is optional.

| Variable | Purpose |
|---|---|
| `PRTG_MODE` | `read` (default) or `standard` |
| `PRTG_AUTH` | `auto` (default: Bearer header, falls back to `apitoken=` on 401 and remembers), `header`, or `query`. PRTG 26.4 accepts only `apitoken=` |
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
- `get_sensor_trend` uses one of PRTG's five historic-data calls per minute.

## Develop

```powershell
.venv\Scripts\ruff check src tests
.venv\Scripts\mypy src
.venv\Scripts\python -m pytest -q
```

Tests mock PRTG with respx; none need a live server.

## Skill

`skills/prtg-engineer/` teaches an agent the status model, the playbooks
(morning check, sensor-down triage, maintenance pause) and how to join PRTG
to the other node804 servers. It is bundled into the wheel.
