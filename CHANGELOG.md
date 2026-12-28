# TeslaUSB changelog

## Unreleased

- [#121](https://github.com/unstatusthequo/TeslaUSB/issues/121) adds [Service Progress](docs/operator/STALLS.md) to System Health and troubleshooting downloads. Check for stalled web requests, archiving or indexing from the Pi without sudo even when Settings is unavailable. The monitor takes no recovery action.

- [#11](https://github.com/unstatusthequo/TeslaUSB/issues/11) adds an [upgrade preview and offline rollback](docs/operator/UPGRADE.md). Preview settings and free space without changing the installation. Run setup separately while parked.

- [#138](https://github.com/unstatusthequo/TeslaUSB/issues/138) makes archive cleanup wait briefly for a busy database instead of keeping every clip. Each cleanup pass waits at most 4 seconds in total, then keeps the remaining clips and logs a warning.

- [#117](https://github.com/unstatusthequo/TeslaUSB/issues/117) rewrites the [README](readme.md) around installation and the first verified recording, under the TeslaUSB Redux name. Maintenance, recovery and incident steps moved to the [operator docs](docs/operator/README.md).

- [#113](https://github.com/unstatusthequo/TeslaUSB/issues/113) adds [First recording check](readme.md#check-your-first-recording) in Settings. Check USB, the latest complete set of camera clips, playback, local copies and optional cloud verification without changing USB mode.

- [#134](https://github.com/unstatusthequo/TeslaUSB/issues/134) keeps owner settings, file permissions and ownership on Git and direct-download upgrades. If the settings merge fails, the script restores the original `config.yaml` and stops.

- [#109](https://github.com/unstatusthequo/TeslaUSB/issues/109) guides [interactive setup](readme.md#install) through private passwords, fallback Wi-Fi, Music and drive sizing. Reruns keep existing images. Confirm settings before sizing. Declining the sizes keeps the saved settings.

- [#108](https://github.com/unstatusthequo/TeslaUSB/issues/108) adds a [trusted Wi-Fi guide](docs/operator/HOTSPOT.md) before setup and upgrade downloads. Choose saved profiles by name, set hotspot limits and confirm replacements without losing spent usage.

- [#116](https://github.com/unstatusthequo/TeslaUSB/issues/116) adds a local troubleshooting report. Preview and save redacted recording, storage and backup diagnostics in Settings without SSH.

### Mode switching

- [#55](https://github.com/unstatusthequo/TeslaUSB/issues/55) runs each switch between Tesla USB and Network Sharing in its own service, so a dashboard crash or restart no longer stops it halfway. Settings shows the step, waits after a lost response or reload, and allows one switch at a time.
- A switch no longer kills programs that are using a drive, or force-detaches a busy drive. It reports their names and stops before it hands the drive to the car or mounts it for writing. Edit Mode also stops if the car is still connected or network sharing does not start.
- Settings checks the car connection, mounts and network sharing before it shows a mode. The failed step survives a retry. Switch logs moved from `present_usb_web.log` and `edit_usb_web.log` to `journalctl -u teslausb-mode@present` and `teslausb-mode@edit`. Run `setup_usb.sh` after upgrading. Not yet tested on a Pi.

### Incident preservation

- Run `sudo python3 scripts/web/incident.py setup` while parked to check prerequisites and create missing credentials without replacing existing ones. Setup lists remaining actions and requires a web token for the local button. CLI preservation works without one. [#112](https://github.com/unstatusthequo/TeslaUSB/issues/112)

- Preview and confirm the camera filename time zone offline in Advanced settings. New requests use it immediately. Incident requests warn when the clock repeats an hour. [#110](https://github.com/unstatusthequo/TeslaUSB/issues/110)

### Camera layout

- [#111](https://github.com/unstatusthequo/TeslaUSB/issues/111) lets you confirm your cameras once under Settings, without editing YAML. Recording Status and new incident requests both use that list. Until you confirm, older camera settings still apply to both, and disagreements are shown without dropping a camera. Earlier incident records do not change.

### Installation guide

- [#107](https://github.com/unstatusthequo/TeslaUSB/issues/107) pins the [spare-card guide](readme.md#install) to `4b822f9`. The earlier pin `73485c0` lacked the trusted network policy and incident tools that the guide describes. The guide now creates the trusted network list before setup downloads packages. It also shows how to confirm the installed revision and check the web service on port 80. Tested on a disposable Pi Zero 2 W spare card. Not yet tested in a vehicle... yet

### Hardware watchdog

- [#61](https://github.com/unstatusthequo/TeslaUSB/issues/61) requires systemd to own `/dev/watchdog0` and request one minute. Setup checks that the hardware reports a timeout of at most 60 seconds. A shorter kernel limit is acceptable. If ownership or the timeout cannot be verified, setup still attempts USB presentation and exits with status 1. If setup stages a new setting, reboot and [verify ownership](docs/operator/MAINTENANCE.md#check-the-hardware-watchdog) before rerunning setup.
- Upgrades preserve load limits and service enablement. Setup recognizes both 60-second templates and the 90-second template. It preserves custom monitoring and reports conflicting device claims. A temporary check before the first daemon start lets recognized upgrades keep load checks when systemd takes ownership. It checks ownership before migrating a configuration, starts an enabled monitor if needed and checks again. Setup and cleanup avoid automatic package removal so that existing monitoring stays installed.
- Fresh installations rely on systemd and add no load-triggered reboots. An application can stall while systemd continues feeding the hardware watchdog. Verification on both Bookworm and Trixie remains open.

### USB startup and recovery

- The third consecutive unresolved startup in a rolling ten-minute window enters recovery. On a Pi without a real-time clock, clock rollback can make failures appear closer together.
- Primary success requires systemd to start the timer before second 45, a writable camera drive for 95 seconds and a matching commit before second 150. Interrupted scheduling or a detected loss of write access invalidates the pending timer. If a primary check fails during publication, TeslaUSB tries to revoke the record even when it cannot remove the marker. The ten-minute fallback can resolve the streak separately.
- If a boot retry cannot cancel the old timer, it must confirm a failure flag for this boot before changing USB. The flag blocks both primary and fallback success. Shutdown detaches and flushes USB before attempting cancellation. A damaged revocation record blocks primary success. The fallback can tolerate an unchanged damaged record if the runtime flag check passes. See [USB startup and recovery](docs/ARCHITECTURE.md#usb-startup-and-recovery) for timing, interrupted writes and recovery checks.
- Rerun setup after upgrading to install the helper permissions for manual USB commands. A non-root web process refuses a refresh before it can cancel the timer or disconnect USB.
- While a startup check is pending, refreshes from second 25 can wait until the next reconnect. This includes random chime selection. Boombox uploads request one refresh per batch. The dashboard distinguishes saved files from failed or deferred USB refreshes. A failed refresh or unconfirmed boot stability triggers a warning to check that Dashcam is recording before driving.

### Private alerts

- [#24](https://github.com/unstatusthequo/TeslaUSB/issues/24) adds [private alerts](docs/operator/ALERTS.md) for Sentry, incident requests, camera gaps and archive failures. The drive and archive share initial Sentry history. A late mount still allows new archive detections. Alerts survive restarts and respect quiet hours and metered limits.

### Offline trip search

- [#23](https://github.com/unstatusthequo/TeslaUSB/issues/23) adds a [local trip timeline](docs/contributor/LOCAL_INTERFACES.md#search-a-trip-offline) for owners with location and media access. Filter by vehicle, date, rectangle and event. Review parking and gaps, play a matching camera or preview preservation of that clip across cameras.

### Metered hotspots

- [#19](https://github.com/unstatusthequo/TeslaUSB/issues/19) adds [ordered Wi-Fi profiles and metered upload limits](docs/operator/HOTSPOT.md). Configure a trusted unmetered profile before setup, upgrades or cloud transfers. Unknown connections default to restricted traffic. Settings requires a password and creates a separate profile for each new connection, even if the network name matches a trusted one. Recovery skips open profiles and backs off after failed authentication. Connect rejects duplicate profile names and verifies the selected UUID. Settings keeps the active profile if a switch fails. Interrupted package preparation restores previously running workers once the session service is ready.

### Last recorded position

- [#21](https://github.com/unstatusthequo/TeslaUSB/issues/21) adds an [optional clip position](docs/contributor/LOCAL_INTERFACES.md#read-the-last-recorded-position) for separately paired clients. The display shows when the clip recorded the position, when the owner observed it and how old it is. Owners can hide private zones, limit retention, pause sharing and purge the cached position.

### Offline incident preservation

- [#14](https://github.com/unstatusthequo/TeslaUSB/issues/14) adds a loopback-only **Preserve incident** button and an administrator CLI. Requests survive restarts, merge overlapping taps and report missing camera intervals. Each saved clip uses the signed vault. Check the [setup and timing limits](docs/operator/INCIDENTS.md#preserve-an-incident-offline) before use.

### Portable incident exports

- [#15](https://github.com/unstatusthequo/TeslaUSB/issues/15) adds signed ZIP exports of protected videos, a camera gap report, and an offline checker. Event metadata, location, and telemetry each require a separate flag. Original videos can still contain embedded data.

- [#16](https://github.com/unstatusthequo/TeslaUSB/issues/16) adds an optional [off-device retention command](docs/INCIDENT_RETENTION.md) for signed exports. Preview runs offline. A confirmed upload can create a paid S3 compliance lock. The command checks the exact version, retention and restored bytes before reporting it as immutable.

### Power loss recovery

- [#42](https://github.com/unstatusthequo/TeslaUSB/issues/42) keeps unreadable cloud tracking data in place, retries interrupted uploads without resetting their counts and includes committed WAL data in migration and clock repair backups. Geodata changes and their schema version commit together.

- Archive jobs record indexing work at completion and check missing copies against the original source identity. App deletions and retention retire the repair record first. Incomplete clips retain their retry counts across boots. Age pruning waits for verified time. Disk and load pauses tolerate clock changes.

- Settings, access-point changes and legacy cleanup migration share a dedicated writer lock so web startup cannot block USB presentation during settings updates. They validate and sync private files before publication and retain the prior settings in `config.yaml.previous`.

- USB migration leaves SD card archive overrides alone. Disabled archive overrides use the default retention period. The archive worker and settings page agree on whole-day values such as `180.0`. A quoted `"true"` can extend retention but cannot shorten it.

- USB cleanup skips stale JSON and waits for verified settings. Age rules also require a synchronized clock. To enable an older YAML override at boot, review and save the rules in **Auto-Cleanup Settings**.

- Boot cleanup verifies the writable camera mount and its backing image before scanning and again before deletion. The installed task normally skips cleanup because the car already has access. The legacy wrapper no longer mounts images for cleanup.

- A repeated boot check or stability update retries the state directory sync without rewriting the counter or changing this boot’s recovery decision.

### Local status service

- [#18](https://github.com/unstatusthequo/TeslaUSB/issues/18) adds an [in-process status service](docs/contributor/LOCAL_INTERFACES.md#read-status-from-a-local-client) for paired clients. It reports recording health, observation age, archive backlog and storage from a published snapshot. Polls never refresh the data. The service opens no listener.

### Storage forecast

- [#9](https://github.com/unstatusthequo/TeslaUSB/issues/9) adds [recording and local archive estimates](docs/operator/RECORDING_AND_STORAGE.md#check-storage-and-catch-up-time) and a redacted JSON download to Settings. The event player estimates temporary ZIP space. A separate offline command checks sequential read speed on a write-locked spare SD card.

### Storage warnings

- [#44](https://github.com/unstatusthequo/TeslaUSB/issues/44) adds optional [manufacturer health reports](docs/operator/RECORDING_AND_STORAGE.md#enable-manufacturer-health-reports) for pinned Swissbit S-56u cards and native PCIe NVMe drives to the local storage snapshot. Both readers default to off.

- [#41](https://github.com/unstatusthequo/TeslaUSB/issues/41) adds a read-only [Storage Health dashboard](docs/operator/RECORDING_AND_STORAGE.md#check-storage-health) to Settings. It ranks risks, shows observation ages and the latest verified backup, and suggests safe next steps.

- [#40](https://github.com/unstatusthequo/TeslaUSB/issues/40) adds [passive storage checks](docs/operator/RECORDING_AND_STORAGE.md#what-the-storage-monitor-observes). The web service keeps local warnings for disk errors, read-only mounts, repeated repairs and slow writes. It tracks space and power separately.

### Recording status

- [#8](https://github.com/unstatusthequo/TeslaUSB/issues/8) adds [Recording Status](docs/operator/RECORDING_AND_STORAGE.md#check-the-cameras) to Settings. It shows the last closed clip for each expected camera, the age of the observation and recent gaps. It reads the existing recording view without changing USB mode, mounts or the watchdog.

### Cloud backups

- [#72](https://github.com/unstatusthequo/TeslaUSB/issues/72) keeps unverified local clips during credential failures and interrupted disconnects. Age and space cleanup follow the selected provider in automatic mode. The [Cloud page](docs/CLOUD_ARCHIVE.md#protect-local-clips) shows the effective setting and lets you finish disconnecting.
- [#68](https://github.com/unstatusthequo/TeslaUSB/issues/68) decrypts unchanged credentials once per protected age or space cleanup pass. Each clip still needs a matching backup at the current destination. Older credentials without a destination ID require reconnection and verification before protected cleanup can remove clips.
- [#7](https://github.com/unstatusthequo/TeslaUSB/issues/7) checks remote files before it marks an event backed up. **Cloud > Sync Queue** shows missing and mismatched files and the verification level. Retries send only files that need repair. The first sync after upgrade rechecks older records against available local footage. Explicitly enabling **Keep clips until backed up to cloud** protects unverified clips even while disconnected.

### Filesystem checks

- [#38](https://github.com/unstatusthequo/TeslaUSB/issues/38) makes `disk_images.boot_fsck_enabled` control bounded read-only validation before USB connects. Existing `false` settings remain disabled. Settings reports unresolved checks. The [offline recovery command](docs/operator/MAINTENANCE.md#recover-an-image-offline) replaces in-place repair and needs space for a full copy.

### Local archive

- [#71](https://github.com/unstatusthequo/TeslaUSB/issues/71) prevents archive retries from overwriting recordings. The worker reuses an exact match and reports different or missing source evidence in [Archive conflicts](docs/operator/ARCHIVE.md#review-local-archive-conflicts), even for a single job. It requests indexing only after the copy and queue updates are durable.
- [#13](https://github.com/unstatusthequo/TeslaUSB/issues/13) signs new incident selections and links protection, export and release receipts. [Initialize a key](docs/operator/INCIDENTS.md#lock-originals-in-the-incident-vault) before the first preview. Save the public key and incident checkpoints separately for [offline verification](docs/operator/INCIDENTS.md#verify-a-signed-incident-offline). Existing selections remain unsigned.
- [#12](https://github.com/unstatusthequo/TeslaUSB/issues/12) adds an [offline incident vault](docs/operator/INCIDENTS.md#lock-originals-in-the-incident-vault). Administrators can preview, protect and recheck original clips, retry interrupted copies and explicitly release a selection. Cleanup skips the vault and saved conflict copies.
- [#10](https://github.com/unstatusthequo/TeslaUSB/issues/10) adds [automatic SD preservation for opaque clips](docs/operator/ARCHIVE.md#recover-an-opaque-sd-snapshot). TeslaUSB verifies the copy byte for byte and stores it under `.opaque/` in the archive. Incomplete MP4s still have to pass the existing recording checks. Private snapshots require manual cleanup.
- [#70](https://github.com/unstatusthequo/TeslaUSB/issues/70) keeps disputed archive files through cleanup until the worker resolves the [archive conflict](docs/operator/ARCHIVE.md#review-local-archive-conflicts). Cleanup skips files that change during a pass or whose conflict status it cannot verify.
- [#59](https://github.com/unstatusthequo/TeslaUSB/issues/59) adds a local archive conflict count to System Health. Owners can [review the evidence](docs/operator/ARCHIVE.md#review-local-archive-conflicts), recheck jobs or preserve each available version without replacing footage. Set up the owner key and a protected connection before review.
- [#51](https://github.com/unstatusthequo/TeslaUSB/issues/51) prevents duplicate archive jobs for clips added in Edit Mode. The worker can use the recording mount after a mode switch and preserves a suspended copy before starting over on the other mount.
- [#56](https://github.com/unstatusthequo/TeslaUSB/issues/56) reconciles older duplicate jobs as the archive worker drains the queue. Both queue readers reuse a verified archive. Pairs with conflicting evidence stay visible in the [archive recovery log](docs/operator/MAINTENANCE.md#check-the-previous-session).

### Interrupted sessions

- [#60](https://github.com/unstatusthequo/TeslaUSB/issues/60) reads the [previous session](docs/operator/MAINTENANCE.md#check-the-previous-session) without launching another Python process and reports lookup timing and fallback reasons. The dashboard starts after the boot presentation attempt. It retries incomplete file watches and avoids starting a second watcher or repeatedly waiting on one that is still stopping. Install the updated web unit with the scripts.

- [#39](https://github.com/unstatusthequo/TeslaUSB/issues/39) adds **Previous Session** to System Health. TeslaUSB records shutdown separately from startup stability. Install the updated service units with the scripts. USB presentation and the web app require a durable session record.
- The local archive worker recovers unfinished claims on restart regardless of their age. It keeps incomplete copies in `.staging/recovered/` and waits for unavailable drives. The old stale-claim age setting no longer applies. See [Check the previous session](docs/operator/MAINTENANCE.md#check-the-previous-session).

### Map playback

- [#10](https://github.com/unstatusthequo/TeslaUSB/issues/10) explains playback failures by camera and adds [Download original](docs/operator/ARCHIVE.md#preserve-a-clip-that-will-not-play). An unreadable header no longer labels a file as encrypted. The player checks the selected file on demand. Manual cloud archives now include MOV, AVI, and MKV clips alongside MP4 and TS files.

### Map event counts

[#35](https://github.com/unstatusthequo/TeslaUSB/issues/35) fixes inflated clip counts for Saved and Sentry events. The map counts a timestamp only when at least one camera has a supported video file. It ignores timestamped sidecars, directories, and unknown camera names. The grid video stays separate.

### Event downloads

- [#6](https://github.com/unstatusthequo/TeslaUSB/issues/6) fixes incomplete SavedClips and SentryClips downloads. **Download ZIP** now includes every supported video in the event folder. The old export kept one file per camera and omitted 12 of 18 files in a three-minute, six-camera test.
- [#34](https://github.com/unstatusthequo/TeslaUSB/issues/34) removes partial ZIPs after a write failure. If the card fills up, the download returns HTTP 507 with instructions to free space and retry.

### Archive baseline

The following changes are on [main](https://github.com/unstatusthequo/TeslaUSB/tree/main). The [milestones](https://github.com/unstatusthequo/TeslaUSB/milestones) track planned work.

| Review order | Change | What to expect |
| --- | --- | --- |
| [#3](https://github.com/unstatusthequo/TeslaUSB/pull/3) | Adopt the [last recoverable upstream main](https://github.com/unstatusthequo/TeslaUSB/commit/2857ef00ca00064e63e17a3b3adc3f4b8a76bd0d) | Adds interactive image sizing, `config.yaml`, the port 80 web app, a local archive, and optional cloud sync to the [earlier fork](docs/operator/LEGACY_SETUP.md). |
| [#2](https://github.com/unstatusthequo/TeslaUSB/pull/2) | [Fix the queue stall](https://github.com/unstatusthequo/TeslaUSB/commit/825d2106c64ae0c96a2d95d96a62f0b18bb3312c) | A clip that exceeds the copy budget yields to eligible clips. Both queue readers release the claim without charging an archive failure. |
| [#4](https://github.com/unstatusthequo/TeslaUSB/pull/4) | [Resume large copies](https://github.com/unstatusthequo/TeslaUSB/commit/73485c0cfab1c5a871e1aa9b1c03ddb88a09bc1a) | One staged copy can make progress across turns. A changed source or partial invalidates the checkpoint. A failed disk flush preserves the previous archive. |

[PR #1](https://github.com/unstatusthequo/TeslaUSB/pull/1) covers a swap-file collision on the earlier installer. The current installer moves a legacy `/var/swap` file before package installation. Cleanup after an interrupted install still needs a separate check.

### Verification

[#43](https://github.com/unstatusthequo/TeslaUSB/issues/43) adds [power interruption tests and a spare-card procedure](docs/contributor/POWER_RECOVERY.md). The tests cover startup timing, delayed session lookup, interrupted repair, config replacement and archive recovery on full media.

The [event download tests](tests/test_video_download_event.py) check filenames and bytes, missing angles, the grid video, flat sessions, and a retry after a failed write. On Linux ARM64, synthetic three-minute events returned all 18 videos in both SavedClips and SentryClips. A separate HTTP test filled a 1 MiB temporary volume, verified the original survived, and confirmed the next smaller download succeeded.

On 2026-12-16, the Linux ARM64 test suite passed at all three code revisions. The baseline passed 2,088 tests, the queue fix passed 2,093, and resumable copying passed 2,102.

A separate copy test held simulated disk usage at 95%. Before resume, only the 8 KiB clip finished. With resume, both queue readers copied that clip first, then the 121 MiB and 245 MiB clips. All SHA-256 hashes matched. The test used synthetic media and a simulated clock. See the [worker tests](tests/test_archive_worker.py) for regression cases.

To rerun the archive regressions in a Linux test environment with the project dependencies installed, run this command from the repository root.

```bash
python -m pytest -q tests/test_archive_worker.py tests/test_pipeline_queue_dualwrite.py
```

### Boot recovery

[#37](https://github.com/unstatusthequo/TeslaUSB/issues/37) keeps USB available across short sessions that reach the 95-second stability mark after presentation. Restarting a service within one Linux boot no longer adds an attempt. Three unresolved starts in ten minutes still trigger recovery. The [boot tests](tests/test_safe_mode.py) cover both paths, clock changes and recovery on the next boot.

### Before a release

- Verify the rights to distribute the inherited code and assets. See the [third-party notices](THIRD_PARTY_NOTICES.md).
- Check setup, swap cleanup, and recovery on a spare card.
- Test simultaneous recording and archiving under storage pressure on a Pi. Check for watchdog resets, lost clips, and playback failures in the vehicle.
