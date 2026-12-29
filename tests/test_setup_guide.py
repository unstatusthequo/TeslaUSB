"""Disposable installer fixtures. Never run package, mount or service steps."""
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from scripts import setup_guide as guide
from helpers import config_updater
from services import network_policy, trusted_wifi

ROOT = Path(__file__).parents[1]
SMB = "fake'$HOME$(false)!"
AP = 'fake"wifi$test'
ANSWERS = [SMB, SMB, "", "Example", AP, AP, "", "yes"]


@pytest.fixture
def card(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    shutil.copyfile(ROOT / "config.yaml", path)
    path.with_suffix(".yaml.previous").write_text("prior")
    monkeypatch.setattr(guide, "ROOT", tmp_path)
    monkeypatch.setattr(config_updater, "CONFIG_YAML", path)
    monkeypatch.setattr(network_policy, "require_unmetered", lambda: SimpleNamespace(uuid="test"))
    monkeypatch.setattr(trusted_wifi, "identity", lambda uid: ("profile", "Synthetic"))
    monkeypatch.setattr(guide.sys, "argv", ["setup_guide.py"])
    return path


def respond(monkeypatch, answers, stop=EOFError):
    items = iter(answers)

    def reply(prompt):
        value = next(items, None)
        if value is None:
            raise stop
        return value

    monkeypatch.setattr("builtins.input", reply)
    monkeypatch.setattr(guide.getpass, "getpass", reply)


def snapshot(card):
    return {p.name: p.read_bytes() for p in card.parent.iterdir()}


def test_fresh_then_enter(card, monkeypatch, capsys):
    original = card.read_bytes()
    respond(monkeypatch, ANSWERS)
    guide.main()
    saved = yaml.safe_load(card.read_bytes())
    assert card.with_suffix(".yaml.previous").read_bytes() == original
    assert saved["network"]["samba_password"] == SMB
    assert saved["offline_ap"]["passphrase"] == AP
    assert saved["offline_ap"]["ssid"] == "Example"
    assert saved["setup"] == yaml.safe_load(original)["setup"]
    before = snapshot(card)
    monkeypatch.setattr(config_updater, "update_config_yaml", lambda patch: pytest.fail("unexpected write"))
    respond(monkeypatch, [""] * 5 + ["yes"])
    guide.main()
    assert snapshot(card) == before
    out, err = capsys.readouterr()
    assert SMB not in out + err and AP not in out + err
    assert "Synthetic" in out and "password unchanged" in out and "password changed" in out


@pytest.mark.parametrize("index", range(len(ANSWERS)))
@pytest.mark.parametrize("stop", [EOFError, KeyboardInterrupt])
def test_cancel_every_question(card, monkeypatch, index, stop):
    before = snapshot(card)
    respond(monkeypatch, ANSWERS[:index], stop)
    with pytest.raises(SystemExit):
        guide.main()
    assert snapshot(card) == before


@pytest.mark.parametrize("answer", ["", "y", "no", "anything"])
def test_summary_requires_yes(card, monkeypatch, answer):
    before = snapshot(card)
    respond(monkeypatch, ANSWERS[:-1] + [answer])
    with pytest.raises(SystemExit):
        guide.main()
    assert snapshot(card) == before


def test_disable_optional_drives_and_interrupt_rerun(card, monkeypatch):
    respond(monkeypatch, [SMB, SMB, "n", "n", "yes"])
    guide.main()
    data = yaml.safe_load(card.read_bytes())
    assert not data["offline_ap"]["enabled"] and not data["disk_images"]["music_enabled"]
    before = snapshot(card)
    respond(monkeypatch, ["", "y", ""], KeyboardInterrupt)
    with pytest.raises(SystemExit):
        guide.main()
    assert snapshot(card) == before


def test_existing_media(card, monkeypatch, capsys):
    for key in ("cam_name", "lightshow_name", "music_name"):
        (card.parent / yaml.safe_load(card.read_bytes())["disk_images"][key]).write_bytes(b"media")
    respond(monkeypatch, [SMB, SMB, "n", "yes"])
    guide.main()
    assert capsys.readouterr().out.count("Keeping existing") == 3
    assert [p.read_bytes() for p in card.parent.glob("*.img")] == [b"media"] * 3


def test_reject_defaults_short_mismatch_and_long(card, monkeypatch, capsys):
    respond(monkeypatch, ["", "tesla", "short", SMB, AP, SMB, SMB, "y", "", "", "teslausb1234",
                          "x" * 64, AP, AP, "n", "yes"])
    guide.main()
    out, err = capsys.readouterr()
    assert out.count("Defaults are unsafe") == 6 and "Passwords differ" in out
    assert not any(value in out + err for value in (SMB, AP, "teslausb1234"))
    assert yaml.safe_load(card.read_bytes())["offline_ap"]["passphrase"] == AP


@pytest.mark.parametrize("failure", ["previous", "live", "sync", "published", "concurrent"])
def test_save_failure(card, monkeypatch, failure, capsys):
    original = card.read_bytes()
    replace = os.replace

    def fail_replace(src, dst):
        if (failure == "previous" and dst.suffix == ".previous") or (failure == "live" and dst == card):
            raise OSError(SMB)
        replace(src, dst)

    if failure == "concurrent":
        update = config_updater.update_config_yaml

        def concurrent(patch):
            card.write_bytes(original + b"\nother: true\n")
            update(patch)

        monkeypatch.setattr(config_updater, "update_config_yaml", concurrent)
    monkeypatch.setattr(os, "replace", fail_replace)
    if failure in ("sync", "published"):
        def fail_sync(directory):
            if failure == "sync" or card.read_bytes() != original:
                raise OSError(AP)

        monkeypatch.setattr(config_updater, "sync_directory", fail_sync)
    respond(monkeypatch, ANSWERS)
    with pytest.raises(SystemExit) as error:
        guide.main()
    if failure == "published":
        assert yaml.safe_load(card.read_bytes())["network"]["samba_password"] == SMB
    else:
        assert card.read_bytes() == original + (b"\nother: true\n" if failure == "concurrent" else b"")
    assert not list(card.parent.glob(".settings-*"))
    assert card.with_suffix(".yaml.previous").read_bytes() == (original if failure in ("live", "sync", "published") else b"prior")
    out, err = capsys.readouterr()
    assert SMB not in out + err + str(error.value) and AP not in out + err + str(error.value)


@pytest.mark.parametrize("case", ["ok", "swap", "low", "legacy", "root", "missing", "unsupported", "bookworm"])
def test_preflight(card, monkeypatch, case, capsys):
    monkeypatch.setattr(guide.platform, "freedesktop_os_release",
                        lambda: {"ID": "debian", "VERSION_ID": {"unsupported": "11", "bookworm": "12"}.get(case, "13")})
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "example")

    def account(user):
        if case == "missing":
            raise KeyError
        return SimpleNamespace(pw_uid=0 if case == "root" else 1000, pw_name=user)

    monkeypatch.setattr(guide.pwd, "getpwnam", account)
    monkeypatch.setattr(shutil, "disk_usage", lambda root: SimpleNamespace(free=1 if case == "low" else 2**37))
    monkeypatch.setattr(guide, "Path", lambda name: card.parent / Path(name).name)
    if case in ("swap", "legacy"):
        (card.parent / "swap").touch()
    if case == "legacy":
        (card.parent / "swap.old").touch()
    before = snapshot(card)
    if case in ("ok", "swap"):
        guide.preflight()
        if case == "swap":
            assert "Found " in capsys.readouterr().out
    else:
        with pytest.raises(SystemExit):
            guide.preflight()
    assert before == snapshot(card)


