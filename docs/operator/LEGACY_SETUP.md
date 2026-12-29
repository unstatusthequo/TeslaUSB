# TeslaUSB at 4effec6

**Historical guide.** Use this page only for [the earlier two-drive fork](https://github.com/unstatusthequo/TeslaUSB/tree/4effec670835bd76a32c1b6d58a1dc6c350dc4e9). For the archive version, follow the [current guide](../../readme.md).

TeslaUSB turns a Raspberry Pi into two USB drives. The car writes dashcam and Sentry footage to **TeslaCam** and reads lock chimes and light shows from **Lightshow**. You can browse recordings over Wi-Fi while the Pi is connected.

This independent community fork builds on Michael Hacker's (`mphacker`) original TeslaUSB project. Thanks to Joost Buskermolen, Richard Lutkus and the other TeslaUSB contributors. The project is independent of Tesla and has no official successor status. See [credits and history](../../readme.md#credits-and-history).

## Before you install

Use a dedicated Raspberry Pi Zero 2 W, a USB data cable, and a microSD card sized for your recordings. The intended OS is Raspberry Pi OS Lite, 64-bit Debian Trixie, with no desktop. Setup expects systemd, NetworkManager, `/boot/firmware/config.txt`, and a USB controller that supports device mode through `dwc2`.

This guide is based on code review. We have not verified it on a Pi or in a vehicle, including a Cybertruck. Treat Pi 4, Pi 5, other OS images, and fallback Wi-Fi as experimental.

**Keep the Pi on a trusted network.** The web app listens on all interfaces over plain HTTP without a login. Anyone who can reach it can change settings, view the access point password, and delete footage. Samba credentials protect only the file shares.

## Install and configure

**Flashing erases the selected card.** Back it up first. Write the OS with [Raspberry Pi Imager](https://github.com/raspberrypi/rpi-imager/releases/latest). Configure Wi-Fi, SSH, and a first user named `pi`. Leave [USB networking](https://www.raspberrypi.com/news/usb-gadget-mode-in-raspberry-pi-os-ssh-over-usb/) off so the storage gadget can use the USB controller.

Boot the Pi with internet access and the vehicle disconnected. Sign in as `pi`. Check for user and group IDs of 1000, which the boot scripts assume. If Git is missing, install it with `sudo apt install git`. Keep this guide open because the README at the pinned revision predates these instructions.

```bash
id pi
git clone https://github.com/unstatusthequo/TeslaUSB.git /home/pi/TeslaUSB
cd /home/pi/TeslaUSB
git switch --detach 4effec670835bd76a32c1b6d58a1dc6c350dc4e9
git rev-parse HEAD
df -h .
swapon --show
ls -ld /var/swap /var/swap.old /swapfile
```

Missing swap paths are fine. **Stop if `/var/swap` is a regular file or you need to preserve existing swap files.** Package installation can fail because setup needs `/var/swap` as a directory before it moves the old file aside. Setup can also remove an existing `/swapfile`. Never delete or rename active swap. [PR #1](https://github.com/unstatusthequo/TeslaUSB/pull/1) is separate from this revision.

Edit these tracked files locally before setup. Keep passwords out of commits.

| File | Settings |
| --- | --- |
| [setup_usb.sh](https://github.com/unstatusthequo/TeslaUSB/blob/4effec670835bd76a32c1b6d58a1dc6c350dc4e9/setup_usb.sh) | Set `PART1_SIZE` for TeslaCam and `PART2_SIZE` for Lightshow. Replace `SAMBA_PASS` with a unique password. |
| [scripts/config.sh](https://github.com/unstatusthequo/TeslaUSB/blob/4effec670835bd76a32c1b6d58a1dc6c350dc4e9/scripts/config.sh) | Set `OFFLINE_AP_SSID` and a new `OFFLINE_AP_PASSPHRASE` of 8 to 63 characters. Set `OFFLINE_AP_ENABLED="false"` to disable automatic fallback. |
| [scripts/web/config.py](https://github.com/unstatusthequo/TeslaUSB/blob/4effec670835bd76a32c1b6d58a1dc6c350dc4e9/scripts/web/config.py) | `WEB_PORT` controls the listener. It defaults to `5000`. The same name in the installer only changes its messages. |

**Check capacity against the available space in `df`.** The defaults of `427G` and `20G` total **447 GiB**. Setup skips capacity checks and confirmation. Use whole numbers with `G` (GiB) or `M` (MiB). For example, `80G` and `4G` need room for 84 GiB plus packages, swap, thumbnails, and OS headroom. The sparse images grow as the car records and can fill the Pi's root filesystem.

**Setup writes to disk and changes the OS.** It creates and formats missing `usb_cam.img` and `usb_lightshow.img` files in the checkout. Each uses FAT32 through 32 GiB and exFAT above that. Setup can mount existing images for writing and move chimes. Changing the sizes does not resize existing images.

Setup can disable the graphical desktop. It changes boot settings, passwordless sudo rules, Samba, networking and [legacy watchdog settings](MAINTENANCE.md#check-the-hardware-watchdog). It adds a persistent 1 GiB swap file at `/var/swap/fsck.swap` to `/etc/fstab`. Run the installer with Bash because the checkout lacks its execute bit.

```bash
cd /home/pi/TeslaUSB
sudo bash ./setup_usb.sh
```

If setup requests a reboot, run `sudo reboot`. Open `http://<pi-ip>:5000/` with the Pi's IP address. If fallback Wi-Fi starts, join the configured network and use `http://192.168.4.1:5000/` with the default address and port.

## Record and manage files

Select the mode in **Settings**. Stop recording before switching modes or changing media.

- **Present Mode** starts at boot. The Pi stops Samba and mounts both images locally read-only. The vehicle can write to TeslaCam. Connect the Zero 2 W's **USB** data port to a vehicle port that supports dashcam storage. Check that you can record and play back a new clip before relying on it.
- **Edit Mode** disconnects USB storage and mounts both images read-write. It can automatically repair both filesystems after a check fails or times out. Back up important footage first. Connect to the Samba shares `gadget_part1` and `gadget_part2` as `pi` with your Samba password. Close all share connections before returning to Present.

After setup, the equivalent commands from `/home/pi/TeslaUSB` are `sudo ./scripts/edit_usb.sh` and `sudo ./scripts/present_usb.sh`. Run only the one for the mode you want.

**Videos** lets you browse, switch camera views, and download clips. Deletion requires Edit. **Lock Chimes** supports trimming, groups, and schedules. **Light Shows** manages sequences and audio. Some media changes can temporarily write to Lightshow or reconnect USB even in Present.

**Analytics** shows storage use and cleanup rules. Preview deletions in Edit. Manual cleanup can include folders excluded from automatic boot cleanup. **Cleanup deletes files.** This revision has no automatic clip archive or cloud upload. Copy important recordings elsewhere.

[Settings](https://github.com/unstatusthequo/TeslaUSB/blob/4effec670835bd76a32c1b6d58a1dc6c350dc4e9/examples/settings.png) · [Videos](https://github.com/unstatusthequo/TeslaUSB/blob/4effec670835bd76a32c1b6d58a1dc6c350dc4e9/examples/videos-browser.png) · [Session view](https://github.com/unstatusthequo/TeslaUSB/blob/4effec670835bd76a32c1b6d58a1dc6c350dc4e9/examples/session-view.png) · [Chime editor](https://github.com/unstatusthequo/TeslaUSB/blob/4effec670835bd76a32c1b6d58a1dc6c350dc4e9/examples/lock-chime-editor-waveform.png) · [Analytics](https://github.com/unstatusthequo/TeslaUSB/blob/4effec670835bd76a32c1b6d58a1dc6c350dc4e9/examples/analytics.png)

## Upgrade or recover

1. Stop recording and close network shares. Shut down the Pi with `sudo poweroff`. Back up the entire card offline and verify the copy. Preserve both images, local configuration, and the JSON files for cleanup, schedules, and groups.
2. Avoid [upgrade.sh](https://github.com/unstatusthequo/TeslaUSB/blob/4effec670835bd76a32c1b6d58a1dc6c350dc4e9/upgrade.sh). It runs `git reset --hard origin/main` in a Git install, discarding tracked edits. Its download fallback targets the old repository and skips image backups.
3. Install on a spare card using the steps above. After selecting the pinned revision, compare `git rev-parse HEAD` with the commit you reviewed. Reapply your settings before setup. A fresh install starts with empty images. Test recording, playback, and both modes before retiring the old card.
4. If the upgrade fails, power down and reinstall the original card. If you suspect filesystem damage, keep the original offline and work on a copy. Avoid Edit, repair, or setup on the only copy. [cleanup.sh](https://github.com/unstatusthequo/TeslaUSB/blob/4effec670835bd76a32c1b6d58a1dc6c350dc4e9/cleanup.sh) removes state and logs and targets an older image layout. It cannot restore the previous install.

For a missing gadget or web page, check the controller, mounts, and service logs on the Pi.

```bash
ls /sys/class/udc
findmnt
sudo losetup -l
sudo systemctl status gadget_web.service present_usb_on_boot.service
sudo journalctl -b -u gadget_web.service -u present_usb_on_boot.service
```

An empty controller list after reboot points to the board or USB configuration. Check the `dwc2` overlay and competing USB gadget services. In Present, look for `/mnt/gadget/part1-ro` and `/mnt/gadget/part2-ro`. In Edit, look for `/mnt/gadget/part1` and `/mnt/gadget/part2`.

If clips are missing, preserve the card even if the web app reports a healthy filesystem. The [filesystem check helper](https://github.com/unstatusthequo/TeslaUSB/blob/4effec670835bd76a32c1b6d58a1dc6c350dc4e9/scripts/fsck_with_swap.sh) reports success for some nonzero results, even during a read-only check.

## Upstream comparison

The original `mphacker/TeslaUSB` repository was inaccessible during review. The following changes are absent from [the reviewed fork revision](https://github.com/unstatusthequo/TeslaUSB/commit/4effec670835bd76a32c1b6d58a1dc6c350dc4e9).

- The [last recoverable upstream main](https://github.com/ts-ben/TeslaUSB/commit/2857ef00ca00064e63e17a3b3adc3f4b8a76bd0d) adds a Zero 2 W performance warning to the [code shared with Pablo](https://github.com/pabloromeu/TeslaUSB/commit/75bfca040bf05a930de152964d2bc0eef8d25519). That code has interactive sizing, an [early swap fix](https://github.com/pabloromeu/TeslaUSB/commit/467f07f56ccabf4227950095240ed85188d63e6b), `config.yaml`, a Music drive, maps on port 80, a local archive, and rclone cloud sync.
- [Pablo Romeu's main](https://github.com/pabloromeu/TeslaUSB/commit/10d75addbcaea854a68b076da9945b67cf3c0f26) adds a units switch, Wi-Fi changes, and machine-specific backup scripts. It also merges [Michael Hacker's archive and configuration fixes](https://github.com/pabloromeu/TeslaUSB/commit/02ec02810206c86d63dc1b31598f8958c3b25b04).
- A separate [Rust development branch](https://github.com/ts-ben/TeslaUSB/commit/87cf4aa45ac93c7d1f6ec5be0eed740ea4ba8b90) uses a different installer and zram. Its setup instructions do not apply here.

## Third-party licensing

No project-wide license has been verified for the inherited TeslaUSB code. The original README welcomed forks and changes. That invitation and the dependency notices below do not establish permission to redistribute TeslaUSB code or builds.

The browser fetches [Bootstrap Icons 1.11.3](https://github.com/twbs/icons/blob/v1.11.3/LICENSE) (MIT, copyright 2019-2024 The Bootstrap Authors) and [lamejs 1.2.1](https://github.com/zhuker/lamejs/blob/260ecf8a2cf15b97e65442986c5c9149b0be7764/LICENSE) ([LGPL-3.0 package declaration](https://github.com/zhuker/lamejs/blob/260ecf8a2cf15b97e65442986c5c9149b0be7764/package.json), based on [LAME](https://lame.sourceforge.io/)) from jsDelivr. Neither library is bundled in this revision. They may be unavailable offline. Setup installs system packages separately.
