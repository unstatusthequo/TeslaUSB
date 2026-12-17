import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest

import incident
import verify_incident
from services import file_safety, incident_vault as vault
from test_incident_vault import archive, EVENT


@pytest.fixture
def sealed(archive):
    event = archive / 'SavedClips/one'
    for name, raw in {
        'event.json': b'{"reason":"honk","est_lat":"25.5","speed":18,"secret":"hidden"}',
        'thumb.png': b'private preview',
        '2026-12-15_11-00-00-front.mp4': b'early',
        '2026-12-15_11-01-00-front.mp4': b'late',
        '2026-12-15_11-01-00-grid.mp4': b'grid',
    }.items():
        path = event / name
        path.write_bytes(raw)
        os.utime(path, (1000, 1000))
    key = vault.plan([EVENT])['id']
    return vault.lock(key, [EVENT])


def export(sealed, capsys, *flags):
    capsys.readouterr()
    assert request(sealed, *flags) == 0
    output = capsys.readouterr()
    assert 'telemetry' in output.err
    return json.loads(output.out)


def check(path, pin):
    tools = path.parent.parent / 'offline'
    if not tools.exists():
        (tools / 'services').mkdir(parents=True)
        for name in ['verify_incident.py', 'services/__init__.py', 'services/incident_evidence.py']:
            shutil.copyfile(Path(incident.__file__).parent / name, tools / name)
    checker = tools / 'verify_incident.py'
    return subprocess.run([sys.executable, checker, path, '--public-key', pin],
                          cwd=path.parent, capture_output=True, text=True)


def test_portable_export(sealed, archive, capsys):
    originals = {p.name: p.read_bytes() for p in archive.rglob('one/*.mp4')}
    for path in archive.rglob('one/*'):
        path.unlink()
    report = export(sealed, capsys)
    path = Path(report['path'])
    assert path.stat().st_mode & 0o077 == 0
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert digest == report['artifact_sha256']
    local = vault.verify(sealed['id'], sealed['public_key'], report['head'])
    assert local['evidence']['events'][-1]['artifact_sha256'] == digest
    with zipfile.ZipFile(path) as package:
        manifest = json.loads(package.read('manifest.json'))
        assert len(package.namelist()) == len(originals) + 1
        assert {Path(i['name']).name: package.read(i['member']) for i in manifest['items']} == originals
        assert any(g['filename_time'] == '2026-12-15T11:01:00' and 'back' in g['missing_angles']
                   for g in manifest['gaps'])
    for private in (b'honk', b'25.5', b'speed', b'hidden', b'private preview'):
        assert private not in path.read_bytes()
    file_safety.incident_key().unlink()
    result = check(path, sealed['public_key'])
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['manifest'] == manifest
    wrong = check(path, 'ab' * 32)
    assert wrong.returncode == 1 and not wrong.stdout
    assert 'verification failed' in wrong.stderr


@pytest.mark.parametrize('flags,expected', [
    ([], {}),
    (['--metadata'], {'reason': 'honk'}),
    (['--location'], {'est_lat': '25.5'}),
    (['--telemetry'], {'speed': 18}),
    (['--metadata', '--location', '--telemetry'], {'reason': 'honk', 'est_lat': '25.5', 'speed': 18}),
])
def test_independent_choices(sealed, capsys, flags, expected):
    path = Path(export(sealed, capsys, *flags)['path'])
    with zipfile.ZipFile(path) as package:
        manifest = json.loads(package.read('manifest.json'))
        assert manifest['companions'] == ({EVENT: expected} if expected else {})
        assert manifest['included_fields'] == [flag[2:] for flag in flags]
        assert all(name == 'manifest.json' or name.startswith('originals/') for name in package.namelist())
        assert b'hidden' not in path.read_bytes()