@pytest.fixture
def installer(tmp_path):
    """Only the installer prefix, with a fake sudo user, disk and network."""
    scripts = tmp_path / "scripts"
    web = scripts / "web"
    (web / "helpers").mkdir(parents=True)
    (web / "services").mkdir()
    for name in ("config.yaml", "scripts/config.sh", "scripts/web/config.py",
                 "scripts/web/helpers/config_yaml.py", "scripts/web/helpers/config_updater.py"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    (web / "services/network_policy.py").write_text(
        "from types import SimpleNamespace\n"
        "if __name__ == '__main__': open('gate', 'w').close()\n"
        "def require_unmetered(): return SimpleNamespace(uuid='fake')\n")
    (web / "services/trusted_wifi.py").write_text("def identity(uid): return ('fake', 'Example')\n")
    script = (ROOT / "setup_usb.sh").read_text()
    source = script[:script.index("# Install prerequisites (only")]
    source = source[:source.index("prepare_memory()")] + "prepare_memory() { echo approved; }\n" + source[source.index("GUIDED=0"):]
    (tmp_path / "setup_usb.sh").write_text('echo start >> runs\n' + source + (
        'echo "plan=$SKIP_IMAGE_CREATION $NEED_CAM_IMAGE $NEED_LIGHTSHOW_IMAGE $NEED_MUSIC_IMAGE '
        '$P1_MB $P2_MB $P3_MB"\n'))
    fake = """
from types import SimpleNamespace
platform.freedesktop_os_release = lambda: dict(ID="debian", VERSION_ID="13")
os.geteuid = lambda: 0
pwd.getpwnam = lambda user: SimpleNamespace(pw_uid=1000, pw_name=user, pw_dir=str(ROOT))
shutil.disk_usage = lambda path: SimpleNamespace(free=int(os.environ["FREE"]))
"""
    (scripts / "setup_guide.py").write_text(Path(guide.__file__).read_text().replace(
        "def preflight():", fake + "def preflight():").replace('Path("/', 'ROOT / Path("'))
    for name, body in {
        "df": 'echo "$FREE"',
        "id": "echo 1000",
        "stat": 'if [ "$1" = --format=%s ]; then echo 1073741824; else echo 0; fi',
        "blkid": "echo vfat",
        "yq": '''python3 -c 'import json,sys,yaml; print(json.dumps(yaml.safe_load(open(sys.argv[1]))))' "$3" | jq -r "$2"''',
        "apt-get": "exit 99",
    }.items():
        path = tmp_path / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)
    return tmp_path


