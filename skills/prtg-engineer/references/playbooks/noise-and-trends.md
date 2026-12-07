# Noise and trends

What is wrong but never shows up as a current alarm.

1. **Fast twitch:** `find_flapping_sensors(hours=24)`. Set `short_minutes`
   to the Down trigger delay. If you don't know it, run
   `get_notification_triggers(object=<a top group>)` first and read
   `down.min_delay_seconds`. Flaps shorter than that delay never notified anyone.
   - Many flapping sensors on one device: suspect the device or its uplink.
     Check switch `find_host` / `get_port_report` for errors and link flaps.
   - Ping and HTTP sensors flapping across many devices at once: suspect the
     probe or the WAN path.
   - One metric sensor flapping on Warning: its limit is probably too tight.
2. **Recurring:** `find_recurring_alarms(days=30)`.
   - `typical_hours` with one dominant hour means a schedule: backups,
     scheduled tasks, AV scans or reboots. Correlate with vbr `list_sessions`
     and vcenter `list_tasks` at that hour.
   - Many episodes with a short `median_seconds` is flapping. Long episodes
     on several days is a real recurring outage.
   - `open_now` means it is failing right now as well.
3. **Trending problems:** read the `worsening` list from step 2 (alarms
   twice as often in the second half of the window). For capacity, run
   `get_sensor_trend(sensor=<id>)` on disk, memory and traffic sensors and
   report `projected_crossing` (days until the limit).
4. **Before concluding "no flapping":** check `truncated` and
   `retention_note`. Only the rows that were read count.
5. **Report:** worst offenders with counts and pattern, the likely cause
   class (device or path, schedule, threshold, capacity), and the fix. Fixes
   are a delay or limit change, a dependency, or repairing the link; they are
   recommendations, since this server doesn't change settings.
