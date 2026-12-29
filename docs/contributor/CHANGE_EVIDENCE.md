# Change evidence

This record keeps the test commands, test results, hardware test status and review history for changes listed in the [changelog](../../CHANGELOG.md). Text moved from the changelog is copied word for word. Only relative link paths changed to suit this folder.

Add evidence for a new change here, under a heading that names the issue. Keep the changelog entry to what owners see and what they must do.

## Card replacement (#45)

`python -B -m pytest -p no:cacheprovider -q tests/test_settings_migration.py tests/test_setup_guide.py tests/test_upgrade_settings.py --tb=short` passed 193 tests on macOS, including 39 synthetic migration tests. For #109 and #113, partial and incompatible restores kept omitted values and setup choices intact, and retry after an interrupted write preserved the prior configuration. Finish setup first and repeat the recording check after recovery. The spare-card power cut, recording check and swap-back still need hardware.

## Inherited archive baseline

These pull requests built the archive baseline. The table lists them in review order.

The following changes are on [main](https://github.com/unstatusthequo/TeslaUSB/tree/main). The [milestones](https://github.com/unstatusthequo/TeslaUSB/milestones) track planned work.

| Review order | Change | What to expect |
| --- | --- | --- |
| [#3](https://github.com/unstatusthequo/TeslaUSB/pull/3) | Adopt the [last recoverable upstream main](https://github.com/unstatusthequo/TeslaUSB/commit/2857ef00ca00064e63e17a3b3adc3f4b8a76bd0d) | Adds interactive image sizing, `config.yaml`, the port 80 web app, a local archive, and optional cloud sync to the [earlier fork](../operator/LEGACY_SETUP.md). |
| [#2](https://github.com/unstatusthequo/TeslaUSB/pull/2) | [Fix the queue stall](https://github.com/unstatusthequo/TeslaUSB/commit/825d2106c64ae0c96a2d95d96a62f0b18bb3312c) | A clip that exceeds the copy budget yields to eligible clips. Both queue readers release the claim without charging an archive failure. |
| [#4](https://github.com/unstatusthequo/TeslaUSB/pull/4) | [Resume large copies](https://github.com/unstatusthequo/TeslaUSB/commit/73485c0cfab1c5a871e1aa9b1c03ddb88a09bc1a) | One staged copy can make progress across turns. A changed source or partial invalidates the checkpoint. A failed disk flush preserves the previous archive. |

[PR #1](https://github.com/unstatusthequo/TeslaUSB/pull/1) covers a swap-file collision on the earlier installer. The current installer moves a legacy `/var/swap` file before package installation. Cleanup after an interrupted install still needs a separate check.

## Archive baseline and event download tests

[#43](https://github.com/unstatusthequo/TeslaUSB/issues/43) adds [power interruption tests and a spare-card procedure](POWER_RECOVERY.md). The tests cover startup timing, delayed session lookup, interrupted repair, config replacement and archive recovery on full media.

The [event download tests](../../tests/test_video_download_event.py) check filenames and bytes, missing angles, the grid video, flat sessions, and a retry after a failed write. On Linux ARM64, synthetic three-minute events returned all 18 videos in both SavedClips and SentryClips. A separate HTTP test filled a 1 MiB temporary volume, verified the original survived, and confirmed the next smaller download succeeded.

On 2026-12-16, the Linux ARM64 test suite passed at all three code revisions. The baseline passed 2,088 tests, the queue fix passed 2,093, and resumable copying passed 2,102.

A separate copy test held simulated disk usage at 95%. Before resume, only the 8 KiB clip finished. With resume, both queue readers copied that clip first, then the 121 MiB and 245 MiB clips. All SHA-256 hashes matched. The test used synthetic media and a simulated clock. See the [worker tests](../../tests/test_archive_worker.py) for regression cases.

To rerun the archive regressions in a Linux test environment with the project dependencies installed, run this command from the repository root.

```bash
python -m pytest -q tests/test_archive_worker.py tests/test_pipeline_queue_dualwrite.py
```

## Event download completeness (#6)

The old export kept one file per camera and omitted 12 of 18 files in a three-minute, six-camera test.

## Boot recovery tests (#37)

The [boot tests](../../tests/test_safe_mode.py) cover both paths, clock changes and recovery on the next boot.

## Hardware test status

These notes record which changes have run on hardware. The changelog repeats the open gaps as warnings.

- [#55](https://github.com/unstatusthequo/TeslaUSB/issues/55) mode switching: Not yet tested on a Pi.
- [#107](https://github.com/unstatusthequo/TeslaUSB/issues/107) spare-card guide: Tested on a disposable Pi Zero 2 W spare card. Not yet tested in a vehicle... yet
- [#61](https://github.com/unstatusthequo/TeslaUSB/issues/61) hardware watchdog: Verification on both Bookworm and Trixie remains open.

## Before a release

- Verify the rights to distribute the inherited code and assets. See the [third-party notices](../../THIRD_PARTY_NOTICES.md).
- Check setup, swap cleanup, and recovery on a spare card.
- Test simultaneous recording and archiving under storage pressure on a Pi. Check for watchdog resets, lost clips, and playback failures in the vehicle.
