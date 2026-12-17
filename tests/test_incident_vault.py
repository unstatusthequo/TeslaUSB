import hashlib
import json
import os

import pytest

import config
import incident
from services import file_safety, incident_vault as vault


def test_cleanup_refuses_private_trees(tmp_path, monkeypatch):
    vault = tmp_path / 'incidents'
    monkeypatch.setattr(file_safety, 'VAULT', vault, raising=False)
    for root in (vault, tmp_path / 'archive' / '.conflicts'):
        saved = root / 'selection' / 'front.clip'
        saved.parent.mkdir(parents=True)
        saved.write_bytes(b'original')
        assert file_safety.safe_delete_archive_video(str(saved)).outcome == file_safety.DeleteOutcome.PROTECTED
        assert not file_safety.safe_remove(str(saved))
        assert not file_safety.safe_rmtree(str(root.parent))
        assert hashlib.sha256(saved.read_bytes()).digest() == hashlib.sha256(b'original').digest()


@pytest.fixture
def archive(tmp_path, monkeypatch):
    root = tmp_path / 'archive'
    root.mkdir()
    monkeypatch.setattr(config, 'ARCHIVE_DIR', str(root))
    monkeypatch.setattr(file_safety, 'VAULT', tmp_path / 'vault')
    monkeypatch.setattr(vault, '_OWNER', os.geteuid())
    monkeypatch.setattr(vault, '_floor', lambda: 1)
    for event in ['one', 'two']:
        directory = root / 'SavedClips' / event
        directory.mkdir(parents=True)
        for camera in ['front', 'back']:
            clip = directory / (camera + '.mp4')
            clip.write_bytes((event + camera).encode())
            os.utime(clip, (1000, 1000))
    return root


EVENT = 'archive/SavedClips/one'
OTHER = 'archive/SavedClips/two/front.mp4'


def test_selection(archive):
    paths = [EVENT, OTHER]
    plan = vault.plan(paths)
    assert not file_safety.VAULT.exists()
    assert plan['required_bytes'] == 23
    assert plan['fits']
    key = plan['id']
    report = vault.lock(key, paths)
    assert report['state'] == 'protected'
    assert report['independently_verified'] is False
    assert vault.resume(key) == report
    assert vault.lock(key, paths) == report
    assert {p.read_bytes() for p in file_safety.VAULT.glob('*.clip')} == {
        b'onefront', b'oneback', b'twofront'}
    for path in archive.rglob('*.mp4'):
        path.unlink()
    assert vault.status(key) == report


@pytest.mark.parametrize('bad', [b'', b'\x00\x00\x00\x20ftypcut'])
def test_partial(archive, bad):
    path = archive / 'SavedClips/one/back.mp4'
    path.write_bytes(bad)
    os.utime(path, (1000, 1000))
    with pytest.raises(ValueError):
        vault.plan([EVENT])
    assert not file_safety.VAULT.exists()


def test_changed(archive):
    key = vault.plan([OTHER])['id']
    path = archive / OTHER.split('/', 1)[1]
    path.write_bytes(b'newfront')
    with pytest.raises(ValueError):
        vault.plan([OTHER])
    os.utime(path, (1000, 1000))
    with pytest.raises(ValueError):
        vault.lock(key, [OTHER])
    assert not list(file_safety.VAULT.iterdir())


@pytest.mark.parametrize('when', ['intent', 'first', 'second'])
def test_cut(archive, monkeypatch, when):
    paths = [EVENT]
    key = vault.plan(paths)['id']
    link = os.link

    def interrupt(src, dst, **kwargs):
        link(src, dst, **kwargs)
        if dst.endswith({'intent': '.json', 'first': '-0.clip', 'second': '-1.clip'}[when]):
            raise SystemExit

    with monkeypatch.context() as fault:
        fault.setattr(os, 'link', interrupt)
        with pytest.raises(SystemExit):
            vault.lock(key, paths)
    assert vault.status(key)['state'] == dict(intent='pending', first='partial', second='protected')[when]
    copies = {p: p.stat().st_ino for p in file_safety.VAULT.glob('*.clip')}
    result = vault.resume(key)
    assert result['state'] == 'protected'
    assert all(p.stat().st_ino == inode for p, inode in copies.items())
    assert {i['sha256'] for i in result['items']} == {
        hashlib.sha256(b'oneback').hexdigest(), hashlib.sha256(b'onefront').hexdigest()}


