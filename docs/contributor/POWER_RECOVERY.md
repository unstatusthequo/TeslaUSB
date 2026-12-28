# Test power interruption and recovery

Run the synthetic matrix in a disposable Linux checkout with the project test
dependencies, Debian yq, util-linux, dosfstools and exfatprogs. Use an
unprivileged account and a writable temporary filesystem that supports leases
and unnamed temporary files. Keep network access off and leave host media and
devices disconnected. From the repository root, run the following in Bash.

```bash
python -m pytest -q -rs --tb=short \
  tests/test_{safe_mode,safe_mode_b1,safe_mode_durability,safe_mode_c1,safe_mode_activate,safe_mode_writable,usb_notices,session,image_presentation,web_fsck,repair_copy}.py \
  tests/test_{hardware_watchdog,session_recovery,archive_watchdog,archive_worker,archive_worker_staging}.py \
  tests/test_{archive_mount_reconciliation,reclaim_stationary_recent_clips,prune_destination}.py \
  tests/test_{archive_versions,archive_opaque,archive_opaque_store,pipeline_queue_dualwrite}.py \
  tests/test_{cloud_archive_blueprint,rclone_lsf_batched}.py
```

Ordinary pytest discovery includes these cases. Inspect any skips before
claiming coverage. Each run creates fresh images, clips and databases.

