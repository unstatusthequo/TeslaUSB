"""Interactive editor for TeslaUSB's ordered list of trusted NetworkManager UUIDs."""
from contextlib import closing, ExitStack
from dataclasses import dataclass, replace
from datetime import datetime
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from uuid import UUID

if __package__:
    from . import network_policy as policy
else:
    import network_policy as policy


@dataclass(frozen=True)
class Station:
    name: str
    ssid: str
    priority: int
    last: str


def identity(uid):
    details = policy._command("nmcli", "-e", "no", "-g", "connection.id,802-11-wireless.ssid",
                              "connection", "show", "uuid", uid)
    if not details:
        raise OSError
    name, ssid = details.removesuffix("\n").split("\n")
    if not name or not ssid:
        raise ValueError
    return name, ssid


def stations():
    output = policy._command("nmcli", "-t", "-f", "UUID,TYPE,TIMESTAMP,AUTOCONNECT-PRIORITY",
                             "connection", "show")
    if output is None:
        raise OSError
    saved = {}
    for line in output.splitlines():
        try:
            uid, kind, timestamp, priority = line.split(":")
            if kind not in ("wifi", "802-11-wireless") or str(UUID(uid)) != uid:
                continue
            if not policy.secure_station(uid):
                continue
            name, ssid = identity(uid)
            last = "never"
            if timestamp not in ("", "--", "0"):
                last = datetime.fromtimestamp(int(timestamp)).strftime("%Y-%m-%d %H:%M")
            saved[uid] = Station(name, ssid, int(priority), last)
        except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
            continue
    return saved


def read_policy():
    if policy.POLICY.is_symlink():
        raise ValueError
    try:
        return list(policy.profiles(strict=True).values())
    except FileNotFoundError:
        return []


def carry_usage(source, target):
    # Commit before publishing trust. A retry can only raise the destination's
    # spent count, even after power loss between the two durable writes.
    try:
        policy.LEDGER.stat()
    except FileNotFoundError:
        return
    with closing(sqlite3.connect(f"{policy.LEDGER.as_uri()}?mode=rw", uri=True, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT spent FROM usage WHERE uuid IN (?, ?)", (source, target))
        spent = 0
        for (value,) in rows:
            if type(value) is not int or value < 0:
                raise ValueError
            spent = max(spent, value)
        if spent:
            db.execute("INSERT OR REPLACE INTO usage (uuid, spent) VALUES (?, ?)", (target, spent))


def save(old, new, check, transfer):
    path = policy.POLICY
    directory = path.parent
    if not directory.exists():
        directory.mkdir(mode=0o755)
        directory.chmod(0o755)
    entries = [dict(uuid=link.uuid, metered=link.kind == "metered",
                    **({"upload_bytes": link.budget} if link.budget else {})) for link in new]
    with ExitStack() as stack:
        folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, folder)
        info = os.fstat(folder)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise OSError
        fcntl.flock(folder, fcntl.LOCK_EX)
        if read_policy() != old:
            raise ValueError
        with tempfile.NamedTemporaryFile(dir=directory, mode="w", delete=False) as tmp:
            staged = directory / tmp.name
            stack.callback(staged.unlink, missing_ok=True)
            json.dump(entries, tmp, indent=2)
            tmp.write("\n")
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o644)
            os.fsync(tmp.fileno())
        if list(policy.profiles(staged, strict=True).values()) != new:
            raise ValueError
        check()
        if transfer:
            carry_usage(*transfer)
            check()
        os.replace(staged, path)
        os.fsync(folder)


def number(prompt, maximum, default=None):
    raw = input(prompt).strip()
    if not raw and default is not None:
        return default
    value = int(raw)
    if not 1 <= value <= maximum:
        raise ValueError
    return value


def yes(prompt):
    return input(prompt + " [yes/no] ").strip().lower() == "yes"


def show(title, links, labels):
    print(title)
    for position, link in enumerate(links, 1):
        limit = "home" if link.kind == "unmetered" else f"metered, {link.budget} bytes total"
        print(f"{position}. {labels[link.uuid]} — {limit}")


def edit():
    old = read_policy()
    saved = stations()
    active = policy.active_uuid()
    labels = {}
    print("Saved secured Wi-Fi profiles")
    for i, (uid, station) in enumerate(saved.items(), 1):
        marker = " (connected now on wlan0)" if uid == active else ""
        labels[uid] = (f"#{i} {station.name!r} Wi-Fi {station.ssid!r}{marker}, "
                       f"last used {station.last}, autoconnect priority {station.priority}")
        print(labels[uid])
    if active not in saved:
        print("No confirmed secured connection on wlan0.")
    for i, link in enumerate(old, 1):
        labels.setdefault(link.uuid, f"Unavailable profile at original position {i}")
    show("Current order", old, labels)
    new = old.copy()
    transfer = None
    uid = None
    if old and yes("Remove a policy entry?"):
        new.pop(number("Position to remove: ", len(old)) - 1)
    elif not saved:
        print("Save a secured Wi-Fi profile in NetworkManager first.")
        return
    else:
        uid = list(saved)[number("Saved profile number: ", len(saved)) - 1]
        existing = next((link for link in old if link.uuid == uid), None)
        matches = [link for link in old if link.uuid in saved and saved[link.uuid].ssid == saved[uid].ssid]
        if (not existing and uid == active and matches
                and yes("Same Wi-Fi name. Replace an existing entry instead of adding a new one?")):
            show("Same Wi-Fi name. Confirm the old profile before replacing it.", matches, labels)
            source = matches[number("Old profile number in this list: ", len(matches)) - 1]
            if not yes("Transfer trust, limit and spent usage to the connected secured profile?"):
                return
            transfer = (source.uuid, uid)
            new[old.index(source)] = replace(source, uuid=uid)
        else:
            position = len(old) + 1
            if existing:
                position = old.index(existing) + 1
                new.remove(existing)
            default_kind = existing.kind if existing else ""
            hint = f" [{default_kind}]" if existing else ""
            kind = input(f"Choose home (unmetered) or metered{hint}: ").strip().lower() or default_kind
            if kind == "unmetered":
                kind = "home"
            if kind not in ("home", "metered"):
                raise ValueError
            budget = 0
            if kind == "metered":
                default_budget = existing.budget if existing else 0
                budget = int(input(f"Total upload bytes (0 disables uploads) [{default_budget}]: ").strip()
                             or default_budget)
                if not 0 <= budget < 2**63:
                    raise ValueError
                if budget and not yes(f"Approve metered uploads up to {budget} bytes total?"):
                    return
            if new:
                position = number(f"Priority position (1 first) [{position}]: ", len(new) + 1, position)
            new.insert(position - 1, policy.Link("unmetered" if kind == "home" else kind, uid, budget))

    show("Proposed order", new, labels)
    if not yes("Save this policy?"):
        return

    def check():
        if uid:
            for key in transfer or (uid,):
                station = saved[key]
                if identity(key) != (station.name, station.ssid) or not policy.secure_station(key):
                    raise ValueError
        if policy.active_uuid() != active:
            raise ValueError

    save(old, new, check, transfer)
    print("Saved. Downloads require trusted unmetered Wi-Fi.")


def main():
    if os.geteuid() or not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("Run with sudo from an interactive terminal.")
    try:
        edit()
    except (EOFError, KeyboardInterrupt, OSError, ValueError, KeyError, OverflowError,
            RecursionError, sqlite3.Error, subprocess.SubprocessError):
        sys.exit("Could not save. Check your selection, connection, network policy and storage.")


if __name__ == "__main__":
    main()