def test_release(archive, monkeypatch):
    key = vault.plan([EVENT])['id']
    report = vault.lock(key, [EVENT])
    with pytest.raises(ValueError):
        vault.release(key, confirm='yes')
    with monkeypatch.context() as fault:
        fault.setattr(vault, '_OWNER', -1)
        with pytest.raises(PermissionError):
            vault.release(key, confirm=key)
    assert vault.status(key) == report
    unlink = os.unlink

    def interrupt(path):
        assert (file_safety.VAULT / (key + '.released')).exists()
        unlink(path)
        raise SystemExit

    with monkeypatch.context() as fault:
        fault.setattr(os, 'unlink', interrupt)
        with pytest.raises(SystemExit):
            vault.release(key, confirm=key)
    interrupted = vault.resume(key)
    assert interrupted['state'] == 'partial'
    assert len(list(file_safety.VAULT.glob('*.clip'))) == 1
    final = vault.release(key, confirm=key)
    assert final['state'] == 'released'
    assert final['release'] == interrupted['release']
    assert vault.release(key, confirm=key) == final
    assert vault.lock(key, [EVENT]) == final
    assert not list(file_safety.VAULT.glob('*.clip'))
    assert len(list(archive.rglob('*.mp4'))) == 4


def test_capacity(archive, monkeypatch):
    key = vault.plan([OTHER])['id']
    locked = vault.lock(key, [OTHER])
    plan = vault.plan([EVENT])
    for field in ['_LIMIT', '_free']:
        with monkeypatch.context() as fault:
            if field == '_LIMIT':
                fault.setattr(vault, field, vault._MARGIN + vault.inventory()['used_bytes'] + 14)
            else:
                fault.setattr(vault, field, lambda: 14)
            assert not vault.plan([EVENT])['fits']
            with pytest.raises(ValueError):
                vault.lock(plan['id'], [EVENT])
            assert vault.status(key) == locked
            assert vault.inventory()['ids'] == [key]


def test_loss_of_space_and_change_mid_copy(archive, monkeypatch):
    key = vault.plan([OTHER])['id']
    write = os.write
    original = archive / 'SavedClips/two/front.mp4'

    def change(fd, chunk):
        if chunk == b'twofront':
            original.write_bytes(b'changed!')
        return write(fd, chunk)

    with monkeypatch.context() as fault:
        fault.setattr(os, 'write', change)
        assert vault.lock(key, [OTHER])['state'] == 'failed'
    assert not list(file_safety.VAULT.glob('*.clip'))
    assert vault.resume(key)['state'] == 'failed'
    original.write_bytes(b'twofront')
    os.utime(original, (1000, 1000))

    def full(fd, chunk):
        raise OSError(28, 'no space')

    with monkeypatch.context() as fault:
        fault.setattr(os, 'write', full)
        assert vault.resume(key)['state'] == 'failed'
    assert vault.resume(key)['state'] == 'protected'


def test_unsafe(archive):
    (archive / 'alias').symlink_to(archive / 'SavedClips')
    (archive / 'SavedClips/one/front.mp4.partial').touch()
    for name in [EVENT, 'archive/alias/one/front.mp4', 'archive/.conflicts/file.mp4',
                 'archive/../file.mp4', 'archive/SavedClips/one/front.mp4.partial']:
        with pytest.raises((OSError, ValueError)):
            vault.plan([name])


def test_cli(archive, capsys):
    assert incident.main(['plan', OTHER]) == 0
    key = json.loads(capsys.readouterr().out)['id']
    assert incident.main(['lock', key, OTHER]) == 0
    assert json.loads(capsys.readouterr().out)['state'] == 'protected'
    assert incident.main(['list']) == 0
    assert key in json.loads(capsys.readouterr().out)['ids']
    assert incident.main(['release', key, '--confirm', 'wrong']) == 1
    assert incident.main(['release', key, '--confirm', key]) == 0


def test_cleanup_after_admission(archive, monkeypatch):
    key = vault.plan([EVENT])['id']
    record = vault._record

    def prune(directory, name, content):
        record(directory, name, content)
        if name.endswith('.json'):
            for clip in archive.rglob('*.mp4'):
                assert file_safety.safe_delete_archive_video(str(clip)).bytes_freed

    monkeypatch.setattr(vault, '_record', prune)
    assert vault.lock(key, [EVENT])['state'] == 'protected'
    assert {p.read_bytes() for p in file_safety.VAULT.glob('*.clip')} == {b'onefront', b'oneback'}


