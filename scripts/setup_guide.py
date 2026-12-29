"""Interactive setup. Save changed answers only after explicit confirmation."""
import getpass
import os
from pathlib import Path
import platform
import pwd
import re
import shutil
import subprocess
import sys
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/web"))
GIB = 1024 ** 3
DRIVES = (("cam", "TeslaCam", "usb_cam.img"),
          ("lightshow", "Lightshow", "usb_lightshow.img"),
          ("music", "Music", "usb_music.img"))


def existing_images(directory, images):
    existing = {}
    for key, label, default in DRIVES:
        name = images.get(key + "_name") or default
        path = directory / name.lstrip("/")
        if path.is_symlink() or (path.exists() and not path.is_file()):
            sys.exit(f"Check the {label} image path. Setup needs a regular file or an unused name.")
        if path.is_file():
            existing[key] = path.stat()
    return existing


def size_mib(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,9}[GgMm]", value):
        sys.exit("Check reserve sizes in config.yaml. Use whole sizes like 512M or 5G.")
    return int(value[:-1]) * (1024 if value[-1].lower() == "g" else 1)


def check_space(directory, config):
    images = config.get("disk_images") or {}
    setup = config.get("setup") or {}
    existing = existing_images(directory, images)
    while not directory.exists():
        directory = directory.parent
    free = shutil.disk_usage(directory).free
    print(f"{free / GIB:.1f} GiB free under {directory}.")
    if free < GIB:
        sys.exit("Free at least 1 GiB for setup or use a larger card. Drives need additional space.")
    missing = [key for key, _, _ in DRIVES if key not in existing
               and (key != "music" or images.get("music_enabled") is not False)]
    if not missing:
        return
    growth = sum(max(0, st.st_size - st.st_blocks * 512) for st in existing.values())
    reserve = size_mib(setup.get("reserve_size") or "5G")
    if not reserve:
        sys.exit("Set a positive setup.reserve_size in config.yaml.")
    archive = size_mib(setup.get("archive_reserve_size") or "50G")
    required = reserve + archive + 512 * len(missing)
    if free - growth < required * 1024**2:
        sys.exit(f"Need {required} MiB after image growth for OS, archive and at least 512 MiB "
                 "per missing drive. Free space, use a larger card or lower setup.archive_reserve_size.")


def preflight():
    release = platform.freedesktop_os_release()
    if release.get("ID") not in ("debian", "raspbian") or release.get("VERSION_ID") != "13":
        sys.exit("Use Raspberry Pi OS Trixie (Debian 13). Setup supports only the current release.")
    try:
        account = pwd.getpwnam(os.environ.get("SUDO_USER", ""))
    except KeyError:
        account = None
    if os.geteuid() or not account or not account.pw_uid:
        sys.exit("Sign in as a regular user and run sudo bash ./setup_usb.sh.")
    print(f"File sharing account {account.pw_name}.")
    # config.sh uses the checkout directory, ignoring installation.gadget_dir.
    existing_images(ROOT, {})
    try:
        from helpers.config_yaml import load_config_yaml
    except ModuleNotFoundError:
        # Before the YAML bootstrap only the shipped defaults are available.
        config = {}
    else:
        config = load_config_yaml((ROOT / "config.yaml").read_bytes())
    check_space(ROOT, config)
    swap = Path("/var/swap")
    old = Path("/var/swap.old")
    for path in (swap, old, swap / "fsck.swap", Path("/swapfile")):
        if path.is_symlink():
            sys.exit(f"Unexpected swap link at {path}. Check swap configuration before retrying.")
        if path.is_file():
            print(f"Found {path}")
    if swap.is_file() and old.exists():
        sys.exit("Preserve /var/swap.old elsewhere before setup moves /var/swap there.")
    print("Setup moves legacy /var/swap to /var/swap.old and manages swap at /var/swap/fsck.swap.")


def choice(label, current):
    if not isinstance(current, bool):
        raise ValueError
    while True:
        answer = input(f"{label} [{'Y/n' if current else 'y/N'}] ").strip().lower()
        if not answer:
            return current
        if answer in ("yes", "y", "no", "n"):
            return answer.startswith("y")
        print("Enter yes or no.")


