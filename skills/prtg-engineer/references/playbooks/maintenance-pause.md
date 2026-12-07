# Maintenance pause

Requires `PRTG_MODE=standard`. `server_status.writes_available` tells you.

1. Identify the target precisely: `list_devices(pattern=...)` or
   `list_groups(...)`. Pause the highest object that covers the work (one
   device or group, not 40 sensors).
2. Confirm with the user: target **id and name**, and the duration in minutes.
   Push for a timed pause; indefinite pauses get forgotten.
3. `pause_object(object=<id>, minutes=<n>, message="<who> <change/ticket> <why>")`.
4. Report `verified` and `status_after`. If `verified` is false, re-check with
   `get_device` / `get_sensor` after a minute.
5. Afterwards: `resume_object(object=<id>)` if the work finished early, then
   `get_device(device=<id>)` to confirm sensors came back Up.

Acknowledge instead of pausing when the sensor is already Down and someone is
fixing it: monitoring continues and recovery is recorded.
`acknowledge_alarm(sensor=<id>, message="<who> working <ticket>")`.
