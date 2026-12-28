import json
import os
from pathlib import Path
import pty
import sqlite3
import subprocess
import sys

import pytest

from services import network_policy as policy, trusted_wifi as guide


OLD = "11111111-1111-4111-8111-111111111111"
NEW = "22222222-2222-4222-8222-222222222222"
OPEN = "33333333-3333-4333-8333-333333333333"
ROOT = Path(__file__).parents[1]


@pytest.fixture
def console(tmp_path, monkeypatch):
    state = dict(active=NEW, secure=True, ssid="shared")
    monkeypatch.setattr(policy, "POLICY", tmp_path / "etc" / "networks.json")
    monkeypatch.setattr(policy, "LEDGER", tmp_path / "metered.sqlite")

    def command(*args, **kwargs):
        if args[0] == "ip":
            return "default dev wlan0"
        assert args[0] == "nmcli" and "show" in args and "secret" not in repr(args)
        if "device" in args:
            if not state["active"]:
                return "GENERAL.STATE:30\n"
            return f"GENERAL.STATE:100\nGENERAL.CON-UUID:{state['active']}\nGENERAL.METERED:no\n"
        if args[-1] == "show":
            return "".join(f"{uid}:802-11-wireless:1000:{i}\n" for i, uid in enumerate([OLD, OPEN, NEW]))
        uid = args[-1]
        if "-g" in args:
            assert args[args.index("-g")+1] == "connection.id,802-11-wireless.ssid"
            return "saved:name\n" + (state["ssid"] if uid == NEW else "shared") + "\n"
        key = "none" if uid == OPEN or (uid == NEW and not state["secure"]) else "sae"
        return f"802-11-wireless.mode:infrastructure\n802-11-wireless-security.key-mgmt:{key}\n"

    monkeypatch.setattr(policy, "_command", command)

    def run(*answers, change=None):
        choices = iter(answers)

        def reply(prompt):
            if change and prompt.startswith("Save this"):
                state.update(change)
            return next(choices)

        monkeypatch.setattr("builtins.input", reply)
        guide.edit()

    return state, run


def test_first_install_and_duplicate_names(console, capsys):
    state, run = console
    assert policy.current().kind == "restricted"
    run("2", "home", "yes")
    output = capsys.readouterr().out
    assert "#2 'saved:name' Wi-Fi 'shared' (connected now" in output
    assert "last used" in output and "priority 2" in output
    assert not any(uid in output for uid in (OLD, NEW, OPEN))
    assert policy.require_unmetered().uuid == NEW
    assert policy.POLICY.stat().st_mode & 0o777 == 0o644
    assert policy.POLICY.parent.stat().st_mode & 0o777 == 0o755
    state["active"] = OLD
    assert policy.current().kind == "restricted"


def test_limits_priority_removal_and_persistence(console):
    state, run = console
    run("2", "metered", "100", "no")
    assert not policy.POLICY.exists()
    run("2", "metered", "", "yes")
    assert "no approval" in policy.pause_message()
    run("no", "2", "metered", "100", "yes", "yes")
    policy.reserve_upload(40, policy.require_upload())
    run("no", "1", "home", "1", "yes")
    assert list(policy.profiles()) == [OLD, NEW]
    run("no", "2", "metered", "120", "yes", "1", "yes")
    assert list(policy.profiles()) == [NEW, OLD]
    run("yes", "2", "yes")
    assert list(policy.profiles()) == [NEW]
    # Reopen both files in a fresh process without NetworkManager or a live device.
    code = """
from pathlib import Path
import network_policy as p
import sys
p.POLICY, p.LEDGER = map(Path, sys.argv[1:])
print(p._remaining(next(iter(p.profiles().values()))))
"""
    assert subprocess.check_output([sys.executable, "-c", code, policy.POLICY, policy.LEDGER],
                                   cwd=Path(policy.__file__).parent, text=True).strip() == "80"
    policy.reserve_upload(80, policy.require_upload())
    assert "budget spent" in policy.pause_message()
    state["active"] = None
    assert "Offline" in policy.pause_message()
    state["active"] = OPEN
    assert "Restricted" in policy.pause_message() and "trusted_wifi.py" in policy.pause_message()


@pytest.fixture
def replacement(console):
    state, run = console
    state["active"] = OLD
    run("1", "metered", "100", "yes", "yes")
    policy.reserve_upload(60, policy.require_upload())
    state["active"] = NEW
    assert policy.current().kind == "restricted"
    return state, run


def test_replacement_keeps_spent_and_requires_confirmation(replacement):
    state, run = replacement
    run("no", "2", "1", "no")
    assert list(policy.profiles()) == [OLD]
    run("no", "2", "1", "yes", "yes")
    assert list(policy.profiles()) == [NEW]
    assert policy.status()["upload_bytes_remaining"] == 40
    state["active"] = OLD
    assert policy.current().kind == "restricted"


@pytest.mark.parametrize("change", [dict(active=None), dict(active=OLD), dict(secure=False), dict(ssid="changed")])
def test_connection_changes_abort_replacement(replacement, change):
    state, run = replacement
    before = policy.POLICY.read_bytes()
    with pytest.raises(ValueError):
        run("no", "2", "1", "yes", "yes", change=change)
    assert policy.POLICY.read_bytes() == before


