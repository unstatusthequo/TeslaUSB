from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import json
import os
import shutil

import pytest

import config
import incident
from services import file_safety, incident_vault as vault

NOW = 1700000040
ANGLES = ('front', 'back', 'left_repeater', 'right_repeater')


@pytest.fixture
def archive(tmp_path, monkeypatch):
    root = tmp_path / 'archive'
    root.mkdir()
    monkeypatch.setattr(config, 'ARCHIVE_DIR', str(root))
    monkeypatch.setattr(file_safety, 'VAULT', tmp_path / 'vault')
    monkeypatch.setattr(vault, '_OWNER', os.geteuid())
    monkeypatch.setattr(vault, '_floor', lambda: 1)
    monkeypatch.setitem(config.config, 'incident', dict(before_seconds=60, after_seconds=60))
    vault.init_key()
    return root


def clip(root, offset, angle, folder='RecentClips'):
    stamp = datetime.fromtimestamp(NOW + offset, timezone.utc).strftime('%Y-%m-%d_%H-%M-%S')
    path = root / folder / f'{stamp}-{angle}.mp4'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'\x00\x00\x00\x10ftypisom0000\x00\x00\x00\x08moov\x00\x00\x00\x0cmdatdata')
    os.utime(path, (1000, 1000))
    return path


def test_preserve(archive, monkeypatch, capsys):
    monkeypatch.setattr('time.time', lambda: NOW)
    assert incident.main(['preserve']) == 0
    received = json.loads(capsys.readouterr().out)
    assert received['state'] == 'received'
    from services import incident_window as window
    assert window.latest() == received
    assert list(window.request_states()) == [(received['id'], NOW - 60, 'received')]
    assert (received['start'], received['end']) == (NOW - 60, NOW + 60)
    for angle in ANGLES:
        for offset in (-120, -60, 0, 60):
            clip(archive, offset, angle)
    window.collect()
    assert window.latest()['state'] == 'collecting'
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    report = window.latest()
    assert report['state'] == 'protected'
    assert not report['missing']
    assert len(report['ids']) == 8
    for key in report['ids']:
        saved = vault.status(key)
        assert saved['state'] == 'protected' and saved['evidence']['head']
    assert len(list(archive.rglob('*.mp4'))) == 16


@pytest.fixture
def window(archive, monkeypatch):
    from services import incident_window
    monkeypatch.setattr('time.time', lambda: NOW)
    config.config['incident']['expected_cameras'] = ['front']
    config.config['incident']['after_seconds'] = 0
    return incident_window


@pytest.mark.parametrize('cut', ['intent', '.json', '.clip', '.protected'])
def test_power_cut(window, archive, monkeypatch, cut):
    path = clip(archive, -60, 'front')
    original = path.read_bytes()
    window.preserve()
    link = os.link

    def interrupt(src, dst, **kwargs):
        if cut == 'intent':
            raise SystemExit
        link(src, dst, **kwargs)
        if dst.endswith(cut):
            raise SystemExit

    with monkeypatch.context() as fault:
        fault.setattr(os, 'link', interrupt)
        with pytest.raises(SystemExit):
            window.collect()
    assert window.latest()['state'] == 'collecting'
    if cut in ('.clip', '.protected'):
        path.unlink()
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    window.collect()
    report = window.latest()
    assert report['state'] == 'protected'
    assert report['ids'] == vault.inventory()['ids']
    payload, = file_safety.VAULT.glob('*.clip')
    assert payload.read_bytes() == original


def test_concurrent_taps_and_tap_during_copy(window, archive, monkeypatch):
    clip(archive, -60, 'front')
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(lambda _: window.preserve(), range(8)))
    assert {r['id'] for r in replies} == {1}
    copy = vault._copy

    def tap(*args):
        monkeypatch.setattr('time.time', lambda: NOW + 60)
        assert window.preserve()['taps'] == 9
        copy(*args)

    with monkeypatch.context() as fault:
        fault.setattr(vault, '_copy', tap)
        window.collect()
    assert window.latest()['end'] == NOW + 60
    clip(archive, 0, 'front')
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'protected'
    assert len(list(file_safety.VAULT.glob('*.clip'))) == 2


