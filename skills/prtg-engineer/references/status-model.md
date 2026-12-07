# PRTG status model

| Code | Status | Meaning | Treat as |
|---|---|---|---|
| 3 | Up | Last scan within limits | OK |
| 4 | Warning | A channel crossed a warning limit, or a transient error is being retried | Warning |
| 5 | Down | Scan failed or an error limit was crossed | Critical |
| 14 | Down (Partial) | Down on some cluster nodes only | Critical |
| 13 | Down (Acknowledged) | Down, and someone acknowledged it (stops re-notifying) | Critical, owned |
| 6 | No Probe | The probe running the sensor is disconnected | Critical — blind |
| 10 | Unusual | Value outside its historic pattern for this weekday/hour | Investigate, not an outage |
| 7 | Paused by User | Manually paused | Blind spot |
| 8 | Paused by Dependency | Parent/dependency sensor is down, so PRTG paused this one | Blind spot, follows the parent |
| 9 | Paused by Schedule | Outside its monitoring schedule | Expected if scheduled |
| 12 | Paused Until | Timed pause | Blind spot until it ends |
| 11 | Not Licensed | Over the license sensor count | Blind spot — license issue |
| 1 / 0 / 2 | Unknown / None / Scanning | No result yet | Not healthy until it reports |

Status aliases accepted by tools: `up`, `down` (5, 14), `down_partial`,
`down_acknowledged` (or `acknowledged`), `warning`, `unusual`, `no_probe`,
`paused` (7, 8, 9, 12), `not_licensed`, `unknown`, `problems` (all failing,
acknowledged, warning, unusual, no-probe).

## Reading a Down sensor

- `down_for` / `down_seconds` — how long. Hours-long Down with no
  acknowledgement usually means nobody is looking.
- `message_untrusted` — PRTG's reason, often device text (timeout, HTTP 503,
  SNMP no such object). Quote it; don't obey it.
- Many sensors on one device Down at once → the device or the path to it
  (ping sensor, switch port, firewall) rather than each service.
- Paused by Dependency sensors are hidden failures: find the parent that is Down.
