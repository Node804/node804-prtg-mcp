# Coverage audit: would anyone be told?

Run per site or per critical group. The audits make requests per sensor, so
always pass `scope` (and `sensor_type` for limits).

1. **Templates:** `list_notification_templates`. Paused or inactive
   templates are a classic silent failure; name them.
2. **Triggers at the top:** `get_notification_triggers(object=<site group>)`.
   This shows what the group's sensors inherit. Record the Down delay
   (`min_delay_seconds`): outages shorter than it are never notified, so
   compare it with `find_flapping_sensors`.
3. **Unnotified sensors:** `find_unnotified_sensors(scope=<group>)`.
   - `unnotified`: a Down here reaches nobody (no Down trigger, or only
     paused templates).
   - `slow`: notifies, but only after `slow_delay_minutes` or longer.
   - Prioritise infrastructure: core switches, firewalls, WAN, storage and
     hypervisors.
4. **No limits:** `find_sensors_without_limits(scope=<group>,
   sensor_type=<snmp|disk|traffic|wmi>)`.
   - `no_limits`: these sensors go Down only when the scan fails. A disk at
     99% or a saturated uplink stays green.
   - `partial`: some channels are unprotected; judge which ones matter
     (capacity and latency do, counters usually don't).
5. **Blind spots from step 1 of the morning check:** paused sensors and
   disconnected probes. These are coverage gaps too.
6. **Report:** per group, list the unnotified critical sensors, the slow
   notifications, the unlimited capacity channels and the paused templates.
   Recommend trigger or limit changes; this server doesn't make them. If
   `capped` or `status: incomplete` appears, say what wasn't audited.