def test_active_truncated_and_late_close(window, archive, monkeypatch):
    path = clip(archive, -60, 'front')
    path.touch()
    window.preserve()
    window.collect()
    assert not vault.inventory()['ids']
    path.write_bytes(path.read_bytes()[:-1])
    os.utime(path, (1000, 1000))
    window.collect()
    assert not vault.inventory()['ids']
    clip(archive, -60, 'front')
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'protected'


def test_missing_window_and_angle_after_rotation(window, archive, monkeypatch):
    config.config['incident'].update(before_seconds=120, expected_cameras=['front', 'back'])
    clip(archive, -120, 'front', 'SavedClips/event')
    clip(archive, -120, 'front')
    rotating = clip(archive, -60, 'right_pillar')
    rotating.touch()
    window.preserve()
    window.collect()
    rotating.unlink()
    monkeypatch.setattr('time.time', lambda: NOW + 600)
    window.collect()
    result = window.latest()
    assert result['state'] == 'partial'
    assert len(result['ids']) == 1
    assert result['missing'] == [
        dict(angle='back', start=NOW - 120, end=NOW),
        dict(angle='front', start=NOW - 60, end=NOW),
        dict(angle='right_pillar', start=NOW - 120, end=NOW),
    ]


def test_without_originals(window, monkeypatch):
    window.preserve()
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'failed'
    assert window.latest()['missing'] == [dict(angle='front', start=NOW - 60, end=NOW)]


def test_recording_reserve(window, archive, monkeypatch):
    path = clip(archive, -60, 'front')
    window.preserve()
    monkeypatch.setattr(vault, '_free', lambda: 0)
    with pytest.raises(OSError):
        window.preserve()
    assert window.latest()['taps'] == 1
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'failed'
    assert path.exists() and not vault.inventory()['ids']


def test_no_false_protection_if_vault_damaged(window, archive, monkeypatch):
    clip(archive, -60, 'front')
    window.preserve()
    window.collect()
    payload, = file_safety.VAULT.glob('*.clip')
    payload.write_bytes(b'changed')
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'failed'
    assert payload.read_bytes() == b'changed'
    assert len(vault.inventory()['ids']) == 1


def test_mounted_sources_only(window, archive, tmp_path, monkeypatch):
    root = tmp_path / 'present'
    path = clip(root / 'TeslaCam', -60, 'front')
    monkeypatch.setattr(window, 'recording_mounts', lambda: (str(root), str(tmp_path / 'edit')))
    monkeypatch.setattr(vault, 'recording_mounts', window.recording_mounts)
    (archive / 'RecentClips').symlink_to(path.parent)
    window.preserve()
    window.collect()
    assert not vault.inventory()['ids']
    monkeypatch.setattr(os.path, 'ismount', lambda p: str(p) == str(root))
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    key, = window.latest()['ids']
    assert vault.status(key)['selection'] == ['present/RecentClips/' + path.name]


@pytest.mark.parametrize('seconds', [-1, 901, False, '60', 0])
def test_invalid_window(window, seconds):
    config.config['incident']['before_seconds'] = seconds
    with pytest.raises(ValueError):
        window.preserve()
    assert not file_safety.incident_requests().exists()


