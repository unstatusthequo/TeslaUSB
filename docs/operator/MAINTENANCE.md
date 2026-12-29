# Maintenance and recovery

Use this page after installation. It covers the installation checks, mode switches, interrupted sessions, image checks, upgrades, startup recovery and the hardware watchdog. **Make a verified offline backup of the whole card before any repair or upgrade.**

## Shut down from the dashboard

1. Park and stop recording. Keep the Pi powered. If the car uses the drive, wait for it to sleep. Disconnect the USB data cable only if a separate supply keeps the Pi powered. In Network Sharing, finish copying files and eject the shares on every computer.
2. Unlock **Settings → Administrator**. In **System**, select **Shut Down**. Follow any instructions about busy storage, then try again. You can cancel before confirming.
3. Confirm **Shut Down** to stop recording and request a normal system shutdown. Once accepted, you cannot cancel it. If shutdown fails, leave power connected and check the message before trying again.
4. Keep power connected while the Pi shuts down. A lost connection means the outcome is **unconfirmed**. On a Pi Zero 2 W, watch the green activity LED through shutdown until it goes dark and stays dark. On other models, check the halt indicator for your board. A momentary pause in activity does not confirm a halt. If unsure, leave power connected.

After the halt, disconnect power before removing the card. To restart, reconnect power and check that recording resumes. An interrupted or unknown session still triggers the usual startup checks.

## Check the installation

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

## Manage recordings and media

- Open **Map** to browse events, trips, and clips. Available telemetry depends on the recording.
- Use **Media** for chimes, light shows, wraps, plates, music, and Boombox sounds. Available controls depend on the disk images.
- To edit files over Samba, stop recording first. Select **Settings** > **Enable Network Sharing**. This disconnects the drives from the car. Use `gadget_part1`, `gadget_part2`, and, if enabled, `gadget_part3`. Close all shares before you select **Reconnect to Tesla**.
- A switch runs on the Pi even if the page loses its connection or the dashboard restarts. Settings shows the current step and offers another switch only after this one ends. Do not power off the Pi while it runs.
- A switch never closes the program that is using a drive, and never force-detaches the drive. It stops and names the program before it hands the drive to the car or mounts it for writing. Close the file or share, wait a moment, then retry. Settings shows **Drives need attention** when the car connection, mounts and network sharing do not add up to either mode.
- For the log of a switch, run `sudo journalctl -u teslausb-mode@present` or `sudo journalctl -u teslausb-mode@edit`. The latest result is in `mode-switch.json` in the install folder, and the latest failure in `mode-switch.last-failure.json`. After an upgrade, run `setup_usb.sh` to install the switch service.

## Check the previous session

Open **Settings** > **System Health** > **Previous Session**. An interrupted session means TeslaUSB did not confirm a completed shutdown. A failed service can also cause this result. The cause is unknown. Check recent recordings and copy important footage to separate storage. An orderly stop cannot confirm that the car finished writing a clip or that the filesystem is clean.

When both services start at boot, the dashboard waits for the USB presentation attempt to finish. A slow attempt can delay the dashboard. If USB presentation fails, the dashboard can still start so you can retry. At startup, enabled indexing and cloud workers wait for a single watcher to cover TeslaCam and any enabled SD archive. If the watcher cannot start or a mode switch takes too long to stop it, the dashboard retries in the background. Each cloud sync checks which TeslaCam mount is active. If neither mount is available, a running worker can still sync selected ArchivedClips from the SD card. It leaves pending USB uploads for a later check.

The [session service](../../templates/teslausb-session.service) records one active session per Linux boot before USB presentation and archiving. Missing, invalid, and legacy records give `unknown`. Startup stability uses a separate counter. To read the previous result from the installation directory, run `python3 scripts/web/helpers/session.py previous`.

If TeslaUSB cannot save the new session, USB presentation and the web app stay off. Over SSH, check `sudo journalctl -b -u teslausb-session.service` and `df -h /var/lib/teslausb`. Preserve the card before fixing storage errors. Install the updated scripts and units together with [setup_usb.sh](../../setup_usb.sh) on a spare card.