@pytest.mark.parametrize("inputs", ["", "\n", "\n\n", "\n\n\n", "\n\n\n\n", "\n\n\n\nn\n",
                                    "\n\n\n200G\ny\n", "\n\n\n0G\ny\n", "bad\n", "low"])
def test_sizing_refusal(installer, inputs):
    source = (installer / "setup_usb.sh").read_text()
    sizing = source[source.index("# Source the configuration file"):]
    result = subprocess.run(["bash", "-eu", "-c", "SCRIPT_DIR=$PWD; GUIDED=1; prepare_memory() { echo approved; }\n" + sizing],
                            cwd=installer, text=True, capture_output=True, input=inputs if inputs != "low" else "\n",
                            env=environment(installer, 54 if inputs == "low" else 128), timeout=10)
    assert result.returncode
    assert all(line.startswith(("Choose at least", "Invalid size")) for line in result.stderr.splitlines())
    assert "approved" not in result.stdout


def snapshot_files(folder):
    return {p.name: p.read_bytes() for p in folder.glob("config.yaml*")}


def environment(folder, gib):
    return dict(os.environ, PATH=f"{folder}:{Path(guide.sys.executable).parent}:{os.environ['PATH']}",
                FREE=str(int(gib * 2**30)), SUDO_USER="example")


