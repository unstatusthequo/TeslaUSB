import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).parents[1]
pytestmark = pytest.mark.skipif(
    sys.platform != 'linux' or not shutil.which('yq'), reason='requires Debian yq and Linux'
)


def command(path, body):
    path.write_text('#!/bin/bash\n' + body + '\n')
    path.chmod(0o755)


@pytest.fixture
def present(tmp_path):
    scripts = tmp_path / 'scripts'
    helpers = scripts / 'web/helpers'
    helpers.mkdir(parents=True)
    helper = ROOT / 'scripts/web/helpers/image_check.py'
    if helper.exists():
        (helpers / helper.name).write_text(
            helper.read_text().replace('/run/teslausb-', f'{tmp_path}/teslausb-'))
    shutil.copy(ROOT / 'scripts/config.sh', scripts)
    script = (ROOT / 'scripts/present_usb.sh').read_text()
    (tmp_path / 'session').mkdir()
    script = script.replace('/var/lib/teslausb', str(tmp_path / 'session'))
    script = script.replace('/sys/kernel/config', f'{tmp_path}/sys/kernel/config')
    script = script.replace('/sys/class/udc', f'{tmp_path}/sys/class/udc')
    script = script.replace('/mnt/gadget', f'{tmp_path}/mnt')
    script = script.replace('/run/teslausb-', f'{tmp_path}/teslausb-')
    (scripts / 'present_usb.sh').write_text(script)

    config = yaml.safe_load((ROOT / 'config.yaml').read_text())
    config['installation'].update(target_user='root', mount_dir=str(tmp_path / 'mnt'))
    for name in ('cam', 'lightshow', 'music'):
        filename = f'usb_{name}.img'
        config['disk_images'][name + '_name'] = filename
        (tmp_path / filename).write_bytes(bytes(512))
    udc = tmp_path / 'sys/class/udc'
    udc.mkdir(parents=True)
    (udc / 'controller').touch()
    command(tmp_path / 'sudo', '''
case "$1" in
    mkdir) shift; mkdir "$@" || exit 1
           if [[ "$*" == *mass_storage.usb0 ]]; then mkdir -p functions/mass_storage.usb0/lun.0; fi ;;
    tee) if [[ "$2" == UDC ]]; then echo bind >> "$TRACE"; fi; shift; tee "$@" ;;
    ln) shift; ln "$@" ;;
    losetup|blkid|fsck.*) exec "$@" ;;
    nsenter) [[ "$*" != *mountpoint* ]] ;;
    *) exit 0 ;;
esac''')
    command(tmp_path / 'mountpoint', '[[ "$*" == */sys/kernel/config ]]')
    command(tmp_path / 'losetup', 'if [[ "$1" != -j ]]; then echo /dev/null; fi')
    command(tmp_path / 'blkid', 'echo vfat')
    for name in ('sync', 'systemctl', 'systemd-run', 'chown', 'lsmod'):
        command(tmp_path / name, 'exit 0')
    command(tmp_path / 'fsck.vfat', 'printf "%s\\n" "$1" >> "$TRACE"; exit 1')
    trace = tmp_path / 'trace'
    script_env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", TRACE=str(trace))

    def run(*args, enabled=True, previous=None, music=False, rc=0):
        config['disk_images'].update(boot_fsck_enabled=enabled, music_enabled=music)
        if enabled is None:
            del config['disk_images']['boot_fsck_enabled']
        (tmp_path / 'config.yaml').write_text(yaml.safe_dump(config))
        if previous:
            (helpers / 'session.py').write_text(
                f"def status():\n    return {{'result': {previous!r}}}\n")
        result = subprocess.run(['bash', scripts / 'present_usb.sh', *args], env=script_env,
                                cwd=tmp_path, capture_output=True, text=True, timeout=10)
        assert result.returncode == rc, result.stdout + result.stderr
        return (trace.read_text().splitlines() if trace.exists() else []), result.stdout + result.stderr
    return run


