"""Mode switching: the attempt record, verified mode and request handling (#55).

Script tests run the real switch scripts against disposable images, a fake sudo
and temporary configfs and mount tables. No real devices are involved.
"""

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest
import yaml
from flask import Flask
from jinja2 import Template

from blueprints import mode_control
from services import mode_service, mode_switch
from test_image_presentation import ROOT, command, present  # noqa: F401

linux = pytest.mark.skipif(
    sys.platform != 'linux' or not shutil.which('yq'), reason='requires Debian yq and Linux')

PRESENT_STEPS = ['lock', 'stop_samba', 'unmount', 'detach', 'teardown',
                 'image_check', 'bind', 'mount_ro', 'done']
EDIT_STEPS = ['lock', 'unbind', 'unmount', 'detach', 'image_check', 'mount_rw', 'start_samba', 'done']


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Point every reader at this test's gadget directory."""
    monkeypatch.setattr(mode_switch, 'GADGET_DIR', str(tmp_path))
    monkeypatch.setattr(mode_control, '_pending', None)
    monkeypatch.setattr(mode_control, '_refused', None)
    monkeypatch.setattr(mode_service, 'CONFIGFS_GADGET',
                        str(tmp_path / 'sys/kernel/config/usb_gadget/teslausb'))
    monkeypatch.setattr(mode_service, 'MOUNTS_FILE', str(tmp_path / 'mounts'))
    monkeypatch.setattr(mode_service, 'LEGACY_MODULE', str(tmp_path / 'sys/module/g_mass_storage'))
    monkeypatch.setattr(mode_service, 'MNT_DIR', str(tmp_path / 'mnt'))
    monkeypatch.setattr(mode_service, 'USB_PARTITIONS', ('part1', 'part2'))
    monkeypatch.setattr(mode_service, '_DRIVES', (
        ('part1', 'lun.0', 'TeslaCam', str(tmp_path / 'usb_cam.img')),
        ('part2', 'lun.1', 'Lightshow', str(tmp_path / 'usb_lightshow.img'))))
    monkeypatch.setattr(mode_service, '_smbd_active', lambda: False)


