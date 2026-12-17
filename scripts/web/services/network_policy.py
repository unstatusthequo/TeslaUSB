"""TeslaUSB Wi-Fi selection and bulk traffic admission. Never log nmcli output."""
from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time
from uuid import UUID


POLICY = Path("/etc/teslausb/networks.json")
LEDGER = Path("/var/lib/teslausb/metered.sqlite")
WIFI = "wlan0"


class Paused(Exception):
    """A policy deferral must not count as a failed backup."""


@dataclass(frozen=True)
class Link:
    kind: str
    uuid: str = ""
    budget: int = 0


def profiles():
    try:
        entries = json.loads(POLICY.read_text())
        if not isinstance(entries, list):
            return {}
        result = {}
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) - {"uuid", "metered", "upload_bytes"}:
                return {}
            uid = entry["uuid"]
            metered = entry["metered"]
            limit = entry.get("upload_bytes", 0)
            if (not isinstance(uid, str) or str(UUID(uid)) != uid or uid in result
                    or type(metered) is not bool or type(limit) is not int
                    or not 0 <= limit < 2**63 or (not metered and limit)):
                return {}
            result[uid] = Link("metered" if metered else "unmetered", uid, limit)
        return result
    except (OSError, ValueError, KeyError, RecursionError):
        return {}


def _command(*args, timeout=3):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                                env={**os.environ, "LC_ALL": "C"})
        if result.returncode == 0:
            return result.stdout
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    return None


def _fields(fields, *args):
    out = _command("nmcli", "-t", "-e", "no", "-f", fields, *args)
    return dict(line.split(":", 1) for line in (out or "").splitlines() if ":" in line)


def secure_station(selector, value):
    data = _fields("802-11-wireless.mode,802-11-wireless-security.key-mgmt",
                   "connection", "show", selector, value)
    return (data.get("802-11-wireless.mode") == "infrastructure"
            and data.get("802-11-wireless-security.key-mgmt") in
            ("wpa-psk", "sae", "wpa-eap", "wpa-eap-suite-b-192"))


def _device():
    return _fields("GENERAL.STATE,GENERAL.CON-UUID,GENERAL.METERED", "device", "show", WIFI)


def reconnect():
    """Prefer visible secured profiles in owner order. Stop at a working link."""
    trusted = profiles()
    if not trusted:
        return False
    active = _device()
    current = active.get("GENERAL.CON-UUID") if _connected(active) else None
    if current == next(iter(trusted)):
        return True
    visible = _command("nmcli", "-e", "no", "-g", "SSID", "device", "wifi", "list",
                       "ifname", WIFI, "--rescan", "auto", timeout=10)
    if visible is None:
        return False
    visible = set(visible.splitlines())
    for uid in trusted:
        if uid == current:
            active = _device()
            if _connected(active) and active.get("GENERAL.CON-UUID") == uid:
                return True
        if not secure_station("uuid", uid):
            continue
        ssid = _command("nmcli", "-e", "no", "-g", "802-11-wireless.ssid",
                        "connection", "show", "uuid", uid)
        if ssid and ssid.rstrip("\n") in visible:
            if _command("nmcli", "--wait", "15", "connection", "up", "uuid", uid,
                        "ifname", WIFI, timeout=18) is not None:
                return True
    return False


def _connected(device):
    return device.get("GENERAL.STATE", "").split(" ", 1)[0] == "100"


def current():
    device = _device()
    if not _connected(device):
        return Link("offline" if device else "restricted")
    uid = device.get("GENERAL.CON-UUID")
    link = profiles().get(uid)
    if not link or not secure_station("uuid", uid):
        return Link("restricted")
    # A second default route can carry rclone traffic even with Wi-Fi associated.
    routes = []
    for family in ("-4", "-6"):
        out = _command("ip", family, "-o", "route", "show", "default")
        if out is None:
            return Link("restricted")
        routes.extend(out.splitlines())
    if not routes:
        return Link("offline")
    if any(f" dev {WIFI} " not in f" {line} " or "nexthop" in line for line in routes):
        return Link("restricted")
    if _device() != device:
        return Link("restricted")
    if device.get("GENERAL.METERED") not in ("no", "no (guessed)"):
        return Link("metered", uid, link.budget)
    return link


def _remaining(link, reserve=0):
    if link.budget == 0:
        return 0
    try:
        LEDGER.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(LEDGER, timeout=1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS usage (uuid TEXT PRIMARY KEY, spent INTEGER NOT NULL)")
            row = db.execute("SELECT spent FROM usage WHERE uuid=?", (link.uuid,)).fetchone()
            spent = row[0] if row else 0
            if type(spent) is not int or spent < 0:
                raise Paused("Invalid metered upload accounting")
            remaining = max(0, link.budget - spent)
            if reserve > remaining:
                raise Paused("Metered upload budget too small")
            if reserve:
                db.execute("INSERT OR REPLACE INTO usage VALUES (?, ?)", (link.uuid, spent + reserve))
            return remaining - reserve
    except (OSError, sqlite3.Error):
        raise Paused("Metered upload accounting unavailable") from None


def status():
    link = current()
    try:
        remaining = _remaining(link)
    except Paused:
        remaining = 0
    return dict(link=link.kind, upload_bytes_remaining=remaining,
                bulk_allowed=link.kind == "unmetered")


def require_unmetered():
    link = current()
    if link.kind != "unmetered":
        raise Paused("Waiting for trusted unmetered Wi-Fi")
    return link


def require_upload():
    link = current()
    if link.kind == "unmetered" or (link.kind == "metered" and _remaining(link)):
        return link
    raise Paused("Waiting for trusted Wi-Fi or metered upload budget")


def reserve_upload(size, expected):
    link = current()
    if link != expected or link.kind not in ("metered", "unmetered"):
        raise Paused("Network changed before transfer")
    if link.kind == "metered":
        if not link.budget:
            raise Paused("Metered uploads disabled")
        if type(size) is not int or size <= 0:
            raise Paused("Unknown upload size")
        _remaining(link, size)
    return link


def communicate(proc, link, timeout, data=None, *, group=False):
    """Recheck the original grant while the transfer is in flight."""
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                return proc.communicate(data, timeout=min(2, max(0, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    raise
                data = None
                if current() != link:
                    raise Paused("Network changed during transfer")
    except BaseException:
        if group:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            proc.kill()
        proc.communicate()
        raise


def run_unmetered(cmd, *, timeout, capture_output=True, text=True):
    link = require_unmetered()
    pipe = subprocess.PIPE if capture_output else None
    proc = subprocess.Popen(cmd, stdout=pipe, stderr=pipe, text=text, start_new_session=True)
    out, err = communicate(proc, link, timeout, group=True)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["reconnect"]:
            sys.exit(0 if reconnect() else 1)
        if sys.argv[1:2] == ["download"] and len(sys.argv) > 2:
            result = run_unmetered(sys.argv[2:], timeout=3600, capture_output=False)
            sys.exit(result.returncode)
        require_unmetered()
    except (Paused, OSError, subprocess.SubprocessError):
        sys.exit("Transfer paused. Check trusted unmetered Wi-Fi in /etc/teslausb/networks.json.")
