# Use the local archive

**The local archive shares the SD card with the recordings.** It is not an independent backup. Copy important footage to another device or configure [cloud backup](../CLOUD_ARCHIVE.md).

## How the archive works

The Pi presents **TeslaCam**, **LightShow**, and an optional **Music** drive to the car. File notifications, a boot scan, and periodic scans feed a local queue. The worker copies eligible clips to `~/ArchivedClips` by default. Saved and Sentry events have priority. The worker can skip RecentClips that lack GPS data.

Clips you add to TeslaCam in Edit Mode keep one archive job when you return to Present Mode. The archive worker reads from the mounted TeslaCam view. When it continues a job from the other mount, it saves any suspended copy in `.staging/recovered/` before it starts a fresh copy.

A large clip can appear as `pending` between turns. The worker keeps one partial file in `.staging/` and checks the source and partial before it resumes. The worker publishes a complete, validated copy only at an empty destination. Keep the archive on a Linux filesystem that supports hard links and directory sync, such as ext4. A pause preserves progress in the same worker. After a restart, the worker saves the partial for review and starts a fresh copy if the source still exists and the destination is empty.

Archive completion and the indexing job commit together. The worker checks up to 64 completed jobs at startup and another batch each idle minute. It can recopy a missing destination for a new single-source job when the mounted source still matches the saved device, inode, size and timestamps. Older jobs, copies made through a different mount and disputed versions need manual review. Use TeslaUSB to delete archived clips. It records the deletion before unlinking. Removing a file outside TeslaUSB can trigger a new copy.

Incomplete MP4 deferrals count across restarts. Age-based cleanup waits for clock synchronization if the current boot record is missing, invalid, or reports unverified time. A clock jump of more than five seconds during a scan stops that pass. Capacity limits still apply. Disk and load pauses use elapsed time even if the wall clock changes.

At 95% disk usage, the default pause doubles to half a second per 1 MiB chunk. A 121 MiB clip can spend its entire 60-second budget on pauses. The worker aims to yield after 30 seconds with the default settings. A blocking disk operation can take longer. Keep the pauses and load limits in place so the watchdog can run.

| What you see | What to check |
| --- | --- |
| Smaller clips finish first | A large clip may need several turns. The [copy lifecycle](../VIDEO_LIFECYCLE.md#resuming-a-large-clip) explains retries. |
| Copies pause | Check `load_pause`, `disk_pause`, and `last_error` at `http://<pi-ip>/api/archive/status`. A file that cannot fit above the reserve waits. Below the reserve, all copies pause. |
| Older clips disappear | Check **Settings** > **Storage & Retention**. Cleanup can delete clips early to meet the free-space target. The car can also rotate a source out before the worker finishes. |

**The archive shares the card with the recordings.** Copy important footage to another device. For optional uploads, configure a provider and destination under **Cloud**. Select `ArchivedClips` for the local copies of recent footage. The [cloud guide](../CLOUD_ARCHIVE.md) covers rclone providers and folder selection.

Open **Cloud > Sync Queue > Recent backup checks** to see which files still need repair. TeslaUSB checks every event file before it reports a verified backup. [Check the verification level and retry an incomplete event](../CLOUD_ARCHIVE.md#check-an-event-backup).

By default, selecting a cloud provider protects unverified clips from age and space cleanup. Protection continues if credentials disappear, expire, or stop working. **Disconnect** ends automatic protection only when it clears the provider. To keep protection after disconnecting, save **Keep clips until backed up to cloud** while connected. See [local cleanup settings](../CLOUD_ARCHIVE.md#protect-local-clips).

Protected cleanup checks each local clip against its backup record. A pass can reuse the destination ID while the encrypted credentials and key inputs match. Cleanup checks the current provider and folder for each clip. If it cannot confirm the destination, it keeps the clip. If your credentials predate destination IDs, reconnect the provider and verify the backups before cleanup can remove those clips.

## Download an event

On the map, choose **Download ZIP** for a Saved or Sentry event. The ZIP includes all MP4, MOV, AVI and MKV files directly in that event folder, across all minutes and cameras. It includes the grid video (`event.mp4`) when present and leaves out thumbnails and `event.json`. Original videos can still contain location data.

In the event player, choose **Check ZIP space** to compare free staging space with the selected videos plus 1% and 4 KiB per entry and one extra 4 KiB for the ZIP. This estimate reserves no space. Leave room for recording and the archive reserve. If the card fills up, free space and retry. Check the downloaded files before deleting any originals. Downloads from RecentClips and ArchivedClips cover the selected session.

## Preserve a clip that will not play

If playback fails, the map viewer checks the selected camera file. It distinguishes a missing file from an empty one, an unreadable header, an incomplete MP4, and an unsupported format. A recent modification time suggests the car may still be writing. Reopen the clip after recording stops.

**Possibly encrypted** means an opaque file came from `EncryptedClips` or the viewer found a top-level MP4 protection header (`pssh`). A bad header alone proves nothing about encryption. The viewer checks a limited number of container headers. It cannot verify every frame, confirm encryption, or decrypt video. It never asks for keys.

Once the file stops changing, choose **Download original** for that camera or **Download ZIP** for the event. Both preserve the original bytes. If you have a cloud provider connected, you can also choose **Archive to Cloud** for the source event in the clips panel. The upload uses the destination folder configured when the worker starts. Manual archives copy the whole event folder when it contains an MP4 or TS file. For other events and flat sessions, they copy only the selected MP4, TS, MOV, AVI, and MKV files. Check the copy before deleting any original.

### Recover an opaque SD snapshot

With local archiving enabled, TeslaUSB also preserves stable `.mp4` files whose headers it cannot identify. It checks the file size and modification time at admission and again before copying. It waits for the longer of the normal and RecentClips settling intervals (90 seconds by default). Empty files, headers shorter than 16 bytes, all-zero headers and recognizable MP4 fragments stay subject to the existing recording checks.

The worker reads the SD copy back and compares every byte with the source before publishing it. It records a matching snapshot as `preserved`. This confirms the bytes observed during the copy. It cannot establish that the camera finished recording, that the video will play or that a cloud backup exists. Changes detected on later scans can produce another version. A rewrite that leaves all observed file metadata unchanged can escape detection.

To recover the bytes, open the hidden `.opaque/` directory inside `ArchivedClips` on the SD card. Each version has a separate directory containing `<original filename>.clip`. Copy the file to another drive and remove the final `.clip` from that copy. Keep the SD original until you verify the copy. The map, cloud sync and automatic retention skip these private snapshots. Monitor free space because snapshots count against the SD reserve and need manual cleanup.

If an opaque source later becomes a complete MP4, the worker can archive the playable file too. It reuses an existing playable copy only after checking the recording structure and comparing every byte. A different file at that location stays untouched. Check **Failed Jobs** for repeated read or verification errors. If two historical mount jobs refer to the same opaque clip, use [Archive conflicts](#review-local-archive-conflicts) to review the available versions.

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