def test_restart_after_process_exit(window, archive, monkeypatch):
    import subprocess
    import sys
    from pathlib import Path

    path = clip(archive, -60, 'front')
    window.preserve()
    script = """
import os, sys
from pathlib import Path
import config
from services import file_safety, incident_vault as vault, incident_window
config.ARCHIVE_DIR = sys.argv[1]
file_safety.VAULT = Path(sys.argv[2])
vault._OWNER = os.geteuid()
vault._floor = lambda: 1
link = os.link
def cut(src, dst, **kwargs):
    link(src, dst, **kwargs)
    if dst.endswith('.clip'):
        os._exit(42)
os.link = cut
incident_window.collect()
"""
    child = subprocess.run([sys.executable, '-c', script, archive, file_safety.VAULT],
                           cwd=Path(incident.__file__).parent, timeout=15)
    assert child.returncode == 42
    path.unlink()
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'protected'
    assert len(vault.inventory()['ids']) == 1


def test_collector_cannot_relock_released_selection(window, archive, monkeypatch):
    clip(archive, -60, 'front')
    window.preserve()
    window.collect()
    key, = window.latest()['ids']
    vault.release(key, confirm=key)
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'failed'
    assert vault.inventory()['ids'] == [key]
    assert not list(file_safety.VAULT.glob('*.clip'))


def test_failed_copy_retries_same_admission(window, archive, monkeypatch):
    source = clip(archive, -60, 'front')
    window.preserve()
    with monkeypatch.context() as fault:
        def fail(*args):
            raise OSError('short write')

        fault.setattr(vault, '_copy', fail)
        window.collect()
    key, = vault.inventory()['ids']
    assert vault.status(key)['state'] == 'failed'
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['ids'] == [key] and window.latest()['state'] == 'protected'
    payload, = file_safety.VAULT.glob('*.clip')
    assert payload.read_bytes() == source.read_bytes()


def test_private_request_store(window, tmp_path):
    root = file_safety.incident_requests()
    root.symlink_to(tmp_path)
    with pytest.raises(OSError):
        window.preserve()
    root.unlink()
    window.preserve()
    assert not file_safety.safe_rmtree(str(root))
    assert not file_safety.safe_remove(str(root / 'requests.db'))
    assert window.latest()['state'] == 'received'


def test_timezone_and_optional_angles(window, archive, monkeypatch):
    config.config['incident']['timezone'] = 'America/New_York'
    for angle in config.CAMERA_ANGLES:
        clip(archive, -60 - 5 * 3600, angle)
    window.preserve()
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'protected'
    assert len(window.latest()['ids']) == 6


def test_scan_crossing_deadline_must_rescan(window, archive, monkeypatch):
    window.preserve()
    scan = window._candidates

    def late_close(row):
        result = scan(row)
        clip(archive, -60, 'front')
        monkeypatch.setattr('time.time', lambda: NOW + 500)
        return result

    monkeypatch.setattr(window, '_candidates', late_close)
    window.collect()
    assert window.latest()['state'] == 'collecting'
    monkeypatch.setattr(window, '_candidates', scan)
    window.collect()
    assert window.latest()['state'] == 'protected'


def test_discovered_camera_survives_interrupted_scan(window, archive, monkeypatch):
    window.preserve()
    clip(archive, -60, 'front')
    angle = clip(archive, -60, 'right_pillar')
    with monkeypatch.context() as fault:
        def stop(*args):
            raise SystemExit

        fault.setattr(vault, '_copy', stop)
        with pytest.raises(SystemExit):
            window.collect()
    angle.unlink()
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'partial'
    assert window.latest()['missing'] == [dict(angle='right_pillar', start=NOW - 60, end=NOW)]


def test_stale_recording_does_not_hide_other_events(window, archive, monkeypatch):
    clip(archive, -60, 'front', 'SavedClips/valid')
    (archive / 'SavedClips/unavailable').mkdir()
    clip(archive, -60, 'back', 'SentryClips/second')
    config.config['incident']['expected_cameras'] = ['front', 'back']
    window.preserve()
    original = window.files._directory

    def disappear(stack, path, *args, **kwargs):
        if path == 'unavailable':
            raise FileNotFoundError
        return original(stack, path, *args, **kwargs)

    monkeypatch.setattr(window.files, '_directory', disappear)
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'protected'


