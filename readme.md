# TeslaUSB Redux

TeslaUSB Redux turns a Raspberry Pi into a dashcam drive for your Tesla and lets you review and archive recordings over Wi-Fi.

This independent community fork builds on Michael Hacker's (`mphacker`) original TeslaUSB project, which provided the [original USB gadget, Samba and web setup](https://github.com/unstatusthequo/TeslaUSB/commit/502ce635e94126fd849ebeda9153445c28b9746d). Thanks to Joost Buskermolen for the [music controls](https://github.com/unstatusthequo/TeslaUSB/commit/b620139578cfe113d4868fc754c0961ad0210d84), and to Richard Lutkus and the other TeslaUSB contributors. The project is independent of Tesla.

<!-- TODO(#117): add a synthetic dashboard screenshot. The inherited map screenshot has unverified provenance. -->

## Release status

TeslaUSB Redux is **unreleased**. You install the current `main` branch. The [changelog](CHANGELOG.md) lists changes and test results.

Guided setup and the first recording check have passed synthetic tests only. The last spare-card test used `4b822f9`, which predates guided setup. No revision has a vehicle test.

If your checkout uses port 5000 and has no `config.yaml`, follow the [guide for the earlier fork](docs/operator/LEGACY_SETUP.md).

## What you need

- A Raspberry Pi Zero 2 W. Other boards with USB device mode are experimental.
- Raspberry Pi OS Lite, 64-bit, Debian Trixie, with no desktop. Setup refuses earlier releases such as Bookworm.
- A USB data cable from the Pi's **USB** port to the car's dashcam port.
- A microSD card. Setup keeps 5 GiB free for the OS and reserves 50 GiB for the local archive. Each drive needs at least 512 MiB more.
- A private, password-protected home Wi-Fi network.

## Install

**Flashing erases the selected card.** Back it up first.

1. Write the OS with [Raspberry Pi Imager](https://github.com/raspberrypi/rpi-imager/releases/latest). Set your home Wi-Fi, turn on SSH and create a user named `pi`. Leave USB networking off.
2. Start the Pi with the car disconnected. Sign in as `pi` over SSH.
3. If Git is missing, run `sudo apt install git`.
4. Download TeslaUSB Redux, record the revision and start setup interactively.

	```bash
	git clone https://github.com/unstatusthequo/TeslaUSB.git ~/TeslaUSB
	cd ~/TeslaUSB
	git rev-parse HEAD
	sudo bash ./setup_usb.sh
	```

5. Answer the questions. Setup first checks the OS, account, free space, existing images and swap files. If a check fails, setup explains the fix and changes nothing.
	- If setup asks, choose your home Wi-Fi from the [trusted Wi-Fi guide](docs/operator/HOTSPOT.md) and mark it unmetered.
	- Choose a file sharing password of at least 8 characters.
	- Choose whether to offer fallback Wi-Fi away from home. If you do, enter a network name and a password of 8 to 63 printable ASCII characters.
	- Choose whether to create a Music drive.
6. Review the summary. Setup installs packages and configures Samba, networking, swap, startup services, sudo rules and the watchdog. It may disable the desktop. Type `yes` to continue.
7. Accept or change the OS reserve and the suggested drive sizes. TeslaCam gets the space that Lightshow and Music leave. Check the space left, then type `y`.
8. If setup prints `REBOOT REQUIRED`, run `sudo reboot`. If setup reports a watchdog error, follow [Check the hardware watchdog](docs/operator/MAINTENANCE.md#check-the-hardware-watchdog).

To cancel, answer anything other than `yes` at the summary. Setup saves no settings. If you decline the sizes, setup keeps the saved settings and creates no drives. To resume, run the same command again. Press Enter to keep a current answer. Existing drive images and their files stay.

`config.yaml` and `config.yaml.previous` contain your passwords. Never commit them. Edit [`config.yaml`](config.yaml) for advanced settings.

## Open the dashboard

**The dashboard has no login.** It runs as root and serves plain HTTP on every network interface. Anyone who can reach it can change settings and delete footage. Keep the Pi on private networks, and use a strong fallback Wi-Fi password.

Setup prints the dashboard address, such as `http://<hostname>.local/`, and the Pi's IP addresses. Open one on the same network. On fallback Wi-Fi, use `http://192.168.4.1/`.

To see the installed revision, run `git -C ~/TeslaUSB rev-parse HEAD` on the Pi. If the page does not load, follow [Check the installation](docs/operator/MAINTENANCE.md#check-the-installation).

## Check your first recording

**Settings** > **First recording check** confirms that the car records to the Pi. It never switches USB mode. Resume it any time without rerunning setup.

1. Before you connect the car, open **Settings** > **Recording Status** and select **Confirm or change your cameras**. Choose the cameras your car records and save.
2. Check the Pi clock. Then open **Advanced settings** > **Camera filename time zone** and confirm the zone your camera uses.
3. Park the car. Connect the Pi's **USB** data port to the car's dashcam port. The **PWR IN** port supplies power only. Check the Dashcam icon.
4. Wait a few minutes. Open **First recording check** and select **Refresh checks**. Each row shows a result, its age and, if needed, one next step.
5. When **Recent clip** names a file, play it. On **Map**, select **Videos**, then **All Clips** > **Recent Clips**. Then select **I played a recent clip**.
6. Save a clip in the car with the Dashcam icon. The archive skips RecentClips without GPS data, which often includes parked recordings. Saved events are copied first.
7. Wait for **Local archive** to report a completed copy. Then find the saved event under **All Clips** > **Archived Clips**. The row describes the latest copy, which can be a different recording.

**The local archive is not a backup.** It is on the same microSD card as the drives. If the card fails or someone takes the Pi, you lose both. Copy important footage to another device, or set up [cloud backup](docs/CLOUD_ARCHIVE.md) and wait for **Cloud backup** to report a verified copy.

## Manage files and footage

**Network Sharing stops recording.** Select **Settings** > **Enable Network Sharing** only while parked. It disconnects the drives from the car and opens the `gadget_part1`, `gadget_part2` and `gadget_part3` shares. Sign in as `pi` with your file sharing password. Close every share, then select **Reconnect to Tesla**.

To protect an incident on the Pi, run `sudo python3 scripts/web/incident.py setup` from `~/TeslaUSB` while parked. Then follow [Preserve incidents](docs/operator/INCIDENTS.md).

## Upgrade

Make a verified backup of the whole card first. An older `upgrade.sh` can overwrite your settings. Back up `config.yaml` and update the script before you run it.

```bash
bash ~/TeslaUSB/upgrade.sh
```

The upgrade shows a plan, asks before it writes and keeps a rollback point. Then run `sudo ./setup_usb.sh` while parked. See [Upgrade and roll back](docs/operator/UPGRADE.md).

## Documentation

- [Check recording and storage health](docs/operator/RECORDING_AND_STORAGE.md)
- [Use the local archive](docs/operator/ARCHIVE.md)
- [Maintenance and recovery](docs/operator/MAINTENANCE.md), including troubleshooting
- The [operator index](docs/operator/README.md) for incidents, cloud backup, hotspots and alerts
- The [contributor index](docs/contributor/README.md)

## Credits and history

GitHub lists [RdeLange/TeslaUSB](https://github.com/RdeLange/TeslaUSB) as this repository's parent. That is fork metadata, not authorship. The commit history credits Michael Hacker with the original TeslaUSB.

[Pull request #3](https://github.com/unstatusthequo/TeslaUSB/pull/3) adopted the [last recoverable upstream main](https://github.com/unstatusthequo/TeslaUSB/commit/2857ef00ca00064e63e17a3b3adc3f4b8a76bd0d) as the baseline, with the installer, map, archive queue and cloud sync. The [earlier fork](https://github.com/unstatusthequo/TeslaUSB/commit/4effec670835bd76a32c1b6d58a1dc6c350dc4e9) lacks the archive queue.

This fork has since added its own queue and resume changes, guided setup, recording checks, storage health, incident preservation and trusted Wi-Fi. It excludes [Michael Hacker's separate throughput changes](https://github.com/pabloromeu/TeslaUSB/commit/02ec02810206c86d63dc1b31598f8958c3b25b04) and the later units switch, Wi-Fi changes and machine-specific backup scripts in [Pablo Romeu's fork](https://github.com/pabloromeu/TeslaUSB/commit/10d75addbcaea854a68b076da9945b67cf3c0f26). The repository, install paths and service names keep the TeslaUSB name.

## Licensing

See [third-party notices](THIRD_PARTY_NOTICES.md) for the bundled libraries, fonts, icons and other assets. The browser fetches lamejs separately.

No project-wide license has been verified for the inherited TeslaUSB code. Dependency licenses do not grant redistribution rights for TeslaUSB or its builds.
