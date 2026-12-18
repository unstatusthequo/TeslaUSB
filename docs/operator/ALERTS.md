# Receive private alerts

Alerts start off. Use one trusted receiver for one owner. The foreground command polls every 30 seconds after each batch. It installs no listener, service or startup task. Leaving the command stopped can miss short-lived events. On the first successful poll of each source, the worker records existing events without sending them. Open requests, incident windows starting at or after the alert database was initialized, and confirmed recording gaps still alert. A window can start before the tap. A terminal request with an earlier start counts as history on the first poll. A missing database or unmounted drive delays that first poll. A mounted drive without a Sentry folder counts as empty. The mount and archive remember their starting folders separately. A new detection from either can alert once under the same ID. If a database or drive disappears after a successful poll, the terminal reports the source as unavailable.

## Set up the receiver

Use a private HTTPS endpoint that accepts JSON via POST. Restrict access to the sender on your private network. The command checks the server certificate, sends no login credentials and follows no redirects. Keep secrets out of the URL. A generic message webhook that posts every request can produce duplicates.

The receiver must save the `Idempotency-Key` and the owner's notification together before returning a 2xx response. On a repeated key, acknowledge the previous notification without posting another. A lost reply or a power cut after acceptance can cause a retry with the same ID and a different delay flag or state.

A typical body looks like this.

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

Keep `/var/lib/teslausb-alerts/alerts.db` private and with the same installation and recipient. It stores the ID salt, observed states and retry history. Losing this database starts a new baseline and loses pending alerts. Active issues can alert again. Changing the destination can send pending alerts to the new recipient. The worker stops on a storage error or at 4,096 pages. With 4 KiB pages, a test held about 150,000 historical Sentry entries. Pending alerts also need index space. Check the terminal and available space. Recording and incident collection run independently.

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