@pytest.mark.parametrize('args,previous,enabled,music,expected', [
    (['--boot'], None, True, False, ['-n', '-n', 'bind']),
    (['--boot'], 'interrupted', True, True, ['-n', '-n', '-n', 'bind']),
    (['--boot'], 'invalid', None, False, ['-n', '-n', 'bind']),
    (['--boot'], 'orderly', True, False, ['bind']),
    (['--boot'], 'interrupted', False, False, ['bind']),
    ([], None, True, False, ['-n', '-n', 'bind']),
])
def test_checks_before_bind(present, tmp_path, args, previous, enabled, music, expected):
    trace, output = present(*args, previous=previous, enabled=enabled, music=music)
    assert trace == expected
    result = report(tmp_path)
    assert len(result['checks']) == (3 if music else 2)
    for check in result['checks']:
        assert check['outcome'] == ('errors' if '-n' in expected else 'skipped')
        assert check['reason'] and check['elapsed_ms'] >= 0
        assert str(check['outcome']) in output


def report(tmp_path):
    return json.loads((tmp_path / 'teslausb-image-checks.json').read_text())


@pytest.mark.parametrize('enabled', [True, False])
def test_busy_writer_on_second_image_prevents_bind(present, tmp_path, enabled):
    with (tmp_path / 'usb_lightshow.img').open('r+b'):
        trace, output = present('--boot', enabled=enabled, rc=75)
    assert 'bind' not in trace
    assert report(tmp_path)['checks'][1]['outcome'] == 'busy'
    assert 'Refusing concurrent' in output
    ledger = tmp_path / 'image-checks-pending.json'
    assert ledger.exists() == enabled
    if enabled:
        assert json.loads(ledger.read_text())['pending']['part2']['outcome'] == 'busy'
    unit = (ROOT / 'templates/present_usb_on_boot.service').read_text()
    assert 'RestartPreventExitStatus=75' in unit


def test_only_one_deadline_and_no_reset_after_mount_failure(present, tmp_path):
    command(tmp_path / 'fsck.vfat', 'echo start >> "$TRACE"; exec sleep 15')
    command(tmp_path / 'sudo', (tmp_path / 'sudo').read_text().replace(
        'nsenter) [[ "$*" != *mountpoint* ]]', 'nsenter) exit 1'))
    trace, output = present('--boot', music=True)
    assert trace == ['start', 'bind']
    assert 'unavailable for local browsing' in output
    result = report(tmp_path)
    assert 1800 <= result['elapsed_ms'] < 3000
    pending = json.loads((tmp_path / 'image-checks-pending.json').read_text())['pending']
    assert [entry['outcome'] for entry in pending.values()] == ['timeout'] * 3
    assert [c['outcome'] for c in result['checks']] == ['timeout'] * 3
    trace, output = present('--boot', music=True)
    assert trace == ['start', 'bind']
    assert 'already bound' in output


@pytest.mark.parametrize('filesystem,rc,outcome', [
    ('vfat', 0, 'clean'), ('vfat', 2, 'failed'), ('exfat', 4, 'errors'),
    ('ext4', 0, 'unsupported'),
])
def test_result_semantics(present, tmp_path, filesystem, rc, outcome):
    command(tmp_path / 'blkid', f'echo {filesystem}')
    command(tmp_path / f'fsck.{filesystem}', f'echo run >> "$TRACE"; exit {rc}')
    trace, _ = present('--boot')
    assert trace == (['bind'] if filesystem == 'ext4' else ['run', 'run', 'bind'])
    for check in report(tmp_path)['checks']:
        assert check['outcome'] == outcome
        assert check['rc'] == (None if filesystem == 'ext4' else rc)


def test_real_non_mutating_checks(present, tmp_path):
    if not all(shutil.which(name) for name in ('mkfs.fat', 'mkfs.exfat', 'fsck.vfat', 'fsck.exfat', 'blkid')):
        pytest.skip('requires FAT and exFAT tools')
    (tmp_path / 'blkid').unlink()
    (tmp_path / 'fsck.vfat').unlink()
    expected = {}
    for name, fmt, offset, value in [('cam', 'exfat', 106, 2), ('lightshow', 'fat', 37, 1)]:
        path = tmp_path / f'usb_{name}.img'
        with path.open('wb') as image:
            image.truncate(16 * 1024 * 1024)
        subprocess.run([f'mkfs.{fmt}', path], check=True)
        with path.open('r+b') as image:
            image.seek(offset)
            image.write(bytes([value]))
        expected[path] = path.read_bytes()
    trace, _ = present('--boot')
    assert trace == ['bind']
    cam, light = report(tmp_path)['checks']
    assert cam['outcome'] in ('dirty', 'errors')
    assert light['outcome'] in ('dirty', 'errors')
    for path, data in expected.items():
        assert path.read_bytes() == data


