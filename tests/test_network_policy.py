import concurrent.futures
import json
from pathlib import Path
import subprocess
import sys

import pytest
from werkzeug.test import Client

from services import network_policy as policy, wifi_service
from services import cloud_rclone_service, bandwidth_test_service
from services.status_service import StatusService


HOME = "11111111-1111-4111-8111-111111111111"
PHONE = "22222222-2222-4222-8222-222222222222"
OPEN = "33333333-3333-4333-8333-333333333333"
PRIVATE = "private:network"
ROOT = Path(__file__).parents[1]


class Radio:
    active = HOME
    metering = "no (guessed)"
    ipv4 = "default via 192.0.2.1 dev wlan0 metric 600"
    ipv6 = ""
    nearby = {HOME: PRIVATE, PHONE: "phone", OPEN: "public"}

    def __init__(self):
        self.failed = set()
        self.attempts = []

    def command(self, *args, timeout):
        if args[0] == "ip":
            return self.ipv4 if args[1] == "-4" else self.ipv6
        assert args[0] == "nmcli"
        if args[-3:] == ("device", "show", "wlan0"):
            if not self.active:
                return "GENERAL.STATE:30 (disconnected)\n"
            return (f"GENERAL.CON-UUID:{self.active}\nGENERAL.STATE:100 (connected)\n"
                    f"GENERAL.METERED:{self.metering}\n")
        if args[-2:] == ("connection", "show"):
            return (f"{OPEN}:802-11-wireless:yes:100\n{PHONE}:802-11-wireless:yes:1\n"
                    f"{HOME}:802-11-wireless:yes:20\n")
        if "list" in args:
            return "\n".join(self.nearby.values())
        if "up" in args:
            assert args[-4] == "uuid"
            uid = args[-3]
            self.attempts.append(uid)
            self.active = None if uid in self.failed else uid
            return "connected" if self.active else None
        if "-g" in args:
            return self.nearby[args[-1]]
        key = "none" if args[-1] == OPEN else "sae"
        return f"802-11-wireless.mode:infrastructure\n802-11-wireless-security.key-mgmt:{key}\n"


@pytest.fixture
def radio(tmp_path, monkeypatch):
    device = Radio()
    monkeypatch.setattr(policy, "BACKOFF", tmp_path / "backoff", raising=False)
    monkeypatch.setattr(policy, "POLICY", tmp_path / "networks.json")
    monkeypatch.setattr(policy, "LEDGER", tmp_path / "metered.db")
    monkeypatch.setattr(policy, "_command", lambda *a, timeout=3: device.command(*a, timeout=timeout))
    policy.POLICY.write_text(json.dumps([
        dict(uuid=OPEN, metered=False), dict(uuid=HOME, metered=False),
        dict(uuid=PHONE, metered=True),
    ]))
    return device


def test_only_visible_secured_profiles_in_order_after_auth_failure(radio, caplog, capsys):
    radio.active = None
    radio.failed.add(HOME)
    assert policy.reconnect()
    assert radio.attempts == [HOME, PHONE]
    assert policy.current().kind == "metered"
    radio.failed.clear()
    policy.BACKOFF.write_text("{}")
    assert policy.reconnect()
    assert radio.attempts == [HOME, PHONE, HOME]
    assert policy.current().kind == "unmetered"
    radio.active = None
    radio.failed.update([HOME, PHONE])
    assert not policy.reconnect()
    assert policy.current().kind == "offline"
    assert radio.attempts[-2:] == [HOME, PHONE]
    assert PRIVATE not in caplog.text + str(capsys.readouterr())


@pytest.mark.parametrize("bad", [
    "not json", "{}", "[]", '[{"uuid":"bad","metered":false}]',
    json.dumps([dict(uuid=HOME, metered="false")]),
    json.dumps([dict(uuid=HOME, metered=True, upload_bytes=True)]),
    json.dumps([dict(uuid=HOME, metered=False)] * 2),
    json.dumps([dict(uuid=HOME, metered=False, password=PRIVATE)]),
])
def test_invalid_policy_denies_bulk_and_leaves_active_link(radio, bad):
    policy.POLICY.write_text(bad)
    policy.reconnect()
    with pytest.raises(policy.Paused):
        policy.require_upload()
    assert radio.attempts == []