class Switch:
    """One switch script with its fake system underneath."""

    def __init__(self, path, target, script, env):
        self.path, self.target, self.script, self.env = path, target, script, env

    def run(self, rc=0):
        result = subprocess.run(['bash', self.script], env=self.env, cwd=self.path,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == rc, result.stdout + result.stderr
        return result.stdout + result.stderr

    def popen(self):
        return subprocess.Popen(['bash', self.script], env=self.env, cwd=self.path,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)

    def fake(self, name, body):
        command(self.path / name, body)


def _edit_switch(tmp_path):
    scripts = tmp_path / 'scripts'
    helpers = scripts / 'web/helpers'
    helpers.mkdir(parents=True, exist_ok=True)
    (helpers / 'safe_mode.py').write_text('')
    helper = ROOT / 'scripts/web/helpers/image_check.py'
    (helpers / helper.name).write_text(
        helper.read_text().replace('/run/teslausb-', f'{tmp_path}/teslausb-'))
    shutil.copy(ROOT / 'scripts/config.sh', scripts)
    script = (ROOT / 'scripts/edit_usb.sh').read_text()
    for real in ('/sys/kernel/config', '/sys/class/udc', '/mnt/gadget'):
        script = script.replace(real, f'{tmp_path}/mnt' if real == '/mnt/gadget' else f'{tmp_path}{real}')
    (scripts / 'edit_usb.sh').write_text(script)
    config = yaml.safe_load((ROOT / 'config.yaml').read_text())
    config['installation'].update(target_user='root', mount_dir=str(tmp_path / 'mnt'))
    config['disk_images'].update(music_enabled=False)
    for name in ('cam', 'lightshow'):
        config['disk_images'][name + '_name'] = f'usb_{name}.img'
        (tmp_path / f'usb_{name}.img').write_bytes(bytes(512))
    (tmp_path / 'config.yaml').write_text(yaml.safe_dump(config))
    (tmp_path / 'mounts').touch()
    # The gadget a present-mode Pi would have.
    gadget = tmp_path / 'sys/kernel/config/usb_gadget/teslausb'
    gadget.mkdir(parents=True)
    (gadget / 'UDC').write_text('controller\n')
    command(tmp_path / 'sudo', '''
case "$1" in
    mkdir) shift; exec mkdir "$@" ;;
    tee) shift; exec tee "$@" ;;
    losetup|blkid|fuser) exec "$@" ;;
    nsenter) shift; while [[ "$1" == -* || "$1" == 1 ]]; do shift; done; exec "$@" ;;
    *) exit 0 ;;
esac''')
    command(tmp_path / 'mountpoint', 'grep -qF " ${!#} " "$MOUNTS"')
    command(tmp_path / 'mount', 'echo "loop ${!#} vfat rw 0 0" >> "$MOUNTS"')
    command(tmp_path / 'umount', 'grep -vF " ${!#} " "$MOUNTS" > "$MOUNTS.new"; mv "$MOUNTS.new" "$MOUNTS"')
    command(tmp_path / 'losetup', '''
case "$1" in
    --show) echo "/dev/null: ${!#}" >> "$MOUNTS.loops"; echo /dev/null ;;
    -l) cat "$MOUNTS.loops" ;;
esac''')
    command(tmp_path / 'blkid', 'echo vfat')
    for name in ('sync', 'systemctl', 'chown', 'lsmod', 'fuser'):
        command(tmp_path / name, 'exit 0')
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", MOUNTS=str(tmp_path / 'mounts'))
    return Switch(tmp_path, 'edit', scripts / 'edit_usb.sh', env)


@pytest.fixture
def edit_switch(tmp_path):
    return _edit_switch(tmp_path)


@pytest.fixture
def present_switch(present, tmp_path):  # noqa: F811
    present()  # Writes config.yaml.
    for name in ('mode-switch.json', 'trace'):
        (tmp_path / name).unlink()
    # The fake sudo cannot remove configfs entries, so start with no gadget.
    shutil.rmtree(tmp_path / 'sys/kernel/config')
    command(tmp_path / 'fuser', 'exit 0')
    sudo = tmp_path / 'sudo'
    # Real removals let the script replace the gadget it made on an earlier run.
    sudo.write_text(sudo.read_text().replace('losetup|blkid|fsck.*)', 'losetup|blkid|fuser|rm|fsck.*)'))
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", TRACE=str(tmp_path / 'trace'))
    return Switch(tmp_path, 'present', tmp_path / 'scripts/present_usb.sh', env)


def latest():
    return mode_switch.read()[1]


def raw(tmp_path):
    return json.loads((tmp_path / 'mode-switch.json').read_text())


def wait_for(condition, seconds=20):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, 'condition not reached'
        time.sleep(0.02)


def holder_process(tmp_path):
    """A live process whose arguments must never be recorded."""
    process = subprocess.Popen(
        ['sleep', '60'], executable=shutil.which('sleep'))
    (tmp_path / 'holder.pid').write_text(str(process.pid))
    return process


def fake_fuser(switch):
    switch.fake('fuser', f'echo "$@" >> "{switch.path}/fuser.args"; cat "{switch.path}/holder.pid"')


def record_history(switch):
    switch.fake('mv', f'''
[[ "$2" == */mode-switch.json.tmp.* ]] && cat "$2" >> "{switch.path}/history"
exec {shutil.which('mv')} "$@"''')


@linux
@pytest.mark.parametrize('name,steps', [('present_switch', PRESENT_STEPS), ('edit_switch', EDIT_STEPS)])
def test_record_walks_every_step(request, tmp_path, name, steps):
    switch = request.getfixturevalue(name)
    record_history(switch)
    switch.run()
    seen = [json.loads(line) for line in (tmp_path / 'history').read_text().splitlines()]
    assert list(dict.fromkeys(entry['step'] for entry in seen)) == steps
    assert {entry['outcome'] for entry in seen[:-1]} == {'running'}
    final = latest()
    assert (final['target'], final['outcome'], final['exit_code'], final['step']) == (
        switch.target, 'succeeded', 0, 'done')
    assert final['attempt'] == 1 and final['error'] is None
    assert final['started_at'] <= final['updated_at'] and final['updated_at'].endswith('Z')
    assert not (tmp_path / 'mode-switch.last-failure.json').exists()


def _busy_unmount(switch, drive='part1'):
    """One drive never unmounts. A lazy unmount would still take its path away."""
    sudo = switch.path / 'sudo'
    sudo.write_text(sudo.read_text().replace(
        'nsenter) [[ "$*" != *mountpoint* ]] ;;',
        'nsenter) if [[ "$*" == *fuser* ]]; then shift 5; exec "$@"; '
        'elif [[ "$*" == *"umount -l"* ]]; then touch "$TRACE.lazy"; '
        f'elif [[ "$*" == *mountpoint* ]]; then [[ ! -e "$TRACE.lazy" && "$*" == */mnt/{drive} ]]; '
        'else [[ "$*" != *umount* ]]; fi ;;\n    umount) exit 1 ;;'))


def _break(switch, step):
    """Make one step fail and return the repair."""
    path = switch.path
    if step == 'image_check':
        writer = (path / 'usb_cam.img').open('r+b')
        return writer.close
    if step == 'bind':
        (path / 'sys/class/udc/controller').unlink()
        return (path / 'sys/class/udc/controller').touch
    name = {'unmount': 'sudo', 'mount_rw': 'mount', 'start_samba': 'systemctl'}[step]
    original = (path / name).read_text()
    if step == 'unmount':
        _busy_unmount(switch)
    elif step == 'mount_rw':
        switch.fake('mount', 'echo "password=hunter2 /TeslaCam/clip.mp4" >&2; exit 32')
    else:
        switch.fake('systemctl', 'exit 3')
    return lambda: (path / name).write_text(original)


@linux
@pytest.mark.parametrize('name,step,rc', [
    ('present_switch', 'unmount', 1), ('present_switch', 'image_check', 75),
    ('present_switch', 'bind', 1), ('edit_switch', 'mount_rw', 32), ('edit_switch', 'start_samba', 1),
])
def test_failed_step_is_named_and_survives_a_retry(request, tmp_path, name, step, rc):
    switch = request.getfixturevalue(name)
    repair = _break(switch, step)
    switch.run(rc=rc)
    failed = latest()
    assert (failed['step'], failed['outcome'], failed['exit_code']) == (step, 'failed', rc)
    assert failed['error'] == mode_switch.STEPS[step][1]
    saved = (tmp_path / 'mode-switch.last-failure.json').read_text()
    for private in ('hunter2', 'TeslaCam/', 'clip.mp4'):
        assert private not in saved + json.dumps(mode_control.mode_state())

    repair()
    switch.run()
    running, record, failure = mode_switch.read()
    assert not running and record['outcome'] == 'succeeded' and record['attempt'] == 2
    assert (failure['attempt'], failure['step'], failure['exit_code']) == (1, step, rc)


@linux
def test_refused_script_leaves_the_record_alone(present_switch, tmp_path):
    present_switch.run()
    before = (tmp_path / 'mode-switch.json').read_bytes()
    lock = os.open(tmp_path, os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        present_switch.run(rc=75)
    finally:
        os.close(lock)
    assert (tmp_path / 'mode-switch.json').read_bytes() == before

    sudo = tmp_path / 'sudo'
    sudo.write_text(sudo.read_text().replace('case "$1" in', '[[ "$*" == systemctl* ]] && sleep 1\ncase "$1" in'))
    both = [present_switch.popen(), present_switch.popen()]
    assert sorted(process.wait(timeout=30) for process in both) == [0, 75]
    assert raw(tmp_path)['attempt'] == 2 and latest()['outcome'] == 'succeeded'


@linux
def test_killed_switch_reads_as_interrupted_until_retried(edit_switch, tmp_path):
    (tmp_path / 'mounts').write_text(f'loop {tmp_path}/mnt/part1-ro vfat ro 0 0\n')
    original = (tmp_path / 'umount').read_text()
    edit_switch.fake('umount', 'exec sleep 30')
    process = edit_switch.popen()
    try:
        wait_for(lambda: (tmp_path / 'mode-switch.json').exists() and raw(tmp_path)['step'] == 'unmount')
        running, record, _ = mode_switch.read()
        assert running and record['outcome'] == 'running' and record['error'] is None
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    wait_for(lambda: not mode_switch.read()[0])
    assert raw(tmp_path)['outcome'] == 'running'  # Never stored as interrupted.
    record = latest()
    assert record['outcome'] == 'interrupted' and record['step_label'] == 'unmounting the drives'
    assert 'Retry' in record['error']

    (tmp_path / 'umount').write_text(original)
    edit_switch.run()
    _, record, failure = mode_switch.read()
    assert record['outcome'] == 'succeeded'
    assert (failure['outcome'], failure['step'], failure['attempt']) == ('interrupted', 'unmount', 1)


@linux
def test_terminated_switch_is_a_failure(edit_switch, tmp_path):
    (tmp_path / 'mounts').write_text(f'loop {tmp_path}/mnt/part1-ro vfat ro 0 0\n')
    edit_switch.fake('umount', 'exec sleep 30')
    process = edit_switch.popen()
    wait_for(lambda: (tmp_path / 'mode-switch.json').exists() and raw(tmp_path)['step'] == 'unmount')
    os.killpg(process.pid, signal.SIGTERM)  # What the unit timeout sends.
    assert process.wait(timeout=10) != 0
    wait_for(lambda: not mode_switch.read()[0])
    record = latest()
    assert record['outcome'] == 'failed' and record['error'].startswith('The switch stopped')


@linux
@pytest.mark.parametrize('drive', ['part1', 'part1-ro'])
def test_busy_drive_is_reported_not_killed(present_switch, tmp_path, drive):
    holder = holder_process(tmp_path)
    try:
        fake_fuser(present_switch)
        _busy_unmount(present_switch, drive)
        for attempt in (1, 2):  # A retry must not lose who holds the drive.
            output = present_switch.run(rc=1)
            record = latest()
            assert (record['attempt'], record['step'], record['holders']) == (attempt, 'unmount', ['sleep'])
        assert holder.poll() is None
    finally:
        holder.kill()
    for line in (tmp_path / 'fuser.args').read_text().splitlines():
        words = line.split()
        assert '-M' in words  # Never the whole root filesystem.
        assert not any(word.startswith('-') and 'k' in word for word in words)
    assert not (tmp_path / 'trace.lazy').exists()
    trace = tmp_path / 'trace'
    assert not trace.exists() or 'bind' not in trace.read_text().split()
    assert record['error'].endswith('In use by: sleep.')
    assert 'is in use by: sleep' in output


@linux
def test_holders_belong_to_one_drive_and_only_a_mountpoint_is_scanned(edit_switch, tmp_path):
    holder = holder_process(tmp_path)
    fake_fuser(edit_switch)
    (tmp_path / 'mounts').write_text(f'loop {tmp_path}/busy vfat ro 0 0\nloop {tmp_path}/other vfat ro 0 0\n')
    script = f'''
source "{tmp_path}/scripts/config.sh"
lock_usb_mode
mode_record_start edit
mode_record_step unmount
mode_record_holders "{tmp_path}/busy"
cp "$MODE_RECORD" "{tmp_path}/first"
: > "{tmp_path}/holder.pid"
mode_record_holders "{tmp_path}/other"
cp "$MODE_RECORD" "{tmp_path}/second"
mode_record_holders "{tmp_path}/gone"
echo $$ > "{tmp_path}/holder.pid"
mode_record_holders "{tmp_path}/busy"
mode_record_step detach
'''
    try:
        subprocess.run(['bash', '-c', script], env=edit_switch.env, cwd=tmp_path, check=True, timeout=30)
    finally:
        holder.kill()
    assert json.loads((tmp_path / 'first').read_text())['holders'] == ['sleep']
    assert json.loads((tmp_path / 'second').read_text())['holders'] == []
    assert f'{tmp_path}/gone' not in (tmp_path / 'fuser.args').read_text()
    assert raw(tmp_path)['holders'] == []  # A later step does not inherit them.


@linux
def test_edit_mode_never_adds_a_second_mount_to_an_attached_image(edit_switch, tmp_path):
    # A lazily unmounted writer leaves no mount, only its loop device.
    edit_switch.fake('losetup', '''
case "$1" in
    -j) [[ "$2" != *cam* ]] || echo "/dev/loop7: $2" ;;
    --show) echo /dev/null ;;
esac''')
    output = edit_switch.run(rc=1)
    assert latest()['step'] == 'detach'
    assert 'still in use' in output
    assert ' rw ' not in (tmp_path / 'mounts').read_text()


@linux
def test_edit_retry_releases_its_own_write_mounts_first(edit_switch, tmp_path):
    (tmp_path / 'mounts').write_text(f'loop {tmp_path}/mnt/part1 vfat rw 0 0\n')
    edit_switch.fake('losetup', '''
case "$1" in
    -j) [[ "$2" != *cam* ]] || { grep -q "/mnt/part1 " "$MOUNTS" && echo "/dev/loop7: $2"; } || true ;;
    --show) echo "/dev/null: ${!#}" >> "$MOUNTS.loops"; echo /dev/null ;;
    -l) cat "$MOUNTS.loops" ;;
esac''')
    edit_switch.run()
    assert latest()['outcome'] == 'succeeded'


@linux
def test_edit_mode_never_mounts_while_the_legacy_gadget_is_loaded(edit_switch, tmp_path):
    shutil.rmtree(tmp_path / 'sys/kernel/config')
    edit_switch.fake('lsmod', 'echo "g_mass_storage 16384 0"')
    sudo = tmp_path / 'sudo'
    sudo.write_text(sudo.read_text().replace('case "$1" in', 'case "$1" in\n    timeout|rmmod) exit 1 ;;'))
    output = edit_switch.run(rc=1)
    assert latest()['step'] == 'unbind'
    assert 'still loaded' in output
    assert ' rw ' not in (tmp_path / 'mounts').read_text()


def test_legacy_gadget_is_never_healthy_edit_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(mode_service, '_smbd_active', lambda: True)
    (tmp_path / 'mounts').write_text(
        ''.join(f'loop {tmp_path}/mnt/{part} vfat rw 0 0\n' for part in ('part1', 'part2')))
    assert mode_service.classify(mode_service.observe()) == ('edit', [])
    (tmp_path / 'sys/module/g_mass_storage').mkdir(parents=True)
    state = mode_service.observe()
    verified, problems = mode_service.classify(state)
    assert state['bound'] and verified == 'mixed'
    assert 'The legacy USB gadget module is loaded.' in problems


@linux
def test_switch_is_seen_as_running_when_the_lock_belongs_to_another_user(edit_switch, tmp_path):
    # What a run as the service user finds after the root unit made the file.
    (tmp_path / '.mode-switch.lock').touch(mode=0o444)
    (tmp_path / 'mounts').write_text(f'loop {tmp_path}/mnt/part1-ro vfat ro 0 0\n')
    edit_switch.fake('umount', 'exec sleep 30')
    process = edit_switch.popen()
    try:
        wait_for(lambda: (tmp_path / 'mode-switch.json').exists() and raw(tmp_path)['step'] == 'unmount')
        assert mode_switch.read()[0]
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()


@linux
def test_record_survives_another_users_leftover_temp_file(edit_switch, tmp_path):
    for name in ('mode-switch.json.tmp', 'mode-switch.last-failure.json.tmp'):
        (tmp_path / name).touch(mode=0o444)
    edit_switch.run()
    assert latest()['outcome'] == 'succeeded'
    assert not list(tmp_path.glob('mode-switch*.tmp*'))


def test_first_switch_starting_during_a_read_is_not_called_interrupted(tmp_path, monkeypatch):
    real, held = mode_switch._load, []

    def load(name):
        if name == 'mode-switch.json' and not held:
            # The script creates its lock and record after the reader's probe.
            held.append(os.open(tmp_path / '.mode-switch.lock', os.O_CREAT | os.O_RDWR))
            fcntl.flock(held[0], fcntl.LOCK_EX)
            (tmp_path / name).write_text(json.dumps(dict(
                attempt=1, target='edit', step='unbind', outcome='running', exit_code=None, holders=[])))
        return real(name)

    monkeypatch.setattr(mode_switch, '_load', load)
    try:
        running, record, _ = mode_switch.read()
    finally:
        os.close(held[0])
    assert running and record['outcome'] == 'running'


@linux
def test_busy_drive_stops_edit_mode_before_any_write_mount(edit_switch, tmp_path):
    holder = holder_process(tmp_path)
    try:
        fake_fuser(edit_switch)
        (tmp_path / 'mounts').write_text(f'loop {tmp_path}/mnt/part1-ro vfat ro 0 0\n')
        edit_switch.fake('umount', 'exit 32')
        edit_switch.run(rc=1)
        assert holder.poll() is None
    finally:
        holder.kill()
    record = latest()
    assert (record['step'], record['holders']) == ('unmount', ['sleep'])
    assert ' rw ' not in (tmp_path / 'mounts').read_text()


@linux
def test_edit_mode_never_mounts_while_the_car_is_still_connected(edit_switch, tmp_path):
    edit_switch.fake('tee', 'if [[ "$1" == */UDC ]]; then exit 1; fi; cat > "$1"')
    edit_switch.run(rc=1)
    assert latest()['step'] == 'unbind'
    assert ' rw ' not in (tmp_path / 'mounts').read_text()


def web_client():
    app = Flask(__name__)
    app.secret_key = 'test'
    app.register_blueprint(mode_control.mode_control_bp)
    return app


@pytest.fixture
def workers(monkeypatch):
    events = []
    monkeypatch.setattr(mode_control, '_pause_worker_for_mode_switch',
                        lambda **_: events.append('pause') or True)
    monkeypatch.setattr(mode_control, '_resume_worker_after_mode_switch',
                        lambda: events.append('resume'))
    monkeypatch.setattr(mode_control, '_restart_watcher_after_mode_switch',
                        lambda: events.append('watch'))
    return events


def idle():
    return mode_control._pending is None


def fake_start(tmp_path, monkeypatch, gate=None, succeed=True, record=True):
    """Stand in for the systemd unit, writing what the script would."""
    calls = []

    def start(target):
        calls.append(target)
        if gate:
            gate.wait(10)
        if record:
            (tmp_path / 'mode-switch.json').write_text(json.dumps(dict(
                attempt=len(calls), target=target, step='done' if succeed else 'unmount',
                outcome='succeeded' if succeed else 'failed', exit_code=0 if succeed else 1,
                holders=[])))
        return succeed

    monkeypatch.setattr(mode_switch, 'start', start)
    return calls


def test_repeated_and_concurrent_requests_start_one_switch(tmp_path, monkeypatch, workers):
    gate = threading.Event()
    calls = fake_start(tmp_path, monkeypatch, gate)
    app = web_client()
    codes = []

    def post():
        codes.append(app.test_client().post('/settings/present_usb').status_code)

    clients = [threading.Thread(target=post) for _ in range(10)]
    for client in clients:
        client.start()
    for client in clients:
        client.join(5)
    assert sorted(codes) == [202] + [409] * 9
    opposite = app.test_client().post('/settings/edit_usb')
    assert opposite.status_code == 409 and opposite.json['switching'] == 'present'
    wait_for(lambda: calls)
    assert calls == ['present'] and workers == ['pause']  # Held until the unit ends.

    gate.set()
    wait_for(idle)
    assert workers == ['pause', 'watch', 'resume']
    state = app.test_client().get('/settings/mode_status').json
    assert state['switching'] is None and state['switch']['outcome'] == 'succeeded'
    assert app.test_client().post('/settings/edit_usb').status_code == 202
    wait_for(idle)


@pytest.mark.parametrize('refusal', ['workers', 'unit'])
def test_request_that_never_reaches_the_script_is_explained(tmp_path, monkeypatch, workers, refusal):
    calls = fake_start(tmp_path, monkeypatch, succeed=False, record=False)
    if refusal == 'workers':
        monkeypatch.setattr(mode_control, '_pause_worker_for_mode_switch', lambda: False)
    app = web_client()
    assert app.test_client().post('/settings/edit_usb').status_code == 202
    wait_for(idle)
    refused = app.test_client().get('/settings/mode_status').json['refused']
    if refusal == 'workers':
        assert not calls and not workers and 'indexed or archived' in refused
    else:
        assert workers == ['pause', 'resume'] and 'teslausb-mode@edit.service' in refused


def test_successful_switch_without_a_record_is_not_called_a_refusal(tmp_path, monkeypatch, workers):
    fake_start(tmp_path, monkeypatch, record=False)  # A full card cannot hold the record.
    assert web_client().test_client().post('/settings/present_usb').status_code == 202
    wait_for(idle)
    assert workers == ['pause', 'watch', 'resume'] and mode_control.mode_state()['refused'] is None


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    """The real app and Settings page, with the network and system readers stubbed."""
    from services import video_service
    from web_control import app

    for name, value in {'ap_status': {}, 'get_ap_config': {}, 'get_current_wifi_connection': {},
                        'get_wifi_status': None, '_get_system_info': {}}.items():
        monkeypatch.setattr(mode_control, name, lambda value=value: value)
    monkeypatch.setattr(video_service, 'get_teslacam_path', lambda: '/teslacam')
    monkeypatch.setattr(mode_service, 'STATE_FILE', str(tmp_path / 'state.txt'))
    return app.test_client()


def running_switch(tmp_path):
    """A switch script still alive: its record and the lock it holds."""
    (tmp_path / 'mode-switch.json').write_text(json.dumps(dict(
        attempt=4, target='present', step='unmount', outcome='running', exit_code=None, holders=[])))
    script = os.open(tmp_path / '.mode-switch.lock', os.O_CREAT | os.O_RDWR)
    fcntl.flock(script, fcntl.LOCK_EX)
    return script


def test_dashboard_restart_waits_for_the_running_switch(tmp_path, workers, dashboard):
    script = running_switch(tmp_path)
    client = dashboard
    try:
        assert mode_control.startup_teslacam_path() is None
        mode_control.adopt_running_switch()
        assert client.post('/settings/present_usb').status_code == 409
        page = client.get('/settings/').get_data(as_text=True)
        assert 'Switching to Tesla USB' in page and 'unmounting the drives' in page
        assert 'id="loadingOverlay"' not in page  # Nothing covers the status card.
        assert 'data-switching="true"' in page  # The script leaves this card as it is.
        assert 'data-switch-target="' not in page
        time.sleep(0.2)
        assert workers == ['pause']
    finally:
        os.close(script)
    wait_for(idle)
    assert workers == ['pause', 'resume']
    assert mode_control.startup_teslacam_path() == '/teslacam'
    page = client.get('/settings/').get_data(as_text=True)
    assert 'Drives need attention' in page and 'was interrupted while unmounting the drives' in page
    assert 'data-switch-target="present"' in page and 'data-switch-target="edit"' in page


def test_adopted_switch_that_succeeds_reattaches_the_watcher(tmp_path, workers):
    script = running_switch(tmp_path)
    try:
        mode_control.adopt_running_switch()
        assert workers == ['pause']  # Before adoption returns, not later.
        (tmp_path / 'mode-switch.json').write_text(json.dumps(dict(
            attempt=4, target='present', step='done', outcome='succeeded', exit_code=0, holders=[])))
    finally:
        os.close(script)
    wait_for(idle)
    assert workers == ['pause', 'watch', 'resume']


def test_workers_started_during_an_adopted_switch_stay_paused(tmp_path, monkeypatch):
    from services import archive_worker, indexing_worker
    monkeypatch.setattr(mode_control, '_restart_watcher_after_mode_switch', lambda: None)
    resumed = []
    monkeypatch.setattr(mode_control, '_resume_worker_after_mode_switch', lambda: resumed.append(True))
    script = running_switch(tmp_path)
    try:
        mode_control.adopt_running_switch()
        assert archive_worker.start_worker(str(tmp_path / 'geo.db'), str(tmp_path / 'archive'))
        assert indexing_worker.start_worker(str(tmp_path / 'geo.db'), str(tmp_path))
        assert archive_worker.is_paused() and indexing_worker.is_paused()
    finally:
        os.close(script)
        wait_for(idle)
        assert archive_worker.stop_worker(timeout=10)
        assert indexing_worker.stop_worker(timeout=10)
    assert resumed


@pytest.mark.parametrize('recorded,observed,file_operation', [
    ('present', dict(bound=True, presented=True, writable=True), True),
    ('blocked', dict(bound=True, presented=True, writable=True), False),
    ('blocked', dict(), False),
    ('edit', dict(), True),
])
def test_mixed_state_is_never_shown_as_healthy(
        tmp_path, monkeypatch, dashboard, recorded, observed, file_operation):
    (tmp_path / 'state.txt').write_text(recorded + '\n')
    monkeypatch.setattr(mode_service, 'observe', lambda: observation(**observed))
    monkeypatch.setattr(mode_control, 'observe', lambda: observation(**observed))
    monkeypatch.setattr(mode_control, 'check_operation_in_progress',
                        lambda: {'in_progress': file_operation})
    monkeypatch.setattr(mode_control, 'ap_status', lambda: {})
    page = dashboard.get('/settings/').get_data(as_text=True)
    assert 'Connected to Tesla' not in page and 'Network Sharing Active' not in page
    for problem in mode_service.classify(observation(**observed))[1]:
        assert problem in page
    assert ('USB connection blocked</strong>' in page) == (recorded == 'blocked')
    assert ('A file operation is running' in page) == file_operation
    status = dashboard.get('/settings/status').json
    assert status['verified_mode'] == 'mixed'
    assert status['mode'] == ('blocked' if recorded == 'blocked' else 'mixed')
    assert status['mode'] not in ('present', 'edit')


def test_shown_mode_follows_the_drives_not_the_state_file(tmp_path, monkeypatch, dashboard):
    (tmp_path / 'state.txt').write_text('edit\n')
    healthy = observation(bound=True, presented=True)
    monkeypatch.setattr(mode_service, 'observe', lambda: healthy)
    monkeypatch.setattr(mode_control, 'observe', lambda: healthy)
    monkeypatch.setattr(mode_control, 'ap_status', lambda: {})
    status = dashboard.get('/settings/status').json
    assert (status['mode'], status['verified_mode'], status['share_paths']) == ('present', 'present', [])
    assert 'title="USB Gadget Mode"' in dashboard.get('/settings/').get_data(as_text=True)


def switch_client(**context):
    """The mode-switch part of the Settings script, as the browser receives it."""
    source = (ROOT / 'scripts/web/templates/index.html').read_text()
    block = source[source.index('// Mode switching.'):source.index('// AP form elements')]
    return Template(block).render(url_for=lambda name: '/' + name.split('.')[1], **context)


BROWSER = """
const assert = require('node:assert/strict');
const timers = [], requests = [];
const setTimeout = (fn, ms) => { const timer = {fn, ms}; timers.push(timer); return timer; };
const clearTimeout = timer => { const at = timers.indexOf(timer); if (at >= 0) timers.splice(at, 1); };
const fire = ms => { const at = timers.findIndex(t => t.ms === ms); assert.ok(at >= 0, 'no timer of ' + ms); timers.splice(at, 1)[0].fn(); };
const settle = () => new Promise(resolve => setImmediate(resolve));
let click, reloaded = false;
const element = () => ({textContent: '', className: ''});
const parts = {strong: element(), p: element()};
const card = Object.assign(element(), {dataset: {}, innerHTML: 'Connected to Tesla', querySelector: key => parts[key]});
const button = {dataset: {switchTarget: 'edit'}, disabled: false, addEventListener: (_, fn) => { click = fn; }};
const nodes = {modeSwitchText: element(), modeSwitchError: element()};
const document = {getElementById: id => nodes[id], querySelectorAll: () => [button], querySelector: () => card};
const window = {location: {reload: () => { reloaded = true; }}};
const console = {error: () => {}};
// Each request waits until the test answers it, or the page gives up on it.
const fetch = (url, options) => new Promise((resolve, reject) => {
    requests.push({url, resolve});
    if (options && options.signal) options.signal.addEventListener('abort', () => reject(new Error('aborted')));
});
const answer = async (status, body) => {
    requests.shift().resolve({status, ok: status < 300, json: async () => body});
    await settle();
};
"""


@pytest.mark.skipif(not shutil.which('node'), reason='page script test requires Node.js')
@pytest.mark.parametrize('checks', [
    # A refused request is explained on the page, not reloaded away.
    """
click(); await answer(500); assert.equal(requests[0].url, '/mode_status');
await answer(200, {switching: null});
assert.equal(reloaded, false);
assert.match(nodes.modeSwitchError.textContent, /HTTP 500/);
assert.equal(button.disabled, false);
""",
    # Unless a switch is running anyway.
    """
click(); await answer(502);
await answer(200, {switching: 'edit', switch: null});
assert.equal(nodes.modeSwitchError.textContent, '');
assert.equal(parts.strong.textContent, 'Switching to Network Sharing');
assert.equal(parts.p.textContent, 'Last recorded mode: USB Gadget Mode.');
assert.ok(!card.innerHTML.includes('Connected to Tesla'));
""",
    # A POST that never answers is given up, and the Pi is asked instead.
    """
click(); requests.shift(); fire(10000); await settle();
assert.equal(requests[0].url, '/mode_status');
await answer(200, {switching: 'edit', switch: {outcome: 'running', step_label: 'unmounting the drives'}});
assert.match(nodes.modeSwitchText.textContent, /unmounting the drives/);
assert.equal(button.disabled, true);
""",
    # A poll that never answers is given up and retried.
    """
click(); await answer(202); requests.shift(); fire(10000); await settle();
assert.match(nodes.modeSwitchText.textContent, /not responding/);
fire(2000); await settle();
assert.equal(requests[0].url, '/mode_status');
await answer(200, {switching: null});
assert.equal(reloaded, true);
""",
])
def test_page_recovers_from_slow_and_refused_requests(checks):
    source = BROWSER + switch_client(card_mode='present', last_mode='USB Gadget Mode') + checks
    subprocess.run(['node', '-e', '(async () => {' + source + '})().catch(e => { process.stderr.write(e.stack); process.exit(1); });'],
                   check=True, timeout=20)


def observation(bound=False, smbd=False, held=False, presented=False, writable=False, drives=('TeslaCam', 'Lightshow')):
    return dict(bound=bound, smbd=smbd, legacy=False, drives=[
        dict(label=label, held=held or presented, presented=presented, writable=writable)
        for label in drives])


@pytest.mark.parametrize('state,verified,problems', [
    (observation(bound=True, presented=True), 'present', 0),
    (observation(smbd=True, writable=True), 'edit', 0),
    # The car and the Pi could both write.
    (observation(bound=True, presented=True, writable=True), 'mixed', 1),
    (observation(bound=True), 'mixed', 1),
    # #55: no mounts, Samba down, gadget unbound, while state.txt still said edit.
    (observation(), 'mixed', 3),
    (observation(writable=True), 'mixed', 2),
    (observation(smbd=True, writable=True, held=True), 'mixed', 2),
    # A client could write into the empty mount folders on the SD card.
    (observation(bound=True, presented=True, smbd=True), 'mixed', 1),
    # Nothing to verify is not healthy in either direction.
    (observation(bound=True, drives=()), 'mixed', 1),
    (observation(smbd=True, drives=()), 'mixed', 1),
])
def test_verified_mode(state, verified, problems):
    result, disagreements = mode_service.classify(state)
    assert (result, len(disagreements)) == (verified, problems)


def test_switch_client_has_no_timeout_to_orphan_the_script(monkeypatch):
    calls = []

    def run(args, **kwargs):
        assert 'timeout' not in kwargs
        calls.append(args[3:])
        return subprocess.CompletedProcess(args, 1 if args[3] == 'start' else 0)

    monkeypatch.setattr(mode_switch.subprocess, 'run', run)
    assert mode_switch.start('edit') is False
    # A failed start leaves earlier failures for the shutdown accounting.
    assert calls == [['start', 'teslausb-mode@edit.service']]
    with pytest.raises(ValueError):
        mode_switch.start('boot')


def test_started_switch_clears_only_the_other_units_failure(monkeypatch):
    calls = []
    monkeypatch.setattr(mode_switch.subprocess, 'run',
                        lambda args, **kwargs: calls.append(args[3:]) or subprocess.CompletedProcess(args, 0))
    assert mode_switch.start('present') is True
    assert calls == [['start', 'teslausb-mode@present.service'],
                     ['reset-failed', 'teslausb-mode@edit.service']]


@linux
@pytest.mark.parametrize('target', ['present', 'edit'])
def test_web_switch_answers_while_slow_and_verifies_the_result(
        request, tmp_path, monkeypatch, workers, target):
    switch = request.getfixturevalue(f'{target}_switch')
    if target == 'edit':
        monkeypatch.setattr(mode_service, '_smbd_active', lambda: True)
    gate = tmp_path / 'gate'
    sudo = tmp_path / 'sudo'
    sudo.write_text(sudo.read_text().replace(
        'case "$1" in', f'[[ "$*" == smbcontrol* ]] && while [[ ! -e {gate} ]]; do sleep 0.05; done\ncase "$1" in'))
    monkeypatch.setattr(mode_switch, 'start', lambda _: switch.run() is not None)
    monkeypatch.setattr(mode_control, 'ap_status', lambda: {})
    client = web_client().test_client()

    began = time.monotonic()
    assert client.post(f'/settings/{target}_usb').status_code == 202
    assert time.monotonic() - began < 1
    slow_step = 'stop_samba' if target == 'present' else 'start_samba'
    wait_for(lambda: (latest() or {}).get('step') == slow_step)
    for url in ('/settings/mode_status', '/settings/status'):
        began = time.monotonic()
        state = client.get(url).json
        assert time.monotonic() - began < 1
        assert state['switching'] == target and state['switch']['step_label']
        assert state['switch']['outcome'] == 'running'

    gate.touch()
    wait_for(idle)
    state = client.get('/settings/mode_status').json
    assert state['switch']['outcome'] == 'succeeded'
    assert (state['verified_mode'], state['disagreements']) == (target, [])


def seed_pending(tmp_path):
    ledger = tmp_path / 'image-checks-pending.json'
    entry = dict(since=100, updated=101, reason='interrupted', outcome='timeout',
                 filesystem='vfat', elapsed_ms=1840)
    ledger.write_text(json.dumps(dict(version=1, pending={'part1': entry})))
    return ledger


@linux
@pytest.mark.parametrize('owed', [True, False])
def test_network_sharing_finishes_pending_check_before_write_mount(edit_switch, tmp_path, owed):
    if owed:
        ledger = seed_pending(tmp_path)
    edit_switch.fake('fsck.vfat', 'echo check >> "$MOUNTS.checked"; cat "$MOUNTS" >> "$MOUNTS.checked"')
    edit_switch.run()
    assert latest()['outcome'] == 'succeeded'
    checked = tmp_path / 'mounts.checked'
    if not owed:
        assert not checked.exists()
        return
    assert checked.read_text() == 'check\n'
    assert not ledger.exists()
    report = json.loads((tmp_path / 'teslausb-image-checks.json').read_text())
    assert report['context'] == 'edit'
    assert [check['outcome'] for check in report['checks']] == ['clean', 'skipped']


@linux
def test_failed_network_sharing_check_keeps_entry_and_switches(edit_switch, tmp_path, monkeypatch):
    from helpers import image_check
    from services import fsck_service, storage_health

    ledger = seed_pending(tmp_path)
    monkeypatch.setattr(image_check, 'LEDGER', ledger)
    monkeypatch.setattr(fsck_service, 'PRESENTATION_FILE', tmp_path / 'teslausb-image-checks.json')
    edit_switch.fake('fsck.vfat', 'exit 4')
    edit_switch.run()
    assert latest()['outcome'] == 'succeeded'
    entry = image_check.load_ledger(['part1'])['part1']
    assert (entry['outcome'], entry['since']) == ('errors', 100)
    report = fsck_service.get_presentation()
    assert report['context'] == 'edit'
    assert storage_health._image('TeslaCam', 1, report)['level'] == 'critical'