| Interruption or fault | Expected result | Pytest module |
| --- | --- | --- |
| Three 120-second boots, failed starts, repeated checks and clock jumps (#37, #39) | Stable starts keep USB eligible even with an interrupted session. Resets before stability trigger recovery on boot three. The live flag survives until reboot. | [Safe mode](../../tests/test_safe_mode.py), [B1 contract](../../tests/test_safe_mode_b1.py), [session](../../tests/test_session.py) |
| Interrupt the primary record sync, lose the commit marker, refuse commit at 150 seconds, or let `stable` fail (#61) | The next boot enters recovery. A matching marker with `0 <= observed_boot_s < 150` is required. | [C1](../../tests/test_safe_mode_c1.py), [activate](../../tests/test_safe_mode_activate.py), [writable LUN](../../tests/test_safe_mode_writable.py) |
| Watchdog ownership changes, a write fails or setup exits during replacement (#61) | A changed owner cancels the pending write. After interruption the file contains the complete old or new settings. Retry preserves the load checks. | [Hardware watchdog](../../tests/test_hardware_watchdog.py) |
| Previous-session lookup exceeds its budget, even with partial output (#38) | The decision is unknown. Idle images get read-only validation. Busy images block USB. Check the report and bind trace. | [Presentation](../../tests/test_image_presentation.py), [health](../../tests/test_web_fsck.py) |
| Stop on either side of config replacement (#42) | A fresh shell reads the old or new boot policy and the same image name. A retry succeeds. | [Presentation](../../tests/test_image_presentation.py) |
| No space during copy or process killed after FAT or exFAT repair (#38) | No incomplete destination appears. The original hash survives and a fresh repair can publish a verified copy. | [Offline repair](../../tests/test_repair_copy.py) |
| Stop during a copy, fail a flush or run out of space while preserving partials (#39, #42) | The prior archive survives. Recovery reports blocked storage, then preserves the partial and releases the claim once. | [Worker](../../tests/test_archive_worker.py), [staging](../../tests/test_archive_worker_staging.py), [session recovery](../../tests/test_session_recovery.py) |
| Lose credentials between cleanup passes or run out of space during disconnect (#72) | With a provider selected, automatic protection keeps unverified clips through two restarts. Restore matching credentials and check exact clip evidence. A completed disconnect ends automatic protection. Explicit keep survives. | [Watchdog](../../tests/test_archive_watchdog.py), [Cloud page](../../tests/test_cloud_archive_blueprint.py), [destination](../../tests/test_prune_destination.py) |
| Full archive, then stop after publication but before the queue commit (#42) | Capacity cleanup keeps the pending backup. Repeated recovery leaves matching SHA-256 hashes, a consistent SQLite database, one completed job in each archive queue and one indexing job. | [Archive watchdog](../../tests/test_archive_watchdog.py) |
| Run cleanup during a review, after reservation, on low space or after a failed decision commit (#70) | Both queue readers retain the disputed bytes. Two restarts reuse the same protected copies with matching SHA-256 hashes. Normal retention resumes only after both jobs finish. | [Mount reconciliation](../../tests/test_archive_mount_reconciliation.py) |
| Interrupt publication at the hard link, timestamp, file or directory sync, or either queue update (#71) | Both readers retain existing bytes. Two restarts reuse a complete match at its original inode. Only a successful commit triggers indexing. | [Staging](../../tests/test_archive_worker_staging.py), [session recovery](../../tests/test_session_recovery.py) |
| Replace a source with equal size and nanosecond mtime, race publication, change either file during comparison or lose the claim (#71) | Compare stable bytes and check MP4 structure. Defer changes, retain a missing source's archive as unverified and expose a single disputed job for review. A new copy reads the payload once. | [Worker](../../tests/test_archive_worker.py), [session recovery](../../tests/test_session_recovery.py) |
| Run out of space between versions or interrupt the owner's decision (#71) | Protect the original, resume without duplicate outputs or failed attempts and let another job run between bounded turns. After confirmed preservation, only the original returns to normal cleanup. | [Conflict recovery](../../tests/test_archive_mount_reconciliation.py) |
| Reserve a decision or replace a clip during a yield. Lose access to the conflict database (#70) | Age, capacity, critical cleanup and stationary reclamation skip disputed, changed or uncertain files. An eligible clip with the same name in another event still prunes. | [Archive watchdog](../../tests/test_archive_watchdog.py), [stationary cleanup](../../tests/test_reclaim_stationary_recent_clips.py), [destination checks](../../tests/test_prune_destination.py) |

The tests simulate resets, disk usage and command timeouts. They run the
archive prune synchronously and reopen database connections. A process exit
cannot establish SD card durability after power loss. The watchdog timing
check replays 15 second and 60 second resets against the USB stability delay.
Setup requires an observed watchdog timeout of 60 seconds or less.
It cannot measure a real reset.

## Optional bench test with a spare card

Run this procedure only with explicit approval for a separate bench test.
Never interrupt a production vehicle or use an owner's only copy. Use a spare
Pi, a disposable card and an isolated USB host. Keep uploads off. Use only
synthetic clips with known lengths, camera names, sequence numbers and SHA-256
hashes. Keep the manifest and a clean card image on a separate machine.

1. Record the revision, Pi model, OS, card and image sizes. [Verify ownership](../operator/MAINTENANCE.md#check-the-hardware-watchdog)
   before and after fresh setup, repeated setup, upgrade and orderly reboot.
   Record the actual timeout and any competing opens or fallback starts.
   Use a stopwatch or a monotonic host clock. Start at power-on. Record USB
   enumeration, bind time with the large camera image, the first successful
   recording write and the first complete playable clip separately. Run three
   orderly boots for a baseline.
2. Have the host write numbered clips to the exported TeslaCam volume. Run
   three 120-second cycles. Confirm the 95-second stability timer fired after
   USB presentation before each cut. Record any cycle that missed the timer
   separately. Verify the third stable cycle still presents USB.
3. From a clean baseline, interrupt two startups after the boot check but
   before stability, within ten minutes. On the third start check for
   `/run/teslausb-safe-mode`, absent USB and recovery access over Wi-Fi.
   Leave power on for just over ten minutes. Reboot once and check USB again.
4. Repeat from a clean baseline for each cut during a synthetic recording,
   an archive copy and recovery of an unfinished copy. Restart twice per
   case. Inspect **Previous Session**, the image report and archive recovery
   status. Check the [service logs](../operator/MAINTENANCE.md#upgrade-or-recover) for
   watchdog resets. Leave watchdog protection enabled throughout.
5. After each run, stop writes and shut down before offline inspection.
   Compare completed files with the manifest. Log missing sequence numbers,
   incomplete clips and seconds of missing coverage per camera, including
   the last clip before each cut and the first after restart. Compare boot
   times with the baseline. Stop on a changed completed file, a reset loop
   or unexplained loss. Preserve the card for inspection.

Record one row per boot. Mark an unavailable measurement as unknown.
A successful host write cannot establish in-vehicle recording coverage.

| Case and run | USB / first write / playable (s) | Expected / playable clips by camera | Gap (s) | Hash mismatches | Session, USB, archive and watchdog results |
| --- | --- | --- | --- | --- | --- |
| | | | | | |
