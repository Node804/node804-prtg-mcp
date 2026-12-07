# Sensor down triage

1. `get_sensor(sensor=<id or exact name>)` — status, `down_for`,
   `message_untrusted`, last up/down, channels. On `ambiguous`, ask which one.
2. Scope: `get_device(device=<device name>)` (problem sensors). Ping sensor
   Down too → reachability problem; only one service Down → that service.
3. When it started and whether it flaps: `query_logs(object=<sensor id>,
   since="7days")`.
4. Trend before the failure: `get_sensor_history(sensor=<id>, hours=24)` —
   rising response time or traffic before Down points at load, a cliff at
   capacity.
5. Path checks with the other servers (see `tool-map.md`): switch
   `find_host(<device host>)` for the port/link, panos policy/traffic for
   blocked probes, vcenter for a VM that is off or migrated.
6. Report: what is down, since when, evidence, likely cause, next step. If the
   user asks to silence it while they work it, use the maintenance playbook or
   `acknowledge_alarm` (standard mode, with confirmation).