def test_bad_state_never_replaces_or_deletes(archive):
    key = vault.plan([OTHER])['id']
    vault.lock(key, [OTHER])
    root = file_safety.VAULT
    payload, = root.glob('*.clip')
    payload.write_bytes(b'distinct')
    assert vault.resume(key)['state'] == 'failed'
    with pytest.raises(OSError):
        vault.release(key, confirm=key)
    (root / (key + '.json')).write_bytes(b'{')
    with pytest.raises(ValueError):
        vault.release(key, confirm=key)
    assert not file_safety.safe_remove(str(payload))
    assert not file_safety.safe_rmtree(str(root))
    assert payload.read_bytes() == b'distinct'


def test_recording_mount(archive, monkeypatch):
    mount = archive.parent / 'part1-ro'
    folder = mount / 'TeslaCam' / 'RecentClips'
    folder.mkdir(parents=True)
    path = folder / 'opaque.mp4'
    path.write_bytes(b'RIFFopaque')
    os.utime(path, (1000, 1000))
    paths = ['present/RecentClips/opaque.mp4']
    monkeypatch.setattr(config, 'RO_MNT_DIR', str(archive.parent / 'recording'))
    monkeypatch.setattr(vault, 'recording_mounts', lambda: (str(mount), 'missing'))
    with pytest.raises(OSError):
        vault.plan(paths)
    monkeypatch.setattr(os.path, 'ismount', lambda p: str(p) == str(mount))
    key = vault.plan(paths)['id']
    report = vault.lock(key, paths)
    assert report['state'] == 'protected'
    assert (file_safety.VAULT / report['items'][0]['payload']).read_bytes() == path.read_bytes()


def test_critical_floor(monkeypatch):
    monkeypatch.setattr(config, 'config', {'setup': {'reserve_size': '20M'}})
    monkeypatch.setattr(config, 'ARCHIVE_MIN_FREE_SPACE_GB', 0)
    monkeypatch.setattr(config, 'CLOUD_ARCHIVE_DISK_SPACE_CRITICAL_MB', 100)
    assert vault._floor() == 100 * 1024**2
    monkeypatch.setattr(config, 'ARCHIVE_MIN_FREE_SPACE_GB', 20)
    assert vault._floor() == 20 * 1024**3
    monkeypatch.setattr(config, 'config', {'setup': {'reserve_size': '32G'}})
    assert vault._floor() == 32 * 1024**3


def test_whole_event(archive):
    event = archive / 'SavedClips/one'
    for name in ('event.json', 'thumb.png'):
        (event / name).write_bytes(name.encode())
        os.utime(event / name, (1000, 1000))
    key = vault.plan([EVENT])['id']
    result = vault.lock(key, [EVENT])
    assert result['state'] == 'protected'
    assert {p.read_bytes() for p in file_safety.VAULT.glob('*.clip')} == {
        b'onefront', b'oneback', b'event.json', b'thumb.png'}


def test_release_sync_failure(archive, monkeypatch):
    key = vault.plan([OTHER])['id']
    vault.lock(key, [OTHER])
    root = file_safety.VAULT
    sync = os.fsync

    def fail(fd):
        if (root / (key + '.released')).exists():
            raise OSError('sync failed')
        sync(fd)

    with monkeypatch.context() as fault:
        fault.setattr(os, 'fsync', fail)
        with pytest.raises(OSError):
            vault.release(key, confirm=key)
    assert vault.resume(key)['state'] == 'release_pending'
    assert (root / (key + '-0.clip')).read_bytes() == b'twofront'
    assert vault.release(key, confirm=key)['state'] == 'released'


def test_overlap_and_busy(archive, monkeypatch):
    key = vault.plan([OTHER])['id']
    with monkeypatch.context() as fault:
        fault.setattr(file_safety, 'VAULT', archive / 'nested')
        with pytest.raises(OSError):
            vault.lock(key, [OTHER])
    vault.lock(key, [OTHER])
    with vault._session():
        with pytest.raises(BlockingIOError):
            vault.release(key, confirm=key)
    assert vault.status(key)['state'] == 'protected'