def test_overdue_request_on_boot_waits_for_media(window, archive, monkeypatch):
    window.preserve()
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    elapsed = [0]
    monkeypatch.setattr(window.time, 'monotonic', lambda: elapsed[0])

    def mount_after_first_pass(seconds):
        if not elapsed[0]:
            assert window.latest()['state'] == 'collecting'
            clip(archive, -60, 'front')
            elapsed[0] = 150
        else:
            raise SystemExit

    monkeypatch.setattr(window._WAKE, 'wait', mount_after_first_pass)
    with pytest.raises(SystemExit):
        window.run()
    assert window.latest()['state'] == 'protected'


def test_busy_vault_is_not_missing_footage(window, archive, monkeypatch):
    clip(archive, -60, 'front')
    window.preserve()
    window.collect()
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    with vault._session():
        window.collect()
    assert window.latest()['state'] == 'collecting'
    window.collect()
    assert window.latest()['state'] == 'protected'
    assert len(vault.inventory()['ids']) == 1


def test_release_between_final_checks(window, archive, monkeypatch):
    for angle in ('front', 'back'):
        clip(archive, -60, angle)
    window.preserve()
    window.collect()
    first, second = window.latest()['ids']
    status = vault.status

    def release_between(key):
        if key == second:
            vault.release(first, confirm=first)
        return status(key)

    monkeypatch.setattr(vault, 'status', release_between)
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert status(first)['state'] == 'released'
    report = window.latest()
    assert report['ids'] == [second]
    assert report['state'] == 'partial'
    assert report['missing'] == [dict(angle='back', start=NOW - 60, end=NOW)]


def test_release_cannot_split_coverage_and_commit(window, archive, monkeypatch):
    clip(archive, -60, 'front')
    window.preserve()
    window.collect()
    key, = window.latest()['ids']
    gaps = window._gaps

    def concurrent_release(*args):
        with pytest.raises(BlockingIOError):
            vault.release(key, confirm=key)
        return gaps(*args)

    monkeypatch.setattr(window, '_gaps', concurrent_release)
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'protected'
    assert vault.release(key, confirm=key)['state'] == 'released'


def test_bad_receipt_excluded_from_completion(window, archive, monkeypatch):
    path = clip(archive, -60, 'front')
    original = path.read_bytes()
    window.preserve()
    window.collect()
    key, = window.latest()['ids']
    receipt = file_safety.VAULT / (key + '.protected')
    envelope = json.loads(receipt.read_bytes())
    envelope['signature'] = '0' * 128
    receipt.write_text(json.dumps(envelope))
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'failed'
    assert window.latest()['ids'] == []
    assert path.read_bytes() == original


def test_camera_requirements_survive_overlapping_taps_and_stale_scan(window, archive, monkeypatch):
    clip(archive, -60, 'front')
    clip(archive, -60, 'left_pillar')
    window.preserve()
    scan = window._candidates

    def tap_during_scan(row):
        config.config['incident']['expected_cameras'] = ['back']
        result = window.preserve()
        assert result['taps'] == 2
        assert set(result['angles']) == {'front', 'back'}
        return scan(row)

    with monkeypatch.context() as fault:
        fault.setattr(window, '_candidates', tap_during_scan)
        window.collect()
    assert set(window.latest()['angles']) == {'front', 'back', 'left_pillar'}
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    assert window.latest()['state'] == 'partial'
    assert window.latest()['missing'] == [dict(angle='back', start=NOW - 60, end=NOW)]


@pytest.fixture
def mounted(window, tmp_path, monkeypatch):
    root = tmp_path / 'present'
    path = clip(root / 'TeslaCam', -60, 'front')

    def mounts():
        return str(root), str(tmp_path / 'edit')

    monkeypatch.setattr(window, 'recording_mounts', mounts)
    monkeypatch.setattr(vault, 'recording_mounts', mounts)
    monkeypatch.setattr(os.path, 'ismount', lambda p: str(p) == str(root))
    gadget = tmp_path / 'gadget'
    gadget.mkdir()
    monkeypatch.setattr(config, 'GADGET_DIR', str(gadget))
    return path