@pytest.mark.parametrize("scenario", ["fresh", "decline", "existing", "partial", "tight", "preset", "retry"])
def test_terminal_install(installer, scenario):
    import pty
    import select
    import time

    original = snapshot_files(installer)
    saved = yaml.safe_load(original["config.yaml"])
    if scenario == "preset":
        saved["setup"].update(part1_size="010G", part2_size="08G", part3_size="0512M", reserve_size="09G")
        (installer / "config.yaml").write_text(yaml.safe_dump(saved))
        original = snapshot_files(installer)
    if scenario == "partial":
        saved["disk_images"]["cam_name"] = None
        del saved["disk_images"]["lightshow_name"]
        (installer / "config.yaml").write_text(yaml.safe_dump(saved))
        original = snapshot_files(installer)
    media = []
    if scenario in ("existing", "partial"):
        for drive in (["cam"] if scenario == "partial" else ["cam", "music", "lightshow"]):
            image = installer / (saved["disk_images"][drive + "_name"] or "usb_cam.img")
            image.write_bytes(b"kept")
            media.append(image)
    prompts = [("required): ", SMB), ("Repeat to confirm: ", SMB), ("[Y/n] ", ""),
               ("Wi-Fi name ['TeslaUSB']: ", ""), ("required): ", AP), ("Repeat to confirm: ", AP)]
    if scenario != "existing":
        prompts.append(("[Y/n] ", ""))
    prompts.append(("Type yes to proceed: ", "yes"))
    if scenario != "existing":
        if scenario != "preset":
            os_prompt = "default 5G): "
            light = "Lightshow size (default 10G): "
            if scenario == "retry":
                prompts.extend([(os_prompt, "0G"), (os_prompt, "bad"), (os_prompt, ""),
                                (light, "1M"), (light, "10GB")])
            else:
                prompts.append((os_prompt, ""))
            prompts.extend([(light, ""), ("Music size (default " + ("16G" if scenario == "tight" else "32G") + "): ", "")])
            if scenario != "partial":
                prompts.append(("TeslaCam size (default " + ("16G" if scenario == "tight" else "31G") + "): ", ""))
        prompts.append(("Proceed with these sizes? [y/N]: ", "n" if scenario == "decline" else "y"))

    master, slave = pty.openpty()
    output = b""
    try:
        with subprocess.Popen(["bash", "setup_usb.sh"], cwd=installer, stdin=slave, stdout=slave,
                              stderr=slave, env=environment(installer, 97 if scenario == "tight" else 128), start_new_session=True) as proc:
            try:
                offset = 0
                for prompt, answer in prompts:
                    while prompt.encode() not in output[offset:]:
                        assert select.select([master], [], [], 4)[0], output
                        data = os.read(master, 8192)
                        assert data and len(output) < 32768, (prompt, output[-200:])
                        output += data
                    offset = len(output)
                    os.write(master, (answer + "\n").encode())
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if select.select([master], [], [], 0.1)[0]:
                        data = os.read(master, 8192)
                        if not data:
                            break
                        output += data
                    elif proc.poll() is not None:
                        break
                proc.wait(timeout=3)
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        os.close(master)
        os.close(slave)
    assert SMB.encode() not in output and AP.encode() not in output
    assert b"Delete ALL" not in output
    assert output.count(b"plan=") == int(scenario != "decline")
    assert (installer / "runs").read_text().splitlines() == ["start"]
    assert all(p.read_bytes() == b"kept" for p in media)
    if scenario == "decline":
        assert proc.returncode and snapshot_files(installer)["config.yaml.previous"] == original["config.yaml"]
        assert yaml.safe_load((installer / "config.yaml").read_bytes())["network"]["samba_password"] == SMB
        assert b"approved" not in output
    else:
        assert proc.returncode == 0, output
        assert b"approved" in output
        if scenario in ("fresh", "retry"):
            assert b"plan=0 1 1 1 31744 10240 32768" in output
            assert b"archive: 5120 MiB" in output and b"archive: 51200 MiB" in output
        elif scenario == "partial":
            assert b"plan=0 0 1 1 1024 10240 32768" in output
            assert b"archive: 35840 MiB" in output
        elif scenario == "tight":
            assert b"plan=0 1 1 1 16384 10240 16384" in output
        elif scenario == "preset":
            assert b"plan=0 1 1 1 10240 8192 512" in output
        else:
            assert b"plan=1 0 0 0 1024 1024 1024" in output
        assert snapshot_files(installer)["config.yaml.previous"] == original["config.yaml"]


