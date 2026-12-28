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
BACKOFF = Path("/run/teslausb-wifi-retries.json")
WIFI = "wlan0"


class Paused(Exception):
    """A policy deferral must not count as a failed backup."""


@dataclass(frozen=True)
class Link:
    kind: str
    uuid: str = ""
    budget: int = 0


def profiles(path=None, *, strict=False):
    if path is None:
        path = POLICY
    try:
        entries = json.loads(path.read_text())
        if not isinstance(entries, list):
            raise ValueError("Invalid network policy")
        result = {}
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) - {"uuid", "metered", "upload_bytes"}:
                raise ValueError("Invalid network policy")
            uid = entry["uuid"]
            metered = entry["metered"]
            limit = entry.get("upload_bytes", 0)
            if (not isinstance(uid, str) or str(UUID(uid)) != uid or uid in result
                    or type(metered) is not bool or type(limit) is not int
                    or not 0 <= limit < 2**63 or (not metered and limit)):
                raise ValueError("Invalid network policy")
            result[uid] = Link("metered" if metered else "unmetered", uid, limit)
        return result
    except (OSError, ValueError, KeyError, RecursionError):
        if strict:
            raise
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


def secure_station(uid):
    data = _fields("802-11-wireless.mode,802-11-wireless-security.key-mgmt",
                   "connection", "show", "uuid", uid)
    return (data.get("802-11-wireless.mode") == "infrastructure"
            and data.get("802-11-wireless-security.key-mgmt") in
            ("wpa-psk", "sae", "wpa-eap", "wpa-eap-suite-b-192"))


def _device():
    return _fields("GENERAL.STATE,GENERAL.CON-UUID,GENERAL.METERED", "device", "show", WIFI)


def _saved_wifi():
    output = _command("nmcli", "-t", "-f", "UUID,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY",
                      "connection", "show")
    saved = []
    for line in (output or "").splitlines():
        try:
            uid, kind, auto, priority = line.split(":")
            if kind in ("wifi", "802-11-wireless") and auto == "yes":
                saved.append((int(priority), str(UUID(uid))))
        except ValueError:
            continue
    return [uid for _, uid in sorted(saved, reverse=True)]


def _retry_state():
    try:
        data = json.loads(BACKOFF.read_text())
        return {uid: (float(until), int(delay)) for uid, (until, delay) in data.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def reconnect():
    """Retry visible secured stations. Saved fallback never grants traffic trust."""
    connected = active_uuid()
    trusted = profiles()
    if connected and not trusted:
        return True
    order = list(trusted) or _saved_wifi()
    if not order:
        return False
    if connected == order[0] and secure_station(connected):
        return True
    scan = _command("nmcli", "-e", "no", "-g", "SSID", "device", "wifi", "list",
                    "ifname", WIFI, "--rescan", "auto", timeout=10)
    if scan is None:
        return False
    visible = set(scan.splitlines())
    retries = _retry_state()
    for uid in order:
        if not secure_station(uid):
            continue
        if uid == connected:
            active = _device()
            if _connected(active) and active.get("GENERAL.CON-UUID") == uid:
                return True
        until, delay = retries.get(uid, (0, 0))
        if uid != connected and time.monotonic() < until:
            continue
        ssid = _command("nmcli", "-e", "no", "-g", "802-11-wireless.ssid",
                        "connection", "show", "uuid", uid)
        if not ssid or ssid.rstrip("\n") not in visible:
            continue
        success = _command("nmcli", "--wait", "15", "connection", "up", "uuid", uid,
                           "ifname", WIFI, timeout=18) is not None
        if success:
            retries.pop(uid, None)
        else:
            delay = min(1800, max(180, delay * 2))
            retries[uid] = (time.monotonic() + delay, delay)
        try:
            BACKOFF.write_text(json.dumps(retries))
        except OSError:
            pass
        if success:
            return True
    return False


def _connected(device):
    return device.get("GENERAL.STATE", "").split(" ", 1)[0] == "100"


def active_uuid():
    device = _device()
    return device.get("GENERAL.CON-UUID") if _connected(device) else None


def current():
    for _ in range(2):
        link = _sample()
        if link is not None:
            return link
    return Link("restricted")


def _sample():
    device = _device()
    if not _connected(device):
        return Link("offline") if device else None
    uid = device.get("GENERAL.CON-UUID")
    link = profiles().get(uid)
    if not link:
        return Link("restricted")
    if not secure_station(uid):
        return None
    # A second default route can carry rclone traffic even with Wi-Fi associated.
    routes = []
    for family in ("-4", "-6"):
        out = _command("ip", family, "-o", "route", "show", "default")
        if out is None:
            return None
        routes.extend(out.splitlines())
    if not routes:
        return Link("offline")
    if any(f" dev {WIFI} " not in f" {line} " or "nexthop" in line for line in routes):
        return Link("restricted")
    confirmation = _device()
    if not confirmation:
        return None
    if confirmation != device:
        return Link("restricted")
    if device.get("GENERAL.METERED") not in ("no", "no (guessed)"):
        return Link("metered", uid, link.budget)
    return link


def _remaining(link, reserve=0):
    if reserve > link.budget:
        raise Paused("Metered upload budget too small")
    if link.budget == 0:
        return 0
    try:
        if reserve:
            LEDGER.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif not LEDGER.exists():
            return link.budget
        mode = "rwc" if reserve else "ro"
        with closing(sqlite3.connect(f"{LEDGER.as_uri()}?mode={mode}", uri=True, timeout=1)) as db, db:
            if reserve:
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


def recheck(expected):
    link = current()
    if (link.kind != expected.kind or link.uuid != expected.uuid
            or link.budget < expected.budget or link.kind not in ("metered", "unmetered")):
        raise Paused("Network changed during transfer")
    return link


def reserve_upload(size, expected):
    link = recheck(expected)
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
                recheck(link)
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


def download(cmd):
    """A detached child must not outlive an interrupted SSH session."""
    proc = None
    interrupted = False

    def stop(signum, frame):
        nonlocal interrupted
        interrupted = True
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    link = require_unmetered()
    if interrupted:
        return 1
    proc = subprocess.Popen(cmd, start_new_session=True)
    if interrupted:
        stop(None, None)
    communicate(proc, link, 3600, group=True)
    return 1 if interrupted else proc.returncode


def pause_message():
    try:
        link = current()
        if link.kind == "offline":
            reason = "Offline. Connect wlan0 to secured home Wi-Fi."
        elif link.kind == "restricted":
            reason = "Restricted. Check for an unknown network, insecure profile or another default route."
        elif link.kind == "metered":
            if not link.budget:
                reason = "Metered uploads have no approval."
            elif _remaining(link) <= 0:
                reason = "Metered upload budget spent. Increase the total to resume uploads."
            else:
                reason = "Metered approval covers queued uploads only."
        else:
            reason = "Transfer interrupted."
    except (Paused, OSError, subprocess.SubprocessError, sqlite3.Error):
        reason = "Transfer interrupted."
    return (f"Transfer paused. {reason} Run sudo python3 scripts/web/services/trusted_wifi.py "
            "from the checkout to review trust and limits. Retry downloads on trusted unmetered Wi-Fi.")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["reconnect"]:
            sys.exit(0 if reconnect() else 1)
        if sys.argv[1:2] == ["download"] and len(sys.argv) > 2:
            sys.exit(download(sys.argv[2:]))
        require_unmetered()
    except (Paused, OSError, subprocess.SubprocessError):
        sys.exit(pause_message())