@pytest.mark.parametrize('between_mounts', [False, True])
def test_mode_lock_at_deadline_retries(window, mounted, monkeypatch, between_mounts):
    window.preserve()
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    directory = os.open(config.GADGET_DIR, os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        with monkeypatch.context() as transition:
            if between_mounts:
                transition.setattr(os.path, 'ismount', lambda path: False)
            window.collect()
        assert window.latest()['state'] == 'collecting'
    finally:
        os.close(directory)
    window.collect()
    assert window.latest()['state'] == 'protected'
    assert mounted.exists()


@pytest.fixture
def rotated(window, mounted, archive, monkeypatch):
    window.preserve()

    def cut(*args):
        raise SystemExit

    with monkeypatch.context() as fault:
        fault.setattr(vault, '_copy', cut)
        with pytest.raises(SystemExit):
            window.collect()
    key, = vault.inventory()['ids']
    destination = archive / 'RecentClips' / mounted.name
    destination.parent.mkdir()
    shutil.copy2(mounted, destination)
    mounted.unlink()
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    return key, destination


def test_recover_admitted_original_after_rotation(window, rotated, monkeypatch):
    key, destination = rotated
    original = vault.status(key)['items'][0]['name']
    link = os.link

    def cut(src, dst, **kwargs):
        link(src, dst, **kwargs)
        if dst.endswith('.clip'):
            raise SystemExit

    with monkeypatch.context() as fault:
        fault.setattr(os, 'link', cut)
        with pytest.raises(SystemExit):
            window.collect()
    window.collect()
    report = window.latest()
    assert report['state'] == 'protected'
    assert report['ids'] == vault.inventory()['ids'] == [key]
    assert vault.status(key)['selection'] == [original]
    assert original.startswith('present/')
    assert report['archive_recovery_attempts'] == {key: 'archive/RecentClips/' + destination.name}
    payload, = file_safety.VAULT.glob('*.clip')
    assert payload.read_bytes() == destination.read_bytes()


@pytest.mark.parametrize('change', ['same_size', 'mtime', 'released'])
def test_rotation_refuses_unverified_or_released_source(window, rotated, change):
    key, destination = rotated
    if change == 'same_size':
        destination.write_bytes(destination.read_bytes()[:-4] + b'nope')
        os.utime(destination, (1000, 1000))
    elif change == 'mtime':
        os.utime(destination, (999, 999))
    else:
        vault.release(key, confirm=key)
    window.collect()
    assert window.latest()['state'] == 'failed'
    assert not list(file_safety.VAULT.glob('*.clip'))
    assert vault.inventory()['ids'] == [key]
    assert not window.latest()['archive_recovery_attempts']
    assert destination.exists()


def test_reconnect_after_lost_confirmation(archive, window, monkeypatch):
    from web_control import app

    clip(archive, -60, 'front')
    token = window.web_token()['token']
    headers = {'Authorization': 'Bearer ' + token}
    client = app.test_client()
    assert client.get('/api/incident', headers={'Authorization': 'Bearer ' + '0' * 64}).status_code == 401
    assert window.latest() is None
    client.post('/api/incident', headers=headers)  # Response lost before the owner sees the ID.
    client = app.test_client()
    assert client.get('/api/incident').status_code == 401
    pending = client.get('/api/incident', headers=headers).json
    assert pending['state'] == 'received' and pending['taps'] == 1
    monkeypatch.setattr('time.time', lambda: NOW + 500)
    window.collect()
    report = client.get('/api/incident', headers=headers).json
    assert report['id'] == pending['id'] and report['state'] == 'protected'
    assert vault.status(report['ids'][0])['state'] == 'protected'
