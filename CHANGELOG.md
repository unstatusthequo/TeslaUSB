# TeslaUSB changelog

## Unreleased

### Hardware watchdog

- Setup starts a stopped or failed load monitor after a recognized migration if the service is enabled, then rechecks PID 1 ownership. For excessive PID 1 timeouts it stages a one-minute request once and reports conflicting settings on reruns.
- Fresh installations no longer install the `watchdog` daemon or configure load-triggered reboots. Setup reports when it adds no load checks on a system with no enabled daemon and no default configuration. Upgrades preserve existing load limits and service enablement.
- USB rebinds wait while the stability timer is running or its callback is still active. Disconnections limit timer cancellation time and leave the reset to the next activation. Boot retries reuse a confirmed flag for the current boot.
- Boot retries check stability before stopping competing gadget services or unloading the legacy module. They count Python startup against the timer deadline and skip activation after a confirmed failure. Activation reserves time to revoke credit and stop a stalled timer. A failed state update outside boot retries leaves the pending timer alone.
- Boombox uploads request one USB refresh per batch. A failed USB refresh after a successful wrap, plate, chime or Boombox change now shows a warning. Deferred refreshes and unconfirmed boot stability appear as informational notices. Upload responses report USB warnings separately from file success.
- Setup warns when an active watchdog has no visible holder.
- Non-root web processes refuse USB refreshes before cancelling the stability timer or disconnecting USB. The boot check removes interrupted marker writes from earlier boots without disturbing concurrent writers.

- Startup and shutdown now use a separate lock for boot records. Shutdown detaches and flushes USB before cancelling the timer. Recovery counts consecutive unresolved boots in a rolling ten-minute window and rejects late or poisoned commits.
- Setup checks the runtime watchdog setting and stops on uncertain service status. It keeps the working daemon enabled until PID 1 takes over and cleans up only its own configuration migration file. Rerun setup after upgrading to install the isolated Python helper permissions. Setup reports success only after watchdog verification. A failed USB continuity check invalidates the pending timer. Retrying a successful commit preserves its marker even on a full disk. The fallback removes its recovery marker on a failed sync. Boot retries can confirm a saved poison flag after a helper timeout. Mode changes and web refreshes now allow ten seconds for cancellation. Boot retries and shutdown keep their five-second timeouts. Activation now checks the cutoff after reading the camera, and the timer rechecks eligibility before publishing a marker. Setup preserves custom monitoring and verifies the hardware owner before migrating a legacy configuration. A damaged revocation record blocks primary credit. The ten-minute fallback tolerates an unchanged damaged record from startup if the runtime poison check passes. A later boot can quarantine the record after counting the unresolved attempt. An unreadable record must remain unchanged across a boot before quarantine.