def test_slow_session_falls_back_to_unknown(present, tmp_path):
    session = tmp_path / 'scripts/web/helpers/session.py'
    session.write_text('import time\ntime.sleep(20)\nprint("orderly")')
    trace, _ = present('--boot')
    assert trace == ['-n', '-n', 'bind']
    assert report(tmp_path)['previous'] == 'unknown'
    assert report(tmp_path)['lookup']['reason'] == 'lookup timeout'


def test_busy_loop_prevents_bind_even_after_orderly_shutdown(present, tmp_path):
    command(tmp_path / 'losetup', 'echo "/dev/loop7: active"')
    trace, _ = present('--boot', previous='orderly', rc=75)
    assert not trace
    assert {c['outcome'] for c in report(tmp_path)['checks']} == {'busy'}


def test_live_quick_cannot_claim_clean_while_open_for_writes(present, tmp_path):
    command(tmp_path / 'fsck.vfat', '[[ "$1" == -n ]]')
    image = tmp_path / 'usb_cam.img'
    with image.open('r+b'):
        result = subprocess.run(
            [sys.executable, tmp_path / 'scripts/web/helpers/image_check.py', 'quick', image],
            env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}"),
            capture_output=True, check=True, timeout=3,
        )
    assert json.loads(result.stdout)['outcome'] == 'inconclusive'


@pytest.mark.parametrize('probe', ['exit 1', 'exec sleep 15'])
def test_unknown_ownership_stops_presentation(present, tmp_path, probe):
    command(tmp_path / 'losetup', probe)
    with (tmp_path / 'usb_lightshow.img').open('r+b'):
        trace, _ = present('--boot', enabled=False, rc=75)
    assert trace == []
    assert not report(tmp_path)['safe_to_bind']