@pytest.mark.parametrize("failure", [False, True])
def test_file_sharing_stdin_only(installer, failure):
    path = installer / "config.yaml"
    config = yaml.safe_load(path.read_bytes())
    config["network"]["samba_password"] = SMB
    config["offline_ap"]["passphrase"] = AP
    path.write_text(yaml.safe_dump(config))
    source = (ROOT / "setup_usb.sh").read_text()
    setup = source[source.index("# Add user to Samba"):source.index("# Backup smb.conf")]
    fixture = """
set -euo pipefail
GUIDED=1
source scripts/config.sh
sudo() {
    echo "$@"
    IFS= read -r first
    IFS= read -r second
    [[ $first == "$SAMBA_PASS" && $second == "$SAMBA_PASS" ]] || exit 23
    return "$RESULT"
}
printf '%s\\n' "$SAMBA_PASS" "$OFFLINE_AP_PASSPHRASE" > received
"""
    result = subprocess.run(["bash", "-c", f"RESULT={int(failure)}\n" + fixture + setup + "echo done"], cwd=installer,
                            env=environment(installer, 128), capture_output=True, text=True, timeout=5)
    assert (installer / "received").read_text().splitlines() == [SMB, AP]
    assert result.returncode == int(failure)
    assert "smbpasswd -s -a pi" in result.stdout
    assert ("done" in result.stdout) != failure
    assert SMB not in result.stdout + result.stderr and AP not in result.stdout + result.stderr


def test_next_steps():
    source = (ROOT / "setup_usb.sh").read_text()
    summary = source[source.index('echo "Installation complete.'):source.index('echo " - gadget auto-present')]
    fixture = """
WEB_PORT=80
GADGET_DIR=/example
hostname() { if [[ $1 == -s ]]; then echo example; else echo "192.0.2.1 2001:db8::1 fe80::1"; fi; }
"""
    output = subprocess.check_output(["bash", "-ec", fixture + summary], text=True)
    for address in ("example.local", "192.0.2.1", "[2001:db8::1]"):
        assert f"http://{address}/" in output
    assert "fe80" not in output
    fallback = subprocess.check_output(["bash", "-ec", fixture + "hostname() { return 1; }\n" + summary], text=True)
    assert "teslausb.local/" in fallback
    assert "sudo python3 scripts/web/incident.py setup" in output and "Settings" in output


@pytest.mark.parametrize("drive", ["cam", "lightshow", "music"])
@pytest.mark.parametrize("guided", [0, 1])
def test_image_creation_never_replaces_media(tmp_path, drive, guided):
    source = (ROOT / "setup_usb.sh").read_text()
    helper = source[source.index("create_sparse_image()"):source.index("# Create TeslaCam image")]
    image = tmp_path / (drive + ".img")
    cmd = ["bash", "-ec", helper + f'\nGUIDED={guided}; create_sparse_image "$1" 1', "fixture", image]
    subprocess.run(cmd, check=True, timeout=5)
    assert image.stat().st_size == 1024**2
    image.write_bytes(b"kept")
    assert subprocess.run(cmd, capture_output=True, timeout=5).returncode
    assert image.read_bytes() == b"kept"
    image.unlink()
    image.symlink_to(tmp_path / "missing")
    assert subprocess.run(cmd, capture_output=True, timeout=5).returncode
    assert not image.exists()


@pytest.mark.parametrize("guided", [0, 1])
def test_failed_swap_activation_keeps_preexisting_file(tmp_path, guided):
    script = (ROOT / "setup_usb.sh").read_text()
    start = script.index("    # Try to use any existing swapfile")
    create = script[start:script.index('  echo "  Swap already active:', start)]
    create = create[:create.rindex("  else")]
    cleanup = swap_cleanup(script)
    swap = tmp_path / "swapfile"
    swap.write_bytes(b"existing")
    fixture = """
set -eu
GUIDED=1
SWAP_FILE=other
CREATED_SWAPFILE=0
swapon() { return 1; }
swapoff() { touch attempted-removal; }
dd() { [[ " $* " == *" conv=excl "* ]] || touch attempted-overwrite; return 1; }
prepare() {
""" + create + "\n}\nprepare\n" + cleanup
    subprocess.run(["bash", "-c", fixture.replace("GUIDED=1", f"GUIDED={guided}").replace("/swapfile", str(swap))], cwd=tmp_path,
                   check=True, capture_output=True, timeout=5)
    assert swap.read_bytes() == b"existing"
    assert list(tmp_path.iterdir()) == [swap]


