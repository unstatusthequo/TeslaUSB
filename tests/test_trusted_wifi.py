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
    run("no", "2", "yes", "1", "no")
    assert list(policy.profiles()) == [OLD]
    run("no", "2", "yes", "1", "yes", "yes")
    assert list(policy.profiles()) == [NEW]
    assert policy.status()["upload_bytes_remaining"] == 40
    state["active"] = OLD
    assert policy.current().kind == "restricted"


@pytest.mark.parametrize("change", [dict(active=None), dict(active=OLD), dict(secure=False), dict(ssid="changed"), dict(ssid="")])
def test_connection_changes_abort_replacement(replacement, change):
    state, run = replacement
    before = policy.POLICY.read_bytes()
    with pytest.raises(ValueError):
        run("no", "2", "yes", "1", "yes", "yes", change=change)
    assert policy.POLICY.read_bytes() == before


@pytest.mark.parametrize("failure", ["temp", "write", "mode", "fsync", "replace",
                                     "verify", "ledger"])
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

            def wrong(path=None, **kwargs):
                if path is None:
                    return original(**kwargs)
                assert path != policy.POLICY and policy.POLICY.read_bytes() == before
                return {}

            patch.setattr(policy, "profiles", wrong)
            patch.setattr(os, "replace", lambda *_: pytest.fail("published before verification"))
            patch.setattr(guide, "carry_usage", lambda *_: pytest.fail("charged before verification"))
        else:
            obj, key = {"temp": (guide.tempfile, "NamedTemporaryFile"), "write": (json, "dump"),
                        "mode": (os, "fchmod")}.get(failure, (os, failure))
            patch.setattr(obj, key, fail)
        with pytest.raises((OSError, ValueError, sqlite3.Error)):
            run("no", "2", "yes", "1", "yes", "yes")
    assert policy.POLICY.read_bytes() == before
    assert list(policy.POLICY.parent.iterdir()) == [policy.POLICY]
    state["active"] = OLD
    assert policy.status()["upload_bytes_remaining"] == 40


@pytest.mark.parametrize("failure", ["mkdir", "chmod", "verify", "disconnect"])
def test_failed_first_save(console, monkeypatch, failure):
    state, run = console
    if failure == "verify":
        monkeypatch.setattr(policy, "profiles", lambda *args, **kw: {})
    elif failure != "disconnect":
        def fail(*args, **kwargs):
            raise OSError
        monkeypatch.setattr(Path, failure, fail)
    with pytest.raises((OSError, ValueError)):
        run("2", "home", "yes", change={"active": None} if failure == "disconnect" else None)
    assert not policy.POLICY.exists()


