# Local interfaces and record formats

These interfaces run in one trusted Python process or on a trusted computer. They open no network listener. Owner-facing steps are in the [operator docs](../operator/README.md).

## Read status from a local client

Developers can use `services.status_service.StatusService` in one trusted Python process. It opens no port and adds no routes to the administration app. There is no remote pairing, background sampler or automatic refresh.

The local owner keeps the service object and each revocation handle private. Give each client a separate bearer token through a private channel. The following example uses a simulated client and two samples that the owner has already collected from `recording_status.monitor.snapshot()` and `storage_forecast.snapshot()` in `scripts/web/services`.

```python
from werkzeug.test import Client
from services.status_service import StatusService

owner = StatusService()
handle, token = owner.pair(scope='status', ttl_seconds=900)
owner.publish(recording, forecast)
client = Client(owner.app)
response = client.get('/v1/status', headers={'Authorization': f'Bearer {token}'})
owner.revoke(handle)
```

Only `GET /v1/status` accepts the token. Keep tokens out of URLs and logs. A grant lasts 1 to 86,400 seconds. Revocation takes effect on the next request. Restarting clears all grants and the snapshot. The separate `media` and `admin` scopes have no privileges here. Status tokens cannot access media or control the device. Give untrusted clients only request access. Keep the Python callable private too. Its bound method exposes the owner, which can manage grants.

Publish a new pair of samples together as soon as they are available. Polls read only memory. Before the first publication, a paired client gets HTTP 503. After that, check both ages before relying on the last sample. Missing measurements are JSON `null`.

| Version 1 field | Meaning |
| --- | --- |
| `snapshot_age_seconds` | Seconds since the owner published the recording and forecast samples. Polling never resets this age. |
| `recording` | Source state, confirmed gap count for an active sample, last observation in UTC (`observed_at`) and its age in seconds. The state describes the observation and can remain `active` as the sample ages. |
| `queue` | Pending local archive files and bytes, including jobs in progress or under review. |
| `storage` | Free archive bytes and estimated seconds of recording headroom. |

## Read the last recorded position

**This is a historical clip location.** A parked car can move after the last recording. Check the recorded time and age before using the coordinates. Location sharing starts off and resets to off on restart.

Use the same trusted `StatusService` owner and client as above. The owner supplies an existing `SeiSidecar` from `services.sei_parser` for the latest clip, or `None` when telemetry is unavailable. The example uses a synthetic private zone. Replace it with your own zones before enabling access. Each tuple holds latitude and longitude in degrees and a radius in meters.

```python
owner.position.enable(retention_seconds=3600, private_zones=[(10.0, 20.0, 250)])
handle, token = owner.pair(scope='location', ttl_seconds=900)
owner.position.publish(sidecar)
response = client.get('/v1/position', headers={
    'Authorization': f'Bearer {token}',
    'Accept': 'text/plain',
})
print(response.text if response.status_code == 200 else 'Position unavailable')
owner.revoke(handle)
```

Only a `location` grant can read `GET /v1/position`. Local clients use the same check as remote clients. Keep the owner, token and display private. The service opens no listener, sends no alerts and makes no map requests. Status responses never include a position.

Omit `Accept` for JSON. The source is `clip_sei` and `live` is always false. `recorded_at` uses the MP4 creation time in UTC plus the latest GPS frame offset. Offsets outside 0 to 60 seconds invalidate the sample. `observed_at` is when the owner first supplied that fix. `age_seconds` counts from recording. At five minutes the state changes from `recorded` to `stale`. Polling and replaying a clip cannot refresh it.

