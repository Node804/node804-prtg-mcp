# Tool map

| Tool | Use for |
|---|---|
| `server_status` | Mode, TLS, auth mode, audit, session counters (no network) |
| `list_servers` | Configured PRTG servers; names for `server=` |
| `check_connectivity` | Key accepted, PRTG version/clock/alarm counters, probes, visible sensor count |
| `get_health_summary` | **First call.** Problem sensors worst first, counts by category, probe problems, paused count, PRTG status |
| `get_alerts` | Alerting sensors, filterable by status/group/device/name, paged |
| `list_sensors` | Sensor inventory: status, group, device, probe, type, tags (OR), name |
| `get_sensor` | One sensor + channels (id or exact name) |
| `list_devices` / `get_device` | Devices with sensor counts / one device with its problem or all sensors |
| `list_groups` / `list_probes` | Groups and probes with sensor counts |
| `get_sensor_history` | Time series + min/max/avg per channel (`summary_only` for many sensors; 5 calls/min) |
| `query_logs` | Message log for an object (children included) or the server: `since` or `start`/`end` |
| `find_flapping_sensors` | Short Down/Warning blips that recovered (`short_minutes` ≈ your trigger delay), from the message log |
| `find_recurring_alarms` | Repeat problems over days: episodes, distinct days, `typical_hours`, `open_now`; `worsening` = trending problems |
| `get_sensor_trend` | Per-channel slope/day, r², limits, `projected_crossing` (v2 dataset, or one v1 historic-data call) |
| `list_notification_templates` | Templates and whether each is active (paused templates notify nobody) |
| `get_notification_triggers` | Own + inherited triggers; `down.notifies_on_down`, `min_delay_seconds` |
| `find_unnotified_sensors` | Audit: Down notifies nobody / only after `slow_delay_minutes` (1 request per sensor) |
| `find_sensors_without_limits` | Audit: channels with no limits (1 request per sensor + per channel) |
| `pause_object` (standard) | Pause, timed (`minutes`) or indefinite; needs `message` |
| `resume_object` (standard) | Resume a paused object |
| `acknowledge_alarm` (standard) | Acknowledge a Down sensor; needs `message` |

Shared params: `verbose`, `fields`, `pattern`, `pagination` (limit/offset;
`next_offset` when more rows exist).

## Join keys to the other MCP servers

| From prtg | To | Key |
|---|---|---|
| Device `host` (IP / DNS) | switch `find_host` | IP → switch port, VLAN, MAC |
| Device `host`, Down time window | panos `get_traffic_logs`, `test_security_policy_match` | IP + time (PRTG times are server-local) |
| Device name = VM name | vcenter `search_vms`, `get_vm_details` | VM name (not unique — confirm host/IP) |
| SAN / storage sensors | hpe-msa `get_health_summary`, `get_events` | Array name, time window |
| Backup / Veeam sensors | vbr `get_job_states`, `list_sessions` | Job name, time window |
