# Operator documentation

These pages are for people who install and run TeslaUSB Redux. To install a device and check its first recording, start with the [project README](../../readme.md). To change the code, read the [contributor documentation](../contributor/README.md).

## Find a task

| Task | Document |
| --- | --- |
| Check cameras, storage health, catch-up time or the troubleshooting report | [Check recording and storage health](RECORDING_AND_STORAGE.md) |
| Download events, recover unplayable clips or review archive conflicts | [Use the local archive](ARCHIVE.md) |
| Back up footage to a cloud provider | [Cloud archive](../CLOUD_ARCHIVE.md) |
| Preserve, verify and export an incident | [Preserve incidents](INCIDENTS.md) |
| Keep a signed incident export off the device | [Incident retention](../INCIDENT_RETENTION.md) |
| Enroll or reset the dashboard administrator passphrase | [Dashboard administrator](ADMIN.md) |
| Identify the SSH account or reset its password | [Raspberry Pi OS login](SSH_ACCOUNT.md) |
| Choose trusted Wi-Fi and limit hotspot uploads | [Use a phone hotspot](HOTSPOT.md) |
| Send private alerts to your own receiver | [Private alerts](ALERTS.md) |
| See whether the web service, archive or indexer has stalled | [Diagnose a stalled service](STALLS.md) |
| Check the installation, switch modes, upgrade or recover | [Maintenance and recovery](MAINTENANCE.md) |
| Move settings to a new card | [Replace the card](MAINTENANCE.md#replace-the-card) |
| Preview an upgrade, roll back, or rehearse on a spare card | [Upgrade and roll back](UPGRADE.md) |
| Install the earlier port 5000 fork | [Legacy setup](LEGACY_SETUP.md) |

## Background

- [Video lifecycle](../VIDEO_LIFECYCLE.md) follows one clip from recording to deletion.
- [Architecture](../ARCHITECTURE.md) explains how the services fit together.
- [Glossary](../GLOSSARY.md) defines recurring terms.

## When something is wrong

Before any repair, make a verified offline backup of the whole card.

1. Open **Settings** and check **Recording Status**, **Storage Health** and **System Health**.
2. Open **Settings** > **Troubleshooting report** to preview redacted diagnostics without SSH.
3. Follow [Check the installation](MAINTENANCE.md#check-the-installation) for service and port checks over SSH.
4. Follow [Upgrade or recover](MAINTENANCE.md#upgrade-or-recover) for a missing drive, failed USB refresh or startup recovery.