def test_unknown_open_ambiguous_and_metered_routes_deny_bulk(radio):
    for uid in [OPEN, "unknown", None]:
        radio.active = uid
        with pytest.raises(policy.Paused):
            policy.require_upload()
    radio.active = HOME
    radio.ipv6 = "default dev usb0"
    assert policy.current().kind == "restricted"
    radio.ipv6 = ""
    radio.metering = "yes (guessed)"
    with pytest.raises(policy.Paused):
        policy.require_upload()
    radio.metering = "no"
    radio.ipv4 = ""
    assert policy.current().kind == "offline"


def test_budget_is_atomic_and_persistent_across_flaps(radio):
    radio.active = PHONE
    policy.POLICY.write_text(json.dumps([dict(uuid=PHONE, metered=True, upload_bytes=100)]))
    link = policy.require_upload()

    def reserve(_):
        try:
            policy.reserve_upload(60, link)
            return True
        except policy.Paused:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as workers:
        assert sum(workers.map(reserve, range(4))) == 1
    radio.active = None
    assert policy.status()["link"] == "offline"
    radio.active = PHONE
    assert policy.status() == dict(link="metered", upload_bytes_remaining=40, bulk_allowed=False)
    policy.reserve_upload(40, link)
    with pytest.raises(policy.Paused):
        policy.require_upload()


def test_ledger_failure_denies_metered_traffic(radio):
    policy.POLICY.write_text(json.dumps([dict(uuid=HOME, metered=True, upload_bytes=500)]))
    policy.LEDGER.write_bytes(b"broken accounting")
    with pytest.raises(policy.Paused):
        policy.require_upload()
    assert policy.status()["upload_bytes_remaining"] == 0


def test_no_unbounded_jobs_on_budgeted_link(radio, tmp_path):
    policy.POLICY.write_text(json.dumps([dict(uuid=HOME, metered=True, upload_bytes=500)]))
    marker = tmp_path / "unexpected"
    with pytest.raises(policy.Paused):
        policy.run_unmetered(["touch", marker], timeout=5)
    assert not marker.exists()
    assert not cloud_rclone_service.archive_event("SavedClips", "event", str(tmp_path))[0]
    assert not bandwidth_test_service.start_bandwidth_test("fake", "test")[0]


def test_running_download_stops_when_link_changes(radio, tmp_path, monkeypatch):
    seen = []
    real = policy.current

    def change():
        if seen:
            radio.active = PHONE
        seen.append(real())
        return seen[-1]

    monkeypatch.setattr(policy, "current", change)
    marker = tmp_path / "started"
    with pytest.raises(policy.Paused):
        policy.run_unmetered([sys.executable, "-c",
                              "import time,sys; open(sys.argv[1],'w').close(); time.sleep(15)",
                              str(marker)], timeout=10)
    assert marker.exists() and len(seen) == 2


def test_probe_errors_do_not_disclose_network_secrets(monkeypatch, caplog, capsys):
    def fail(*a, **kw):
        raise subprocess.TimeoutExpired([PRIVATE], 3, stderr=PRIVATE)

    monkeypatch.setattr(subprocess, "run", fail)
    assert policy.status()["link"] == "restricted"
    monkeypatch.setattr(wifi_service, "_save_station", fail, raising=False)
    with pytest.raises(RuntimeError) as failure:
        wifi_service.update_wifi_credentials(PRIVATE, "synthetic-password")
    assert PRIVATE not in str(failure.value)
    assert PRIVATE not in caplog.text + str(capsys.readouterr())


