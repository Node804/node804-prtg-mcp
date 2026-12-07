# Morning check

1. `get_health_summary`. If `reachable: false`, stop and report the error
   (`check_connectivity` for detail).
2. Verdict from `status`. If `incomplete`, name each failed check — those
   areas are unknown, not OK.
3. Critical first: `probe_problems` (whole probes blind), then `down` sensors
   by `down_for`. Group sensors that share a device — one device outage, not N
   problems.
4. Acknowledged: list who owns what (`get_sensor` → `message_untrusted`, or
   `query_logs(object=<id>, since="7days")` for the ack text).
5. Warning / unusual: one line each; flag anything that has been warning for days.
6. Blind spots: `paused_sensors`. If high, `list_sensors(statuses=["paused"])`
   and point out indefinite pauses older than a maintenance window.
7. What happened overnight: `find_flapping_sensors(hours=16)` for blips that
   recovered before anyone was notified; `query_logs(since="yesterday")` for
   detail on a specific sensor.
8. Report: verdict → critical → owned → warnings → blind spots → overnight flaps.