@pytest.mark.parametrize("script", ["setup_usb.sh", "upgrade.sh"])
@pytest.mark.parametrize("mode,expected", [
    ("trusted", ["policy", "policy", "admitted"]),
    ("approve", ["policy", "guide", "policy", "admitted"]),
    ("decline", ["policy", "guide", "policy"]),
    ("fail", ["policy", "guide"]),
    ("no_stdin", ["policy"]),
    ("no_stdout", ["policy"]),
])
def test_interactive_gate(tmp_path, script, mode, expected):
    source = (ROOT / script).read_text()
    source = source.split('\npython3 "$POLICY"\n', 1)[0] + '\npython3 "$POLICY"\n'
    path = tmp_path / script
    path.write_text(source + 'echo admitted >> trace\n')
    stub = tmp_path / "python3"
    stub.write_text("""#!/bin/sh
case "$1" in
  -I) test "$4" = --preflight ;;
  */trusted_wifi.py)
    echo guide >> trace
    case "$MODE" in
      fail) exit 1 ;;
      decline) exit 0 ;;
      *) touch approved ;;
    esac ;;
  *) echo policy >> trace; test -e approved ;;
esac
""")
    stub.chmod(0o755)
    if mode == "trusted":
        (tmp_path / "approved").touch()
    command = ["bash", script]
    if script == "upgrade.sh":
        services = tmp_path / "scripts/web/services"
        services.mkdir(parents=True)
        for name in ("network_policy.py", "trusted_wifi.py"):
            (services / name).write_text(
                "import os, sys\nos.execv('./python3', ['./python3', __file__])\n")
        command = [sys.executable, "-c",
                   f"import sys; sys.path.insert(0, {str(ROOT / 'scripts/web')!r}); "
                   "from upgrade import Upgrade, Path; Upgrade(Path('.')).network_gate(True); "
                   "open('trace', 'a').write('admitted\\n')"]
    master, slave = pty.openpty()
    try:
        result = subprocess.run(command, cwd=tmp_path,
                                stdin=subprocess.DEVNULL if mode == "no_stdin" else slave,
                                stdout=subprocess.PIPE if mode == "no_stdout" else slave,
                                env=dict(os.environ, MODE=mode, PATH=f"{tmp_path}:{os.environ['PATH']}"),
                                timeout=5)
    finally:
        os.close(master)
        os.close(slave)
    assert (result.returncode == 0) == ("admitted" in expected)
    assert (tmp_path / "trace").read_text().splitlines() == expected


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
            run("no", "2", "yes", "1", "yes", "yes")
    assert policy.current().kind == "restricted"
    run("no", "2", "yes", "1", "yes", "yes")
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
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    def failed(args, **kw):
        return subprocess.CompletedProcess(args, 1, secret, secret)

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(SystemExit) as error:
        guide.main()
    assert secret not in str(error.value) + caplog.text + repr(capsys.readouterr())
    assert not policy.POLICY.exists()


@pytest.mark.parametrize("active", [NEW, OLD])
def test_same_ssid_add_without_transfer(replacement, active):
    state, run = replacement
    state["active"] = active
    answers = ["no"] if active == NEW else []
    run("no", "2", *answers, "home", "", "yes")
    assert list(policy.profiles().values()) == [policy.Link("metered", OLD, 100),
                                                policy.Link("unmetered", NEW)]
    with sqlite3.connect(policy.LEDGER) as db:
        assert db.execute("SELECT uuid, spent FROM usage").fetchall() == [(OLD, 60)]


def test_reorder_preserves_kind_and_limit(replacement):
    state, run = replacement
    state["active"] = OLD
    run("no", "2", "home", "", "yes")
    run("no", "1", "", "", "yes", "2", "yes")
    assert list(policy.profiles()) == [NEW, OLD]
    assert policy.status()["upload_bytes_remaining"] == 40


@pytest.mark.parametrize("row,details", [
    ("bad:wifi:0:0", "name\nssid\n"), ("too:few", None),
    (f"{OLD}:wifi:0:0", None), (f"{OLD}:wifi:0:0", "name\n\n"),
    (f"{OLD}:wifi:0:0", "extra\nname\nssid\n"),
    (f"{OLD}:wifi:0:--", "name\nssid\n"), (f"{OLD}:wifi:bad:1", "name\nssid\n"),
    (f"{OLD}:wifi:99999999999999999999:1", "name\nssid\n"),
])
def test_skip_bad_sibling(console, monkeypatch, row, details):
    command = policy._command

    def probe(*args):
        if args[-1] == "show":
            return f"{row}\n{NEW}:wifi:0:2\n"
        if args[-1] == OLD and "-g" in args:
            return details
        return command(*args)

    monkeypatch.setattr(policy, "_command", probe)
    assert list(guide.stations()) == [NEW]


def test_identity_only_splits_lf(console):
    state, run = console
    state["ssid"] = "one\rtwo\u2028three"
    assert guide.identity(NEW) == ("saved:name", state["ssid"])


def test_unmetered_alias(console):
    _, run = console
    run("2", "unmetered", "yes")
    assert policy.require_unmetered().uuid == NEW


def test_named_usage_columns(replacement):
    with sqlite3.connect(policy.LEDGER) as db:
        db.execute("ALTER TABLE usage ADD COLUMN extra TEXT")
    guide.carry_usage(OLD, NEW)
    with sqlite3.connect(policy.LEDGER) as db:
        assert db.execute("SELECT spent FROM usage WHERE uuid=?", (NEW,)).fetchone() == (60,)