def test_settings_status_omits_identifiers(radio, monkeypatch):
    from services.recording_status import monitor
    health = dict(state="active", age_seconds=2, gaps=0)
    monkeypatch.setattr(monitor, "cached_health", lambda: dict(health, location=PRIVATE))
    from flask import Flask
    from blueprints.mode_control import mode_control_bp
    app = Flask(__name__)
    app.register_blueprint(mode_control_bp)
    radio.active = PHONE
    response = app.test_client().get("/settings/api/wifi/policy")
    assert response.cache_control.no_store
    assert response.json == dict(link="metered", upload_bytes_remaining=0, bulk_allowed=False, recording=health)


def test_paired_status_through_hotspot_flapping(radio):
    owner = StatusService()
    _, token = owner.pair(scope="status", ttl_seconds=90)
    client = Client(owner.app)
    for i, uid in enumerate([HOME, PHONE, None, PHONE, None, HOME]):
        radio.active = uid
        assert policy.status()["bulk_allowed"] == (uid == HOME)
        owner.publish(dict(state="active", ssid=PRIVATE), dict(pending_files=i))
        response = client.get("/v1/status", headers={"Authorization": f"Bearer {token}"})
        assert response.json["recording"]["state"] == "active"
        assert response.json["queue"]["pending_files"] == i
        assert PRIVATE.encode() not in response.data


@pytest.mark.parametrize("script", ["upgrade.sh", "setup_usb.sh"])
def test_install_refuses_unknown_wifi_before_fetch(tmp_path, script):
    import os
    import shutil

    swap = tmp_path / "swap"
    backup = tmp_path / "swap.old"
    swap.write_text("legacy")
    backup.write_text("backup")
    source = (ROOT / script).read_text().replace("/var/swap", str(swap))
    (tmp_path / script).write_text(source)
    services = tmp_path / "scripts/web/services"
    services.mkdir(parents=True)
    shutil.copy(policy.__file__, services)
    if script == "upgrade.sh":
        shutil.copy(ROOT / "scripts/web/upgrade.py", services.parent)
    (tmp_path / ".git").mkdir()
    for command in ["git", "curl", "nmcli", "systemctl", "apt-get", "swapoff", "swapon"]:
        path = tmp_path / command
        path.write_text("#!/bin/sh\ntouch attempted-" + command + "\nexit 1\n")
        path.chmod(0o755)
    result = subprocess.run(["bash", script], cwd=tmp_path, text=True,
                            env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}"),
                            capture_output=True, timeout=5)
    assert result.returncode and "Transfer paused" in result.stderr
    assert (tmp_path / "attempted-nmcli").exists()
    assert backup.read_text() == "backup"
    assert swap.read_text() == "legacy"
    assert list(tmp_path.glob("attempted-*")) == [tmp_path / "attempted-nmcli"]


@pytest.mark.parametrize("existing", [True, False])
def test_wifi_credentials_use_settings_bus_not_argv(existing, monkeypatch, caplog):
    from types import SimpleNamespace
    from unittest.mock import Mock
    password = "synthetic-password"
    settings = Mock()
    settings.ListConnections.return_value = ["/station"] if existing else []
    station = Mock()
    station.GetSettings.return_value = {
        "connection": {"id": "saved", "uuid": HOME},
        "802-11-wireless": {"ssid": PRIVATE.encode()},
        "802-11-wireless-security": {"key-mgmt": "wpa-psk"},
    }
    bus = Mock()
    bus.get_object.side_effect = lambda name, path: station if path == "/station" else settings
    dbus = SimpleNamespace(SystemBus=lambda: bus, Interface=lambda obj, name: obj,
                           ByteArray=bytes, Dictionary=lambda data, signature: data)
    monkeypatch.setitem(sys.modules, "dbus", dbus)
    commands = []

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", password)

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError) as error:
        wifi_service.update_wifi_credentials(PRIVATE, password)
    station.Update.assert_not_called()
    profile = settings.AddConnection.call_args.args[0]
    assert profile["connection"]["uuid"] != HOME
    assert profile["connection"]["autoconnect"] is False
    assert profile["802-11-wireless-security"] == {"key-mgmt": "wpa-psk", "psk": password}
    assert profile["802-11-wireless"]["ssid"] == PRIVATE.encode()
    assert password not in caplog.text + str(error.value) + repr(commands)
    assert [cmd[-3:] for cmd in commands if "delete" in cmd] == [
        ["delete", "uuid", profile["connection"]["uuid"]]
    ]