- [#61](https://github.com/unstatusthequo/TeslaUSB/issues/61) requires PID 1 to own `/dev/watchdog0` with an observed timeout of 60 seconds or less. When no holder is verified, or the legacy daemon owns the device, setup writes `RuntimeWatchdogSec=60s`. A kernel clamp near 15 seconds is accepted. A daemon owner, no owner, or a timeout above 60 seconds fails setup. Migration keeps the configured load limits and service enablement. Verify load monitoring after reboot. Setup recognizes both historical 60-second templates and the 90-second template. A missing default configuration leaves the service unchanged. Cleanup preserves watchdog settings. [Verify ownership after reboot](readme.md#check-the-hardware-watchdog).
- Primary USB stability records an activation generation and requires 95 continuous seconds with a writable camera LUN and a non-empty backing file. `stable` must finish strictly before 150 seconds of boot clock. `commit` writes `boot_commit` only after that success. The next boot resolves only a matching marker with `0 <= observed_boot_s < 150`. A missing marker leaves recovery in place. After 600 seconds a fallback marker may resolve the streak. It never counts as primary success. A boot retry that cannot deactivate writes `/run/teslausb/primary-poisoned` and still presents USB. Primary mark and commit refuse that boot until reboot. Only an already-bound boot retry can retain a pending timer. TeslaUSB waits for systemd to start the primary timer before 45 seconds. An interrupted scheduling request cannot credit its reserved generation. While a generation is pending, a rebind that starts at or after 25 seconds (45 minus the 20-second rebind budget) is deferred, and the page says the change applies on the next reconnect. If the USB refresh fails, check that Dashcam is recording. Boot-time random chime selection usually runs after that window, so a present-mode rebind is deferred until the next reconnect. Hardware confirmation on a fresh Trixie or Bookworm image is still required.

### Private alerts

- [#24](https://github.com/unstatusthequo/TeslaUSB/issues/24) adds [private alerts](docs/operator/ALERTS.md) for Sentry, incident requests, camera gaps and archive failures. The drive and archive share initial Sentry history. A late mount still allows new archive detections. Alerts survive restarts and respect quiet hours and metered limits.

### Offline trip search

- [#23](https://github.com/unstatusthequo/TeslaUSB/issues/23) adds a [local trip timeline](readme.md#search-a-trip-offline) for owners with location and media access. Filter by vehicle, date, rectangle and event. Review parking and gaps, play a matching camera or preview preservation of that clip across cameras.

### Metered hotspots

- [#19](https://github.com/unstatusthequo/TeslaUSB/issues/19) adds [ordered Wi-Fi profiles and metered upload limits](docs/operator/HOTSPOT.md). Configure a trusted unmetered profile before setup, upgrades or cloud transfers. Unknown connections default to restricted traffic. Settings requires a password and creates a separate profile for each new connection, even if the network name matches a trusted one. Recovery skips open profiles and backs off after failed authentication. Connect rejects duplicate profile names and verifies the selected UUID. Settings keeps the active profile if a switch fails. Interrupted package preparation restores previously running workers once the session service is ready.

### Last recorded position

- [#21](https://github.com/unstatusthequo/TeslaUSB/issues/21) adds an [optional clip position](readme.md#read-the-last-recorded-position) for separately paired clients. The display shows when the clip recorded the position, when the owner observed it and how old it is. Owners can hide private zones, limit retention, pause sharing and purge the cached position.

### Offline incident preservation

- [#14](https://github.com/unstatusthequo/TeslaUSB/issues/14) adds a loopback-only **Preserve incident** button and an administrator CLI. Requests survive restarts, merge overlapping taps and report missing camera intervals. Each saved clip uses the signed vault. Check the [setup and timing limits](readme.md#preserve-an-incident-offline) before use.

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

- [#18](https://github.com/unstatusthequo/TeslaUSB/issues/18) adds an [in-process status service](readme.md#read-status-from-a-local-client) for paired clients. It reports recording health, observation age, archive backlog and storage from a published snapshot. Polls never refresh the data. The service opens no listener.

### Storage forecast

- [#9](https://github.com/unstatusthequo/TeslaUSB/issues/9) adds [recording and local archive estimates](readme.md#check-storage-and-catch-up-time) and a redacted JSON download to Settings. The event player estimates temporary ZIP space. A separate offline command checks sequential read speed on a write-locked spare SD card.

### Storage warnings

- [#44](https://github.com/unstatusthequo/TeslaUSB/issues/44) adds optional [manufacturer health reports](readme.md#enable-manufacturer-health-reports) for pinned Swissbit S-56u cards and native PCIe NVMe drives to the local storage snapshot. Both readers default to off.

- [#41](https://github.com/unstatusthequo/TeslaUSB/issues/41) adds a read-only [Storage Health dashboard](readme.md#check-storage-health) to Settings. It ranks risks, shows observation ages and the latest verified backup, and suggests safe next steps.

- [#40](https://github.com/unstatusthequo/TeslaUSB/issues/40) adds [passive storage checks](readme.md#what-the-storage-monitor-observes). The web service keeps local warnings for disk errors, read-only mounts, repeated repairs and slow writes. It tracks space and power separately.

### Recording status

- [#8](https://github.com/unstatusthequo/TeslaUSB/issues/8) adds [Recording Status](readme.md#check-the-cameras) to Settings. It shows the last closed clip for each expected camera, the age of the observation and recent gaps. It reads the existing recording view without changing USB mode, mounts or the watchdog.

### Cloud backups

- [#72](https://github.com/unstatusthequo/TeslaUSB/issues/72) keeps unverified local clips during credential failures and interrupted disconnects. Age and space cleanup follow the selected provider in automatic mode. The [Cloud page](docs/CLOUD_ARCHIVE.md#protect-local-clips) shows the effective setting and lets you finish disconnecting.
- [#68](https://github.com/unstatusthequo/TeslaUSB/issues/68) decrypts unchanged credentials once per protected age or space cleanup pass. Each clip still needs a matching backup at the current destination. Older credentials without a destination ID require reconnection and verification before protected cleanup can remove clips.
- [#7](https://github.com/unstatusthequo/TeslaUSB/issues/7) checks remote files before it marks an event backed up. **Cloud > Sync Queue** shows missing and mismatched files and the verification level. Retries send only files that need repair. The first sync after upgrade rechecks older records against available local footage. Explicitly enabling **Keep clips until backed up to cloud** protects unverified clips even while disconnected.

### Filesystem checks

- [#38](https://github.com/unstatusthequo/TeslaUSB/issues/38) makes `disk_images.boot_fsck_enabled` control bounded read-only validation before USB connects. Existing `false` settings remain disabled. Settings reports unresolved checks. The [offline recovery command](readme.md#recover-an-image-offline) replaces in-place repair and needs space for a full copy.

### Local archive

- [#71](https://github.com/unstatusthequo/TeslaUSB/issues/71) prevents archive retries from overwriting recordings. The worker reuses an exact match and reports different or missing source evidence in [Archive conflicts](readme.md#review-local-archive-conflicts), even for a single job. It requests indexing only after the copy and queue updates are durable.
- [#13](https://github.com/unstatusthequo/TeslaUSB/issues/13) signs new incident selections and links protection, export and release receipts. [Initialize a key](readme.md#lock-originals-in-the-incident-vault) before the first preview. Save the public key and incident checkpoints separately for [offline verification](readme.md#verify-a-signed-incident-offline). Existing selections remain unsigned.
- [#12](https://github.com/unstatusthequo/TeslaUSB/issues/12) adds an [offline incident vault](readme.md#lock-originals-in-the-incident-vault). Administrators can preview, protect and recheck original clips, retry interrupted copies and explicitly release a selection. Cleanup skips the vault and saved conflict copies.
- [#10](https://github.com/unstatusthequo/TeslaUSB/issues/10) adds [automatic SD preservation for opaque clips](readme.md#recover-an-opaque-sd-snapshot). TeslaUSB verifies the copy byte for byte and stores it under `.opaque/` in the archive. Incomplete MP4s still have to pass the existing recording checks. Private snapshots require manual cleanup.
- [#70](https://github.com/unstatusthequo/TeslaUSB/issues/70) keeps disputed archive files through cleanup until the worker resolves the [archive conflict](readme.md#review-local-archive-conflicts). Cleanup skips files that change during a pass or whose conflict status it cannot verify.
- [#59](https://github.com/unstatusthequo/TeslaUSB/issues/59) adds a local archive conflict count to System Health. Owners can [review the evidence](readme.md#review-local-archive-conflicts), recheck jobs or preserve each available version without replacing footage. Set up the owner key and a protected connection before review.
- [#51](https://github.com/unstatusthequo/TeslaUSB/issues/51) prevents duplicate archive jobs for clips added in Edit Mode. The worker can use the recording mount after a mode switch and preserves a suspended copy before starting over on the other mount.
- [#56](https://github.com/unstatusthequo/TeslaUSB/issues/56) reconciles older duplicate jobs as the archive worker drains the queue. Both queue readers reuse a verified archive. Pairs with conflicting evidence stay visible in the [archive recovery log](readme.md#check-the-previous-session).

### Interrupted sessions

- [#60](https://github.com/unstatusthequo/TeslaUSB/issues/60) reads the [previous session](readme.md#check-the-previous-session) without launching another Python process and reports lookup timing and fallback reasons. The dashboard starts after the boot presentation attempt. It retries incomplete file watches and avoids starting a second watcher or repeatedly waiting on one that is still stopping. Install the updated web unit with the scripts.

- [#39](https://github.com/unstatusthequo/TeslaUSB/issues/39) adds **Previous Session** to System Health. TeslaUSB records shutdown separately from startup stability. Install the updated service units with the scripts. USB presentation and the web app require a durable session record.
- The local archive worker recovers unfinished claims on restart regardless of their age. It keeps incomplete copies in `.staging/recovered/` and waits for unavailable drives. The old stale-claim age setting no longer applies. See [Check the previous session](readme.md#check-the-previous-session).

### Map playback

- [#10](https://github.com/unstatusthequo/TeslaUSB/issues/10) explains playback failures by camera and adds [Download original](readme.md#preserve-a-clip-that-will-not-play). An unreadable header no longer labels a file as encrypted. The player checks the selected file on demand. Manual cloud archives now include MOV, AVI, and MKV clips alongside MP4 and TS files.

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