After a restart, the archive worker requeues unfinished work without counting a failed copy. It waits for an unavailable drive and reports missing clips once the drive is mounted. Look for incomplete copies in `~/ArchivedClips/.staging/recovered/` under the default configuration. You may need `sudo` to inspect them over SSH. These files can be incomplete or unplayable. They stay on disk until you remove them. Back up important files first. Keep the staging directory and archive on the same filesystem. If recovery cannot save a partial or update the queue, the worker pauses and retries.

An interruption can leave a complete recording in the archive before the job finishes. On retry, the worker compares the source and archive byte for byte in bounded turns. It checks MP4 structure and verifies that both files stayed the same. An exact match keeps the existing file. The worker syncs the file and directories and commits both queue records before it requests indexing. New copies need only one pass through the recording.

If the files differ, or the source is missing on a mounted drive, check [Archive conflicts](ARCHIVE.md#review-local-archive-conflicts). The existing recording stays in place. A missing source leaves its identity unverified. An offline drive alone leaves the job pending until the drive returns.

As it drains the queue, the worker checks older jobs that use both TeslaCam mount paths for the same clip. It compares the full path within TeslaCam, the recorded file size and modification time, and the files on any mounted aliases. Once a byte-for-byte verified archive satisfies both jobs, the worker completes their queue records together. It can reuse a copy that reached its final location before a restart.

To [review unresolved pairs](ARCHIVE.md#review-local-archive-conflicts), open System Health. For the service log, run `sudo journalctl -b -u gadget_web.service --grep='Archive mount jobs'` over SSH. The entries show both job IDs, the clip path, and the reason for deferral. If a clip changed after it was queued, the worker can preserve the settled clip at an empty archive destination and leave the older job pending. Older queue rows carry size and modification time without a content hash, so a replacement with identical metadata may be indistinguishable when only one alias is mounted.

For details, open `http://<pi-ip>/api/system/health`. The `session` object gives the previous result and reason. Its `observed_at` time is when this boot read the record, in Unix seconds. Check `time_confidence` before relying on the clock. The `archive.recovery` object reports the worker's last recovery, including requeued claims, repaired queue entries, and the count of preserved partials.

## Check the recording images

Leave `disk_images.boot_fsck_enabled: true` in `config.yaml` to check TeslaCam, LightShow and enabled Music before USB connects. A missing key also enables checks. Keep an existing `false` to skip automatic checks. No key rename is needed. The change takes effect at the next presentation. Upgrade the scripts, web app, boot unit and installer sudo rules together on the spare card.

- USB presentation requires an active [session service](#check-the-previous-session). At boot, an interrupted or unknown session triggers validation. The boot helper uses the same validated decision as `session.py previous`. It allows up to 300 ms within the shared deadline. An unavailable reader, an untrusted record or a timeout gives `unknown`. An orderly shutdown skips validation and leaves filesystem health unconfirmed. Returning from Network Sharing always triggers validation when enabled.
- The images share two seconds, including helper startup, with TeslaCam first. Automatic checkers have a 64 MiB address-space limit to leave room for the boot service. A large FAT can exceed this limit and require offline inspection. The script allows three seconds for the helper plus 250 ms to stop it. There is no deferred repair. An active loop device, a writer or an incomplete ownership check blocks USB even with validation disabled. The service exits with status 75 and skips automatic restart. Stop the conflicting access, then select **Retry USB connection** in Settings. A checker timeout or reported image errors still allow USB to connect. **Verify that the car records a new clip.**
- After an interrupted or unknown session, unfinished checks stay **pending** through orderly reboots. While parked, switch to **Network Sharing** to retry them. This disconnects the car and can add up to 95 seconds before sharing starts. The drives share 90 seconds of read-only checks before writable mounts. Only a completed clean automatic check clears the warning. A manual **Quick Check** leaves it pending. Disabling automatic checks leaves existing entries visible. If a check stays pending, [verify the image offline](#recover-an-image-offline).
- The `pending` field of `GET /fsck/api/status` shows outstanding checks. TeslaUSB saves them in `image-checks-pending.json` in the installation directory. If the file is unreadable, treat all drives as pending. If the log says `WARNING: pending image checks were not saved`, an orderly reboot can lose the warning. Check the current report before rebooting.
- Open **Settings** > **Filesystem Health Check** or read `journalctl -b -u present_usb_on_boot.service`. The latest automatic report is also in `/run/teslausb-image-checks.json` and the `presentation` field of `GET /fsck/api/status`. For an enabled boot check, `presentation.lookup` gives the decision reason and elapsed milliseconds. The report also records the reason, filesystem, checker exit code and elapsed milliseconds per image. Partitions 1, 2 and 3 correspond to TeslaCam, LightShow and Music.
- Only `clean` means a completed read-only check found no errors. A dirty flag or `errors` requires offline inspection. Skipped, timed out, unsupported, failed, busy and inconclusive checks leave health unknown. A manual **Quick Check** can be inconclusive while an image is in use.
- Raspberry Pi OS handles its own filesystems. Inspect `journalctl -b -u 'systemd-fsck*'` separately. An empty log gives no health verdict.

### Recover an image offline

The web app no longer repairs images or disconnects the vehicle for a check. The API rejects `mode=repair`. Power down, preserve the original card and work from an offline backup. On a Linux host with `dosfstools`, `exfatprogs` and `util-linux`, unmount the image and detach its loop device. As the image owner, run this from the reviewed checkout with a new destination on a filesystem such as ext4 that supports unnamed temporary files and hard links. Allow space for the full image.

```bash
python3 scripts/web/helpers/repair_copy.py /backup/usb_cam.img /recovery/usb_cam.img --confirm
```

The command requires exclusive access to the source and repairs a private copy. Use a separate host. Do not mount images or start external writers during a mode change. A clean check produces no copy. A checker can miss orphaned footage, so keep the backup even after a clean result. A corrected copy must pass a fresh read-only check before it appears at the destination. The command requests orphan recovery (`-f` on FAT and `-s` on exFAT). Repair can still discard files. Inspect the recovered footage before restoring anything. Keep the backup if verification fails.

## Upgrade or recover

See the [power recovery test matrix](../contributor/POWER_RECOVERY.md) for synthetic checks and a separate, opt-in spare-card procedure.

1. Stop recording, close the shares, and shut down with `sudo poweroff`. Make a verified offline backup of the whole card. Include the images, configuration, databases, and `ArchivedClips`.
2. Follow [Upgrade and roll back](UPGRADE.md). [upgrade.sh](../../upgrade.sh) previews the plan, keeps a private rollback point and carries matching settings from `config.yaml`. If you have an older `upgrade.sh`, back up `config.yaml` and update the script before running it. Older scripts can overwrite your settings. Back up other local edits because the upgrade replaces tracked files.
3. To move to a spare card, follow [Replace the card](#replace-the-card).
4. If the test fails, power down and return to the original card. If footage is missing, preserve the card offline. Run repairs only on a copy. [cleanup.sh](../../cleanup.sh) removes state and cannot restore an installation.

### Replace the card

1. **Preserve the original.** While parked, check the latest verified backup in **Storage Health**. [Export each protected incident](INCIDENTS.md), copy its ZIP off the card and verify it offline with the saved public key. Stop recording, close shares and run `sudo poweroff`. Make and verify an offline image of the whole card. Set the original aside.
2. **Export from a read-only backup.** On a computer with Git, Python 3 and PyYAML, open a current TeslaUSB Git checkout. Replace the example path with the mounted backup's configuration path. Run `python3 -B scripts/web/carry_settings.py --export ~/teslausb-settings.json --config /mnt/backup/TeslaUSB/config.yaml`. This works even if the old installation lacks the command. Keep the output outside both checkouts. The command creates a private file and refuses to overwrite one. Only settings in the committed configuration can transfer. The file reveals the exporting computer's hostname, the configuration path, cloud provider and folder names.
3. **Set up the new card.** [Install a fresh checkout](../../readme.md#install), record the revision and run `sudo bash ./setup_usb.sh`. Choose trusted Wi-Fi, new passwords, fallback Wi-Fi, Music and drive sizes. Finish setup before restoring. From the computer, substitute your SSH login and Pi address in `scp -p ~/teslausb-settings.json user@new-pi:~/`. On the Pi, run `chmod 600 ~/teslausb-settings.json`.
4. **Review the destination.** From the new checkout, run `python3 scripts/web/carry_settings.py --restore ~/teslausb-settings.json`. If setup left a root-owned private settings lock, run the same command with `sudo`. Leave at least 16 MiB free. Check the file, exporting computer, backup path and exporter revision under **From**. Check the new card under **To**. Review each current and incoming value and any skipped, dropped or excluded names. Type `yes` only on the new card. Restore keeps setup answers and device settings. It saves the prior configuration in `config.yaml.previous`. After an interruption, rerun restore with the same export.
5. **Reconnect.** Run `sudo systemctl restart gadget_web.service` and reconnect your provider on the **Cloud** page. Confirm Wi-Fi and trusted networks. Review retention and cleanup, including any custom folder policies. Check that the camera layout and incident time zone carried over. Hotspot usage starts at zero, so lower the limit to your remaining allowance for this period. Reissue status and alert grants. For incidents, [create a new signing key](INCIDENTS.md) with `sudo python3 scripts/web/incident.py setup`. Never copy the old key. [Set the card ID again](RECORDING_AND_STORAGE.md) only for a confirmed Swissbit S-56u.
6. **Verify before retiring the old card.** Run the [first recording check](../../readme.md#check-your-first-recording), confirm cameras and restored preferences in Settings, and check playback, archive progress and sharing. Storage Health starts with fresh history. After verification, delete the export on the Pi with `rm ~/teslausb-settings.json`. If a check fails, power down and put the original card back. Keep the whole-card backup.

Footage stays on the original card and in the backup. Restore skips disk images, `ArchivedClips`, databases and chime files. Copying archived clips without their sync records can upload them again.

### USB cleanup and settings recovery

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

**How to interpret the boot logs.** TeslaUSB needs systemd to start the timer before 45 seconds of uptime. The camera drive must stay connected and writable for 95 seconds. For a scored boot, the USB host must also verify a flushed recording before second 120. Both the stability check and its matching record must finish before 150 seconds for primary success. After ten minutes, a separate fallback can reset the streak without proving primary success. Neither check proves that the vehicle recorded a clip. See [USB startup and recovery](../ARCHITECTURE.md#usb-startup-and-recovery) for the timing and storage checks.

A damaged USB revocation record blocks primary credit. The 600-second fallback can still resolve the boot if the damaged record matches the file identified at startup. If TeslaUSB cannot confirm the damaged file is unchanged, it refuses fallback credit. A revocation for this boot or a matching or unreadable runtime poison flag also blocks the fallback. After counting the unresolved attempt, a later boot moves malformed evidence to `/var/lib/teslausb/boot_revoked.damaged.<boot-id>`. An unreadable record must survive a boot unchanged first. If the move fails, check the journal and storage health. Preserve the record for diagnosis.

The boot, timer and USB helpers use Python isolated mode (`-I`). Keep the installed checkout and its parent directories under trusted administration. Isolated mode excludes local imports but still executes the installed script as root.

**If a boot retry cannot cancel the old timer**, TeslaUSB requires a matching failure flag in `/run/teslausb/primary-poisoned` before it changes USB. With the flag, USB can still connect, but neither timer can resolve that boot. If the flag cannot be confirmed, the retry stops. Check the service journal and free space. Leave the flag in place until reboot.

Use the installed [web service](../../templates/gadget_web.service) for USB refreshes. It runs as root. A non-root web process refuses a refresh before it can cancel the stability timer or disconnect USB. If you already saved a file, the change stays on disk.

Upgrade the helper, both USB scripts and the [boot](../../templates/present_usb_on_boot.service) and [recovery](../../templates/teslausb-safe-mode.service) units together. Rerun setup to install the helper permissions for manual use of `present_usb.sh` and `edit_usb.sh`. An old boot unit still calls bare `stable`, which fails closed before 600 seconds.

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