@pytest.mark.parametrize("activated", [True, False])
def test_same_ssid_needs_new_uuid_for_success(radio, monkeypatch, activated):
    from unittest.mock import Mock

    candidate = "44444444-4444-4444-8444-444444444444"
    monkeypatch.setattr(wifi_service, "_save_station", lambda *_: candidate)
    monkeypatch.setattr(wifi_service, "_save_wifi_status", lambda status: None)
    monkeypatch.setattr(wifi_service, "get_current_wifi_connection",
                        lambda: dict(connected=True, current_ssid=PRIVATE))
    monkeypatch.setattr(wifi_service.time, "sleep", lambda _: None)
    promote = Mock()
    monkeypatch.setattr(wifi_service, "_promote_new_connection", promote)
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        if "up" in cmd and activated:
            radio.active = candidate
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    result = wifi_service.update_wifi_credentials(PRIVATE, "synthetic-password")
    assert result["success"] is activated
    assert result["action"] == ("connected" if activated else "reverted")
    up = next(cmd for cmd in commands if "up" in cmd)
    assert up[up.index("up"):] == ["up", "uuid", candidate, "ifname", "wlan0"]
    deleted = [cmd[-3:] for cmd in commands if "delete" in cmd]
    if activated:
        assert not deleted
        promote.assert_called_once_with(candidate)
        assert policy.current().kind == "restricted"
    else:
        assert deleted == [["delete", "uuid", candidate]]
        promote.assert_not_called()
        assert policy.current().uuid == HOME


@pytest.mark.parametrize("previous", [HOME, OPEN])
def test_failed_activation_restores_only_previous_secure_uuid(radio, monkeypatch, previous):
    radio.active = previous
    monkeypatch.setattr(wifi_service, "_save_station", lambda *_: PHONE)
    monkeypatch.setattr(wifi_service, "_save_wifi_status", lambda status: None)
    monkeypatch.setattr(wifi_service, "_start_fallback_ap", lambda: True)
    monkeypatch.setattr(wifi_service.time, "sleep", lambda _: None)
    attempts = []

    def run(cmd, **kwargs):
        if "up" in cmd:
            uid = cmd[cmd.index("uuid") + 1]
            attempts.append(uid)
            if uid == PHONE:
                radio.active = None
                raise subprocess.TimeoutExpired(cmd, 30)
            radio.active = uid
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    result = wifi_service.update_wifi_credentials(PRIVATE, "synthetic-password")
    assert not result["success"]
    assert result["action"] == ("reverted" if previous == HOME else "ap_started")
    assert attempts == ([PHONE, HOME] if previous == HOME else [PHONE])


def test_preferred_auth_failure_backs_off_across_monitor_cycles(radio, monkeypatch):
    now = 1000
    monkeypatch.setattr(policy.time, "monotonic", lambda: now)
    radio.active = PHONE
    radio.failed.add(HOME)
    for _ in range(3):
        assert policy.reconnect()
        assert radio.active == PHONE
        now += 60
    assert radio.attempts == [HOME, PHONE]
    now += 300
    radio.failed.clear()
    assert policy.reconnect()
    assert radio.active == HOME


@pytest.mark.parametrize("bad", [None, "{"])
def test_no_policy_recovers_only_saved_secure_wifi(radio, bad):
    if bad is None:
        policy.POLICY.unlink()
    else:
        policy.POLICY.write_text(bad)
    radio.active = None
    assert policy.reconnect()
    assert radio.attempts == [HOME]
    assert policy.status()["link"] == "restricted"
    assert not policy.status()["bulk_allowed"]