def test_mode_switch_excludes_quick_edits_and_presentation(present, tmp_path, monkeypatch):
    import fcntl
    from services import partition_mount_service as mounts

    monkeypatch.setattr(mounts, 'GADGET_DIR', str(tmp_path))
    monkeypatch.setattr(mounts, 'subprocess', None)
    fd = os.open(tmp_path, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        trace, _ = present('--boot', rc=75)
        assert not trace
        monkeypatch.setattr(mounts.os, "geteuid", lambda: 0)
        for operation in (mounts.quick_edit_part2, mounts.quick_edit_part3, mounts.rebind_usb_gadget):
            ok, reason = operation(lambda: pytest.fail("operation ran while switching modes"))
            assert not ok and 'busy' in reason
    finally:
        os.close(fd)
    trace, _ = present('--boot')
    assert trace[-1] == 'bind'


def test_missing_optional_music_does_not_prevent_recording(present, tmp_path):
    (tmp_path / 'usb_music.img').unlink()
    trace, _ = present('--boot', music=True)
    assert trace == ['-n', '-n', 'bind']
    assert len(report(tmp_path)['checks']) == 2


@pytest.mark.parametrize('prior,expected', [
    ('orderly', 'orderly'), ('active', 'interrupted'), ('missing', 'unknown'),
    ('invalid', 'unknown'), ('foreign', 'unknown'),
])
def test_session_decision_at_presentation(present, tmp_path, prior, expected, monkeypatch):
    from flask import Flask
    from blueprints import fsck, system_health
    from helpers import session as session_helper
    from services import fsck_service

    helpers = tmp_path / 'scripts/web/helpers'
    session = helpers / 'session.py'
    state = tmp_path / 'session'
    record = state / 'session.json'
    source = (ROOT / 'scripts/web/helpers/session.py').read_text()
    session.write_text(source.replace('/var/lib/teslausb', str(state)))
    if prior in ('active', 'orderly', 'foreign'):
        record.write_text(json.dumps(dict(
            version=1, boot_id='00000000-0000-0000-0000-000000000001',
            previous='orderly', phase='active' if prior == 'foreign' else prior,
            observed_at=1, time_confidence='unverified',
        )))
    if prior != 'foreign':
        subprocess.run([sys.executable, session, 'begin'], check=True, timeout=5)
    if prior == 'invalid':
        record.write_text('{')
    before = record.read_bytes()
    trace, _ = present('--boot')
    assert record.read_bytes() == before
    result = report(tmp_path)
    assert result['previous'] == expected
    assert result['lookup']['elapsed_ms'] >= 0
    assert result['lookup']['reason'] == ('no trusted session' if expected == 'unknown' else 'validated')
    cli = subprocess.check_output([sys.executable, session, 'previous'], text=True, timeout=5)
    assert cli.strip() == expected
    monkeypatch.setattr(session_helper, 'RECORD', record)
    monkeypatch.setattr(system_health, '_BLOCKS', ())
    monkeypatch.setattr(fsck_service, 'PRESENTATION_FILE', tmp_path / 'teslausb-image-checks.json')
    app = Flask(__name__)
    app.register_blueprint(system_health.system_health_bp)
    app.register_blueprint(fsck.fsck_bp)
    client = app.test_client()
    assert client.get('/api/system/health').json['session']['result'] == expected
    status = client.get('/fsck/api/status').json['presentation']
    assert status['previous'] == expected
    assert status['lookup'] == result['lookup']
    assert trace == (['bind'] if expected == 'orderly' else ['-n', '-n', 'bind'])
    assert all(c['reason'] == expected for c in result['checks'])
    assert all(c['outcome'] == ('skipped' if expected == 'orderly' else 'errors')
               for c in result['checks'])


def test_inactive_session_stops_before_validation_and_bind(present, tmp_path):
    command(tmp_path / 'systemctl', 'exit 3')
    trace, output = present('--boot', rc=1)
    assert 'No active TeslaUSB session' in output
    assert not trace
    assert not (tmp_path / 'teslausb-image-checks.json').exists()


@pytest.mark.parametrize('previous_mode,reason', [('present', 'writer'), ('edit', 'probe')])
def test_blocked_presentation_replaces_stale_mode_and_can_retry(
    present, tmp_path, monkeypatch, previous_mode, reason,
):
    from jinja2 import Template
    from services import mode_service

    state = tmp_path / 'state.txt'
    monkeypatch.setattr(mode_service, 'STATE_FILE', str(state))
    state.write_text(previous_mode + '\n')
    if reason == 'writer':
        with (tmp_path / 'usb_cam.img').open('r+b'):
            trace, _ = present('--boot', rc=75)
    else:
        probe = tmp_path / 'losetup'
        original = probe.read_text()
        command(probe, 'exit 1')
        trace, _ = present(rc=75)
        probe.write_text(original)

    assert 'bind' not in trace
    token = mode_service.mode_display()[0]
    assert token == 'blocked'
    settings = (ROOT / 'scripts/web/templates/index.html').read_text()
    card = settings.split('<!-- Device Status Card -->')[1].split('<!--')[0]
    html = Template(card).render(mode_token=token)
    assert 'Retry USB connection' in html
    assert 'Connected to Tesla' not in html
    assert 'Network Sharing Active' not in html
    trace, _ = present()
    assert trace == ['-n', '-n', 'bind']
    assert mode_service.mode_display()[0] == 'present'


def test_slow_interpreter_and_stalled_checker_share_budget(present, tmp_path):
    command(tmp_path / 'python3', f'sleep 1.2; exec "{sys.executable}" "$@"')
    command(tmp_path / 'fsck.vfat', 'echo start >> "$TRACE"; exec sleep 10')
    trace, _ = present('--boot')
    assert trace == ['start', 'bind']
    assert {c['outcome'] for c in report(tmp_path)['checks']} == {'timeout'}


def test_transient_loop_release_is_rechecked_before_bind(present, tmp_path):
    command(tmp_path / 'losetup', '''
if [[ "$1" != -j ]]; then
    echo /dev/null
elif [[ ! -e "$TRACE" ]]; then
    echo busy >> "$TRACE"
    echo /dev/loop7
fi''')
    trace, _ = present('--boot')
    assert trace == ['busy', '-n', '-n', 'bind']


def test_checker_memory_exhaustion_is_advisory(present, tmp_path):
    command(tmp_path / 'fsck.vfat', '''
if [[ $(ulimit -v) == unlimited ]]; then exit 0; fi
exec python3 -c 'bytearray(110 * 1024 * 1024)'
''')
    trace, _ = present('--boot')
    assert trace == ['bind']
    assert {c['outcome'] for c in report(tmp_path)['checks']} == {'errors'}


def test_blocked_mode_cannot_overwrite_a_busy_image(present, tmp_path):
    image = tmp_path / 'usb_cam.img'
    original = image.read_bytes()
    os.link(image, tmp_path / 'state.txt')
    with image.open('r+b'):
        trace, _ = present('--boot', rc=75)
    assert 'bind' not in trace
    assert image.read_bytes() == original


@pytest.mark.parametrize('busy', [False, True])
def test_previous_timeout_cannot_bypass_ownership_or_validation(tmp_path, monkeypatch, busy):
    from types import SimpleNamespace

    from helpers import image_check, session

    image = tmp_path / 'cam.img'
    image.write_bytes(bytes(512))
    elapsed = 0.0
    checks = []

    def slow_status():
        nonlocal elapsed
        elapsed += 0.301
        return {'result': 'orderly'}

    monkeypatch.setattr(session, 'status', slow_status)

    def probe(command, *, timeout, **kwargs):
        if command[0] == 'losetup':
            return subprocess.CompletedProcess(command, 0, b'loop' if busy else b'')
        if command[0] == 'blkid':
            return subprocess.CompletedProcess(command, 0, b'vfat')
        checks.append(command[-3:-1])
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.delenv('TESLAUSB_CHECK_START', raising=False)
    clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=lambda _: None, time=lambda: 0)
    monkeypatch.setattr(image_check, 'time', clock)
    monkeypatch.setattr(image_check.subprocess, 'run', probe)
    result = image_check.presentation('boot', True, [image])
    assert result['lookup'] == {'reason': 'lookup timeout', 'elapsed_ms': 301}
    assert result['previous'] == 'unknown'
    assert result['safe_to_bind'] is (not busy)
    assert result['checks'][0]['outcome'] == ('busy' if busy else 'errors')
    assert checks == ([] if busy else [['fsck.vfat', '-n']])


