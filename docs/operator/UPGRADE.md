# Preview and roll back an upgrade

Park first. Back up your recordings and local edits separately. Keep the card
powered and avoid settings changes until the upgrade finishes. Use the same
account for upgrade and rollback. Start in the TeslaUSB installation directory.

## Review the plan

1. Run `bash upgrade.sh --preflight` on trusted, unmetered Wi-Fi.
   The script saves a private copy of your settings and fetches the Git
   revision or unpacks the download in temporary storage. Preflight leaves
   the installation, including `.git`, unchanged. The plan marks completed
   steps. If recovery is pending or space is low, it stops before downloading.
2. Check the method, old and new revisions, and ordered writes. Git shows
   commit IDs. Download installs show fingerprints of the local files to
   replace and the incoming archive.
3. Review each check. A `block` stops the upgrade with exit code 1, even
   with `--yes`. Free space must cover the update, the backup, and 16 MiB
   extra. A recording warning means the drives are presented to the car
   or the script cannot confirm their mode. Setup interrupts recording.
4. Review the setting names. `carried` lists differences to apply.
   Matching values already have the right default. `dropped` lists keys
   absent from the new defaults. `skipped` explains type changes.
   `new` lists keys that keep their defaults. The script does not guess renames.
   If you see `incident.expected_cameras`, confirm the layout in
   **Settings > Recording Status** after upgrading.
5. If the plan fits, run `bash upgrade.sh`. Check the fresh plan before
   answering yes. Use `bash upgrade.sh --yes` to accept warnings without
   a prompt. Run `sudo ./setup_usb.sh` separately when ready. The upgrade
   never switches USB mode.

## Recover the previous version

If replacement fails, the script tries to restore code and settings.
After a power cut or an incomplete recovery, run `bash upgrade.sh --rollback`
before another upgrade. This works offline. It overwrites later settings
and code edits. Check the reported revision and restart with the restored
code before you resume recording.

The private sibling directory named after the installation with
`_rollback` appended holds one active point. Keep it private. It contains
the original settings, including credentials. Each confirmed upgrade
replaces the point. Git restores the recorded commit and discards tracked
edits. The local ref `refs/teslausb/rollback` keeps that commit available.
Download installs restore the files replaced by the archive and remove
unchanged files it added. After an interruption they remove even partial
additions. Both restore the original settings bytes, owner, group, and
permissions.

The launcher uses the private recovery copy for rollback, even if the
installed Python helper is damaged. If the launcher itself cannot start,
run this from the installation directory with the same account.

```sh
python3 "$(pwd -P)_rollback/current/upgrade.py" "$(pwd -P)" --rollback
```

Rollback leaves images, recordings, thumbnails, databases, and USB state
in place. It cannot undo setup, operating system changes, or media damage.

## Rehearse on a spare card

1. Use a disposable installation and synthetic clips. Save SHA-256 hashes
   of the clips and record the revision, owner choices, and USB mode.
   Note archive progress and watchdog severity at `/api/system/health`.
2. Run preflight. Confirm the upgrade and interrupt it after replacement
   starts. Reboot the spare card under the hardware test plan.
3. Run rollback. Compare the revision, settings, and clip hashes with the
   originals. Verify the actual USB mode and drive visibility.
4. Add a synthetic clip. Verify archive progress resumes and the watchdog
   reports healthy after its next check. Record any gaps.
5. Repeat without interruption. Check the saved choices without editing
   YAML. Release distribution still requires the existing rights review.