def test_status_reads_without_reserving_or_creating_database(radio):
    policy.POLICY.write_text(json.dumps([dict(uuid=HOME, metered=True, upload_bytes=100)]))
    assert policy.status()["upload_bytes_remaining"] == 100
    assert not policy.LEDGER.exists()
    policy.reserve_upload(30, policy.current())
    import sqlite3
    with sqlite3.connect(policy.LEDGER) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert policy.status()["upload_bytes_remaining"] == 70


@pytest.mark.parametrize("sig", ["SIGHUP", "SIGTERM", "SIGINT"])
def test_download_reaps_detached_child_on_signal(tmp_path, sig):
    import signal
    import time

    # Execute the CLI unchanged except for the simulated link.
    script = tmp_path / "policy.py"
    source = Path(policy.__file__).read_text()
    script.write_text(source.replace('if __name__ == "__main__":',
                                    'def current(): return Link("unmetered", "home")\n'
                                    'if __name__ == "__main__":'))
    child = ("import pathlib,time; pathlib.Path('started').touch(); time.sleep(1); "
             "pathlib.Path('finished').touch()")
    with subprocess.Popen([sys.executable, script, "download", sys.executable, "-c", child],
                          cwd=tmp_path) as wrapper:
        for _ in range(100):
            if (tmp_path / "started").exists():
                break
            time.sleep(0.02)
        assert (tmp_path / "started").exists()
        wrapper.send_signal(getattr(signal, sig))
        assert wrapper.wait(timeout=2) != 0
        time.sleep(1.1)
        assert not (tmp_path / "finished").exists()


@pytest.mark.parametrize("miss", [1, 2])
def test_budget_increase_and_one_missing_probe_do_not_abort(radio, monkeypatch, miss):
    class Transfer:
        attempts = 0

        def communicate(self, data=None, timeout=None):
            self.attempts += 1
            if self.attempts < 3:
                raise subprocess.TimeoutExpired("copy", timeout)
            return "done", ""

        def kill(self):
            pytest.fail("A confirmed unchanged link should keep its reservation")

    radio.active = PHONE
    policy.POLICY.write_text(json.dumps([dict(uuid=PHONE, metered=True, upload_bytes=100)]))
    before = policy.reserve_upload(30, policy.require_upload())
    policy.POLICY.write_text(json.dumps([dict(uuid=PHONE, metered=True, upload_bytes=200)]))
    command = radio.command
    calls = 0

    def transient(*args, **kw):
        nonlocal calls
        if args[-3:] == ("device", "show", "wlan0"):
            calls += 1
            if calls == miss:
                return None
        return command(*args, **kw)

    monkeypatch.setattr(radio, "command", transient)
    assert policy.communicate(Transfer(), before, 10) == ("done", "")
    assert policy.status()["upload_bytes_remaining"] == 170


@pytest.mark.parametrize("confirmation", [{}, {"GENERAL.STATE": "30 (disconnected)"}])
def test_missing_or_changed_confirmation_never_grants_access(radio, monkeypatch, confirmation):
    samples = 0
    device = policy._device()

    def sample():
        nonlocal samples
        samples += 1
        return device if samples % 2 else confirmation

    monkeypatch.setattr(policy, "_device", sample)
    assert policy.current().kind == "restricted"
    assert samples == (4 if not confirmation else 2)


@pytest.mark.parametrize("valid", [True, False])
def test_installer_verifies_download_before_replacing_binary(tmp_path, valid):
    import hashlib
    import zipfile

    source = (ROOT / "setup_usb.sh").read_text()
    function = source[source.index("install_official_rclone()"):source.index("RCLONE_MIN_VERSION=")]
    function = function.replace("/usr/local/bin/", str(tmp_path) + "/")
    name = "rclone-v1.70.0-linux-arm64"
    package = tmp_path / "sample.zip"
    with zipfile.ZipFile(package, "w") as z:
        z.writestr(name + "/rclone", b"verified")
    digest = hashlib.sha256(package.read_bytes()).hexdigest() if valid else "0" * 64
    (tmp_path / "SHA256SUMS").write_text(f"{digest}  {name}.zip\n")
    binary = tmp_path / "rclone"
    binary.write_text("previous")
    fixture = """
RCLONE_MIN_VERSION=1.65.0
base=$PWD
dpkg() { if [[ $1 = --print-architecture ]]; then echo arm64; else command dpkg "$@"; fi; }
download() {
  case "$3" in
    */version.txt) echo "rclone v1.70.0" ;;
    */SHA256SUMS) cp "$base/SHA256SUMS" "$5" ;;
    */rclone-v1.70.0-linux-arm64.zip) cp "$base/sample.zip" "$5" ;;
    *) return 1 ;;
  esac
}
install_official_rclone
"""
    result = subprocess.run(["bash", "-ec", function + fixture], cwd=tmp_path, timeout=10)
    assert (result.returncode == 0) == valid
    assert binary.read_text() == ("verified" if valid else "previous")