@pytest.mark.parametrize('published', [False, True])
def test_boot_policy_survives_interrupted_config_update(tmp_path, monkeypatch, published):
    from helpers import config_updater

    config = tmp_path / 'config.yaml'
    config.write_text('disk_images:\n  boot_fsck_enabled: true\n  cam_name: test.img\n')
    shutil.copy(ROOT / 'scripts/config.sh', tmp_path)
    monkeypatch.setattr(config_updater, 'CONFIG_YAML', str(config))
    replace = os.replace

    def interrupt(src, dest):
        if Path(dest) == config.with_suffix('.yaml.previous'):
            return replace(src, dest)
        assert Path(dest) == config
        if published:
            replace(src, dest)
        raise SystemExit('power cut')

    def boot_settings():
        return subprocess.check_output(
            ['bash', '-ec', 'source ./config.sh; echo "$BOOT_FSCK_ENABLED $IMG_CAM_NAME"'],
            cwd=tmp_path, text=True, timeout=5,
        ).strip()

    with monkeypatch.context() as fault:
        fault.setattr(config_updater.os, 'replace', interrupt)
        with pytest.raises(SystemExit, match='power cut'):
            config_updater.update_config_yaml({'disk_images.boot_fsck_enabled': False})
    assert 'boot_fsck_enabled: true' in config.with_suffix('.yaml.previous').read_text()
    assert boot_settings() == ('false test.img' if published else 'true test.img')
    config_updater.update_config_yaml({'disk_images.boot_fsck_enabled': False})
    assert boot_settings() == 'false test.img'


@pytest.mark.parametrize("state", ["home", "phone", "offline", "auth-failed"])
def test_no_network_dependency_before_usb_bind(present, tmp_path, state):
    for probe in ("nmcli", "iw", "ip", "ping"):
        command(tmp_path / probe, f'echo {state} >> "$TRACE"; exit 1')
    trace, _ = present("--boot", previous="orderly")
    assert trace == ["bind"]


def test_boot_does_not_depend_on_second_interpreter(present, tmp_path):
    session = tmp_path / 'scripts/web/helpers/session.py'
    session.write_text("""
if __name__ == '__main__':
    raise SystemExit('second interpreter unavailable')

def status():
    return {'result': 'orderly'}
""")
    trace, _ = present('--boot')
    assert trace == ['bind']
    assert report(tmp_path)['previous'] == 'orderly'


