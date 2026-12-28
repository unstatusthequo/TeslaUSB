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

from blueprints import mode_control
from services import mode_service, mode_switch
from test_image_presentation import ROOT, command, present  # noqa: F401

linux = pytest.mark.skipif(
    sys.platform != 'linux' or not shutil.which('yq'), reason='requires Debian yq and Linux')

PRESENT_STEPS = ['lock', 'stop_samba', 'unmount', 'detach', 'teardown',
                 'image_check', 'bind', 'mount_ro', 'done']
EDIT_STEPS = ['lock', 'unbind', 'unmount', 'detach', 'mount_rw', 'start_samba', 'done']


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Point every reader at this test's gadget directory."""
    monkeypatch.setattr(mode_switch, 'GADGET_DIR', str(tmp_path))
    monkeypatch.setattr(mode_control, '_pending', None)
    monkeypatch.setattr(mode_control, '_refused', None)
    monkeypatch.setattr(mode_service, 'CONFIGFS_GADGET',
                        str(tmp_path / 'sys/kernel/config/usb_gadget/teslausb'))
    monkeypatch.setattr(mode_service, 'MOUNTS_FILE', str(tmp_path / 'mounts'))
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
    nsenter) shift 2; exec "$@" ;;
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
[[ "$2" == */mode-switch.json.tmp ]] && cat "$2" >> "{switch.path}/history"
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


def _busy_unmount(switch):
    sudo = switch.path / 'sudo'
    sudo.write_text(sudo.read_text().replace(
        'nsenter) [[ "$*" != *mountpoint* ]] ;;',
        'nsenter) if [[ "$*" == *mountpoint* ]]; then [[ "$*" == */mnt/part1 ]]; '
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
def test_busy_drive_is_reported_not_killed(present_switch, tmp_path):
    holder = holder_process(tmp_path)
    try:
        fake_fuser(present_switch)
        _busy_unmount(present_switch)
        # The lazy unmount lets go of the path, but the holder keeps the loop attached.
        sudo = tmp_path / 'sudo'
        sudo.write_text(sudo.read_text().replace(
            'nsenter) if [[ "$*" == *mountpoint* ]]; then [[ "$*" == */mnt/part1 ]]; ',
            'nsenter) if [[ "$*" == *"umount -lf"* ]]; then touch "$TRACE.lazy"; '
            'elif [[ "$*" == *mountpoint* ]]; then [[ ! -e "$TRACE.lazy" && "$*" == */mnt/part1 ]]; '))
        present_switch.fake('losetup', 'if [[ "$1" != -j ]]; then echo /dev/null; '
                                       'elif [[ "$(readlink -f "$2")" == *cam* ]]; then echo "/dev/loop7: busy"; fi')
        output = present_switch.run(rc=75)
        assert holder.poll() is None
    finally:
        holder.kill()
    for line in (tmp_path / 'fuser.args').read_text().splitlines():
        assert not any(word.startswith('-') and 'k' in word for word in line.split())
    trace = tmp_path / 'trace'
    assert not trace.exists() or 'bind' not in trace.read_text().split()
    assert (tmp_path / 'state.txt').read_text().strip() == 'blocked'
    record = latest()
    assert (record['step'], record['exit_code'], record['holders']) == ('image_check', 75, ['sleep'])
    assert record['error'].endswith('In use by: sleep.')
    assert 'is in use by: sleep' in output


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
                        lambda: events.append('pause') or True)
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


def test_dashboard_restart_waits_for_the_running_switch(tmp_path, monkeypatch, workers):
    from services import video_service
    from web_control import app

    for name, value in {'ap_status': {}, 'get_ap_config': {}, 'get_current_wifi_connection': {},
                        'get_wifi_status': None, '_get_system_info': {}}.items():
        monkeypatch.setattr(mode_control, name, lambda value=value: value)
    monkeypatch.setattr(video_service, 'get_teslacam_path', lambda: '/teslacam')
    (tmp_path / 'mode-switch.json').write_text(json.dumps(dict(
        attempt=4, target='present', step='unmount', outcome='running', exit_code=None, holders=[])))
    script = os.open(tmp_path / '.mode-switch.lock', os.O_CREAT | os.O_RDWR)
    fcntl.flock(script, fcntl.LOCK_EX)
    client = app.test_client()
    try:
        assert mode_control.startup_teslacam_path() is None
        mode_control.adopt_running_switch()
        assert client.post('/settings/present_usb').status_code == 409
        page = client.get('/settings/').get_data(as_text=True)
        assert 'Switching to Tesla USB' in page and 'unmounting the drives' in page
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


def observation(bound=False, smbd=False, held=False, presented=False, writable=False):
    return dict(bound=bound, smbd=smbd, drives=[
        dict(label=label, held=held or presented, presented=presented, writable=writable)
        for label in ('TeslaCam', 'Lightshow')])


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
    assert calls[-1] == ['start', 'teslausb-mode@edit.service']
    with pytest.raises(ValueError):
        mode_switch.start('boot')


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