The owner keeps one position in memory for 1 to 86,400 seconds from recording. The service uses a conservative [WGS 84](https://earth-info.nga.mil/?action=wgs84&dir=wgs84) distance bound and adds one meter for rounding. It hides fixes inside the zone and may hide some just outside it. Choose a radius that also accounts for GPS error. Missing GPS, unusable times, a clock rollback, private locations and expired positions all give a paired reader the same HTTP 503 response as disabled sharing. Discard any previous display on failure. Responses use `Cache-Control: no-store`.

- Call `owner.position.pause()` to clear the position and stop accepting samples. Call `owner.position.resume()` to accept only fixes recorded after resuming.
- Call `owner.position.purge()` to clear the position and reject earlier fixes while keeping the sharing settings.
- Call `owner.position.disable()` to clear the position and zones. Supply all zones again when enabling. Each `enable()` replaces the policy and clears the position. Revoke each client grant separately with `owner.revoke(handle)`.

These controls cover the shared position and any offline diary attached to this owner. Original clips, sidecars, the map index and copies already received by clients remain unchanged.

## Search a trip offline

On a private Linux console, use the timeline to find the cameras that recorded a place or event. Searches use the local archive, geodata index and GPS sidecars. They open no listener and request no map tiles. You need a local display and FFplay for video. Run the player as an unprivileged user.

Use a separate trusted owner, archive and database for each vehicle. The label selects that vehicle. TeslaUSB cannot identify the car in a mixed archive. From `scripts/web`, run the example in a private Python session. Replace the synthetic label, zones, date and rectangle. Keep both grants private. An owner without a trip source cannot search.

```python
from pathlib import Path
import config
from services.status_service import StatusService
from services.trip_search import TripSource, review

source = TripSource('car-a', Path(config.ARCHIVE_DIR), Path(config.MAPPING_DB_PATH))
owner = StatusService(trip_source=source)
owner.position.enable(retention_seconds=86400, private_zones=[(10.0, 20.0, 250)])
loc_id, location = owner.pair(scope='location', ttl_seconds=900)
media_id, media = owner.pair(scope='media', ttl_seconds=900)
try:
    review(owner, location, media, vehicle='car-a', day='2026-11-01',
           zone='America/New_York', bounds=(11, 19, 13, 21), event='sentry')
finally:
    owner.revoke(loc_id)
    owner.revoke(media_id)
    owner.position.disable()
```

Omit any filter except `vehicle` to broaden the search. The day uses the selected time zone, which defaults to UTC. Enter the rectangle as south, west, north, east in degrees. West greater than east crosses the date line. Choose `recent`, `saved`, `sentry` or a detected event such as `harsh_brake`. Date, rectangle and detected event must match the same sample. The timeline uses MP4 UTC creation time plus frame offsets. It shows local offsets even when a clock change repeats an hour.

- Enter `1 back` to open the first result's back camera at the first matching sample. Choose any listed camera. Press Return alone to leave.
- Enter `1 plan` to display the [incident preview command](../operator/INCIDENTS.md#preserve-an-incident-offline) for all listed cameras in that recording. Run it from the repository root on the same vehicle archive. Review the original files and follow the existing lock steps. The preview covers whole clips and saves nothing. Recheck the selection if files change.
- A gap means more than five seconds between matching recordings. Filters and missing data can cause gaps. The diary groups adjacent recordings in the same trip and state. A speed within 0.5 m/s of zero across at least 30 seconds of samples suggests a stop. PARK can be the decoder default. Only a trusted, independent `confirmed_park(trip_id, start_utc, end_utc)` callback supplied to `TripSource` can confirm parking. Leave it unset without that evidence.

Search checks both grants and the [position policy](#read-the-last-recorded-position) again on selection. It uses up to the last 24 hours and skips missing trips, ambiguous files, incomplete front GPS and recordings with a private sample. It creates no search cache. The index and archive must agree. A trip can cross a private zone between GPS samples without detection. Original video can contain extra location data. Keep the console private and close the player when done. Revocation cannot recall output you already viewed.

## Read the storage monitor snapshot

Local code in the web process can read `services.media_health.snapshot()`. It returns `None` before the first sample or after 150 seconds without a refresh. Version 1 includes `age_seconds`, `mounts`, `devices`, `kernel_window_complete`, `power`, cached `recording` context and open `alerts`. Recording age is relative to the sample. A missing value gives no verdict. Each alert has an opaque `id`, `code`, suggested `action` and `evidence_current`. Disk alerts list the affected `roles`. Polls return the same incident until two clear observations resolve it. Missing evidence keeps it open. A change in disk sequence resets the disk's history. A web service restart resets all in-memory trends and IDs. At startup the monitor matches this boot's messages by device name. If you swapped a drive while the service was down, messages may describe the previous drive.

## Incident record format

Version 2 signs the selection before copying. The ID binds the preview's random prefix, public key, paths and original inventory. Each item retains its source path, size, SHA-256 and filesystem modification time (`mtime_ns`). Camera angle and filename time are unverified hints. Unknown values and the filename time zone are null. The device records request start, completion of source observation and successful preservation separately as `requested_ns`, `observed_ns` and `evidence.preserved_ns`. These are Unix nanoseconds in UTC from the system wall clock. Synchronization and uncertainty are unknown. Clock changes can reverse their order.

Each record is compact ASCII JSON with sorted keys, Python JSON escaping, integer numbers and no final newline. Ed25519 signs the bytes `TeslaUSB incident v2` followed by one zero byte and the canonical JSON of `body`. The envelope holds `body` and the lowercase hex `signature`. Each receipt includes the SHA-256 of the complete preceding envelope in `previous`. The head is the SHA-256 of the last envelope.

The chain starts at `ID.json`. After all saved copies pass a fresh hash check, `ID.protected` seals the inventory. Each `ID.export-N` receipt records the SHA-256 of a complete artifact. The CLI verifies the ZIP before publication and appends the receipt after syncing the directory. The final `ID.released` authorizes removal before the first unlink. An abandoned incomplete selection can go directly to release. The local failure marker is operational state outside the chain.

Package version 1 uses an uncompressed ZIP with a fixed-length comment. The comment holds a signed envelope in the same canonical format. The package signing domain is `TeslaUSB package v1` followed by one zero byte. Its body contains `event` set to `incident-package`, `version` set to 1, and the lowercase `sha256` of every byte before the comment, including its length field. This covers the inventory, the originals, and the ZIP directory. The receipt digest also includes the comment.

Clients can call `plan(paths)`, then `lock(preview['id'], paths)`. Retain the ID for `status(id)` and `resume(id)`. Only the overall `protected` state indicates completion. `independently_verified` stays false because this is a local check. Existing version 1 selections remain unsigned (`evidence` is null). They still support status, resume and release. To sign available originals, preview and lock a new selection.