def test_chunk_interruption(archive, monkeypatch):
    source = archive / 'large.mp4'
    original = b'camera' * 190000
    source.write_bytes(original)
    os.utime(source, (1000, 1000))
    paths = ['archive/large.mp4']
    key = vault.plan(paths)['id']
    write = os.write

    def cut(fd, chunk):
        written = write(fd, chunk)
        if len(chunk) == 1024**2:
            raise SystemExit
        return written

    with monkeypatch.context() as fault:
        fault.setattr(os, 'write', cut)
        with pytest.raises(SystemExit):
            vault.lock(key, paths)
    assert not list(file_safety.VAULT.glob('*.clip'))
    assert vault.status(key)['state'] == 'pending'
    assert vault.resume(key)['state'] == 'protected'
    saved, = file_safety.VAULT.glob('*.clip')
    assert hashlib.sha256(saved.read_bytes()).digest() == hashlib.sha256(original).digest()


@pytest.mark.parametrize('origin', ['present', 'edit'])
def test_usb_mode_exclusion(archive, monkeypatch, origin):
    import fcntl

    mount = archive.parent / 'recording'
    event = mount / 'TeslaCam' / 'SavedClips' / 'one'
    event.mkdir(parents=True)
    clip = event / 'front.mp4'
    clip.write_bytes(b'original')
    os.utime(clip, (1000, 1000))
    monkeypatch.setattr(vault, 'recording_mounts', lambda: (str(mount), str(mount)))
    monkeypatch.setattr(os.path, 'ismount', lambda p: str(p) == str(mount))
    paths = [origin + '/SavedClips/one']
    mode = os.open(config.GADGET_DIR, os.O_DIRECTORY)
    try:
        def switch():
            fcntl.flock(mode, fcntl.LOCK_EX | fcntl.LOCK_NB)

        key = vault.plan(paths)['id']
        switch()
        with pytest.raises(BlockingIOError):
            vault.plan(paths)
        with pytest.raises(BlockingIOError):
            vault.lock(key, paths)
        other = vault.plan([OTHER])['id']
        assert vault.lock(other, [OTHER])['state'] == 'protected'
        fcntl.flock(mode, fcntl.LOCK_UN)
        read = os.read

        def challenge(fd, size):
            if os.fstat(fd).st_ino == clip.stat().st_ino:
                with pytest.raises(BlockingIOError):
                    switch()
            return read(fd, size)

        def interrupt(*args):
            raise SystemExit

        with monkeypatch.context() as fault:
            fault.setattr(os, 'read', challenge)
            fault.setattr(vault, '_copy', interrupt)
            with pytest.raises(SystemExit):
                vault.lock(key, paths)
        switch()
        with pytest.raises(BlockingIOError):
            vault.resume(key)
        fcntl.flock(mode, fcntl.LOCK_UN)
        monkeypatch.setattr(os, 'read', challenge)
        assert vault.resume(key)['state'] == 'protected'
        switch()
        assert vault.status(key)['state'] == 'protected'
        assert vault.release(key, confirm=key)['state'] == 'released'
    finally:
        os.close(mode)


def test_cli_stdout_is_json_even_on_first_run(tmp_path):
    import subprocess
    import sys

    script = """
import os, sys
from pathlib import Path
sys.path.insert(0, "scripts/web")
import incident
incident.vault.file_safety.VAULT = Path(sys.argv[1]) / "incidents"
incident.vault._OWNER = os.geteuid()
sys.exit(incident.main(["list"]))
"""
    output = subprocess.check_output([sys.executable, '-c', script, str(tmp_path)])
    assert json.loads(output)['ids'] == []


def test_budget_includes_allocation_and_future_receipts(archive, monkeypatch):
    block = os.statvfs(archive).f_frsize
    monkeypatch.setattr(vault, '_LIMIT', vault._MARGIN + 15)
    preview = vault.plan([EVENT])
    assert not preview['fits']
    with pytest.raises(ValueError):
        vault.lock(preview['id'], [EVENT])
    assert not list(file_safety.VAULT.iterdir())
    monkeypatch.setattr(vault, '_LIMIT', vault._MARGIN + 5 * block)
    preview = vault.plan([EVENT])
    assert preview['fits']
    assert preview['allocation_bytes'] == 5 * block
    assert vault.lock(preview['id'], [EVENT])['state'] == 'protected'
    assert vault.inventory()['available_bytes'] == 0
    assert vault.release(preview['id'], confirm=preview['id'])['state'] == 'released'
    assert vault.inventory()['available_bytes'] >= 2 * block
