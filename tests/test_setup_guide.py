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
    monkeypatch.setattr(guide.subprocess, "run", lambda *a, **kw: None)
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


@pytest.mark.parametrize("failure", ["previous", "live", "sync", "published", "concurrent", "sizes"])
def test_save_failure(card, monkeypatch, failure, capsys):
    original = card.read_bytes()
    replace = os.replace

    def fail_replace(src, dst):
        if (failure == "previous" and dst.suffix == ".previous") or (failure == "live" and dst == card):
            raise OSError(SMB)
        replace(src, dst)

    def sizing(*args, **kwargs):
        if failure == "sizes":
            raise subprocess.CalledProcessError(1, "sizes")
        if failure == "concurrent":
            card.write_bytes(original + b"\nother: true\n")

    monkeypatch.setattr(guide.subprocess, "run", sizing)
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


@pytest.mark.parametrize("case", ["ok", "swap", "low", "legacy", "root", "missing", "unsupported"])
def test_preflight(card, monkeypatch, case, capsys):
    monkeypatch.setattr(guide.platform, "freedesktop_os_release",
                        lambda: {"ID": "debian", "VERSION_ID": "11" if case == "unsupported" else "13"})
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
    """Only the read-only installer prefix, with a fake sudo user, disk and network."""
    scripts = tmp_path / "scripts"
    web = scripts / "web"
    (web / "helpers").mkdir(parents=True)
    (web / "services").mkdir()
    for name in ("config.yaml", "scripts/config.sh", "scripts/web/config.py",
                 "scripts/web/helpers/config_yaml.py", "scripts/web/helpers/config_updater.py"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    (web / "services/network_policy.py").write_text(
        "from types import SimpleNamespace\ndef require_unmetered(): return SimpleNamespace(uuid='fake')\n")
    (web / "services/trusted_wifi.py").write_text("def identity(uid): return ('fake', 'Example')\n")
    script = (ROOT / "setup_usb.sh").read_text()
    source = script[:script.index("# Install prerequisites (only")]
    source = source[:source.index("prepare_memory()")] + "prepare_memory() { echo approved; }\n" + source[source.index("GUIDED=0"):]
    (tmp_path / "setup_usb.sh").write_text(source + 'echo "plan=$PLAN"\n')
    (scripts / "setup_guide.py").write_text(Path(guide.__file__).read_text().replace(
        "            preflight()", "            pass"))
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
    before = snapshot_files(installer)
    result = subprocess.run(["bash", "setup_usb.sh", "--guided-sizes", "true"], cwd=installer,
                            text=True, capture_output=True, input=inputs if inputs != "low" else "\n",
                            env=environment(installer, 54 if inputs == "low" else 128), timeout=10)
    assert result.returncode and (not result.stderr or "Invalid size format" in result.stderr)
    assert "Proceeding..." not in result.stdout
    assert snapshot_files(installer) == before


def snapshot_files(folder):
    return {p.name: p.read_bytes() for p in folder.glob("config.yaml*")}


def environment(folder, gib):
    return dict(os.environ, PATH=f"{folder}:{Path(guide.sys.executable).parent}:{os.environ['PATH']}",
                FREE=str(gib * 2**30), SUDO_USER="example")


@pytest.mark.parametrize("scenario", ["fresh", "decline", "existing", "partial"])
def test_terminal_install(installer, scenario):
    import pty
    import select
    import time

    original = snapshot_files(installer)
    saved = yaml.safe_load(original["config.yaml"])
    media = []
    if scenario in ("existing", "partial"):
        for drive in (["cam"] if scenario == "partial" else ["cam", "music", "lightshow"]):
            image = installer / saved["disk_images"][drive + "_name"]
            image.write_bytes(b"kept")
            media.append(image)
    prompts = [("required): ", SMB), ("Repeat to confirm: ", SMB), ("[Y/n] ", ""),
               ("Wi-Fi name ['TeslaUSB']: ", ""), ("required): ", AP), ("Repeat to confirm: ", AP)]
    if scenario != "existing":
        prompts.append(("[Y/n] ", ""))
    prompts.append(("Type yes to proceed: ", "yes"))
    if scenario != "existing":
        prompts.extend([("default 5G): ", ""), ("Lightshow size (default 10G): ", ""),
                        ("Music size (default 32G): ", "")])
        if scenario != "partial":
            prompts.append(("TeslaCam size (default 31G): ", ""))
        prompts.append(("Proceed with these sizes? [y/N]: ", "n" if scenario == "decline" else "y"))

    master, slave = pty.openpty()
    output = b""
    try:
        with subprocess.Popen(["bash", "setup_usb.sh"], cwd=installer, stdin=slave, stdout=slave,
                              stderr=slave, env=environment(installer, 128), start_new_session=True) as proc:
            try:
                offset = 0
                for prompt, answer in prompts:
                    while prompt.encode() not in output[offset:]:
                        assert select.select([master], [], [], 4)[0], output
                        output += os.read(master, 8192)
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
    assert all(p.read_bytes() == b"kept" for p in media)
    if scenario == "decline":
        assert proc.returncode and snapshot_files(installer) == original
        assert b"approved" not in output
    else:
        assert proc.returncode == 0, output
        assert b"approved" in output
        if scenario == "fresh":
            assert b"plan=0 1 1 1 31744 10240 32768" in output
            assert b"archive: 5120 MiB" in output and b"archive: 51200 MiB" in output
        elif scenario == "partial":
            assert b"plan=0 0 1 1" in output
            assert b"archive: 35840 MiB" in output
        else:
            assert b"plan=1 0 0 0" in output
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
    summary = source[source.index('echo "Open the dashboard'):source.index('echo " - gadget auto-present')]
    fixture = """
WEB_PORT=80
GADGET_DIR=/example
hostname() { if [[ $1 == -s ]]; then echo example; else echo "192.0.2.1 2001:db8::1"; fi; }
"""
    output = subprocess.check_output(["bash", "-ec", fixture + summary], text=True)
    for address in ("example.local", "192.0.2.1", "[2001:db8::1]"):
        assert f"http://{address}:80/" in output
    assert "sudo python3 scripts/web/incident.py setup" in output and "Settings" in output


@pytest.mark.parametrize("drive", ["cam", "lightshow", "music"])
def test_image_creation_never_replaces_media(tmp_path, drive):
    source = (ROOT / "setup_usb.sh").read_text()
    helper = source[source.index("create_sparse_image()"):source.index("# Create TeslaCam image")]
    image = tmp_path / (drive + ".img")
    cmd = ["bash", "-ec", helper + '\nGUIDED=1; create_sparse_image "$1" 1', "fixture", image]
    subprocess.run(cmd, check=True, timeout=5)
    assert image.stat().st_size == 1024**2
    image.write_bytes(b"kept")
    assert subprocess.run(cmd, capture_output=True, timeout=5).returncode
    assert image.read_bytes() == b"kept"
    image.unlink()
    image.symlink_to(tmp_path / "missing")
    assert subprocess.run(cmd, capture_output=True, timeout=5).returncode
    assert not image.exists()


def test_failed_swap_activation_keeps_preexisting_file(tmp_path):
    script = (ROOT / "setup_usb.sh").read_text()
    start = script.index("    # Try to use any existing swapfile")
    create = script[start:script.index('  echo "  Swap already active:', start)]
    create = create[:create.rindex("  else")]
    start = script.index("  # Clean up temporary swapfile")
    cleanup = script[start:script.index("  fi", start) + 4]
    swap = tmp_path / "swapfile"
    swap.write_bytes(b"existing")
    fixture = """
set -eu
GUIDED=1
CREATED_SWAPFILE=0
swapon() { return 1; }
swapoff() { touch attempted-removal; }
dd() { [[ " $* " == *" conv=excl "* ]] || touch attempted-overwrite; return 1; }
prepare() {
""" + create + "\n}\nprepare\n" + cleanup
    subprocess.run(["bash", "-c", fixture.replace("/swapfile", str(swap))], cwd=tmp_path,
                   check=True, capture_output=True, timeout=5)
    assert swap.read_bytes() == b"existing"
    assert list(tmp_path.iterdir()) == [swap]