def password(label, current, shipped, maximum=None):
    def valid(value):
        return (isinstance(value, str) and value.isprintable() and value.strip()
                and value != shipped and len(value) >= 8
                and (maximum is None or (value.isascii() and len(value) <= maximum)))

    hint = "Enter keeps current" if valid(current) else "new password required"
    length = "8–63 printable ASCII characters" if maximum else "at least 8 characters"
    while True:
        value = getpass.getpass(f"{label} ({length}, {hint}): ")
        if not value and valid(current):
            return current
        if not valid(value):
            print("Choose a private, printable password of the required length. Defaults are unsafe.")
        elif value == getpass.getpass("Repeat to confirm: "):
            return value
        else:
            print("Passwords differ. Try again.")


def changed_settings(config, answers):
    """Return just the dotted settings whose answers differ from the defaults."""
    changes = {}
    for key, value in answers.items():
        current = config
        for part in key.split("."):
            current = current.get(part) if isinstance(current, dict) else None
        if type(current) is not type(value) or current != value:
            changes[key] = value
    return changes


def save_changed_settings(config, answers):
    """Save only reviewed changes under the existing settings lock."""
    changes = changed_settings(config, answers)
    if changes:
        from helpers.config_updater import update_config_yaml

        def patch(latest):
            if latest != config:
                sys.exit("Settings changed during setup. Rerun to review the new defaults.")
            return changes

        update_config_yaml(patch)


def guide():
    from helpers.config_yaml import load_config_yaml
    from services import network_policy, trusted_wifi

    link = network_policy.require_unmetered()
    print(f"Trusted home Wi-Fi on wlan0: {trusted_wifi.identity(link.uuid)[1]!r}")
    config = load_config_yaml((ROOT / "config.yaml").read_bytes())
    images = config["disk_images"]
    existing = existing_images(ROOT, images)
    for key, label, _ in DRIVES:
        if key in existing:
            print(f"Keeping existing {label} image.")

    ap = config["offline_ap"]
    answers = {
        "network.samba_password": password("File sharing password", config["network"].get("samba_password"), "tesla"),
        "offline_ap.enabled": choice("Offer fallback Wi-Fi when away from home?", ap["enabled"]),
    }
    if answers["offline_ap.enabled"]:
        default = str(ap.get("ssid") or "").strip()
        while True:
            name = input(f"Fallback Wi-Fi name [{default!r}]: ").strip() or default
            if name.isprintable() and 1 <= len(name.encode()) <= 32:
                break
            print("Use a Wi-Fi name of 1–32 printable bytes.")
        answers["offline_ap.ssid"] = name
        answers["offline_ap.passphrase"] = password("Fallback Wi-Fi password", ap.get("passphrase"),
                                                    "teslausb1234", 63)
    music = images.get("music_enabled", True)
    if "music" not in existing:
        music = answers["disk_images.music_enabled"] = choice("Create a Music drive?", music)

    changes = changed_settings(config, answers)
    for key, label in (("network.samba_password", "File sharing password"),
                       ("offline_ap.passphrase", "Fallback Wi-Fi password")):
        print(label, "changed" if key in changes else "unchanged")
    print("Fallback Wi-Fi", repr(answers["offline_ap.ssid"]) if answers["offline_ap.enabled"] else "off")
    print("Music drive", "enabled" if music else "disabled")
    print("Settings to save:", ", ".join(changes) or "none")
    print("Setup creates missing images, installs packages, configures Samba, networking and swap,")
    print("and adds startup services and sudo rules. It may disable the desktop.")
    if input("Continue with setup? Type yes to proceed: ").strip().lower() != "yes":
        sys.exit("Cancelled. No settings saved.")

    save_changed_settings(config, answers)


def main():
    warnings.simplefilter("error", getpass.GetPassWarning)
    try:
        if sys.argv[1:] == ["--preflight"]:
            preflight()
        else:
            guide()
    except (EOFError, KeyboardInterrupt, subprocess.CalledProcessError):
        sys.exit("Setup stopped. Check settings before retrying.")
    except Exception:
        # Parser and writer exceptions can contain private configuration.
        sys.exit("Setup failed. Check OS, trusted Wi-Fi, terminal, config.yaml and free space. "
                 "Check config.yaml.previous before retrying a failed save.")


if __name__ == "__main__":
    main()