@pytest.mark.parametrize('mutation', ['missing', 'added', 'altered', 'duplicate', 'manifest', 'appended'])
def test_reject_changes(sealed, capsys, mutation):
    path = Path(export(sealed, capsys)['path'])
    with zipfile.ZipFile(path) as package:
        members = [(name, package.read(name)) for name in package.namelist()]
        signature = package.comment
    if mutation == 'appended':
        with path.open('ab') as stream:
            stream.write(b'extra bytes')
    else:
        if mutation == 'missing':
            members.pop()
        elif mutation == 'added':
            members.append(('preview.mp4', b'edited'))
        elif mutation == 'altered':
            members[-1] = (members[-1][0], b'x' * len(members[-1][1]))
        elif mutation == 'duplicate':
            members.append(members[-1])
        else:
            members[0] = ('manifest.json', members[0][1].replace(b'front', b'other'))
        with zipfile.ZipFile(path, 'w') as package:
            package.comment = signature
            for name, raw in members:
                if mutation == 'duplicate' and name in package.namelist():
                    with pytest.warns(UserWarning):
                        package.writestr(name, raw)
                else:
                    package.writestr(name, raw)
    result = check(path, sealed['public_key'])
    assert result.returncode == 1 and not result.stdout
    assert 'verification failed' in result.stderr

    if mutation in ('missing', 'added', 'altered', 'duplicate'):
        with path.open('r+b') as stream:
            verify_incident.seal(stream, file_safety.incident_key().read_bytes())
        result = check(path, sealed['public_key'])
        assert result.returncode == 1 and not result.stdout
        assert 'verification failed' in result.stderr


def request(sealed, *flags):
    return incident.main(['export', sealed['id'], '--head', sealed['evidence']['head'],
                          '--public-key', sealed['public_key'], *flags])


def test_checkpoint_and_source(sealed):
    assert request(dict(sealed, public_key='ff' * 32)) == 1
    assert request(dict(sealed, evidence={'head': 'ff' * 32})) == 1
    root = file_safety.VAULT
    payload = root / sealed['items'][0]['payload']
    payload.write_bytes(b'changed')
    assert request(sealed) == 1
    assert not list(root.parent.rglob('*.zip'))
    assert vault.status(sealed['id'])['evidence'] == sealed['evidence']


@pytest.mark.parametrize('when', ['copy', 'publish', 'record'])
def test_interrupted_export(sealed, monkeypatch, capsys, when):
    root = file_safety.VAULT
    link = os.link

    def interrupt(src, dst, **kwargs):
        link(src, dst, **kwargs)
        if (when == 'publish' and dst.endswith('.zip')) or (when == 'record' and dst.endswith('.export-0')):
            raise SystemExit

    def cut(*args):
        raise SystemExit

    with monkeypatch.context() as fault:
        if when == 'copy':
            fault.setattr(zipfile.ZipFile, 'writestr', cut)
        else:
            fault.setattr(os, 'link', interrupt)
        with pytest.raises(SystemExit):
            request(sealed)
    saved = list((root.parent / 'teslausb-exports').iterdir())
    assert len(saved) == int(when != 'copy')
    status = vault.status(sealed['id'])
    assert status['state'] == 'protected'
    if when == 'record':
        assert request(sealed) == 1
        assert status['evidence']['events'][-1]['artifact_sha256'] == hashlib.sha256(saved[0].read_bytes()).hexdigest()
    else:
        if saved:
            inode = saved[0].stat().st_ino
            assert request(sealed, '--location') == 1
        report = export(sealed, capsys)
        if saved:
            assert Path(report['path']).stat().st_ino == inode
    assert len(vault.status(sealed['id'])['evidence']['events']) == 2


def test_large_export_near_reserve(archive, monkeypatch, capsys):
    path = archive / 'SavedClips/one/front.mp4'
    with path.open('wb') as stream:
        for i in range(64):
            stream.write(bytes([i]) * 1024**2)
    os.utime(path, (1000, 1000))
    monkeypatch.setattr(vault.time, 'sleep', lambda seconds: None)
    key = vault.plan([EVENT])['id']
    sealed = vault.lock(key, [EVENT])
    root = file_safety.VAULT.parent / 'teslausb-exports'
    free = vault._free
    start = free()
    with monkeypatch.context() as fault:
        fault.setattr(vault, '_free', lambda: free() - start + 64 * 1024**2)
        assert request(sealed) == 1
        assert 'insufficient space' in capsys.readouterr().err
        assert not list(root.glob('*'))
        fault.setattr(vault, '_free', lambda: 128 * 1024**2 if free() > start - 2 * 1024**2 else 1)
        assert request(sealed) == 1
        assert 'reserve reached' in capsys.readouterr().err
        assert not list(root.glob('*'))
        assert vault.status(key) == sealed
        fault.setattr(vault, '_free', lambda: free() - start + 66 * 1024**2)
        output = Path(export(sealed, capsys)['path'])
        assert 64 * 1024**2 < output.stat().st_size < 65 * 1024**2
    assert check(output, sealed['public_key']).returncode == 0
    assert vault.status(key)['state'] == 'protected'


