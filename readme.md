# TeslaUSB

TeslaUSB turns a Raspberry Pi into USB storage for dashcam recordings, Sentry events, and media. The web app lets you find clips on a map, play camera views together, and manage the archive over Wi-Fi.

This unofficial community fork builds on Michael Hacker's work as `mphacker`. Thanks to Michael, Joost Buskermolen, Richard Lutkus, and the other contributors. The fork is independent of Tesla and has no official successor status.

## Development status

**Unreleased.** See the [changelog](CHANGELOG.md) for changes and test results, [open pull requests](https://github.com/unstatusthequo/TeslaUSB/pulls) for work under review, and [GitHub milestones](https://github.com/unstatusthequo/TeslaUSB/milestones) for the roadmap.

Large clips can now yield to smaller files and resume on a later turn. Both queue readers passed tests at simulated 95% disk usage. Recording, playback, and watchdog behavior still need tests on a Pi and in a vehicle. The original maintainer reported performance problems on the Pi Zero 2 W.

If your checkout uses port 5000 and has no `config.yaml`, use the [guide for the earlier fork](docs/operator/LEGACY_SETUP.md). The archive version uses port 80 and a different installer.

![Map with a trip route and an event preview](docs/screenshots/map-event-popup.png)

On the map, each Saved or Sentry event shows one clip per recording timestamp. Camera angles with the same timestamp count together, even if some angles are missing. The grid video (`event.mp4`) and metadata files add no clips.

## Check the cameras

Open **Settings** > **Recording Status**. The panel checks the existing read-only `RecentClips` view every 30 seconds while open. It works independently of the video browser, map, archive and cloud sync. **Observed** shows when the Pi last read the directory, in UTC. Each clip time comes from the car's filename and can differ from the Pi clock.

Open **Confirm or change your cameras** under Recording Status, select the cameras your vehicle records and save. Recording Status and new incident requests then expect exactly those cameras, including after a restart. The page shows which cameras appear in recent clips. TeslaUSB still collects clips from cameras you did not select into incident requests.

Until you confirm, both checks expect front, back and both repeaters. Once either pillar camera records, Recording Status also expects both pillars until the web app restarts. An incident request collects whichever pillar clips it finds but does not require a pillar that never appears. Older `web.recording_cameras` and `incident.expected_cameras` settings still apply to both checks. If they disagree, TeslaUSB expects every camera in either one and the page asks you to choose. Saving writes `camera_layout` to `config.yaml`, which takes priority over both older settings.

| Status | What it means |
| --- | --- |
| Current | The camera has a closed clip for each recent timestamp checked. |
| Pending | A file may still arrive or finish. A gap stays pending until the panel sees the camera timestamps advance across checks. |
| Gap | The angle has no file at the listed time. A later camera timestamp has a closed clip at least 45 seconds newer by file time. A late file can clear the gap. |
| Unverified | TeslaUSB could not confirm closure. The file may be incomplete, encrypted or unreadable. |
| Sleeping, inaccessible or stale | USB suspension suggests possible sleep. An unavailable recording mount, old view or clock error also prevents a reliable comparison. Check again when recording resumes. |

The check reads MP4 headers for the four most recently modified files per camera that have settled for 90 seconds. If none passes, the panel keeps the last closed clip it observed for that camera until the web app restarts. The header check looks for the file type, movie metadata and media data. It cannot confirm playback.

The panel compares up to four timestamps from the last five minutes by file modification time. A fresh directory read can still show cached files. The panel marks a nonempty view stale if the newest file is over 150 seconds old, more than five seconds in the future, or the latest camera timestamp stays unchanged for 150 seconds. The car may be idle, or the Pi and car clocks may differ. FAT timestamps can also reflect a different time zone. If a gap persists, check the original clips before they rotate out.

## Receive private alerts

[Run the optional alert command](docs/operator/ALERTS.md) to send Sentry events, incident status, camera gaps and archive failures to a private HTTPS receiver. Alerts default to off. The mount and archive share initial Sentry history and one ID per event. Delivery runs separately from recording and preservation. Check the clips and incident status for the final outcome.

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
- Enter `1 plan` to display the [incident preview command](#preserve-an-incident-offline) for all listed cameras in that recording. Run it from the repository root on the same vehicle archive. Review the original files and follow the existing lock steps. The preview covers whole clips and saves nothing. Recheck the selection if files change.
- A gap means more than five seconds between matching recordings. Filters and missing data can cause gaps. The diary groups adjacent recordings in the same trip and state. A speed within 0.5 m/s of zero across at least 30 seconds of samples suggests a stop. PARK can be the decoder default. Only a trusted, independent `confirmed_park(trip_id, start_utc, end_utc)` callback supplied to `TripSource` can confirm parking. Leave it unset without that evidence.

Search checks both grants and the [position policy](#read-the-last-recorded-position) again on selection. It uses up to the last 24 hours and skips missing trips, ambiguous files, incomplete front GPS and recordings with a private sample. It creates no search cache. The index and archive must agree. A trip can cross a private zone between GPS samples without detection. Original video can contain extra location data. Keep the console private and close the player when done. Revocation cannot recall output you already viewed.

## Check storage health

Open **Settings** > **Storage Health**. The panel takes a snapshot when you open it. Select **Refresh** to check again. The heading shows your browser's local time. Ages describe the observations at refresh. Check **Recording Status** for individual camera gaps and **Storage forecast** for recording headroom and archive delays.

The most urgent result appears first. Each reading includes a reason and a next step.

| Result | What to do |
| --- | --- |
| Critical | Recording or storage may be at risk. When parked, preserve readable footage on separate storage. Verify copies before freeing space. Inspect damaged images offline. |
| Degraded | Check recent clips and the storage connection. Look for missing angles, repeated repairs, timeouts or CRC errors. |
| Warning | Review the indicated risk, such as an interrupted session, a backlog or a power drop. Keep both versions of an [archive conflict](#review-local-archive-conflicts) until verified. |
| Unknown | Evidence is missing, stale or inconclusive. Refresh while the car is recording. A failed or skipped check leaves filesystem health unknown. |
| Healthy | Available checks found no current issue. Confirm a new clip in the car before relying on recording. |

**Latest verified backup** reports the latest recorded check for one event or clip at the configured destination. A size match can miss corruption. A hash match covers only the files checked. Check **Cloud** > **Sync Queue** for other items. The dashboard never starts an upload or contacts the provider.

After replacing a card, wait for a new monitor sample and refresh. Previous image checks and backup records may refer to earlier media. A clean image check counts for up to 30 days. Workload and latency cannot establish card age or remaining life. Unsupported wear data stays unavailable.

The panel reads existing observations and files. It never starts a filesystem check, switches USB modes or repairs an image. Keep the original intact and use exclusive offline access for recovery.

## Download a troubleshooting report

To diagnose missing recordings or stalled backups without SSH, open **Settings** > **Troubleshooting report** and choose **Preview report**. Check the JSON before choosing **Save report**. Your browser saves the displayed snapshot locally. Nothing is uploaded. The report omits logs, settings, network names, paths, filenames, locations and footage. A null or unavailable field means the Pi could not confirm a value. Stale observations describe earlier conditions. Clock sync describes the Pi’s system clock.

## Check storage and catch-up time

Open **Settings** > **Storage forecast**. Choose **Refresh** for another snapshot. **Download redacted JSON** saves the displayed sample in your browser. It includes aggregate sizes, rates, durations, counts and status codes. It excludes filenames, clip times, coordinates, media, credentials, logs and error messages. TeslaUSB sends nothing to a support service.

- **Recording headroom** estimates additional recording before the current free space runs out. It uses the smaller of TeslaCam free space and the space behind the sparse image after allowing for the archive reserve. The read-only view can show stale free space while the car writes. Rotation can reuse space. Concurrent copies and downloads can use it sooner.
- **RecentClips retained** converts the visible camera files' bytes into recording time at the observed rate. This estimate cannot prove continuous coverage. The rate needs three complete, recent groups about a minute apart with consistent file times. Check **Recording Status** if the estimate stays unknown.
- **Local backlog** counts outstanding jobs, including copies in progress and jobs under review. Sizes come from the queue and can change. Missing sizes make the total and both drain estimates unknown. **Oldest wait** starts at enqueue time on the Pi. A missing or busy database gives unknown results.
- **Drain if idle** assumes no arrivals. **Catch-up during recording** subtracts the observed camera file rate from recent copies per second. **Cannot keep up** assumes every angle enters the archive. Filtering, event bursts and file sizes can change that result. The estimates need at least three completions, the latest within ten minutes. Times below one second or above 24 hours stay unknown.
- A disk pause protects the archive reserve. A single file can wait if it would cross that floor. High load gives recording priority. The Pi can also slow down under heat, but the worker has no separate thermal pause indicator. Leave these safeguards in place. The archive cleanup age is a policy target. Space pressure and protection for unsynced clips affect actual retention.

### What the storage monitor observes

While the web service runs, it samples the OS and the filesystems behind the configured images once a minute. It groups them by physical disk. A read-only backing mount or a recent read-only remount deserves attention. The read-only browsing view is expected and stays outside this check.

- One block I/O error, two CRC errors or two timeouts in five minutes open separate warnings. Check the storage connection and preserve readable files. Two distinct systemd filesystem checks that explicitly report a modification on the same disk this boot also raise a warning. Read-only checks and offline repairs on another host supply no repair count.
- The monitor uses [Linux disk counters](https://docs.kernel.org/admin-guide/iostats.html) to estimate the mean time per completed write. Two consecutive intervals of at least ten writes each with means of 100 ms or more raise a warning. Idle periods, counter resets and long gaps give no estimate. Heavy load can increase latency. These thresholds are heuristics and cannot measure remaining life.
- Low free space uses the archive reserve threshold. A recent undervoltage message points to possible power trouble. Neither proves media failure. Compare any warning with the last available recording state and camera gaps.

The monitor reads up to 128 kernel messages and 32 filesystem check messages from this boot, plus one record per source to detect truncation. Each journal query has a two-second timeout. Busy or unavailable journals can hide symptoms. Per-disk trends require a Linux disk sequence number. Unsupported device mappings and missing measurements stay unknown. No benchmark, repair or notification runs.

Local code in the web process can read `services.media_health.snapshot()`. It returns `None` before the first sample or after 150 seconds without a refresh. Version 1 includes `age_seconds`, `mounts`, `devices`, `kernel_window_complete`, `power`, cached `recording` context and open `alerts`. Recording age is relative to the sample. A missing value gives no verdict. Each alert has an opaque `id`, `code`, suggested `action` and `evidence_current`. Disk alerts list the affected `roles`. Polls return the same incident until two clear observations resolve it. Missing evidence keeps it open. A change in disk sequence resets the disk's history. A web service restart resets all in-memory trends and IDs. At startup the monitor matches this boot's messages by device name. If you swapped a drive while the service was down, messages may describe the previous drive.

### Enable manufacturer health reports

The background monitor can read a controller report for a disk that backs the OS or a configured image. Both options are off by default. On 64-bit ARM or x86 Linux, edit the existing `web` section of `config.yaml` and restart the web service when convenient.

- For a directly attached PCIe NVMe drive, set `nvme_health: true`. The monitor reads the controller-wide [NVMe SMART log](https://github.com/linux-nvme/libnvme/blob/master/src/nvme/types.h#L3427-L3436) with pending events retained. `nvme_smart` reports the `critical_warning` bit mask and the controller's estimated `percentage_used`. Values can exceed 100. A value of 255 means at least 255%.
- For a [Swissbit S-56u](https://www.mouser.com/catalog/specsheets/Swissbit_02-03-2025_S-56u_data_sheet.pdf#page=23) in a native SD slot, confirm the model and its support for section 9 of the data sheet first. Set `swissbit_s56u_cid_sha256` to the quoted, lowercase SHA-256 digest of the first 15 binary bytes of that card's CID. Decode the first 30 hexadecimal characters of the whole disk's `device/cid` sysfs attribute before hashing. The last byte contains CRC and end bits. Keep the digest private. The vendor ID alone cannot confirm the model. Only the pinned card receives the vendor's read-only CMD56 request. `swissbit_s56u` reports `remaining_percent` for the user area directly from the card.

With either option enabled, local code can read `devices[].manufacturer_health` from the v1 snapshot. Each report includes `source` and `age_seconds` at sampling time. Add the snapshot age for the current age. The monitor tries once per hour per identified disk while the service runs. It waits up to two seconds for each helper. A timeout stops the wait, though the kernel may still be handling the request. Reads can wake a device. No self-test runs.

Missing, denied, stale or unsupported reports give `null`. USB bridges, SPI readers, SATA, virtual namespaces and ordinary microSD cards get no health command. Leave permissions unchanged. Clear the card setting or set the NVMe option to `false` and restart to disable a reader. Dashboard checks and alerts remain separate. The Linux `write_latency_ms` estimate describes workload and never supplies a wear percentage.

### Check a spare card offline

Use a separate offline x86-64 Linux workstation with a native PCI SD reader, disk sequence support and no configured loop devices. Use only an idle, hardware write-locked spare that Linux reports as read-only. Keep the active TeslaUSB card in the Pi. USB readers and gadget hosts are unsupported.

Confirm the spare's whole device name and that none of its partitions is mounted. Stop other raw disk tools. The kernel can grant the block device claim while another program still has a raw reader open. With read access to the card, replace `N` below with its device number. Do not swap cards during the check.

```sh
python3 scripts/check_spare_media.py --confirm-spare /dev/mmcblkN
```

The check reads 16 MiB sequentially and reports MiB/s. It never writes to the card. A refusal means the check could not establish exclusive access, verify the host and card, or finish the read. This result cannot predict write speed or endurance.

## Preserve a clip that will not play

If playback fails, the map viewer checks the selected camera file. It distinguishes a missing file from an empty one, an unreadable header, an incomplete MP4, and an unsupported format. A recent modification time suggests the car may still be writing. Reopen the clip after recording stops.

**Possibly encrypted** means an opaque file came from `EncryptedClips` or the viewer found a top-level MP4 protection header (`pssh`). A bad header alone proves nothing about encryption. The viewer checks a limited number of container headers. It cannot verify every frame, confirm encryption, or decrypt video. It never asks for keys.

Once the file stops changing, choose **Download original** for that camera or **Download ZIP** for the event. Both preserve the original bytes. If you have a cloud provider connected, you can also choose **Archive to Cloud** for the source event in the clips panel. The upload uses the destination folder configured when the worker starts. Manual archives copy the whole event folder when it contains an MP4 or TS file. For other events and flat sessions, they copy only the selected MP4, TS, MOV, AVI, and MKV files. Check the copy before deleting any original.

### Recover an opaque SD snapshot

With local archiving enabled, TeslaUSB also preserves stable `.mp4` files whose headers it cannot identify. It checks the file size and modification time at admission and again before copying. It waits for the longer of the normal and RecentClips settling intervals (90 seconds by default). Empty files, headers shorter than 16 bytes, all-zero headers and recognizable MP4 fragments stay subject to the existing recording checks.

The worker reads the SD copy back and compares every byte with the source before publishing it. It records a matching snapshot as `preserved`. This confirms the bytes observed during the copy. It cannot establish that the camera finished recording, that the video will play or that a cloud backup exists. Changes detected on later scans can produce another version. A rewrite that leaves all observed file metadata unchanged can escape detection.

To recover the bytes, open the hidden `.opaque/` directory inside `ArchivedClips` on the SD card. Each version has a separate directory containing `<original filename>.clip`. Copy the file to another drive and remove the final `.clip` from that copy. Keep the SD original until you verify the copy. The map, cloud sync and automatic retention skip these private snapshots. Monitor free space because snapshots count against the SD reserve and need manual cleanup.

If an opaque source later becomes a complete MP4, the worker can archive the playable file too. It reuses an existing playable copy only after checking the recording structure and comparing every byte. A different file at that location stays untouched. Check **Failed Jobs** for repeated read or verification errors. If two historical mount jobs refer to the same opaque clip, use [Archive conflicts](#review-local-archive-conflicts) to review the available versions.

## Download an event

On the map, choose **Download ZIP** for a Saved or Sentry event. The ZIP includes all MP4, MOV, AVI and MKV files directly in that event folder, across all minutes and cameras. It includes the grid video (`event.mp4`) when present and leaves out thumbnails and `event.json`. Original videos can still contain location data.

In the event player, choose **Check ZIP space** to compare free staging space with the selected videos plus 1% and 4 KiB per entry and one extra 4 KiB for the ZIP. This estimate reserves no space. Leave room for recording and the archive reserve. If the card fills up, free space and retry. Check the downloaded files before deleting any originals. Downloads from RecentClips and ArchivedClips cover the selected session.

## How the archive works

The Pi presents **TeslaCam**, **LightShow**, and an optional **Music** drive to the car. File notifications, a boot scan, and periodic scans feed a local queue. The worker copies eligible clips to `~/ArchivedClips` by default. Saved and Sentry events have priority. The worker can skip RecentClips that lack GPS data.

Clips you add to TeslaCam in Edit Mode keep one archive job when you return to Present Mode. The archive worker reads from the mounted TeslaCam view. When it continues a job from the other mount, it saves any suspended copy in `.staging/recovered/` before it starts a fresh copy.

A large clip can appear as `pending` between turns. The worker keeps one partial file in `.staging/` and checks the source and partial before it resumes. The worker publishes a complete, validated copy only at an empty destination. Keep the archive on a Linux filesystem that supports hard links and directory sync, such as ext4. A pause preserves progress in the same worker. After a restart, the worker saves the partial for review and starts a fresh copy if the source still exists and the destination is empty.

Archive completion and the indexing job commit together. The worker checks up to 64 completed jobs at startup and another batch each idle minute. It can recopy a missing destination for a new single-source job when the mounted source still matches the saved device, inode, size and timestamps. Older jobs, copies made through a different mount and disputed versions need manual review. Use TeslaUSB to delete archived clips. It records the deletion before unlinking. Removing a file outside TeslaUSB can trigger a new copy.

Incomplete MP4 deferrals count across restarts. Age-based cleanup waits for clock synchronization if the current boot record is missing, invalid, or reports unverified time. A clock jump of more than five seconds during a scan stops that pass. Capacity limits still apply. Disk and load pauses use elapsed time even if the wall clock changes.

At 95% disk usage, the default pause doubles to half a second per 1 MiB chunk. A 121 MiB clip can spend its entire 60-second budget on pauses. The worker aims to yield after 30 seconds with the default settings. A blocking disk operation can take longer. Keep the pauses and load limits in place so the watchdog can run.

| What you see | What to check |
| --- | --- |
| Smaller clips finish first | A large clip may need several turns. The [copy lifecycle](docs/VIDEO_LIFECYCLE.md#resuming-a-large-clip) explains retries. |
| Copies pause | Check `load_pause`, `disk_pause`, and `last_error` at `http://<pi-ip>/api/archive/status`. A file that cannot fit above the reserve waits. Below the reserve, all copies pause. |
| Older clips disappear | Check **Settings** > **Storage & Retention**. Cleanup can delete clips early to meet the free-space target. The car can also rotate a source out before the worker finishes. |

**The archive shares the card with the recordings.** Copy important footage to another device. For optional uploads, configure a provider and destination under **Cloud**. Select `ArchivedClips` for the local copies of recent footage. The [cloud guide](docs/CLOUD_ARCHIVE.md) covers rclone providers and folder selection.

Open **Cloud > Sync Queue > Recent backup checks** to see which files still need repair. TeslaUSB checks every event file before it reports a verified backup. [Check the verification level and retry an incomplete event](docs/CLOUD_ARCHIVE.md#check-an-event-backup).

By default, selecting a cloud provider protects unverified clips from age and space cleanup. Protection continues if credentials disappear, expire, or stop working. **Disconnect** ends automatic protection only when it clears the provider. To keep protection after disconnecting, save **Keep clips until backed up to cloud** while connected. See [local cleanup settings](docs/CLOUD_ARCHIVE.md#protect-local-clips).

Protected cleanup checks each local clip against its backup record. A pass can reuse the destination ID while the encrypted credentials and key inputs match. Cleanup checks the current provider and folder for each clip. If it cannot confirm the destination, it keeps the clip. If your credentials predate destination IDs, reconnect the provider and verify the backups before cleanup can remove those clips.

## Check the previous session

Open **Settings** > **System Health** > **Previous Session**. An interrupted session means TeslaUSB did not confirm a completed shutdown. A failed service can also cause this result. The cause is unknown. Check recent recordings and copy important footage to separate storage. An orderly stop cannot confirm that the car finished writing a clip or that the filesystem is clean.

When both services start at boot, the dashboard waits for the USB presentation attempt to finish. A slow attempt can delay the dashboard. If USB presentation fails, the dashboard can still start so you can retry. At startup, enabled indexing and cloud workers wait for a single watcher to cover TeslaCam and any enabled SD archive. If the watcher cannot start or a mode switch takes too long to stop it, the dashboard retries in the background. Each cloud sync checks which TeslaCam mount is active. If neither mount is available, a running worker can still sync selected ArchivedClips from the SD card. It leaves pending USB uploads for a later check.

The [session service](templates/teslausb-session.service) records one active session per Linux boot before USB presentation and archiving. Missing, invalid, and legacy records give `unknown`. Startup stability uses a separate counter. To read the previous result from the installation directory, run `python3 scripts/web/helpers/session.py previous`.

If TeslaUSB cannot save the new session, USB presentation and the web app stay off. Over SSH, check `sudo journalctl -b -u teslausb-session.service` and `df -h /var/lib/teslausb`. Preserve the card before fixing storage errors. Install the updated scripts and units together with [setup_usb.sh](setup_usb.sh) on a spare card.

After a restart, the archive worker requeues unfinished work without counting a failed copy. It waits for an unavailable drive and reports missing clips once the drive is mounted. Look for incomplete copies in `~/ArchivedClips/.staging/recovered/` under the default configuration. You may need `sudo` to inspect them over SSH. These files can be incomplete or unplayable. They stay on disk until you remove them. Back up important files first. Keep the staging directory and archive on the same filesystem. If recovery cannot save a partial or update the queue, the worker pauses and retries.

An interruption can leave a complete recording in the archive before the job finishes. On retry, the worker compares the source and archive byte for byte in bounded turns. It checks MP4 structure and verifies that both files stayed the same. An exact match keeps the existing file. The worker syncs the file and directories and commits both queue records before it requests indexing. New copies need only one pass through the recording.

If the files differ, or the source is missing on a mounted drive, check [Archive conflicts](#review-local-archive-conflicts). The existing recording stays in place. A missing source leaves its identity unverified. An offline drive alone leaves the job pending until the drive returns.

As it drains the queue, the worker checks older jobs that use both TeslaCam mount paths for the same clip. It compares the full path within TeslaCam, the recorded file size and modification time, and the files on any mounted aliases. Once a byte-for-byte verified archive satisfies both jobs, the worker completes their queue records together. It can reuse a copy that reached its final location before a restart.

To [review unresolved pairs](#review-local-archive-conflicts), open System Health. For the service log, run `sudo journalctl -b -u gadget_web.service --grep='Archive mount jobs'` over SSH. The entries show both job IDs, the clip path, and the reason for deferral. If a clip changed after it was queued, the worker can preserve the settled clip at an empty archive destination and leave the older job pending. Older queue rows carry size and modification time without a content hash, so a replacement with identical metadata may be indistinguishable when only one alias is mounted.

For details, open `http://<pi-ip>/api/system/health`. The `session` object gives the previous result and reason. Its `observed_at` time is when this boot read the record, in Unix seconds. Check `time_confidence` before relying on the clock. The `archive.recovery` object reports the worker's last recovery, including requeued claims, repaired queue entries, and the count of preserved partials.

## Preserve an incident offline

While parked, run this from the installation directory on a trusted Pi console or SSH session.

```sh
sudo python3 scripts/web/incident.py setup
```

Type `yes` to [initialize a missing signing key](#lock-originals-in-the-incident-vault) once. Save the displayed **public key** in a trusted file off the Pi. Keep the private key on the Pi. A web token is required for **Setup ready** and the local button. Accept the separate token prompt and save the token privately. If you decline, CLI preservation still works without a token. Rerunning setup keeps both credentials. With redirected input or output, setup only lists checks and exits nonzero if any need attention.

If setup reports the request database as unavailable after an upgrade, check `/var/lib/teslausb-incidents.requests/requests.db`. Both CLI and web requests require a regular, root-owned file with one link and no group or other access (mode `0600`). Setup leaves existing permissions unchanged.

Resolve any warnings and rerun setup. The space check covers the minimum for a request. Actual clips may need more. **Setup ready** means no checks failed. It saves no clips. Wait for a completed request and run `sudo python3 scripts/web/incident.py status <id>` for each returned vault ID. Check for `protected` before relying on a copy.

In **Settings → Advanced settings → Camera filename time zone**, preview the zone the camera uses (default `UTC`). Compare the last closed clip with a known recording time and check the Pi clock. The browser suggests a zone offline. Travel never updates it. Confirm the zone to save `incident.timezone`. New web and CLI requests use the confirmed zone immediately. Existing requests keep their original zone and UTC window.

During a repeated hour, either UTC offset can match the same filename. Check the saved clips against the incident. A skipped local time cannot match a clip.

By default, **Preserve incident** requests the previous 120 seconds and the next 60 seconds. Set `before_seconds` and `after_seconds` to whole numbers between 0 and 900. At least one must be positive. [Confirm your cameras](#check-the-cameras) so that a request reports a missing pillar even when it never appears.

From the installation directory on the Pi, you can request a window immediately and check its progress.

```sh
sudo python3 scripts/web/incident.py preserve
sudo python3 scripts/web/incident.py latest
sudo python3 scripts/web/incident.py request 1
```

Replace `1` with the returned request number. The local web process collects clips in the background, including requests left unfinished before a reboot. The CLI alone does not run the collector.

### Use the local button

1. Use the token from setup. Only run `sudo python3 scripts/web/incident.py web-token` on a trusted console to deliberately replace it. This invalidates the previous token. The token allows requests and status checks. It grants no access to video or release commands.
2. Open `http://127.0.0.1/incident` on the Pi. From another computer, use an SSH tunnel such as `ssh -N -L 8080:127.0.0.1:80 pi@teslausb.local` with your SSH account, hostname and configured web port. Open `http://127.0.0.1:8080/incident` on that computer. The page accepts loopback connections only.
3. Enter the token only on the page and select **Unlock**. Keep it out of URLs, logs and browser storage. The page keeps the token in memory until you reload or close it. Select **Preserve incident** once. Another press that overlaps a pending window in the same time zone extends that request and keeps the cameras required by either press. If unlock fails, check the saved token. If the connection drops, reload and unlock to check the latest request before pressing again.

| Result | What it means |
| --- | --- |
| Request received | The Pi committed the window to its private request database. No clips are guaranteed yet. |
| Collecting | The Pi saves settled clips and retries gaps. Wait for the last nominal minute, the write stability interval and two minutes of extra time. After startup the collector allows at least two minutes for mounts to appear. Copying and final verification can take longer. |
| Protected | At completion, verified signed copies covered every expected camera and time interval using nominal one-minute segments. |
| Partial | Some copies succeeded. Check the missing camera names and times. |
| Failed | No copy verified. Check the clock, key, recording mounts and vault space. |

The collector reads timestamped Tesla MP4s from the archive and already mounted camera volumes. It tries the archive first and saves one recognized original per camera and filename timestamp. It waits for stable writes and complete container headers. It never changes USB mode or the watchdog. If a mode switch holds the recording lock, the collector retries the scan before deciding which clips are missing. Sources can rotate before copying. A gap cannot distinguish an overwritten clip from one never recorded. Clock drift, repeated daylight-saving hours, short clips and incorrect filename zones can make coverage estimates wrong.

After an interrupted copy, the collector can use an archived MP4 with the same filename, size, modification time, SHA-256 and camera metadata. It keeps the original signed selection and ID. The request report lists the last matching archive path tried per ID in `archive_recovery_attempts`. This unsigned record describes an attempt. Check the vault for the result.

Each saved clip has its own signed vault ID. Use [vault status and verification](#verify-a-signed-incident-offline) for each ID before relying on a copy. Request results describe collection time. They do not track later damage or release. The local request database and token digest live in `/var/lib/teslausb-incidents.requests`. The window and its coverage estimate are unsigned. Existing vault size and reserve limits apply to copies.

A physical button could use the same request path without a screen. It still needs wiring, debounce and parked hardware tests. A SavedClips trigger could arrive late or repeat across cameras as files close. Neither trigger is enabled. No phone app, cloud connection or in-motion screen interaction is required.

## Lock originals in the incident vault

Use an authenticated administrator shell on the Pi, locally or over SSH. No internet connection, cloud account or mode switch is needed. Run these commands from the installation directory. Replace the sample path with an actual event directory.

```sh
sudo python3 scripts/web/incident.py init-key
sudo python3 scripts/web/incident.py public-key
```

Run `init-key` **once**, before the first preview. It creates a dedicated Ed25519 signing key with the installed `python3-cryptography` library and refuses to overwrite an existing file. On a trusted console, save the displayed public key separately off the Pi. Use `public-key` to display it again.

Keep the raw secret at `/var/lib/teslausb-incidents.ed25519` root-owned with mode 0600, separate from the vault. It is unencrypted. Never include it in an incident, sync folder or support request. Keep an encrypted offline backup under your control. If lost, restore the original key and compare its public key with your saved value before resuming. A replacement cannot sign new receipts for existing selections. A release that already has a signed authorization can finish without the key. After suspected compromise, retain prior public keys and checkpoints, retire the key and establish fresh trust for new selections on a clean system.

```sh
event=archive/SavedClips/2026-01-02_03-04-05
sudo python3 scripts/web/incident.py plan "$event"
```

Use `archive/` for the exact path under the local archive, including older flat files. Use `present/` or `edit/` for a path under TeslaCam on the **currently mounted** recording or edit view. While the vault reads a recording or edit mount, USB mode changes report busy. Wait for the command to finish before changing modes. For one file, append its filename. For several cameras, pass several paths separated by spaces. An event includes all supported video filenames, `event.json` and `thumb.png` if present. Review the list for missing cameras. The preview cannot discover clips that have already rotated out.

Check the names, SHA-256 hashes, original bytes, allocation including records and filesystem blocks, available bytes and `fits` before proceeding. Preview reads the originals without saving them. Use its full `id` and repeat the same paths in order.

```sh
id=PASTE_PREVIEW_ID
sudo python3 scripts/web/incident.py lock "$id" "$event"
sudo python3 scripts/web/incident.py status "$id"
```

**Wait for protected.** The command runs in the foreground. Hashing large files can take minutes. A pending request can still lose access to a rotating source after an interruption. Partial means the files have different states. Check each file. A failed copy can indicate a changed source, a verification error or insufficient space. Empty, fresh or detectably truncated clips need another preview after writing stops. Stable opaque files keep their original bytes even if playback fails.

After an interruption, use `list` to find recorded IDs. Run `status` to recheck the saved hashes. Use `resume` to retry missing copies before sealing. If the state is `seal_pending`, the copies passed local checks but the protection receipt is missing. Check free space and key access, then resume. A missing or changed copy after sealing is an integrity failure. Resume leaves it untouched. A changed selection requires a new preview. Existing copies stay in place.

```sh
sudo python3 scripts/web/incident.py list
sudo python3 scripts/web/incident.py resume "$id"
```

The private directory `/var/lib/teslausb-incidents` has a 4 GiB budget, with up to 256 files per request. It uses free space on demand. It leaves the largest of the configured setup reserve (default 5 GiB), archive minimum and critical disk threshold, plus an 8 MiB margin for overhead. Competing writes can reduce available space. No locked copy rotates to admit another. The vault requires Linux with unnamed temporary files and durable directory sync. It stays outside USB images, the local archive, conflict copies and cloud sync. Ordinary sources still rotate.

**Local protection cannot survive every drive failure or administrator action.** A matching hash checks local bytes. It provides no independent backup, immutable storage or proof of capture time. Save a separate copy before release. An administrator can read each original at its reported `payload` filename under the private directory.

**Release permanently deletes the selected vault copies.** Check the ID and contents first. Repeat the ID explicitly. The Pi records the release locally before removal and retains the selection and receipt. If interrupted, repeat the release command to finish. A paired status grant cannot release anything.

```sh
sudo python3 scripts/web/incident.py release "$id" --confirm "$id"
```

### Verify a signed incident offline

After `lock` reports `protected`, check that `public_key` matches your separate copy. Save the full incident ID and `evidence.head` outside the Pi in a record you control. Keep prior values and add the new head after each authorized operation that appends a receipt. Do not take either trust value from the evidence you are checking.

```sh
pin=PUBLIC_KEY_SAVED_AT_SETUP
head=LATEST_SAVED_HEAD_FOR_THIS_ID
sudo python3 scripts/web/incident.py verify "$id" --public-key "$pin" --head "$head"
```

Run the check on a trusted system with the local vault and installed software. It works without the signing key or network access. A zero exit with `protected` means every listed payload matched its signed size and SHA-256, all signatures checked against the pinned key and the history ended at the supplied head. After release, `released` verifies only the recorded history and absence of those local copies. It cannot verify deleted bytes or another backup. A mismatch or incomplete state exits nonzero. Keep the records intact and investigate before release. A legitimate new receipt also changes the head.

`status` checks local signatures and hashes without an external checkpoint. A local chain alone cannot detect removal of its tail, replacement of all records or loss of an entire incident. A compromised host can lie about results. Anyone with the secret key can sign new claims. No check proves capture time, vehicle identity, authorship, fault, legal admissibility or that every camera recorded.

### Export and check a portable incident

**Original videos can reveal location and embedded telemetry even when you omit all optional fields.** The ZIP is unencrypted. It contains each protected video in the selection, including any grid video. The inventory includes original relative paths, times, sizes, and hashes. Check names for personal information. Keep previews and privacy edits outside the ZIP. The exporter skips vault thumbnails and never copies raw `event.json`. It cannot tell whether someone edited a video before you locked it.

Use the ID, public key, and latest head you saved separately for a protected version 2 incident. Run the command in the foreground. The vault stays busy during export. Other attempts to lock, release, or check clips may need to retry. Leave room for an uncompressed copy, the inventory, and 1 MiB of overhead above the recording reserve and vault margin.

```sh
sudo python3 scripts/web/incident.py export "$id" --public-key "$pin" --head "$head"
```

Add any of these flags in full to include extra information. Each defaults to off.

| Flag | Fields from a locked `event.json`, when present | First readable video sample |
| --- | --- | --- |
| `--metadata` | Timestamp, reason, camera | None |
| `--location` | Estimated latitude and longitude, city, street | Latitude and longitude |
| `--telemetry` | Speed, gear, brake, accelerator, steering angle | Speed in m/s, brake, gear, steering angle |

Only the listed scalar event fields pass through. The exporter omits non-finite numbers. Review their text before sharing. A requested invalid event file or one over 64 KiB stops the export. The embedded data reader looks for the first SEI sample near the start of each MP4. An empty `first_sample` means none was available within the parser limits. These values are a sample, not a trip history.

1. Save the returned `head` and `artifact_sha256` with your external incident record. Keep the previous head for comparison.
2. Copy the ZIP at the reported `path` under `/var/lib/teslausb-exports` to a trusted computer. Keep the signing key on the Pi.
3. Use a trusted copy of this release and Python 3 with `cryptography` installed. For a minimal offline checker, keep `verify_incident.py`, `services/__init__.py`, and `services/incident_evidence.py` together in their original layout under `scripts/web`.
4. Compare the full public key against the one saved from the trusted setup console. Give recipients the key and expected digest through a separate authenticated channel. Never run a checker supplied inside an untrusted ZIP.

```sh
pin=PUBLIC_KEY_SAVED_AT_SETUP
python3 scripts/web/verify_incident.py incident.zip --public-key "$pin"
```

Replace `incident.zip` with the copied filename. Before opening the ZIP, require exit code zero and compare `artifact_sha256`, `manifest.id`, and `manifest.previous` with the digest, ID, and pre-export head. Another valid package from the same key can pass the signature check. Review `gaps` for configured camera angles absent from each selected folder and filename time. A null time groups undated clips. Missing angles can reflect your selection. The inventory cannot detect a completely absent session or establish what happened outside the selection.

The checker reads the ZIP without extracting files. It authenticates the exact ZIP bytes, then checks the member list, lengths, and SHA-256 hashes against `manifest.json`. Numbered files in `originals/` map to source names through `items[].member`. A changed signature, file, or inventory fails verification. Repacking the ZIP also invalidates it. A valid signature establishes what the key holder packaged. It cannot prove vehicle identity, capture time, fault, or legal admissibility.

**After an interruption**, run `status` and compare the history with your saved checkpoint. If the head is unchanged, retry the same command. Linux discards the unnamed partial file. If the ZIP reached disk before its receipt, the retry verifies the existing package and records it only if it matches. If the head changed, check the latest numbered export receipt and digest before updating your checkpoint. Investigate unexplained differences. If an unrelated file blocks the export, preserve it separately before retrying. Each successful export with a new head creates a separate ZIP. Completed ZIPs remain after vault release and use space until you remove them. Verify your off-device copy first.

### Keep an optional off-device copy

On a trusted computer, [preview write-once retention and recover a signed ZIP](docs/INCIDENT_RETENTION.md). Preview runs offline. Confirming can create a paid Amazon S3 compliance lock that even the account owner cannot shorten. Save the exact version ID outside the Pi. Only a verified restore with matching retention evidence earns `immutable`. Local protection and ordinary cloud uploads carry no such guarantee.

### Incident record format

Version 2 signs the selection before copying. The ID binds the preview's random prefix, public key, paths and original inventory. Each item retains its source path, size, SHA-256 and filesystem modification time (`mtime_ns`). Camera angle and filename time are unverified hints. Unknown values and the filename time zone are null. The device records request start, completion of source observation and successful preservation separately as `requested_ns`, `observed_ns` and `evidence.preserved_ns`. These are Unix nanoseconds in UTC from the system wall clock. Synchronization and uncertainty are unknown. Clock changes can reverse their order.

Each record is compact ASCII JSON with sorted keys, Python JSON escaping, integer numbers and no final newline. Ed25519 signs the bytes `TeslaUSB incident v2` followed by one zero byte and the canonical JSON of `body`. The envelope holds `body` and the lowercase hex `signature`. Each receipt includes the SHA-256 of the complete preceding envelope in `previous`. The head is the SHA-256 of the last envelope.

The chain starts at `ID.json`. After all saved copies pass a fresh hash check, `ID.protected` seals the inventory. Each `ID.export-N` receipt records the SHA-256 of a complete artifact. The CLI verifies the ZIP before publication and appends the receipt after syncing the directory. The final `ID.released` authorizes removal before the first unlink. An abandoned incomplete selection can go directly to release. The local failure marker is operational state outside the chain.

Package version 1 uses an uncompressed ZIP with a fixed-length comment. The comment holds a signed envelope in the same canonical format. The package signing domain is `TeslaUSB package v1` followed by one zero byte. Its body contains `event` set to `incident-package`, `version` set to 1, and the lowercase `sha256` of every byte before the comment, including its length field. This covers the inventory, the originals, and the ZIP directory. The receipt digest also includes the comment.

Clients can call `plan(paths)`, then `lock(preview['id'], paths)`. Retain the ID for `status(id)` and `resume(id)`. Only the overall `protected` state indicates completion. `independently_verified` stays false because this is a local check. Existing version 1 selections remain unsigned (`evidence` is null). They still support status, resume and release. To sign available originals, preview and lock a new selection.

## Review local archive conflicts

Open **Settings** > **System Health** > **Archive conflicts** on a phone or computer. The count groups jobs by the complete path within TeslaCam. Two events with a file named `front.mp4` stay separate. Ordinary pending work and an offline drive alone do not raise this count. Use **Failed Jobs** for exhausted retries.

### Enable owner access

The standard Pi web service uses HTTP. Only the count is public on the conflict endpoint. To see details or send decisions, use a private SSH tunnel or a deployment where the app receives HTTPS. Never enter the key on the ordinary LAN page.

1. On the Pi, create the review key once over SSH. The commands leave an existing key in place.

   ```sh
   sudo mkdir -p -m 700 /etc/teslausb
   sudo sh -c 'umask 077; set -C; openssl rand -hex 32 > /etc/teslausb/archive-review.key'
   sudo cat /etc/teslausb/archive-review.key
   ```

   Keep the key private. The app requires a root-owned directory without group or public write access and a root-owned key with mode `0600` or `0400`.

2. On the device you use for review, forward local port 8080 to the Pi. Replace `pi-host` with its address. On a phone, use the same loopback addresses and ports in your SSH client.

   ```sh
   ssh -N -L 127.0.0.1:8080:127.0.0.1:80 pi@pi-host
   ```

3. Keep the tunnel open. Visit `http://127.0.0.1:8080/jobs#archive-conflicts`, enter the key and select **Unlock**. Select **Lock** when finished.

### Choose what to keep

A single job can appear here when its archive path already contains another recording. If you need both versions, use **Preserve versions** while the source is still available. The camera can rotate a source out of TeslaCam while a review is pending. A missing source cannot be recovered from the queue.

Opening or refreshing a review never queues work. Compare the job IDs, recorded sizes and times, current sources, archive and partials. Older jobs lack content hashes. Matching sizes and times cannot prove which bytes were originally queued. A recovered partial with a matching name might belong to another recording. Leave it in place.

- **Recheck** asks the worker to retry its usual checks. If a view is stale, refresh and review the new evidence. Wait for active copies to finish. A previous conflict between mounted sources requires both sources for verification. Do not force a second mount.
- **Preserve versions** previews the job IDs and destination. **Confirm preservation** saves every available source and existing archive separately under `.conflicts/` inside the archive. The worker checks the copies byte for byte. Only listed jobs close as `preserved`. An unseen source remains pending. No decision certifies a missing historical version. Originals, prior archives and partials stay intact.
- **Leave pending** cancels the confirmation. You can also lock the view without selecting an action.

Refresh **Recent activity** to check the outcome, including after a lost connection. The worker resumes an interrupted request if its evidence still matches. After a remount or file change, review the current files again. If space runs out, back up important footage elsewhere before freeing space. Retry after the cause clears. The worker verifies existing protected copies before reuse.

Age limits, space pressure and **Reclaim stationary RecentClips** leave the disputed archive file in place while a review or decision is pending. This protection applies even when you allow deletion of unsynced clips. Cleanup can still remove eligible files with the same name in other events.

If cleanup cannot check the conflict records, it skips the file. A partial preservation or an interrupted request keeps the original protected. Once the worker resolves every job in the review, normal retention applies to the original again. Protected copies and recovered partials stay outside cleanup.

Protected files use the `.clip` extension and keep their original bytes. Copy them off the card and use the original extension to inspect a copy. These files stay outside automatic video cleanup and still consume space. Preservation needs an existing archive directory on Linux with procfs, anonymous temporary files and hard links, as on a typical ext4 installation. Unsupported storage leaves the jobs pending.

## Use a phone hotspot

Run `sudo python3 scripts/web/services/trusted_wifi.py` to choose [trusted Wi-Fi profiles](docs/operator/HOTSPOT.md). Interactive setup and upgrade offer the same guide when downloads are blocked. List home first and mark your phone as metered. After a password change, use the guide to confirm the connected replacement and keep spent allowances. Give saved profiles distinct names before using Connect or Forget. Confirm the replacement connection before forgetting the old profile. Without a trusted profile, TeslaUSB pauses cloud uploads and package downloads. Setup requires trusted unmetered Wi-Fi before downloading packages. Recording, local archiving and lightweight status stay available.

## Set up a spare card

These instructions cover guided setup on the current branch. **Spare-card verification is pending.** The last spare-card test used `4b822f9`, which predates the guide. That revision passed nightly regression tests and has no vehicle test.

Use a dedicated Pi with USB device mode, a USB data cable, and enough space for the OS, disk images, and archive. The reference setup is a Pi Zero 2 W with Raspberry Pi OS Desktop, 64-bit Debian Trixie. Treat other boards and OS images as experimental.

**Flashing erases the selected card.** Back up the card first. Use [Raspberry Pi Imager](https://github.com/raspberrypi/rpi-imager/releases/latest) to set up your private home Wi-Fi, SSH, and a user named `pi`. Leave USB networking off. Disconnect the vehicle during setup.

The web service runs as root and listens over HTTP on all interfaces. Samba passwords do not protect the web app. Keep the Pi off public networks.

Sign in as `pi` on your private home Wi-Fi. Install Git with `sudo apt install git` if needed. Run setup in an interactive terminal or SSH session and record the revision it prints.

```bash
git clone https://github.com/unstatusthequo/TeslaUSB.git ~/TeslaUSB
cd ~/TeslaUSB
git rev-parse HEAD
sudo bash ./setup_usb.sh
```

1. Check the account, free space and swap report. If prompted, choose your saved home Wi-Fi and mark it unmetered. [Wi-Fi approval](docs/operator/HOTSPOT.md) saves separately. Setup can install missing YAML tools before the next questions.
2. Choose a private file sharing password of at least eight characters. If you want fallback Wi-Fi, choose a name and a private password of 8–63 printable ASCII characters. Decide whether to add Music.
3. Review the changes. Setup configures Samba, networking, startup services, sudo rules, swap and the [hardware watchdog](#check-the-hardware-watchdog). It can disable the desktop and mount existing drives for writing. Type `yes` to save changed settings. Setup keeps the prior version in `config.yaml.previous`.
4. For missing drives, review the suggested sizes. The defaults leave 5 GiB for the OS and 50 GiB for RecentClips. Sparse images grow as you use them. Check the remaining space before you accept. Each new drive needs at least 512 MiB. Declining the sizes stops installation and keeps your confirmed settings and existing images.

To resume, rerun the command from the same checkout. Enter keeps current answers when valid. The guide keeps existing images and skips sizing when all selected drives exist. Protect `config.yaml` and `config.yaml.previous`. They can contain passwords. Never stage or commit local settings.

**Advanced setup.** Edit [config.yaml](config.yaml) to set drive sizes, change `setup.archive_reserve_size` or tune other settings. Piped setup skips the guide and requires you to replace the default passwords yourself.

### Check the installation

Run these checks on the Pi after setup:

1. If setup prints `REBOOT REQUIRED`, run `sudo reboot`. If setup writes `RuntimeWatchdogSec=60s` and exits 1, reboot and run setup again. For other watchdog errors, [check ownership and configuration](#check-the-hardware-watchdog) before proceeding.
2. Confirm the installed version. The services run from `~/TeslaUSB`, so the commit of that checkout is the installed version. The web app does not show a version.

	```bash
	git -C ~/TeslaUSB rev-parse HEAD
	git -C ~/TeslaUSB status --short --untracked-files=no
	```

	Compare the first command’s output with the revision you recorded. Expect local changes to `config.yaml`.
3. Check the web service.

	```bash
	systemctl is-active teslausb-session.service present_usb_on_boot.service gadget_web.service
	sudo ss -ltnp 'sport = :80'
	curl -sS -m 10 http://127.0.0.1/api/system/health
	curl -sS -m 10 http://127.0.0.1/fsck/api/status
	```

	`gadget_web.service` serves the web app on all interfaces at the port in `network.web_port`, which is 80 by default. It starts after USB presentation finishes. It opens the port only after its startup tasks finish. Each unit should report `active`, and both requests should return JSON. If the port stays closed, check for `/run/teslausb-safe-mode`, because safe mode skips the web app. Then read `sudo journalctl -b -u gadget_web.service`.
4. Open the dashboard using the `.local` address or IP printed by setup on the same private network. On the Pi, run `sudo python3 scripts/web/incident.py setup` from `~/TeslaUSB`. Review recording, storage and network sharing in **Settings**.
5. Connect the Zero 2 W's **USB** data port to a vehicle port that supports dashcam storage. This revision has no vehicle test. Verify a new recording, playback, and an archived copy before relying on the device.

## Check your first recording

1. Before connecting the car, open **Settings → Recording Status** and confirm the cameras your vehicle records. Check the Pi clock and **Advanced settings → Camera filename time zone**. Open **First recording check** to see the last local copy and optional cloud verification.
2. While parked, use a data cable from **USB** on the Zero 2 W to the car’s Dashcam data port. **PWR IN** supplies power only. Check the Dashcam icon. A USB connection alone cannot prove recording.
3. Wait a few minutes, then select **Refresh checks**. First recording check uses the newest timestamp with a closed clip from every expected camera. It checks each file before offering a filename for playback. Play the named clip while parked and select **I played a recent clip**. If the filename changes, the list refreshes automatically. Play the new clip before confirming.
4. Find the same recording in the local archive. Check **Cloud** separately if configured. Copy and verification times cover the latest successful item, which may be a different recording. A size check can miss corruption.

Reopen the check to resume without rerunning setup or switching USB mode. Ages reflect the last refresh. The Pi remembers the last playback confirmation, including its filename, even after newer clips arrive.

## Manage recordings and media

- Open **Map** to browse events, trips, and clips. Available telemetry depends on the recording.
- Use **Media** for chimes, light shows, wraps, plates, music, and Boombox sounds. Available controls depend on the disk images.
- To edit files over Samba, stop recording first. Select **Settings** > **Enable Network Sharing**. This disconnects the drives from the car. Use `gadget_part1`, `gadget_part2`, and, if enabled, `gadget_part3`. Close all shares before you select **Reconnect to Tesla**.
- A switch runs on the Pi even if the page loses its connection or the dashboard restarts. Settings shows the current step and offers another switch only after this one ends. Do not power off the Pi while it runs.
- A switch never closes the program that is using a drive, and never force-detaches the drive. It stops and names the program before it hands the drive to the car or mounts it for writing. Close the file or share, wait a moment, then retry. Settings shows **Drives need attention** when the car connection, mounts and network sharing do not add up to either mode.
- For the log of a switch, run `sudo journalctl -u teslausb-mode@present` or `sudo journalctl -u teslausb-mode@edit`. The latest result is in `mode-switch.json` in the install folder, and the latest failure in `mode-switch.last-failure.json`. After an upgrade, run `setup_usb.sh` to install the switch service.

## Check the recording images

Leave `disk_images.boot_fsck_enabled: true` in `config.yaml` to check TeslaCam, LightShow and enabled Music before USB connects. A missing key also enables checks. Keep an existing `false` to skip automatic checks. No key rename is needed. The change takes effect at the next presentation. Upgrade the scripts, web app, boot unit and installer sudo rules together on the spare card.

- USB presentation requires an active [session service](#check-the-previous-session). At boot, an interrupted or unknown session triggers validation. The boot helper uses the same validated decision as `session.py previous`. It allows up to 300 ms within the shared deadline. An unavailable reader, an untrusted record or a timeout gives `unknown`. An orderly shutdown skips validation and leaves filesystem health unconfirmed. Returning from Network Sharing always triggers validation when enabled.
- The images share two seconds, including helper startup, with TeslaCam first. Automatic checkers have a 64 MiB address-space limit to leave room for the boot service. A large FAT can exceed this limit and require offline inspection. The script allows three seconds for the helper plus 250 ms to stop it. There is no deferred repair. An active loop device, a writer or an incomplete ownership check blocks USB even with validation disabled. The service exits with status 75 and skips automatic restart. Stop the conflicting access, then select **Retry USB connection** in Settings. A checker timeout or reported image errors still allow USB to connect. **Verify that the car records a new clip.**
- Open **Settings** > **Filesystem Health Check** or read `journalctl -b -u present_usb_on_boot.service`. The latest presentation report is also in `/run/teslausb-image-checks.json` and the `presentation` field of `GET /fsck/api/status`. For an enabled boot check, `presentation.lookup` gives the decision reason and elapsed milliseconds. The report also records the reason, filesystem, checker exit code and elapsed milliseconds per image. Partitions 1, 2 and 3 correspond to TeslaCam, LightShow and Music.
- Only `clean` means a completed read-only check found no errors. A dirty flag or `errors` requires offline inspection. Skipped, timed out, unsupported, failed, busy and inconclusive checks leave health unknown. A manual **Quick Check** can be inconclusive while an image is in use.
- Raspberry Pi OS handles its own filesystems. Inspect `journalctl -b -u 'systemd-fsck*'` separately. An empty log gives no health verdict.

### Recover an image offline

The web app no longer repairs images or disconnects the vehicle for a check. The API rejects `mode=repair`. Power down, preserve the original card and work from an offline backup. On a Linux host with `dosfstools`, `exfatprogs` and `util-linux`, unmount the image and detach its loop device. As the image owner, run this from the reviewed checkout with a new destination on a filesystem such as ext4 that supports unnamed temporary files and hard links. Allow space for the full image.

```bash
python3 scripts/web/helpers/repair_copy.py /backup/usb_cam.img /recovery/usb_cam.img --confirm
```

The command requires exclusive access to the source and repairs a private copy. Use a separate host. Do not mount images or start external writers during a mode change. A clean check produces no copy. A checker can miss orphaned footage, so keep the backup even after a clean result. A corrected copy must pass a fresh read-only check before it appears at the destination. The command requests orphan recovery (`-f` on FAT and `-s` on exFAT). Repair can still discard files. Inspect the recovered footage before restoring anything. Keep the backup if verification fails.

## Upgrade or recover

See the [power recovery test matrix](docs/contributor/POWER_RECOVERY.md) for synthetic checks and a separate, opt-in spare-card procedure.

1. Stop recording, close the shares, and shut down with `sudo poweroff`. Make a verified offline backup of the whole card. Include the images, configuration, databases, and `ArchivedClips`.
2. [upgrade.sh](upgrade.sh) preserves matching settings from `config.yaml` and lists skipped keys by name. If you have an older `upgrade.sh`, back up `config.yaml` and update the script before running it. Older scripts can overwrite your settings. Back up other local edits before upgrading because the script can overwrite them.
3. On a spare card, [set up a fresh checkout](#set-up-a-spare-card) and record its revision. Reapply settings to its own `config.yaml`. Check recording, playback, archive progress, and network sharing before replacing the original card.
4. If the test fails, power down and return to the original card. If footage is missing, preserve the card offline. Run repairs only on a copy. [cleanup.sh](cleanup.sh) removes state and cannot restore an installation.

**USB cleanup normally skips the installed boot sequence.** TeslaUSB presents the camera image to the car first. The deferred cleanup task leaves exported images and read-only mounts alone. It never mounts or remounts an image to delete files. To run cleanup yourself, switch to Edit mode when parked and review **Preview Cleanup**.

Automatic cleanup requires the configured camera image to be mounted exclusively at `part1` with write access and the USB gadget removed. The task checks the mount and image again after scanning. If it cannot verify either, it keeps the clips and reports the reason in `boot_cleanup.log`. USB presentation continues.

**To set automatic cleanup rules**, open **Auto-Cleanup Settings** and select **Configure Auto-Cleanup**. For each folder, choose **Run cleanup on boot** and the age, size or count rules you want. Select **Save Settings**. Check **Preview Cleanup** before relying on a rule. Manual previews can include folders with boot cleanup off.

Older YAML overrides lack the separate age checkbox. Review and save those rules again to enable boot cleanup. A fresh migration preserves explicit switches from `cleanup_config.json` in `cleanup.usb_rules`. A disabled or missing folder override in `cleanup.policies`, a different retention period or an unfinished migration blocks automatic USB cleanup for the affected folders. The boot task skips age rules until the clock is synchronized. Size and count limits can still apply. USB migration ignores archive rows. For SD card retention, set an enabled **ArchivedClips** override in **Storage & Retention**. A disabled row uses the default period.

The archive accepts whole days such as `180`, `180.0` or `"180"`. Only an explicit YAML boolean `enabled: true` can shorten the default period. For older settings with a quoted switch such as `"true"`, the worker and settings page use the longer of the override and the default. Review the displayed period before saving. An invalid enabled period pauses age cleanup until corrected. Space limits still apply.

**If a settings update fails**, check free space and reread `config.yaml`. A directory sync error can leave the complete new file visible. Settings writers coordinate through `.config.yaml.lock`. Leave that file in place between updates. The previous validated settings are in `config.yaml.previous`. Protect this file like the live configuration. Compare both offline before restoring anything, especially cloud retention settings. Cleanup migration keeps the old JSON until Python and `yq` agree on the published policies. If `cleanup_config.json.migrated` already exists, migration keeps it and tries numbered backups through `.migrated.9`. If all names are occupied, the JSON stays in place and USB cleanup waits.

**If database recovery stops**, check free space and competing writers first. Cloud tracking leaves an unreadable database in place. Preserve the database and its adjacent `-wal` and `-shm` files together while offline. Retry after resolving storage errors. Older geodata upgrades need room for a verified snapshot and the migration itself.

**If the recording drive is missing**, check for `/run/teslausb-safe-mode` over SSH. A resolved boot resets the streak. The third consecutive unresolved startup within a rolling ten-minute window skips USB presentation and the web app. The Wi-Fi monitor remains eligible to start. Leave the Pi powered for just over ten minutes, inspect the logs, then reboot once when safe. The recovery flag stays in place until reboot.

The ten-minute window uses the Pi's wall clock. Without a real-time clock, a power cut can move the clock backward. TeslaUSB can then count failures that happened more than ten minutes apart and enter recovery earlier than expected. Check the dates in the boot logs before diagnosing a rapid restart loop. Retries during one boot count only once.

**If a USB refresh is deferred**, the saved change applies on the next reconnect. That may be the next boot. TeslaUSB does not disconnect USB automatically when the stability check finishes. This also applies to random chime selection at startup. A batch of Boombox uploads requests one refresh after saving the files in present mode.

**If a USB refresh fails or the dashboard cannot confirm boot stability**, the dashboard shows a warning. Check that Dashcam is recording before driving. A successful file change stays on disk. Check the service journal before repeating the change. A reconnect after the startup deadline can succeed even when the Pi can no longer confirm stability for that boot.

**If a mode switch fails because storage is full**, leave the USB connection in place. Over SSH, check `df -h /var/lib` and `df -i /var/lib` for free space and inodes. Preserve recordings and recovery files. Free space only from known disposable files outside the USB images. Retry the switch when the vehicle is parked and recording can safely pause.

**How to interpret the boot logs.** TeslaUSB needs systemd to start the timer before 45 seconds of uptime. The camera drive must stay connected and writable for 95 seconds. For a scored boot, the USB host must also verify a flushed recording before second 120. Both the stability check and its matching record must finish before 150 seconds for primary success. After ten minutes, a separate fallback can reset the streak without proving primary success. Neither check proves that the vehicle recorded a clip. See [USB startup and recovery](docs/ARCHITECTURE.md#usb-startup-and-recovery) for the timing and storage checks.

A damaged USB revocation record blocks primary credit. The 600-second fallback can still resolve the boot if the damaged record matches the file identified at startup. If TeslaUSB cannot confirm the damaged file is unchanged, it refuses fallback credit. A revocation for this boot or a matching or unreadable runtime poison flag also blocks the fallback. After counting the unresolved attempt, a later boot moves malformed evidence to `/var/lib/teslausb/boot_revoked.damaged.<boot-id>`. An unreadable record must survive a boot unchanged first. If the move fails, check the journal and storage health. Preserve the record for diagnosis.

The boot, timer and USB helpers use Python isolated mode (`-I`). Keep the installed checkout and its parent directories under trusted administration. Isolated mode excludes local imports but still executes the installed script as root.

**If a boot retry cannot cancel the old timer**, TeslaUSB requires a matching failure flag in `/run/teslausb/primary-poisoned` before it changes USB. With the flag, USB can still connect, but neither timer can resolve that boot. If the flag cannot be confirmed, the retry stops. Check the service journal and free space. Leave the flag in place until reboot.

Use the installed [web service](templates/gadget_web.service) for USB refreshes. It runs as root. A non-root web process refuses a refresh before it can cancel the stability timer or disconnect USB. If you already saved a file, the change stays on disk.

Upgrade the helper, both USB scripts and the [boot](templates/present_usb_on_boot.service) and [recovery](templates/teslausb-safe-mode.service) units together. Rerun setup to install the helper permissions for manual use of `present_usb.sh` and `edit_usb.sh`. An old boot unit still calls bare `stable`, which fails closed before 600 seconds.

For a missing gadget or stalled archive, inspect the USB controller, free space, and service logs on the Pi.

```bash
ls /sys/class/udc
df -h
sudo systemctl status gadget_web.service present_usb_on_boot.service
sudo journalctl -b -u teslausb-safe-mode.service -u gadget_web.service -u present_usb_on_boot.service
```

### Check the hardware watchdog

Run these read-only checks from the checkout before setup, after setup and after the next normal reboot. Never open a watchdog device to test it. Opening it can arm the reset timer.

```bash
sudo python3 -I scripts/hardware_watchdog.py
sudo systemctl show -p RuntimeWatchdogUSec -p RebootWatchdogUSec
sudo systemctl show watchdog.service -p UnitFileState -p ActiveState -p Result
sudo journalctl -b --grep='watchdog|wd_keepalive'
```

Avoid editing `/etc/watchdog.conf` or changing the watchdog owner during setup. Setup locks the configuration directory against other TeslaUSB migrations. It reserves /etc/.teslausb-watchdog-migration.tmp for interrupted replacements. It leaves editor backups and older temporary files alone.

Setup requires PID 1 to own `/dev/watchdog0` with an observed sysfs timeout of 60 seconds or less. It also checks that PID 1 reports a one-minute runtime watchdog. If this check fails, inspect system.conf and its drop-ins before retrying setup. Setup accepts a shorter hardware timeout, but it still requires the one-minute systemd setting. Setup preserves a shorter operator setting and reports failure. The requested setting alone cannot confirm the effective timeout or reliable watchdog operation. A daemon owner, no owner, or a timeout above 60 seconds fails setup. Setup can stage the systemd drop-in for an available watchdog with no holder, a recognized legacy daemon or an excessive PID 1 timeout. If setup reports that the drop-in is already staged, inspect `systemd-analyze cat-config systemd/system.conf` and `journalctl -b _PID=1 --grep=watchdog` before rebooting again. If `/sys/class/watchdog/watchdog0` is missing, setup cannot enable the device. Check the kernel and boot configuration before retrying. The 95-second USB delay cannot detect a stalled application while systemd keeps feeding the watchdog.

- **Fresh installation.** Setup relies on systemd for the hardware watchdog. To avoid a second device owner, setup leaves the `watchdog` package uninstalled if it is absent. It adds no `max-load-1` or `max-load-5` checks. A stalled application can remain stuck while systemd feeds the watchdog. Archive throttling still limits disk pressure.
- **Upgrade with systemd in control.** Setup leaves PID 1 in control. For a recognized legacy TeslaUSB configuration only, setup comments out the daemon device and the 60- or 90-second timeout. Setup stops for other device claims, including the old 15-second configuration with memory and repair actions. Review those settings manually before rebooting. Migration keeps the load limits and leaves the service enabled or disabled as it found it. For a recognized migration, setup starts an enabled service if it failed or stopped. It checks the service state and confirms PID 1 still owns the device. On failure inspect `journalctl -b -u watchdog.service` and rerun setup after correcting the cause. Check after reboot that the daemon actually runs the load checks and that only PID 1 holds the device. Look for failed starts, device contention and unexpected resets in the journal. Setup leaves custom monitoring alone and asks you to verify it. If `/etc/watchdog.conf` is missing, check whether the service uses another file. Setup leaves the service unchanged. If verification or a write failed, rerun the read-only checks before rebooting.
- **The daemon owns the device.** Setup leaves the running daemon alone and exits with status 1. For an enabled daemon with a recognized configuration, setup stages a temporary pre-start check in `watchdog.service.d/teslausb-handoff.conf` before requesting systemd ownership. On reboot the check removes the device claim only if PID 1 owns the hardware with the required timeout and the configuration is unchanged. The daemon can then start with its existing load limits. If the check fails, the daemon still attempts to start with its original configuration. Verify both ownership and load checks before relying on protection. Rerun setup to confirm the transfer and remove the temporary check and its Python helper. New checks record the helper digest so a later installer can recognize the staged version. If setup warns that it cannot remove them, compare both files with the version used to stage the transfer before rebooting. Setup preserves unexpected files and reports failure. Inspect the service journal and check conflicting local overrides if ownership does not change. If `wd_keepalive` holds the device, investigate the daemon failure first.
- **Ownership is unclear or the device is unavailable.** If the watchdog is active with no visible holder, the Pi may reset unexpectedly. Check PID 1 and `watchdog.service` immediately. Do not assume automatic recovery. If setup wrote the drop-in, reboot and confirm PID 1 holds the device. Never stop a working owner to free the device.

## Upstream comparison

The [earlier fork](https://github.com/unstatusthequo/TeslaUSB/commit/4effec670835bd76a32c1b6d58a1dc6c350dc4e9) lacks the archive queue. The [last recoverable upstream main](https://github.com/unstatusthequo/TeslaUSB/commit/2857ef00ca00064e63e17a3b3adc3f4b8a76bd0d) provides the installer, map UI, queue, and cloud sync. The original repository was inaccessible during review.

This fork implements its own queue and resume changes. It excludes [Michael Hacker's separate throughput changes](https://github.com/pabloromeu/TeslaUSB/commit/02ec02810206c86d63dc1b31598f8958c3b25b04) and the later units switch, Wi-Fi changes, and machine-specific backup scripts in [Pablo Romeu's fork](https://github.com/pabloromeu/TeslaUSB/commit/10d75addbcaea854a68b076da9945b67cf3c0f26).

## Third-party licensing

See [third-party notices](THIRD_PARTY_NOTICES.md) for the bundled libraries, fonts, icons, and other assets. The browser fetches lamejs separately.

No project-wide license has been verified for the inherited TeslaUSB code. Dependency licenses do not grant redistribution rights for TeslaUSB or its builds.