def test_exhausted_budget_never_starts_lookup(monkeypatch):
    from helpers import image_check, session

    monkeypatch.setattr(session, 'status', lambda: pytest.fail('late lookup'))
    monkeypatch.setenv('TESLAUSB_CHECK_START', '0')
    result = image_check.presentation('boot', True, [])
    assert result['previous'] == 'unknown'
    assert result['lookup']['reason'] == 'budget exhausted'


def test_blocked_record_does_not_consume_existing_alarm(present, tmp_path):
    helpers = tmp_path / 'scripts/web/helpers'
    (helpers / 'session.py').write_text(
        "def status():\n    open('stalled', 'rb')\n    return {'result': 'orderly'}\n")
    os.mkfifo(tmp_path / 'stalled')
    probe = """
import signal, time, image_check
def alarm(*args):
    raise RuntimeError('alarm fired')
signal.signal(signal.SIGALRM, alarm)
signal.setitimer(signal.ITIMER_REAL, 5)
assert image_check.previous_session(time.monotonic() + 2) == ('unknown', 'lookup timeout')
assert signal.getsignal(signal.SIGALRM) == alarm
assert signal.getitimer(signal.ITIMER_REAL)[0] > 0
"""
    subprocess.run([sys.executable, '-c', probe], cwd=tmp_path, check=True, timeout=3,
                   env=dict(os.environ, PYTHONPATH=str(helpers)))


@pytest.mark.parametrize('source', [None, 'raise ImportError()', 'def status(): return {}'])
def test_unavailable_session_reader_still_checks_images(present, tmp_path, source):
    if source:
        (tmp_path / 'scripts/web/helpers/session.py').write_text(source)
    trace, _ = present('--boot')
    result = report(tmp_path)
    assert result['previous'] == 'unknown'
    assert result['lookup']['reason'] == 'reader unavailable'
    assert trace == ['-n', '-n', 'bind']


@pytest.mark.parametrize('args,enabled,reason', [([], True, 'transition'), (['--boot'], False, 'disabled')])
def test_only_enabled_boot_uses_session(present, tmp_path, args, enabled, reason):
    (tmp_path / 'scripts/web/helpers/session.py').write_text(
        "open('consulted', 'w').close()\ndef status(): return {'result': 'orderly'}\n")
    trace, _ = present(*args, enabled=enabled)
    assert not (tmp_path / 'consulted').exists()
    result = report(tmp_path)
    assert result.get('lookup') is None
    assert all(c['reason'] == reason for c in result['checks'])
    assert trace == (['-n', '-n', 'bind'] if enabled else ['bind'])


def test_failed_deactivate_precedes_samba_teardown(present, tmp_path):
    command(tmp_path / "sudo", """
case "$*" in
    *safe_mode.py*deactivate*) exit 1 ;;
    *smbcontrol*|*systemctl*stop*|*umount*) echo teardown >> "$TRACE" ;;
esac""")
    trace, message = present(rc=1)
    assert "Leaving the gadget unchanged" in message
    assert not trace


def test_boot_retry_reuses_real_helper_flag_after_failed_stop(present, tmp_path):
    gadget = tmp_path / "sys/kernel/config/usb_gadget/teslausb"
    gadget.mkdir(parents=True)
    (gadget / "UDC").touch()
    boot = "00000000-0000-0000-0000-000000000001"
    (tmp_path / "boot_id").write_text(boot)
    command(tmp_path / "id", "echo 0")
    command(tmp_path / "systemctl", 'if [[ "$1" == stop ]]; then exit 1; fi')
    helper = tmp_path / "scripts/web/helpers/safe_mode.py"
    helper.write_text(f"""
import os, sys
sys.path.insert(0, {str(ROOT / 'scripts/web/helpers')!r})
import safe_mode as sm
root = {str(tmp_path)!r}
sm.STATE_DIR = root
sm.STATE_FILE = root + "/boot_count"
sm.BOOT_ID_FILE = root + "/boot_id"
sm.POISON_FILE = root + "/flag"
sm.os.geteuid = lambda: 0
with open(os.environ["TRACE"], "a") as log:
    print(*sys.argv[1:], file=log)
sys.exit(sm.main())
""")
    trace, message = present("--boot", enabled=False)
    assert trace == ["deactivate --poison", "confirm-poison", "bind"]
    assert "Poisoned primary credit" in message
    for name in ("flag", "boot_revoked"):
        assert json.loads((tmp_path / name).read_text())["boot_id"] == boot