@pytest.mark.parametrize('option,keys', [
    ('--metadata', set()),
    ('--location', {'latitude_deg', 'longitude_deg'}),
    ('--telemetry', {'vehicle_speed_mps', 'brake_applied', 'gear_state', 'steering_wheel_angle'}),
])
def test_embedded_sample(archive, capsys, option, keys):
    import test_sei_parser as sei

    clip = archive / 'SavedClips/one/front.mp4'
    payload = sei._make_sei_protobuf(lat=42, lon=10, speed=12)
    raw = sei.TestExtractSeiMessages()._make_synthetic_mp4([payload])
    clip.write_bytes(raw)
    os.utime(clip, (1000, 1000))
    paths = [EVENT + '/front.mp4']
    sealed = vault.lock(vault.plan(paths)['id'], paths)
    with zipfile.ZipFile(export(sealed, capsys, option)['path']) as package:
        item, = json.loads(package.read('manifest.json'))['items']
        assert package.read(item['member']) == raw
        assert set(item.get('first_sample', {})) == keys
        if option == '--location':
            assert item['first_sample']['latitude_deg'] == 42
        if option == '--telemetry':
            assert item['first_sample']['vehicle_speed_mps'] == 12


@pytest.mark.parametrize('stage', ['copy', 'package', 'receipt'])
def test_process_exit(sealed, monkeypatch, capsys, stage):
    link = os.link

    def publish(src, dst, **kwargs):
        link(src, dst, **kwargs)
        if (stage == 'package' and dst.endswith('.zip')) or (stage == 'receipt' and dst.endswith('.export-0')):
            os._exit(71)

    write = zipfile.ZipFile.open

    def interrupt(package, name, mode='r', **kwargs):
        if mode == 'w' and name.filename.startswith('originals/'):
            os._exit(71)
        return write(package, name, mode, **kwargs)

    pid = os.fork()
    if pid == 0:
        try:
            if stage == 'copy':
                monkeypatch.setattr(zipfile.ZipFile, 'open', interrupt)
            else:
                monkeypatch.setattr(os, 'link', publish)
            request(sealed)
        finally:
            os._exit(72)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 71
    files = list((file_safety.VAULT.parent / 'teslausb-exports').iterdir())
    assert len(files) == int(stage != 'copy')
    if stage == 'receipt':
        assert request(sealed) == 1
    else:
        assert vault.status(sealed['id']) == sealed
        export(sealed, capsys)
    events = vault.status(sealed['id'])['evidence']['events']
    assert len(events) == 2 and events[-1]['event'] == 'export-0'


def test_unsafe_destination(sealed, tmp_path):
    root = file_safety.VAULT.parent / 'teslausb-exports'
    other = tmp_path / 'unrelated'
    other.mkdir()
    root.symlink_to(other)
    assert request(sealed) == 1
    assert not list(other.iterdir())
    root.unlink()
    root.mkdir(mode=0o700)
    existing = root / (sealed['id'] + '-0.zip')
    existing.write_bytes(b'unrelated')
    existing.chmod(0o600)
    assert request(sealed) == 1
    assert existing.read_bytes() == b'unrelated'
    assert vault.status(sealed['id']) == sealed


def test_release_does_not_change_export(sealed, capsys):
    first = export(sealed, capsys)
    second = export(vault.status(sealed['id']), capsys, '--metadata')
    assert first['path'] != second['path']
    released = vault.release(sealed['id'], confirm=sealed['id'])
    assert request(released) == 1
    for report in first, second:
        path = Path(report['path'])
        assert check(path, sealed['public_key']).returncode == 0
        assert hashlib.sha256(path.read_bytes()).hexdigest() == report['artifact_sha256']


def test_no_implicit_privacy_flags(sealed):
    with pytest.raises(SystemExit):
        request(sealed, '--loc')
    assert vault.status(sealed['id']) == sealed