@pytest.mark.parametrize("free", [32*1024, 54*1024, 55*1024+2, 55*1024+100, 55*1024+1535, "link", "custom"])
def test_block_before_network(installer, free):
    import pty

    if isinstance(free, str):
        name = "usb_cam.img"
        if free == "custom":
            name = "custom.img"
            path = installer / "config.yaml"
            path.write_text(path.read_text().replace("usb_cam.img", name))
        (installer / name).symlink_to("absent")
        free = 128*1024
    (installer / "scripts/web/services/network_policy.py").write_text(
        "open('gate', 'w').close()\nraise SystemExit(99)\n")
    before = snapshot_files(installer)
    master, slave = pty.openpty()
    try:
        result = subprocess.run(["bash", "setup_usb.sh"], cwd=installer, stdin=slave, stdout=slave,
                                env=environment(installer, free / 1024),
                                stderr=subprocess.PIPE, timeout=4)
    finally:
        os.close(master)
        os.close(slave)
    assert result.returncode and not (installer / "gate").exists()
    assert b"archive_reserve_size" in result.stderr or b"image path" in result.stderr
    assert snapshot_files(installer) == before


@pytest.mark.parametrize("value", [None, "missing", """a' "$HOME$(touch bad)\\z"""])
def test_config_to_hostapd(installer, value):
    path = installer / "config.yaml"
    config = yaml.safe_load(path.read_bytes())
    for section, key in [("network", "samba_password"), ("offline_ap", "ssid"), ("offline_ap", "passphrase"),
                         ("disk_images", "cam_name"), ("disk_images", "music_name"), ("disk_images", "lightshow_name")]:
        if value == "missing":
            del config[section][key]
        elif not key.endswith("_name") or value is None:
            config[section][key] = value
    path.write_text(yaml.safe_dump(config))
    monitor = (ROOT / "scripts/wifi-monitor.sh").read_text()
    fixture = """
source scripts/config.sh
printf '%s\\n' "$SAMBA_PASS" "$OFFLINE_AP_SSID" "$OFFLINE_AP_PASSPHRASE" > received
printf '%s\\n' "$IMG_CAM" "$IMG_LIGHTSHOW" "$IMG_MUSIC" > paths
HOSTAPD_CONF=ap.conf
cat() { printf '%s\\n' "$@" >&2; command cat "$@"; }
""" + monitor[monitor.index("AP_SSID="):monitor.index("AP_IPV4_CIDR=")] + monitor[
        monitor.index("write_hostapd_conf()"):monitor.index("write_dnsmasq_conf()")] + "write_hostapd_conf uap0"
    result = subprocess.run(["bash", "-euc", fixture], cwd=installer, env=environment(installer, 128),
                            text=True, capture_output=True, check=True)
    expected = "" if value in (None, "missing") else value
    assert (installer / "received").read_text().splitlines() == [expected]*3
    assert (installer / "paths").read_text().splitlines() == [
        str(installer.resolve() / f"usb_{key}.img") for key in ("cam", "lightshow", "music")]
    if expected:
        lines = (installer / "ap.conf").read_text().splitlines()
        assert f"ssid={expected}" in lines and f"wpa_passphrase={expected}" in lines
        assert expected not in result.stdout + result.stderr and not (installer / "bad").exists()


@pytest.mark.parametrize("ssid", [None, "   ", "  Example  "])
def test_wifi_validation(card, monkeypatch, ssid):
    data = yaml.safe_load(card.read_bytes())
    data["offline_ap"]["ssid"] = ssid
    data["disk_images"]["cam_name"] = None
    del data["disk_images"]["lightshow_name"]
    (card.parent / "usb_music.img").touch()
    card.write_text(yaml.safe_dump(data))
    names = [""] if ssid and ssid.strip() else ["", "é"*17, " Example "]
    respond(monkeypatch, [SMB, SMB, "y", *names, "é"*8, AP, AP, "yes"])
    guide.main()
    saved = yaml.safe_load(card.read_bytes())["offline_ap"]
    assert saved["ssid"] == "Example" and saved["passphrase"] == AP