@pytest.mark.parametrize("outcome", ["stale", "disconnect", "switch", "bounce", "drop", "stale_open", "open"])
def test_forget_active_profile_requires_confirmed_replacement(radio, monkeypatch, outcome):
    from unittest.mock import Mock

    saved = [
        dict(name="working", uuid=HOME, ssid=PRIVATE, active=True),
        dict(name="stale", uuid=PHONE, ssid=PRIVATE, active=False),
        dict(name="open", uuid=OPEN, ssid=PRIVATE, active=False),
    ]
    if outcome in ("stale_open", "open"):
        radio.active = OPEN
        if outcome == "open":
            saved[0]["active"] = False
            saved[2]["active"] = True
    monkeypatch.setattr(wifi_service, "get_saved_networks", lambda: saved)
    monkeypatch.setattr(wifi_service, "get_current_wifi_connection",
                        lambda: dict(connected=bool(radio.active), current_ssid=PRIVATE))
    fallback = Mock(return_value=False)
    monkeypatch.setattr(wifi_service, "_start_fallback_ap", fallback)
    monkeypatch.setattr(wifi_service.time, "sleep", lambda _: None)
    changes = []

    def run(cmd, **kwargs):
        if "up" in cmd:
            changes.append(cmd[cmd.index("up"):])
            if HOME in cmd:
                radio.active = HOME if outcome == "drop" else None
            else:
                radio.active = dict(stale=HOME, switch=PHONE, disconnect=None, bounce=PHONE, drop=PHONE)[outcome]
        if "delete" in cmd:
            changes.append(cmd[cmd.index("delete"):])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    command = radio.command

    def probe(*args, **kwargs):
        result = command(*args, **kwargs)
        if outcome in ("bounce", "drop") and radio.active == PHONE and "device" in args:
            radio.active = HOME if outcome == "bounce" else None
        return result

    monkeypatch.setattr(radio, "command", probe)
    monkeypatch.setattr(subprocess, "run", run)
    result = wifi_service.forget_network("working")
    assert result["success"] == (outcome == "switch")
    expected = [] if outcome in ("stale_open", "open") else [["up", "uuid", PHONE, "ifname", "wlan0"]]
    if outcome in ("disconnect", "drop"):
        expected.append(["up", "uuid", HOME, "ifname", "wlan0"])
    if outcome == "drop":
        assert radio.active == HOME
    if outcome == "switch":
        expected.append(["delete", "uuid", HOME])
    assert changes == expected
    assert fallback.call_count == int(outcome == "disconnect")
    if outcome == "disconnect":
        assert "Could not start the fallback AP" in result["message"]


def test_saved_profiles_with_duplicate_names_are_not_deleted(radio, monkeypatch):
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        output = ""
        if "connection" in cmd and "show" in cmd and "-f" in cmd:
            output = "".join(f"{uid}:802-11-wireless:10:saved:name\n" for uid in (PHONE, HOME))
        return subprocess.CompletedProcess(cmd, 0, output, "")

    monkeypatch.setattr(subprocess, "run", run)
    saved = wifi_service.get_saved_networks()
    assert [(n["uuid"], n["active"]) for n in saved] == [(PHONE, False), (HOME, True)]
    assert not wifi_service.forget_network("saved:name")["success"]
    assert all("delete" not in cmd for cmd in commands)