@pytest.mark.parametrize("failure", ["temp", "write", "mode", "fsync", "backup", "replace",
                                     "directory_sync", "verify", "ledger", "cleanup"])
def test_failed_replacement_preserves_policy_and_usage(replacement, monkeypatch, failure):
    state, run = replacement
    before = policy.POLICY.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("synthetic failure")

    with monkeypatch.context() as patch:
        if failure == "ledger":
            with sqlite3.connect(policy.LEDGER) as db:
                db.execute("CREATE TRIGGER blocked BEFORE INSERT ON usage BEGIN SELECT RAISE(ABORT,'full'); END")
        elif failure == "verify":
            original = policy.profiles

            def wrong(**kwargs):
                return {} if policy.POLICY.read_bytes() != before else original(**kwargs)

            patch.setattr(policy, "profiles", wrong)
        elif failure == "directory_sync":
            import stat
            sync = os.fsync
            patch.setattr(os, "fsync", lambda fd: fail() if stat.S_ISDIR(os.fstat(fd).st_mode) else sync(fd))
        elif failure == "cleanup":
            unlink = Path.unlink
            patch.setattr(Path, "unlink", lambda p, **kw: fail() if p.suffix == ".previous" else unlink(p, **kw))
        else:
            obj, key = {"temp": (guide.tempfile, "NamedTemporaryFile"), "write": (json, "dump"),
                        "mode": (os, "fchmod"), "backup": (os, "link")}.get(failure, (os, failure))
            patch.setattr(obj, key, fail)
        with pytest.raises((OSError, ValueError, sqlite3.Error)):
            run("no", "2", "1", "yes", "yes")
    assert policy.POLICY.read_bytes() == before
    assert list(policy.POLICY.parent.iterdir()) == [policy.POLICY]
    state["active"] = OLD
    assert policy.status()["upload_bytes_remaining"] == 40


@pytest.mark.parametrize("failure", ["mkdir", "chmod", "verify", "disconnect"])
def test_failed_first_save(console, monkeypatch, failure):
    state, run = console
    if failure == "verify":
        monkeypatch.setattr(policy, "profiles", lambda **kw: {})
    elif failure != "disconnect":
        def fail(*args, **kwargs):
            raise OSError
        monkeypatch.setattr(Path, failure, fail)
    with pytest.raises((OSError, ValueError)):
        run("2", "home", "yes", change={"active": None} if failure == "disconnect" else None)
    assert not policy.POLICY.exists()


@pytest.mark.parametrize("script", ["setup_usb.sh", "upgrade.sh"])
@pytest.mark.parametrize("trusted", [True, False])
def test_interactive_gate(tmp_path, script, trusted):
    source = (ROOT / script).read_text()
    source = source[:source.index('\npython3 "$POLICY"\n')]
    path = tmp_path / script
    path.write_text(source + '\npython3 "$POLICY"\necho admitted\n')
    stub = tmp_path / "python3"
    stub.write_text("""#!/bin/sh
echo "${1##*/}"
case "$1" in
  */trusted_wifi.py) touch approved ;;
  *) test -e approved ;;
esac
""")
    stub.chmod(0o755)
    if trusted:
        (tmp_path / "approved").touch()
    master, slave = pty.openpty()
    try:
        result = subprocess.run(["bash", script], cwd=tmp_path, stdin=slave, capture_output=True,
                                env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}"), text=True, timeout=5)
    finally:
        os.close(master)
        os.close(slave)
    assert result.returncode == 0
    assert result.stdout.splitlines() == ["network_policy.py"] + (
        [] if trusted else ["trusted_wifi.py"]) + ["network_policy.py", "admitted"]


@pytest.mark.parametrize("prior,remaining", [(0, 40), (85, 15)])
def test_retry_after_ledger_commit_never_reduces_usage(replacement, monkeypatch, prior, remaining):
    state, run = replacement
    with sqlite3.connect(policy.LEDGER) as db:
        db.execute("INSERT INTO usage VALUES (?, ?)", (NEW, prior))
    with monkeypatch.context() as patch:
        def full(*args):
            raise OSError
        patch.setattr(os, "replace", full)
        with pytest.raises(OSError):
            run("no", "2", "1", "yes", "yes")
    assert policy.current().kind == "restricted"
    run("no", "2", "1", "yes", "yes")
    assert policy.status()["upload_bytes_remaining"] == remaining


def test_invalid_existing_policy_is_never_overwritten(console):
    state, run = console
    policy.POLICY.parent.mkdir()
    policy.POLICY.write_text("invalid")
    with pytest.raises(ValueError):
        run("2", "home", "yes")
    assert policy.POLICY.read_text() == "invalid"


def test_cli_probe_failure_redacts_output(tmp_path, monkeypatch, caplog, capsys):
    secret = "synthetic-password"
    monkeypatch.setattr(policy, "POLICY", tmp_path / "networks.json")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    def failed(args, **kw):
        return subprocess.CompletedProcess(args, 1, secret, secret)

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(SystemExit) as error:
        guide.main()
    assert secret not in str(error.value) + caplog.text + repr(capsys.readouterr())
    assert not policy.POLICY.exists()
