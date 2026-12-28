# Preserve incidents

Run these commands on the Pi from the installation directory, `~/TeslaUSB` by default. Local protection keeps copies on the same card. Save a separate copy before you rely on it.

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

By default, **Preserve incident** requests the previous 120 seconds and the next 60 seconds. Set `before_seconds` and `after_seconds` to whole numbers between 0 and 900. At least one must be positive. [Confirm your cameras](RECORDING_AND_STORAGE.md#check-the-cameras) so that a request reports a missing pillar even when it never appears.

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

On a trusted computer, [preview write-once retention and recover a signed ZIP](../INCIDENT_RETENTION.md). Preview runs offline. Confirming can create a paid Amazon S3 compliance lock that even the account owner cannot shorten. Save the exact version ID outside the Pi. Only a verified restore with matching retention evidence earns `immutable`. Local protection and ordinary cloud uploads carry no such guarantee.