@pytest.mark.parametrize("failure", [
    "gate", "download", "swap", "session", "cleanup", "official", "fallback", "none",
])
def test_setup_interrupted_package_preparation_restores_workers(tmp_path, failure):
    source = (ROOT / "setup_usb.sh").read_text()
    helpers = source[source.index("apt_update_safe()"):source.index("cleanup_old_services()")]
    main = source[source.index("# Legacy units"):source.index("# Ensure hostapd/dnsmasq")]
    main = main.replace("/etc/systemd/system", str(tmp_path))
    helpers = helpers.replace("/var/lib/apt/lists", str(tmp_path / "lists"))
    fixture = """
set -euo pipefail
failure=$1
mkdir stage
export TMPDIR=$PWD/stage
SCRIPT_DIR=$PWD GADGET_DIR=tmp MNT_DIR=tmp TARGET_USER=test POLICY=policy
REQUIRED_PACKAGES=(missing)
systemctl() {
    echo "$*" >> units
    case "$1" in
        is-active) case "${!#}" in
            gadget_web.service|chime_scheduler.timer|chime_scheduler.service|cups-browsed.service|smbd) return 0 ;;
            teslausb-session.service) test -e ready ;;
            *) return 3 ;;
        esac ;;
        enable) [ "$failure" != session ] && touch ready ;;
        start) if [ "$2" = gadget_web.service ] && [ ! -e ready ]; then touch unsafe; fi ;;
    esac
}
python3() { [ "$failure" != gate ] && [ ! -e interrupted ]; }
download() {
    if [ "$1" = curl ]; then
        if [ "$failure" = official ]; then touch "$SCRIPT_DIR/interrupted"; kill -HUP "$$"; fi
        return 1
    fi
    if [ "$failure" = download ] || [ "$failure" = cleanup ]; then touch interrupted; return 1; fi
}
dpkg() { if [ "$1" = --print-architecture ]; then echo arm64; else return 1; fi; }
apt-get() { :; }
rclone() { echo "rclone v1.50.0"; }
install_packages() {
    if [ "$1" = rclone ] && [ "$failure" = fallback ]; then touch interrupted; kill -HUP "$$"; fi
}
sed() { :; }
enable_install_swap() { [ "$failure" != swap ]; }
disable_install_swap() { touch cleaned; [ "$failure" != cleanup ]; }
"""
    result = subprocess.run(["bash", "-c", helpers + fixture + main, "setup", failure],
                            cwd=tmp_path, text=True, capture_output=True, timeout=5)
    assert (result.returncode == 0) == (failure == "none"), result.stderr
    units = (tmp_path / "units").read_text().splitlines()
    assert not (tmp_path / "unsafe").exists()
    assert "start chime_scheduler.service" not in units
    assert not list((tmp_path / "stage").iterdir())
    if failure in ("official", "fallback"):
        assert (tmp_path / "interrupted").exists()
    for unit in ("gadget_web.service", "chime_scheduler.timer"):
        if failure not in ("session", "none") and f"stop {unit}" in units:
            assert units.index("enable --now teslausb-session.service") < units.index(f"start {unit}")
        else:
            assert f"start {unit}" not in units
    if failure in ("download", "swap", "cleanup", "none"):
        assert "start smbd" in units and "start cups-browsed.service" in units
    assert "start nmbd" not in units
    if failure == "download":
        assert (tmp_path / "interrupted").exists() and (tmp_path / "cleaned").exists()