def test_wpa_ascii_only(monkeypatch):
    respond(monkeypatch, ["é"*8, "é"*8, "~"*63, "~"*63])
    assert guide.password("Wi-Fi", None, "teslausb1234", 63) == "~"*63


def test_reusable_settings(monkeypatch):
    config = {"a": {"b": {"c": 1}}, "other": None}
    answers = {"a.b.c": True, "other.field": False, "missing.field": "new"}
    assert guide.changed_settings({"flag": 1}, {"flag": True}) == {"flag": True}
    assert guide.changed_settings(config, answers) == answers
    writes = []
    monkeypatch.setattr(config_updater, "update_config_yaml", lambda patch: writes.append(patch(config)))
    guide.save_changed_settings(config, answers)
    assert writes == [answers]


def swap_cleanup(script):
    cleanup = script[script.index("# Clean up temporary swapfile"):]
    return cleanup[:cleanup.index("fi\n")+3]


@pytest.mark.parametrize("created,configured,keep", [(1, True, True), (0, False, True), (1, False, False)])
def test_swap_ownership(tmp_path, created, configured, keep):
    script = (ROOT / "setup_usb.sh").read_text()
    cleanup = swap_cleanup(script)
    swap = tmp_path / "swapfile"
    swap.touch()
    fixture = 'swapoff() { :; }\nGUIDED=0\nCREATED_SWAPFILE=$1\nSWAP_FILE=$2\n'
    subprocess.run(["bash", "-eu", "-c", fixture + cleanup.replace("/swapfile", str(swap)),
                    "fixture", str(created), swap if configured else "elsewhere"], check=True)
    assert swap.exists() == keep


def test_keep_existing_chime(tmp_path):
    (tmp_path / "Chimes").mkdir()
    dest = tmp_path / "Chimes/example.wav"
    dest.write_bytes(b"original")
    wav = tmp_path / dest.name
    wav.write_bytes(b"new")
    script = (ROOT / "setup_usb.sh").read_text()
    migrate = script[script.index("MIGRATED_COUNT=0"):script.index("if [ $MIGRATED_COUNT")]
    subprocess.run(["bash", "-euc", 'GUIDED=0; TEMP_MOUNT=$1\n' + migrate, "fixture", tmp_path], check=True)
    assert dest.read_bytes() == b"original" and wav.read_bytes() == b"new"


@pytest.mark.parametrize("confirm", ["y", "n"])
def test_missing_gadget_directory(installer, confirm):
    gadget = installer / "storage" / "new"
    with (installer / "scripts/config.sh").open("a") as config:
        config.write('\nGADGET_DIR="$PWD/storage/new"\n')
    (installer / "df").write_text('#!/bin/sh\ntest "$3" = "$PWD" || exit 9\necho "$FREE"\n')
    source = (installer / "setup_usb.sh").read_text()
    sizing = source[source.index("# Source the configuration file"):]
    run = subprocess.run(["bash", "-euc", "set -o pipefail; SCRIPT_DIR=$PWD; GUIDED=1; prepare_memory() { :; }\n" + sizing],
                         input="\n"*4 + confirm + "\n", cwd=installer, text=True, capture_output=True,
                         env=environment(installer, 128), timeout=5)
    assert "Remaining for OS" in run.stdout
    assert (run.returncode == 0) == gadget.is_dir() == (confirm == "y")


def test_minimum_with_custom_reserves(card, monkeypatch):
    directory = card.parent / "missing" / "gadget"
    config = {"setup": {"reserve_size": "08G", "archive_reserve_size": "1G"},
              "disk_images": {"music_enabled": False}}

    def usage(path):
        assert path == card.parent
        return SimpleNamespace(free=10 * guide.GIB)

    monkeypatch.setattr(shutil, "disk_usage", usage)
    guide.check_space(directory, config)
    config["disk_images"]["music_enabled"] = True
    with pytest.raises(SystemExit, match="archive_reserve_size"):
        guide.check_space(directory, config)
    assert not directory.exists()