def test_nonfinite_optional_fields(archive, capsys):
    import test_sei_parser as sei

    folder = archive / 'SavedClips/one'
    event = folder / 'event.json'
    event.write_bytes(b'{"speed":NaN,"brake":true}')
    clip = folder / 'front.mp4'
    payload = sei._make_sei_protobuf(lat=37.774929, lon=10, speed=float('nan'))
    clip.write_bytes(sei.TestExtractSeiMessages()._make_synthetic_mp4([payload]))
    for path in [clip, event]:
        os.utime(path, (1000, 1000))
    sealed = vault.lock(vault.plan([EVENT])['id'], [EVENT])
    with zipfile.ZipFile(export(sealed, capsys, '--telemetry', '--location')['path']) as package:
        manifest = json.loads(package.read('manifest.json'))
        assert manifest['companions'][EVENT] == {'brake': True}
        sample = manifest['items'][-1]['first_sample']
        assert 'vehicle_speed_mps' not in sample
        assert sample['latitude_deg'] == pytest.approx(37.774929)


def test_package_signature_domain(sealed, capsys):
    from services import incident_evidence

    with zipfile.ZipFile(export(sealed, capsys)['path']) as package:
        with pytest.raises(ValueError):
            incident_evidence.authenticate(package.comment, sealed['public_key'])


@pytest.mark.parametrize('kind', ['link', 'fifo', 'public', 'hardlink'])
def test_unsafe_retry_file(sealed, tmp_path, kind):
    root = tmp_path / 'teslausb-exports'
    root.mkdir(mode=0o700)
    path = root / (sealed['id'] + '-0.zip')
    if kind == 'fifo':
        os.mkfifo(path)
    elif kind == 'public':
        path.touch()
        path.chmod(0o644)
    elif kind == 'hardlink':
        os.link(file_safety.incident_key(), path)
    else:
        path.symlink_to(file_safety.incident_key())
    assert request(sealed) == 1
    assert vault.status(sealed['id']) == sealed


def test_export_filesystem_must_match_reserve(sealed, monkeypatch, tmp_path, capsys):
    root = tmp_path / 'teslausb-exports'
    root.mkdir(mode=0o700)
    fstat = os.fstat

    def other_device(fd):
        info = fstat(fd)
        if info.st_ino == root.stat().st_ino:
            return os.stat_result((*info[:2], -1, *info[3:]))
        return info

    monkeypatch.setattr(os, 'fstat', other_device)
    assert request(sealed) == 1
    assert 'different filesystem' in capsys.readouterr().err
    assert not list(root.iterdir())
    assert vault.status(sealed['id']) == sealed


def test_receipt_space_recovery_and_concurrent_lock(sealed, monkeypatch, capsys):
    def full(*args):
        with pytest.raises(BlockingIOError):
            vault.lock(sealed['id'], [EVENT])
        raise OSError('vault full')

    with monkeypatch.context() as fault:
        fault.setattr(vault, '_record_export', full)
        assert request(sealed) == 1
        assert 'vault full' in capsys.readouterr().err
    assert vault.status(sealed['id']) == sealed
    saved, = (file_safety.VAULT.parent / 'teslausb-exports').iterdir()
    inode = saved.stat().st_ino
    report = export(sealed, capsys)
    assert Path(report['path']).stat().st_ino == inode
    assert len(vault.status(sealed['id'])['evidence']['events']) == 2


def test_sample_cannot_cross_scan_limit(archive, capsys, monkeypatch):
    import test_sei_parser as sei
    from services import sei_parser

    build = sei._make_sei_nal
    monkeypatch.setattr(sei, '_make_sei_nal', lambda data: build(data).replace(
        b'\x42\x42\x42\x69', b'\x42' * 1024**2 + b'\x69', 1))
    raw = sei.TestExtractSeiMessages()._make_synthetic_mp4([sei._make_sei_protobuf(speed=12)])
    clip = archive / 'SavedClips/one/front.mp4'
    clip.write_bytes(raw)
    os.utime(clip, (1000, 1000))
    assert next(sei_parser.extract_sei_messages(str(clip))).vehicle_speed_mps == 12
    monkeypatch.setattr(sei_parser, '_decode_sei_nal', lambda _: pytest.fail('decoded beyond scan limit'))
    assert not list(sei_parser.extract_sei_messages(str(clip), max_walk_bytes=1024**2))
    paths = [EVENT + '/front.mp4']
    sealed = vault.lock(vault.plan(paths)['id'], paths)
    with zipfile.ZipFile(export(sealed, capsys, '--telemetry')['path']) as package:
        item, = json.loads(package.read('manifest.json'))['items']
        assert item['first_sample'] == {}
        assert package.read(item['member']) == raw