def test_no_hardlink_required(replacement, monkeypatch):
    _, run = replacement
    monkeypatch.setattr(os, "link", lambda *_: pytest.fail("hardlink required"))
    run("no", "2", "yes", "1", "yes", "yes")
    assert policy.status()["upload_bytes_remaining"] == 40


def test_directory_sync_failure_after_verified_publish(replacement, monkeypatch):
    import stat
    _, run = replacement
    sync = os.fsync
    attempts = []

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            attempts.append(list(policy.profiles()))
            raise OSError
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    with pytest.raises(OSError):
        run("no", "2", "yes", "1", "yes", "yes")
    assert attempts == [[NEW]]
    assert list(policy.profiles()) == [NEW]


@pytest.mark.parametrize("where,error", [
    ("current", OSError), ("current", subprocess.SubprocessError), ("current", policy.Paused),
    ("_remaining", OSError), ("_remaining", sqlite3.Error), ("_remaining", policy.Paused),
])
def test_pause_fallback(monkeypatch, where, error):
    def fail(*args):
        raise error("private")

    monkeypatch.setattr(policy, "current", lambda: policy.Link("metered", NEW, 100))
    monkeypatch.setattr(policy, where, fail)
    message = policy.pause_message()
    assert "Transfer interrupted." in message and "private" not in message


def test_negative_remaining_is_spent(monkeypatch):
    monkeypatch.setattr(policy, "current", lambda: policy.Link("metered", NEW, 100))
    monkeypatch.setattr(policy, "_remaining", lambda link: -1)
    assert "budget spent" in policy.pause_message()


@pytest.mark.parametrize("tty", [True, False])
def test_main_timeout_and_redirect(monkeypatch, tty):
    def timeout():
        assert tty
        raise subprocess.TimeoutExpired("private", 3)

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    monkeypatch.setattr(guide, "edit", timeout)
    with pytest.raises(SystemExit, match="Could not save" if tty else "interactive terminal") as error:
        guide.main()
    assert "private" not in str(error.value)


def test_symlink_rejected_before_prompt(console):
    _, run = console
    policy.POLICY.parent.mkdir()
    policy.POLICY.symlink_to("missing")
    with pytest.raises(ValueError):
        run()


def test_directory_swapped_for_symlink_before_open(console, monkeypatch):
    _, run = console
    directory = policy.POLICY.parent
    directory.mkdir()
    target = directory.with_name("target")
    original = os.open

    def swap(path, flags, *args, **kwargs):
        if path == directory:
            directory.rename(target)
            directory.symlink_to(target)
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises(OSError):
        run("2", "home", "yes")
    assert not list(target.iterdir())


def test_default_upload_bytes_with_explicit_kind(replacement):
    _, run = replacement
    run("no", "1", "metered", "", "yes", "yes")
    assert policy.profiles()[OLD].budget == 100


def test_staged_mismatch_stops_before_check(replacement, monkeypatch):
    old = guide.read_policy()
    before = policy.POLICY.read_bytes()
    monkeypatch.setattr(json, "dump", lambda entries, stream, **kw: stream.write("[]"))
    with pytest.raises(ValueError):
        guide.save(old, [policy.Link("unmetered", NEW)], lambda: pytest.fail("checked before parsing"), None)
    assert policy.POLICY.read_bytes() == before


def test_directory_permissions_checked_on_open_descriptor(console, monkeypatch):
    _, run = console
    directory = policy.POLICY.parent
    directory.mkdir()
    original = os.open

    def change_mode(path, flags, *args, **kwargs):
        fd = original(path, flags, *args, **kwargs)
        if path == directory:
            directory.chmod(0o777)
        return fd

    monkeypatch.setattr(os, "open", change_mode)
    with pytest.raises(OSError):
        run("2", "home", "yes")
    assert not policy.POLICY.exists()
