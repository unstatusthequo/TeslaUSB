# TeslaUSB Redux changelog

TeslaUSB Redux has no published release. Every change below is on `main` and listed under Unreleased. Test results, test commands and review history are in [Change evidence](docs/contributor/CHANGE_EVIDENCE.md).

<!-- Entry format: one bullet per change, in the group that says what owners can do or what was fixed. Start with the issue link. Say what changed for the owner in one to three sentences. Add required steps to "Before and after you upgrade" and risks to the warnings. Put tests, benchmarks and review history in docs/contributor/CHANGE_EVIDENCE.md. -->

## Unreleased

### Before and after you upgrade

No revision has a vehicle test. Upgrade only while parked.

1. Make a verified backup of the whole card.
2. Check the release with `grep VERSION_CODENAME /etc/os-release`. If it says `bookworm`, stop. Setup now refuses Bookworm. Install Trixie on a new card and [move your settings](docs/operator/MAINTENANCE.md#replace-the-card) with `carry_settings.py`. [#154](https://github.com/unstatusthequo/TeslaUSB/issues/154)
3. Back up `config.yaml` and [update `upgrade.sh`](readme.md#upgrade) before you run it. An `upgrade.sh` from before [#134](https://github.com/unstatusthequo/TeslaUSB/issues/134) can overwrite your settings.
4. Configure a [trusted unmetered Wi-Fi profile](docs/operator/HOTSPOT.md) before setup, upgrades or cloud transfers. [#19](https://github.com/unstatusthequo/TeslaUSB/issues/19)
5. On that network, run `bash upgrade.sh --preflight` and [review the plan](docs/operator/UPGRADE.md#review-the-plan). Preflight leaves the installation unchanged. A `block` stops the upgrade. [#11](https://github.com/unstatusthequo/TeslaUSB/issues/11)
6. Run `bash upgrade.sh`. The upgrade keeps a rollback point and never switches USB mode.
7. Run `sudo ./setup_usb.sh` while parked. Setup interrupts recording. It installs the mode switch service from [#55](https://github.com/unstatusthequo/TeslaUSB/issues/55), the updated service units from [#39](https://github.com/unstatusthequo/TeslaUSB/issues/39) and [#60](https://github.com/unstatusthequo/TeslaUSB/issues/60), the helper permissions for manual USB commands and the watchdog check from [#61](https://github.com/unstatusthequo/TeslaUSB/issues/61).
8. If setup stages a new watchdog setting, reboot. Then [verify ownership](docs/operator/MAINTENANCE.md#check-the-hardware-watchdog) before you rerun setup.
9. Before you drive, run the [first recording check](readme.md#check-your-first-recording) and confirm your cameras under **Settings > Recording Status**.

### If an upgrade fails

- If file replacement fails, `upgrade.sh` tries to restore the code and settings.
- After a power cut or an incomplete recovery, run `bash upgrade.sh --rollback` before another upgrade. Rollback works offline. It overwrites settings and code edits made after the upgrade. Check the reported revision and restart before you resume recording. See [Recover the previous version](docs/operator/UPGRADE.md#recover-the-previous-version).
- Rollback leaves images, recordings, databases and USB state in place. It cannot undo setup, operating system changes or media damage.
- To move to a new card, follow [Replace the card](docs/operator/MAINTENANCE.md#replace-the-card). It carries portable settings only. Cloud, Wi-Fi and incident keys are set up again, and footage stays on the old card. Keep the old card and your whole-card backup until the first recording check passes. [#45](https://github.com/unstatusthequo/TeslaUSB/issues/45)

### Recording warnings

- Setup and **Network Sharing** disconnect the drives from the car. A mode switch no longer kills programs that use a drive. It names them and stops. [#55](https://github.com/unstatusthequo/TeslaUSB/issues/55)
- Mode switch logs moved from `present_usb_web.log` and `edit_usb_web.log` to `journalctl -u teslausb-mode@present` and `teslausb-mode@edit`.
- While a startup check is pending, USB refreshes can wait until the next reconnect. Random chime selection waits too. If a refresh fails or boot stability is unconfirmed, the dashboard warns you to check that Dashcam is recording before you drive.
- The hardware watchdog cannot detect a stalled application, because systemd keeps feeding it. Fresh installations add no load-triggered reboots. [Service Progress](docs/operator/STALLS.md) shows a stall but takes no recovery action. [#61](https://github.com/unstatusthequo/TeslaUSB/issues/61), [#121](https://github.com/unstatusthequo/TeslaUSB/issues/121)

### Credential warnings

- Keep the settings export private. It reveals the exporting hostname, configuration path, cloud provider and folder names. Delete the copy on the Pi after verification.
- [Enroll a dashboard administrator passphrase](docs/operator/ADMIN.md) from the boot partition. You can replace a forgotten passphrase during a lockout. The dashboard warns before sign-in over plain HTTP from another device. [#145](https://github.com/unstatusthequo/TeslaUSB/issues/145)
- In **Settings > Administrator**, [check the SSH account or reset its OS password](docs/operator/SSH_ACCOUNT.md). The form checks that passwords match before sending them. Use a trusted connection, because plain HTTP exposes both passwords. [#53](https://github.com/unstatusthequo/TeslaUSB/issues/53)
- The rollback point is a private directory next to the installation. It holds your original settings, including credentials. Keep it private. [#11](https://github.com/unstatusthequo/TeslaUSB/issues/11)
- Older cloud credentials without a destination ID need reconnection and verification before protected cleanup can remove clips. [#68](https://github.com/unstatusthequo/TeslaUSB/issues/68)
- [Initialize a signing key](docs/operator/INCIDENTS.md#lock-originals-in-the-incident-vault) before the first incident preview. Save the public key and incident checkpoints separately. Existing selections stay unsigned. [#13](https://github.com/unstatusthequo/TeslaUSB/issues/13)
- **Settings > Network** now stores the Samba password exactly as typed, including quotes, symbols and surrounding spaces, and applies it to the installed user instead of `pi`. A password with a line break or other control character, or longer than 128 characters, is refused. [#144](https://github.com/unstatusthequo/TeslaUSB/issues/144)

### Storage and retention warnings

- Older YAML cleanup overrides do not apply at boot until you review and save the rules in **Auto-Cleanup Settings**. Age rules wait for a synchronized clock. [#42](https://github.com/unstatusthequo/TeslaUSB/issues/42)
- Disabled archive overrides now use the default retention period. A quoted `"true"` can extend retention but cannot shorten it.
- `disk_images.boot_fsck_enabled` now controls a bounded, read-only check before USB connects. Existing `false` settings stay disabled. Settings reports unresolved checks. In-place repair is gone. The [offline recovery command](docs/operator/MAINTENANCE.md#recover-an-image-offline) needs space for a full copy. [#38](https://github.com/unstatusthequo/TeslaUSB/issues/38)
- The first cloud sync after upgrading rechecks older backup records against local footage. [#7](https://github.com/unstatusthequo/TeslaUSB/issues/7)
- Private opaque SD snapshots stay until you remove them. [#10](https://github.com/unstatusthequo/TeslaUSB/issues/10)
- A confirmed [off-device retention upload](docs/INCIDENT_RETENTION.md) can create a paid S3 compliance lock. [#16](https://github.com/unstatusthequo/TeslaUSB/issues/16)
- Boot cleanup normally skips USB clips because the car already has access. The legacy wrapper no longer mounts images for cleanup. [#42](https://github.com/unstatusthequo/TeslaUSB/issues/42)
- In automatic mode, age and space cleanup follow the selected cloud provider. [#72](https://github.com/unstatusthequo/TeslaUSB/issues/72)
- The old stale-claim age setting for archive jobs no longer applies. [#39](https://github.com/unstatusthequo/TeslaUSB/issues/39)

### Hardware test status

- Guided setup and the first recording check have passed synthetic tests only.
- The last spare-card test used `4b822f9` on a Pi Zero 2 W. That revision predates guided setup. [#107](https://github.com/unstatusthequo/TeslaUSB/issues/107)
- Mode switching has not run on a Pi. [#55](https://github.com/unstatusthequo/TeslaUSB/issues/55)
- Watchdog checks still need verification on Trixie. [#61](https://github.com/unstatusthequo/TeslaUSB/issues/61)

See [hardware test status](docs/contributor/CHANGE_EVIDENCE.md#hardware-test-status) for the recorded notes.

### Install and upgrade

- [#154](https://github.com/unstatusthequo/TeslaUSB/issues/154) Setup supports only Raspberry Pi OS Trixie (Debian 13) and refuses Bookworm. To upgrade a Bookworm card, install Trixie on a new card and move your settings with `carry_settings.py`.
- [#45](https://github.com/unstatusthequo/TeslaUSB/issues/45) Use `carry_settings.py --export FILE --config PATH` from a current Git checkout to read a mounted backup and `--restore` after setup on the new card. Check both cards and each changed value before typing `yes`.
- [#109](https://github.com/unstatusthequo/TeslaUSB/issues/109) guides [interactive setup](readme.md#install) through private passwords, fallback Wi-Fi, Music and drive sizing. Confirm settings before sizing. Reruns keep existing images. Declining the sizes keeps the saved settings.
- [#108](https://github.com/unstatusthequo/TeslaUSB/issues/108) adds a [trusted Wi-Fi guide](docs/operator/HOTSPOT.md) for setup and upgrade downloads. Choose saved profiles by name, set hotspot limits and confirm replacements without losing spent usage.
- [#19](https://github.com/unstatusthequo/TeslaUSB/issues/19) adds [ordered Wi-Fi profiles and metered upload limits](docs/operator/HOTSPOT.md). Unknown connections get restricted traffic. Each new connection gets its own profile, even when its network name matches a trusted one. Settings keeps the active profile if a switch fails.
- [#107](https://github.com/unstatusthequo/TeslaUSB/issues/107) pins the [spare-card guide](readme.md#install) to `4b822f9`. The earlier pin `73485c0` lacked the trusted network policy and incident tools. The guide creates the trusted network list before setup downloads packages. It shows how to confirm the installed revision and check the web service on port 80.
- [#134](https://github.com/unstatusthequo/TeslaUSB/issues/134) keeps owner settings, file permissions and ownership on Git and direct-download upgrades. If the settings merge fails, the script restores the original `config.yaml` and stops.
- [#11](https://github.com/unstatusthequo/TeslaUSB/issues/11) adds an [upgrade preview and offline rollback](docs/operator/UPGRADE.md). Setup now runs as a separate step.
- [#117](https://github.com/unstatusthequo/TeslaUSB/issues/117) rewrites the [README](readme.md) around installation and the first verified recording. Maintenance, recovery and incident steps moved to the [operator docs](docs/operator/README.md).

### Check recording and device health

- [#126](https://github.com/unstatusthequo/TeslaUSB/issues/126) keeps unfinished [image checks](docs/operator/MAINTENANCE.md#check-the-recording-images) visible in Settings and Storage Health after a power loss until an automatic check finishes cleanly. While parked, switch to Network Sharing to retry them before the drives open for writing.
- [#113](https://github.com/unstatusthequo/TeslaUSB/issues/113) adds [First recording check](readme.md#check-your-first-recording) in Settings. It checks USB, the latest complete set of camera clips, playback, local copies and optional cloud verification without changing USB mode.
- [#8](https://github.com/unstatusthequo/TeslaUSB/issues/8) adds [Recording Status](docs/operator/RECORDING_AND_STORAGE.md#check-the-cameras). It shows the last closed clip for each expected camera, the observation age and recent gaps. It reads the existing recording view without changing USB mode, mounts or the watchdog.
- [#111](https://github.com/unstatusthequo/TeslaUSB/issues/111) lets you confirm your cameras once in Settings, without editing YAML. Recording Status and new incident requests use that list. Until you confirm, older camera settings apply, and disagreements are shown without dropping a camera. Earlier incident records do not change.
- [#40](https://github.com/unstatusthequo/TeslaUSB/issues/40), [#41](https://github.com/unstatusthequo/TeslaUSB/issues/41) and [#44](https://github.com/unstatusthequo/TeslaUSB/issues/44) add [passive storage checks](docs/operator/RECORDING_AND_STORAGE.md#what-the-storage-monitor-observes), a read-only [Storage Health dashboard](docs/operator/RECORDING_AND_STORAGE.md#check-storage-health) and optional [manufacturer health reports](docs/operator/RECORDING_AND_STORAGE.md#enable-manufacturer-health-reports). Storage Health ranks risks and shows the latest verified backup. Manufacturer reports cover pinned Swissbit S-56u cards and native PCIe NVMe drives. Both readers are off by default.
- [#9](https://github.com/unstatusthequo/TeslaUSB/issues/9) adds [recording and local archive estimates](docs/operator/RECORDING_AND_STORAGE.md#check-storage-and-catch-up-time). Settings also offers a redacted JSON download, and the event player estimates temporary ZIP space. A separate offline command checks sequential read speed on a write-locked spare SD card.
- [#116](https://github.com/unstatusthequo/TeslaUSB/issues/116) adds a local troubleshooting report. Preview and save redacted recording, storage and backup diagnostics in Settings without SSH.
- [#121](https://github.com/unstatusthequo/TeslaUSB/issues/121) adds opt-in private alerts when [Service Progress](docs/operator/STALLS.md) reports action needed. Local Archive now follows the same checks so planned pauses no longer look like stalls. Automatic recovery stays off.
- [#121](https://github.com/unstatusthequo/TeslaUSB/issues/121) adds [Service Progress](docs/operator/STALLS.md) to System Health and troubleshooting downloads. It shows stalled web requests, archiving or indexing. You can read it from the Pi without sudo when Settings is unavailable. This first part takes no recovery action.
- [#39](https://github.com/unstatusthequo/TeslaUSB/issues/39) and [#60](https://github.com/unstatusthequo/TeslaUSB/issues/60) add [Previous Session](docs/operator/MAINTENANCE.md#check-the-previous-session) to System Health. It records shutdown separately from startup stability and reports lookup timing and fallback reasons. USB presentation and the web app require a durable session record.
- [#24](https://github.com/unstatusthequo/TeslaUSB/issues/24) adds [private alerts](docs/operator/ALERTS.md) for Sentry, incident requests, camera gaps and archive failures. Alerts survive restarts and respect quiet hours and metered limits.

### Preserve incidents

- [#14](https://github.com/unstatusthequo/TeslaUSB/issues/14) adds a loopback-only **Preserve incident** button and an administrator CLI. Requests survive restarts, merge overlapping taps and report missing camera intervals. Check the [setup and timing limits](docs/operator/INCIDENTS.md#preserve-an-incident-offline) before use.
- [#112](https://github.com/unstatusthequo/TeslaUSB/issues/112) adds `sudo python3 scripts/web/incident.py setup`. Run it while parked. It checks prerequisites, creates missing credentials without replacing existing ones and lists remaining actions. The local button needs a web token. The CLI does not.
- [#110](https://github.com/unstatusthequo/TeslaUSB/issues/110) lets you preview and confirm the camera filename time zone offline in Advanced settings. New requests use it immediately. Incident requests warn when the clock repeats an hour.
- [#12](https://github.com/unstatusthequo/TeslaUSB/issues/12) adds an [offline incident vault](docs/operator/INCIDENTS.md#lock-originals-in-the-incident-vault). Preview, protect and recheck original clips, and release a selection explicitly. Cleanup skips the vault and saved conflict copies.
- [#13](https://github.com/unstatusthequo/TeslaUSB/issues/13) signs new incident selections and links protection, export and release receipts. [Verify them offline](docs/operator/INCIDENTS.md#verify-a-signed-incident-offline).
- [#15](https://github.com/unstatusthequo/TeslaUSB/issues/15) adds signed ZIP exports of protected videos, a camera gap report and an offline checker. Event metadata, location and telemetry each need a separate flag. Original videos can still contain embedded data.
- [#16](https://github.com/unstatusthequo/TeslaUSB/issues/16) adds an optional [off-device retention command](docs/INCIDENT_RETENTION.md) for signed exports. Preview runs offline. The command checks the exact version, retention and restored bytes before it reports a copy as immutable.

### Fixes for the archive and cloud backup

- [#71](https://github.com/unstatusthequo/TeslaUSB/issues/71) prevents archive retries from overwriting recordings. The worker reports different or missing source evidence in [Archive conflicts](docs/operator/ARCHIVE.md#review-local-archive-conflicts).
- [#70](https://github.com/unstatusthequo/TeslaUSB/issues/70) keeps disputed archive files through cleanup until the worker resolves the conflict. Cleanup skips files that change during a pass or whose conflict status it cannot verify.
- [#59](https://github.com/unstatusthequo/TeslaUSB/issues/59) adds a local archive conflict count to System Health. [Review the evidence](docs/operator/ARCHIVE.md#review-local-archive-conflicts), recheck jobs or preserve each available version without replacing footage. Set up the owner key and a protected connection before review.
- [#51](https://github.com/unstatusthequo/TeslaUSB/issues/51) and [#56](https://github.com/unstatusthequo/TeslaUSB/issues/56) prevent duplicate archive jobs for clips added in Edit Mode and reconcile older duplicates. Pairs with conflicting evidence stay visible in the [archive recovery log](docs/operator/MAINTENANCE.md#check-the-previous-session).
- [#138](https://github.com/unstatusthequo/TeslaUSB/issues/138) makes archive cleanup wait briefly for a busy database instead of keeping every clip. Each cleanup pass waits at most 4 seconds in total, then keeps the remaining clips and logs a warning.
- [#10](https://github.com/unstatusthequo/TeslaUSB/issues/10) adds [automatic SD preservation for opaque clips](docs/operator/ARCHIVE.md#recover-an-opaque-sd-snapshot). TeslaUSB verifies the copy byte for byte and stores it under `.opaque/` in the archive.
- [#7](https://github.com/unstatusthequo/TeslaUSB/issues/7) checks remote files before it marks an event backed up. **Cloud > Sync Queue** shows missing and mismatched files. Retries send only files that need repair. Explicitly enabling **Keep clips until backed up to cloud** protects unverified clips even while disconnected.
- [#72](https://github.com/unstatusthequo/TeslaUSB/issues/72) keeps unverified local clips during credential failures and interrupted disconnects. The [Cloud page](docs/CLOUD_ARCHIVE.md#protect-local-clips) shows the effective setting and lets you finish disconnecting.
- [#68](https://github.com/unstatusthequo/TeslaUSB/issues/68) decrypts unchanged credentials once per protected cleanup pass. Each clip still needs a matching backup at the current destination.
- [PR #2](https://github.com/unstatusthequo/TeslaUSB/pull/2) lets a clip that exceeds the copy budget yield to eligible clips. [PR #4](https://github.com/unstatusthequo/TeslaUSB/pull/4) lets one large copy make progress across worker turns.

### Fixes for downloads and playback

- [#6](https://github.com/unstatusthequo/TeslaUSB/issues/6) fixes incomplete SavedClips and SentryClips downloads. **Download ZIP** now includes every supported video in the event folder.
- [#34](https://github.com/unstatusthequo/TeslaUSB/issues/34) removes partial ZIPs after a write failure. If the card fills up, the download returns HTTP 507 with instructions to free space and retry.
- [#10](https://github.com/unstatusthequo/TeslaUSB/issues/10) explains playback failures by camera and adds [Download original](docs/operator/ARCHIVE.md#preserve-a-clip-that-will-not-play). An unreadable header no longer labels a file as encrypted. Manual cloud archives now include MOV, AVI and MKV clips.
- [#35](https://github.com/unstatusthequo/TeslaUSB/issues/35) fixes inflated clip counts for Saved and Sentry events on the map.

### Fixes for startup, mode switching and power loss

- [#54](https://github.com/unstatusthequo/TeslaUSB/issues/54) adds **Shut Down** under **Settings → System** in both modes. Unlock Administrator first and [check the halt indicator](docs/operator/MAINTENANCE.md#shut-down-from-the-dashboard) before removing power.
- [#55](https://github.com/unstatusthequo/TeslaUSB/issues/55) runs each switch between Tesla USB and Network Sharing in its own service, so a dashboard crash or restart no longer stops it halfway. Settings shows the step, allows one switch at a time and checks the car connection, mounts and network sharing before it shows a mode.
- [#37](https://github.com/unstatusthequo/TeslaUSB/issues/37) keeps USB available across short sessions that reach the 95-second stability mark after presentation. Restarting a service within one Linux boot no longer adds an attempt.
- [PR #90](https://github.com/unstatusthequo/TeslaUSB/pull/90) for [#61](https://github.com/unstatusthequo/TeslaUSB/issues/61) makes the third consecutive unresolved startup in a rolling ten-minute window enter recovery. On a Pi without a real-time clock, clock rollback can make failures appear closer together. The dashboard distinguishes saved files from failed or deferred USB refreshes. See [USB startup and recovery](docs/ARCHITECTURE.md#usb-startup-and-recovery).
- [#61](https://github.com/unstatusthequo/TeslaUSB/issues/61) requires systemd to own `/dev/watchdog0` with a hardware timeout of at most 60 seconds. Upgrades keep load limits, service enablement and custom monitoring. If ownership or the timeout cannot be verified, setup still attempts USB presentation and exits with status 1.
- [PR #84](https://github.com/unstatusthequo/TeslaUSB/pull/84) for [#60](https://github.com/unstatusthequo/TeslaUSB/issues/60) starts the dashboard after the boot presentation attempt. It retries incomplete file watches without starting a second watcher.
- [#42](https://github.com/unstatusthequo/TeslaUSB/issues/42) protects settings, archive jobs and cloud tracking after power loss. Interrupted uploads keep their retry counts. Web startup no longer blocks USB presentation during settings updates, and the prior settings stay in `config.yaml.previous`. Boot cleanup verifies the writable camera mount before scanning and again before deletion.
- [#39](https://github.com/unstatusthequo/TeslaUSB/issues/39) makes the local archive worker recover unfinished claims on restart regardless of their age. It keeps incomplete copies in `.staging/recovered/` and waits for unavailable drives.

### Local data for paired clients

- [#18](https://github.com/unstatusthequo/TeslaUSB/issues/18) adds an [in-process status service](docs/contributor/LOCAL_INTERFACES.md#read-status-from-a-local-client). It reports recording health, observation age, archive backlog and storage from a published snapshot. The service opens no listener.
- [#21](https://github.com/unstatusthequo/TeslaUSB/issues/21) adds an [optional clip position](docs/contributor/LOCAL_INTERFACES.md#read-the-last-recorded-position) for separately paired clients. Owners can hide private zones, limit retention, pause sharing and purge the cached position.
- [#23](https://github.com/unstatusthequo/TeslaUSB/issues/23) adds a [local trip timeline](docs/contributor/LOCAL_INTERFACES.md#search-a-trip-offline). Filter by vehicle, date, map rectangle and event. Review parking and gaps, and preview preservation of a clip.

## Inherited baseline

TeslaUSB Redux is a fork of Michael Hacker's original TeslaUSB. [PR #3](https://github.com/unstatusthequo/TeslaUSB/pull/3) adopted the [last recoverable upstream main](https://github.com/unstatusthequo/TeslaUSB/commit/2857ef00ca00064e63e17a3b3adc3f4b8a76bd0d). That baseline added interactive image sizing, `config.yaml`, the port 80 web app, a local archive and optional cloud sync to the [earlier fork](docs/operator/LEGACY_SETUP.md). This fork made every change listed under Unreleased. The repository, install paths and service names keep the TeslaUSB name. See [Credits and history](readme.md#credits-and-history) for the upstream contributors.
