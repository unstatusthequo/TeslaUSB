# Receive private alerts

Alerts default to off. The foreground command polls 30 seconds after each batch. It installs no service. Events can disappear between polls.

Each source skips existing events on its first successful scan. Open requests, incident windows starting at or after queue creation and confirmed camera gaps still alert. A window can start before the tap. Missing sources start later. A mounted drive without a Sentry folder counts as empty. The terminal reports sources that disappear.

The drive and archive both skip Sentry folders seen on the first poll that reaches either source. If one starts later, its first scan can include new events. The active source can still alert on them unless the late scan dates them more than 14 hours before queue creation. This margin allows for local drive times. Incorrect clocks or recent archive timestamps can misclassify late history.

## Set up the receiver

Use one private HTTPS receiver per owner. Restrict access to your network. The command verifies certificates, sends no credentials and ignores redirects. Keep secrets out of the URL.

Save the POST notification and its `Idempotency-Key` together before returning 2xx. Acknowledge repeated keys without posting again. After a lost reply or power cut, the same ID can carry a different state or delay flag.

A typical notification looks like this.

```json
{"id":"95fbb0963adf320dcce23b2da2bd1fd3","kind":"incident","state":"collecting","delayed":false}
```

Treat the state as an observation. An incident can change while the alert waits. After acknowledgement the command sends no more updates for that key. Check the device for the final outcome.

| Kind | What triggers one notification |
| --- | --- |
| `sentry` | A Sentry folder appears on the read-only mount or in the local archive queue. `detected` says nothing about video completeness. |
| `incident` | A preservation request has state `received`, `collecting`, `partial`, `protected` or `failed`. The alert key uses the request number and window start so a reused number can alert again. Merged taps share the key unless the start changes. |
| `recording` | A fresh, active [camera check](../../readme.md#check-the-cameras) reports a confirmed `gap`. Missing angles at one timestamp count once. A continuing outage can alert at each new clip timestamp. |
| `archive` or `cloud` | The corresponding queue puts a copy in `dead_letter`. The alert says `failed`. Each destination groups failures by event folder or by filename for flat clips. A failure has its own key even if the Sentry detection already arrived. |

## Start and stop delivery

1. Configure [trusted Wi-Fi and metered limits](HOTSPOT.md). Unknown links, offline periods and insufficient upload allowance leave alerts queued. Each metered attempt reserves the JSON body size, including failed attempts. If the incident changes during reservation, the worker discards the stale alert and keeps the charge. Protocol overhead costs extra.
2. Create `/etc/teslausb/alerts.json` as root with mode `0600`. Replace the reserved example address with your receiver. Omit `quiet_utc` for delivery at all hours. The example pauses at 22 UTC and resumes at 06 UTC. Use two distinct whole hours from 0 through 23.

   ```json
   {
     "enabled": true,
     "endpoint": "https://alerts.example.invalid/inbox",
     "quiet_utc": [22, 6]
   }
   ```

3. From the trusted TeslaUSB checkout, run `sudo python3 scripts/web/alerts.py` in a separate administrator terminal. Only run one copy. The command needs access to private incident records and the metered ledger. It reads existing observation databases without changing their schemas. A busy source can miss a poll. Each pass scans the available history in pages of up to 256 rows. A long history can slow polling.
4. Press Control-C to stop. Remove the settings file or set `enabled` to `false` to disable delivery. Changes stop the worker on its next check. Restart it manually to apply a new configuration. A request already in flight can reach the receiver.

The worker attempts at most eight alerts per pass. A deferred alert, a retry or a wait of at least one minute sets `delayed`. Delay starts at first observation, or earlier when a Sentry directory or enqueue timestamp is available. A bad clock can affect delays and quiet hours. Failures back off from 30 seconds to one hour. After a clock rollback, waits longer than one hour become due on the next pass. HTTP 401 or 403 stops delivery until you restore access and restart.

Keep `/var/lib/teslausb-alerts/alerts.db` private and tied to one installation and recipient. Losing it resets history and drops pending alerts. Changing recipients can expose queued alerts. Storage errors or the 4,096-page limit stop the worker. Check the terminal and available space. Recording and incident collection continue.

## Authorize extra details in a trusted Python client

The command sends text only. For optional details, run a single trusted owner process instead. From `scripts/web`, use a private directory with mode `0700` and a separate token channel. The example assumes you have already matched the event to approved media and a recorded position.

```python
from services.private_alerts import AlertQueue, Event, Subscription, webhook

queue = AlertQueue(private_directory / 'alerts.db')
owner = Subscription(webhook(receiver_url), quiet=(22, 6))
key = queue.record(Event('sentry', event_folder_name, 'detected'))
token = owner.share(key, position=event_coordinates, private_zones=zones,
                    ttl_seconds=300, thumbnail=approved_preview, location=False)
queue.deliver(owner)
```

Supply a pair of latitude and longitude values and all private zones as tuples of latitude, longitude and radius in meters. Include a margin for location error. A missing or invalid fix, zero pair or hidden position withholds all links. Use the same exclusions as in [recorded position sharing](../../readme.md#read-the-last-recorded-position). That service has separate controls. Revoke grants when either policy changes.

Omit `thumbnail` to withhold previews. Set `location=True` only to share the coordinates. Supply `footage` separately to allow access to video bytes. Approve and strip metadata from each preview or video first. Do not share footage that crosses a private zone. The owner checks the supplied event position only.

If the grant succeeds, give the token to the intended client privately. The alert carries relative references in `links`. Keep the token out of alerts, URLs and logs. The trusted owner calls `owner.resolve(link, token)` on each request and returns only the authorized result. No route in the dashboard serves these links. Use a protected channel with no caching. Do not expose the Python owner object itself.

Call `owner.revoke(key)` to withdraw details or `owner.revoke()` to stop the subscription. A replacement grant, expiration or restart invalidates old tokens. Access lasts 1 to 86,400 seconds. Each subscription holds up to 64 grants and 8 MiB of media in total. An oversized request withholds the links. The next share, delivery pass or link check releases expired data. Call `owner.expire()` to release it during an idle period. Revocation cannot recall data already received.