def test_boot_retry_without_confirmed_flag_preserves_other_gadgets(present, tmp_path):
    gadget = tmp_path / "sys/kernel/config/usb_gadget/teslausb"
    gadget.mkdir(parents=True)
    (gadget / "UDC").touch()
    command(tmp_path / "id", "echo 1000")
    command(tmp_path / "lsmod", "echo g_mass_storage")
    command(tmp_path / "sudo", """
case "$*" in
    *safe_mode.py*) echo "${!#}" >> "$TRACE"; exit 1 ;;
    systemctl*stop*|rmmod*|tee*|rm*) echo "$*" >> "$TRACE" ;;
    nsenter*) exit 1 ;;
esac""")
    trace, message = present("--boot", rc=1)
    assert "Leaving the gadget unchanged" in message
    assert trace == ["--poison", "confirm-poison", "boot retry deactivate rc=1", "confirm-poison"]


def test_orderly_reboot_keeps_skip_and_pending_entry(present, tmp_path, monkeypatch):
    from helpers import image_check
    from services import storage_health

    path = tmp_path / 'image-checks-pending.json'
    monkeypatch.setattr(image_check, 'LEDGER', path)
    entry = dict(since=100, updated=101, reason='interrupted', outcome='timeout',
                 filesystem='vfat', elapsed_ms=1840)
    path.write_text(json.dumps(dict(version=1, pending={'part1': entry})))
    trace, _ = present('--boot', previous='orderly')
    assert trace == ['bind']
    assert image_check.load_ledger(['part1']) == {'part1': entry}
    assert storage_health._image('TeslaCam', 1, report(tmp_path))['level'] == 'warning'


def test_ledger_write_failure_never_blocks_bind(present, tmp_path):
    (tmp_path / 'image-checks-pending.json').mkdir()
    command(tmp_path / 'python3', f'''
if [[ "$2" == record ]]; then exec 2>>"$TRACE"; fi
exec "{sys.executable}" "$@"''')
    trace, _ = present('--boot', previous='interrupted')
    assert trace[2] == 'bind'
    assert trace[3].startswith('WARNING: pending image checks were not saved')


def test_settle_with_open_writer_is_busy_not_clean(tmp_path, monkeypatch):
    from helpers import image_check

    image = tmp_path / 'cam.img'
    image.write_bytes(bytes(512))
    monkeypatch.setattr(image_check, 'LEDGER', tmp_path / 'ledger.json')
    monkeypatch.setattr(image_check, 'REPORT', tmp_path / 'report.json')
    monkeypatch.setenv('PATH', str(tmp_path))
    command(tmp_path / 'losetup', 'exit 0')
    image_check.LEDGER.write_text('{')
    with image.open('r+b'):
        image_check.settle(True, [image])
    assert image_check.load_ledger(['part1'])['part1']['outcome'] == 'busy'


def test_unreadable_ledger_fails_closed_and_heals(present, tmp_path, monkeypatch):
    from helpers import image_check
    from services import fsck_service

    path = tmp_path / 'image-checks-pending.json'
    monkeypatch.setattr(image_check, 'LEDGER', path)
    path.write_text('broken')
    for part in (1, 2):
        assert fsck_service.latest_result(part, None) == ('pending', None)
    trace, _ = present('--boot', previous='orderly')
    assert trace == ['bind']
    saved = json.loads(path.read_text())
    assert saved['version'] == 1
    assert set(saved['pending']) == {'part1', 'part2'}
    assert all(item['reason'] == 'unreadable' for item in saved['pending'].values())


def test_lost_boot_report_records_active_drives_with_bounded_kill_grace(present, tmp_path):
    command(tmp_path / 'timeout', f'''
if [[ "$*" == *"image_check.py record "* ]]; then
    echo "record $1 $2 $3" >> "$TRACE"
    shift 3
    exec "$@"
elif [[ "$*" == *"image_check.py boot "* ]]; then
    exit 124
fi
exec "{shutil.which('timeout')}" "$@"''')
    trace, _ = present('--boot', rc=75)
    assert trace == ['record -k 1 10']
    saved = json.loads((tmp_path / 'image-checks-pending.json').read_text())
    assert set(saved['pending']) == {'part1', 'part2'}
    assert all(row['outcome'] == 'failed' for row in saved['pending'].values())
