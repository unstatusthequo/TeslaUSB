# Receive private alerts

Alerts default to off. Run one foreground worker per owner. It scans up to 256 rows per page and waits 30 seconds between passes. Long histories slow polling. Brief events can disappear between polls.

## Set up delivery

Use a private HTTPS receiver. The worker checks certificates, sends no credentials and ignores redirects. Keep secrets out of the URL. Store each JSON POST with its `Idempotency-Key` before returning 2xx. Acknowledge duplicate IDs without posting again. A lost reply can cause a retry with a different delay flag or state.

```json
{"id":"95fbb0963adf320dcce23b2da2bd1fd3","kind":"incident","state":"collecting","delayed":false}
```

1. Set [trusted Wi-Fi and metered limits](HOTSPOT.md). Offline, unknown or over-budget links defer alerts. Each metered attempt reserves the JSON size even on failure or a state change during reservation. Allow extra for protocol overhead.
2. Create `/etc/teslausb/alerts.json` as root with mode `0600`. Replace the example address. Omit `quiet_utc` or use two distinct UTC hours from 0 to 23. This example pauses at 22 UTC and resumes at 06 UTC.

   ```json
   {
     "enabled": true,
     "endpoint": "https://alerts.example.invalid/inbox",
     "quiet_utc": [22, 6]
   }
   ```

3. From the trusted checkout run `sudo python3 scripts/web/alerts.py`. A second worker stops before collection. Check the terminal for unavailable sources.
4. Press Control-C to stop. Removing, disabling or changing settings stops delivery at the next check. An in-flight request can still arrive. Restart manually.

## Interpret notifications

Each source skips its first successful scan except for open incidents, incident windows starting at or after queue creation and confirmed camera gaps. A missing database or drive starts later. A mounted drive without Sentry folders counts as empty.

- `sentry` means a folder appeared on the drive or in the local archive queue. Check the video for completeness. Both sources skip initial history. If the first mounted scan breaks, a retry uses the original start time to identify arrivals during the gap. If the drive was absent or the archive starts late, that source skips its own history. Only entries dated more than 14 hours before queue creation also silence the active source. Clock errors, local drive times and recent enqueue dates can misclassify events.
- `incident` reports `received`, `collecting`, `protected`, `partial` or `failed` once per request number and window start. A window can start before the tap. Check final status separately.
- `recording` groups confirmed [camera gaps](RECORDING_AND_STORAGE.md#check-the-cameras) by clip timestamp.
- `archive` and `cloud` report `dead_letter` copies as `failed` per destination and folder or flat filename, separately from detections.

Each pass attempts up to eight sends. Deferral, retry or a wait of at least one minute sets `delayed`. Timing starts at observation or an earlier archive enqueue. Bad clocks affect delays and quiet hours. Retries back off from 30 seconds to one hour. Longer waits after clock rollback become due next pass. HTTP 401 or 403 stops delivery.

Keep `/var/lib/teslausb-alerts/alerts.db` private. Losing it resets history and drops pending alerts. Changing recipients can expose queued alerts. Storage errors or the 4,096-page limit stop alerts. Recording and preservation continue. The worker waits up to 100 ms per busy database read.

## Share extra details

The command sends text only. For optional details run one trusted Python client instead. From `scripts/web`, use an approved event, private queue directory and separate token channel.

```python
from services.private_alerts import AlertQueue, Event, Subscription, webhook

queue = AlertQueue(private_directory / 'alerts.db')
owner = Subscription(webhook(receiver_url), quiet=(22, 6))
key = queue.record(Event('sentry', event_folder_name, 'detected'))
token = owner.share(key, position=event_coordinates, private_zones=zones,
                    ttl_seconds=300, thumbnail=approved_preview, location=False)
queue.deliver(owner)
```

Supply latitude and longitude and all [private zones](../contributor/LOCAL_INTERFACES.md#read-the-last-recorded-position) as latitude, longitude and radius in meters. Include a margin for error. Missing, invalid, zero-pair or hidden positions block links. Only the event position is checked. Approve media, strip metadata and exclude footage crossing private zones. Opt in separately with `thumbnail`, `footage` or `location=True`.

Give the token privately to the intended client. Keep it out of alerts, URLs and logs. Use `owner.resolve(link, token)` over a protected channel without caching. Never expose the owner object. The dashboard serves no links.

Use `owner.revoke(key)` or stop all access with `owner.revoke()`. Replacement, restart or expiry ends access. Grants last 1 to 86,400 seconds. Limits are 64 grants and 8 MiB of media. Call `owner.expire()` during idle periods. Revocation cannot recall delivered data.