@pytest.mark.parametrize("mode", ["existing", "refused", "busy", "normal"])
def test_setup_removes_only_its_inactive_temporary_swap(tmp_path, mode):
    source = (ROOT / "setup_usb.sh").read_text()
    helpers = source[source.index("enable_install_swap()"):source.index("stop_nonessential_services()")]
    swap_dir = tmp_path / "swap"
    swap_dir.mkdir()
    old = swap_dir / "teslausb_pkg.swap"
    old.write_text("previous")
    helpers = helpers.replace("/var/swap", str(swap_dir))
    fixture = """
set -eu
mode=$1
old=$2
INSTALL_SWAP=""
swapon() {
    case "$1" in
        --show*) if [ "$mode" = existing ]; then echo "$old"; elif [ -f active ]; then cat active; fi ;;
        *) [ "$mode" != refused ] || return 1; echo "$1" > active ;;
    esac
}
swapoff() { [ "$mode" != busy ] && rm -f active; }
fallocate() { :; }
dd() { return 1; }
mkswap() { :; }
enable_install_swap || [ "$mode" = refused ]
disable_install_swap || [ "$mode" = busy ]
"""
    subprocess.run(["bash", "-c", helpers + fixture, "swap", mode, str(old)],
                   cwd=tmp_path, check=True, capture_output=True, timeout=5)
    assert old.read_text() == "previous"
    remaining = set(swap_dir.iterdir()) - {old}
    if mode == "busy":
        assert remaining == {Path((tmp_path / "active").read_text().strip())}
    else:
        assert not remaining


@pytest.mark.parametrize("case", [
    "duplicate", "open", "other_uuid", "exact", "stale_active", "already_active", "changed_security",
])
def test_manual_connect_uses_one_secured_uuid(radio, monkeypatch, case):
    from types import SimpleNamespace
    from services import ap_service

    name = "shared"
    uid = OPEN if case == "open" else PHONE
    saved = [dict(name=name, uuid=uid, active=case in ("already_active", "stale_active"))]
    if case == "duplicate":
        saved.insert(0, dict(name=name, uuid=OPEN, active=False))
    if case == "already_active":
        radio.active = PHONE
    monkeypatch.setattr(wifi_service, "get_saved_networks", lambda: saved)
    modes, results, activations = [], [], []
    monkeypatch.setattr(ap_service, "ap_status", lambda: dict(ap_active=True, force_mode="force_on"))
    monkeypatch.setattr(wifi_service, "_set_runtime_force_mode", modes.append)
    monkeypatch.setattr(wifi_service, "_save_wifi_status", results.append)
    monkeypatch.setattr(wifi_service, "_wlan0_has_ipv4", lambda: True)
    ticks = iter(range(0, 1000, 5))
    monkeypatch.setattr(wifi_service, "time", SimpleNamespace(
        monotonic=lambda: next(ticks), sleep=lambda _: None))

    command = radio.command

    def probe(*args, **kwargs):
        if args[-2:] == ("id", name):
            return "".join(command(*args[:-2], "uuid", entry["uuid"], **kwargs) for entry in saved)
        return command(*args, **kwargs)

    monkeypatch.setattr(radio, "command", probe)

    def ap_down(**kwargs):
        if case == "changed_security":
            monkeypatch.setattr(radio, "command", lambda *a, **kw: "")
        return True

    def run(cmd, **kwargs):
        if "up" in cmd:
            activations.append(cmd[cmd.index("up") + 1:])
            radio.active = OPEN if case in ("duplicate", "other_uuid") else uid
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{name}:wlan0\n")

    def inline_worker(target, args, **kwargs):
        return SimpleNamespace(start=lambda: target(*args))

    monkeypatch.setattr(wifi_service, "_wait_for_ap_down", ap_down)
    monkeypatch.setattr(wifi_service, "threading", SimpleNamespace(Thread=inline_worker))
    monkeypatch.setattr(subprocess, "run", run)
    response = wifi_service.connect_to_network(name)
    assert not wifi_service._CONNECT_LOCK.locked()
    if case in ("duplicate", "open", "already_active"):
        assert response["started"] is False
        assert response["success"] is (case == "already_active")
        assert not modes and not activations
    else:
        assert response["started"] is True
        assert modes == ["force_off", "force_on"]
        assert results[0]["success"] is (case in ("exact", "stale_active"))
        expected = [] if case == "changed_security" else [["uuid", PHONE, "ifname", "wlan0"]]
        assert activations == expected
