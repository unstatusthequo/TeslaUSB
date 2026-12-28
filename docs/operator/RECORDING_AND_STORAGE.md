# Check recording and storage health

These Settings panels read existing observations. They never switch USB mode, start a filesystem check or repair storage. After installation, start with [Check your first recording](../../readme.md#check-your-first-recording).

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

## Check storage health

Open **Settings** > **Storage Health**. The panel takes a snapshot when you open it. Select **Refresh** to check again. The heading shows your browser's local time. Ages describe the observations at refresh. Check **Recording Status** for individual camera gaps and **Storage forecast** for recording headroom and archive delays.

The most urgent result appears first. Each reading includes a reason and a next step.

| Result | What to do |
| --- | --- |
| Critical | Recording or storage may be at risk. When parked, preserve readable footage on separate storage. Verify copies before freeing space. Inspect damaged images offline. |
| Degraded | Check recent clips and the storage connection. Look for missing angles, repeated repairs, timeouts or CRC errors. |
| Warning | Review the indicated risk, such as an interrupted session, a backlog or a power drop. Keep both versions of an [archive conflict](ARCHIVE.md#review-local-archive-conflicts) until verified. |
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
