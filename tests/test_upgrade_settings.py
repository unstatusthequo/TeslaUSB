"""Run both upgrade transports without network access or setup."""
import ast
import re
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SECRET = 'synthetic-private-value'


def test_patch():
    from carry_settings import carry_settings

    owner = {'ap': {'password': SECRET, 'removed': 1, 'same': True},
             'types': {'flag': 1, 'names': ['a'], 'old': {'x': 1}},
             'options': {'custom': 3}, 'gone': {'nested': 'old'}}
    defaults = {'ap': {'password': 'public', 'new': 3, 'same': True},
                'types': {'flag': True, 'names': [], 'old': []}, 'options': {}}
    assert carry_settings(owner, defaults) == (
        {'ap.password': SECRET, 'types.names': ['a'], 'options': {'custom': 3}},
        ['ap.removed', 'gone.nested', 'types.flag', 'types.old'])


def test_unconfirmed_settings_stay_absent():
    from carry_settings import carry_settings

    defaults = yaml.safe_load((ROOT / 'config.yaml').read_bytes())
    assert carry_settings(defaults, defaults) == ({}, [])


@pytest.mark.parametrize('owner,defaults,expected', [
    ({'incident': {}}, {'incident': {'new': 1}}, ({}, [])),
    ({'future': [1]}, {'future': None}, ({'future': [1]}, [])),
    ({'rate': 2, 'flag': True}, {'rate': 1.5, 'flag': 1.5}, ({'rate': 2}, ['flag'])),
    ({'incident': {'timezone': 'UTC'}}, {}, ({}, ['incident.timezone'])),
])
def test_schema_changes(owner, defaults, expected):
    from carry_settings import carry_settings
    assert carry_settings(owner, defaults) == expected


@pytest.mark.parametrize('key', ['', 1, 'a.b', 'a\nb'])
def test_invalid_key(key):
    from carry_settings import carry_settings
    with pytest.raises(ValueError):
        carry_settings({'gone': {key: SECRET}}, {})


def test_callback_retry(tmp_path, monkeypatch, capsys):
    import carry_settings
    from helpers import config_updater

    def retry(callback, *, lock_fd):
        callback({})
        callback({'kept': 1})

    monkeypatch.setattr(config_updater, 'update_config_yaml', retry)
    saved = tmp_path / 'saved'
    saved.write_text(f'gone: {SECRET}\nkept: 1')
    capsys.readouterr()
    carry_settings.main(saved)
    assert capsys.readouterr().out == 'Skipped setting: gone\n'


def test_upgrade_warning():
    assert 'older `upgrade.sh`' in (ROOT / 'readme.md').read_text()


def snapshot(directory):
    return {p.relative_to(directory): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in directory.rglob('*')}


def run_upgrade(tmp_path, transport, fault, mode=0o600):
    install = tmp_path / 'install'
    release = tmp_path / 'release'
    web = release / 'scripts/web'
    (web / 'helpers').mkdir(parents=True)
    (web / 'services').mkdir()
    for name in ('config.py', 'carry_settings.py', 'upgrade.py', 'helpers/config_updater.py', 'helpers/config_yaml.py'):
        shutil.copy(ROOT / 'scripts/web' / name, web / name)
    (web / 'services/network_policy.py').write_text("""
import os, subprocess, sys
from pathlib import Path
if len(sys.argv) > 1:
    root = Path(os.environ['FIX'])
    saved, = root.rglob('teslausb-config.*')
    assert saved.stat().st_uid == os.geteuid()
    assert saved.stat().st_mode & 0o777 == 0o600
    assert saved.read_bytes() == (root / 'install/config.yaml').read_bytes()
    (root / 'checked').touch()
    sys.exit(subprocess.call(sys.argv[2:]))
""")
    for name in ('setup_usb.sh', 'cleanup.sh'):
        (release / name).touch()
    shutil.copy(ROOT / 'upgrade.sh', release)
    defaults = (ROOT / 'config.yaml').read_bytes()
    (release / 'config.yaml').write_bytes(defaults)
    shutil.copytree(release, install)
    (install / 'cleanup.sh').write_text('old code')
    (release / 'cleanup.sh').write_text('new code')
    (install / 'usb_cam.img').write_bytes(b'original image')
    (install / 'state.txt').write_text('present' if fault == 'preview' else 'edit')
    config = install / 'config.yaml'
    (release / 'new').mkdir()
    (release / 'new/module.py').write_text('added')
    if fault == 'longer':
        with (release / 'upgrade.sh').open('a') as script:
            script.write('\n' * 8192 + 'exit 42\n')
    if fault == 'metadata':
        with (web / 'carry_settings.py').open('a') as helper:
            helper.write("""
import os
for name in ('config.yaml', 'config.yaml.previous'):
    path = Path(__file__).resolve().parents[2] / name
    path.chmod(0o644)
    if os.geteuid() == 0:
        os.chown(path, 0, 0)
""")
    if fault == 'media':
        (release / 'usb_cam.img').write_bytes(b'unexpected replacement')
    if fault == 'blocked':
        (tmp_path / 'install_rollback').symlink_to(install)
    if fault == 'space':
        (tmp_path / 'sitecustomize.py').write_text(
            'import shutil\ndef fail(*a, **kw): raise OSError(28, "full")\nshutil.copyfile = fail')
    if fault == 'low':
        (tmp_path / 'sitecustomize.py').write_text(
            'import shutil, types\nshutil.disk_usage = lambda path: types.SimpleNamespace(free=1)')

    owner = {'offline_ap': {'passphrase': SECRET}, 'network': {'samba_password': SECRET},
             'incident': {'timezone': 'UTC'}, 'camera_layout': ['front', 'back'],
             'removed': SECRET, 'mapping': {'enabled': SECRET},
             'cleanup': {'policies': {'SavedClips': {'enabled': False}}},
             'cloud_archive': {'delete_unsynced': False}}
    original = yaml.safe_dump(owner).encode()
    if fault == 'invalid':
        original += b'broken: [' + SECRET.encode()
    if fault in ('empty_patch', 'empty_preview'):
        original = defaults
    config.write_bytes(original)
    config.chmod(mode)
    if os.geteuid() == 0:
        os.chown(config, 65534, 65534)
    before = config.stat()
    if fault == 'empty':
        config.write_bytes(b'')
    if fault == 'missing':
        config.unlink()
    if fault == 'symlink':
        config.rename(tmp_path / 'target')
        config.symlink_to(tmp_path / 'target')
    if fault == 'write':
        (install / 'config.yaml.previous').mkdir()
    if transport == 'git':
        (install / '.git').mkdir()
    else:
        with tarfile.open(tmp_path / 'release.tar.gz', 'w:gz') as archive:
            archive.add(release, arcname='release')

    commands = {
        'stat': 'exit 99',
        'sudo': 'test "$PWD" = "$FIX/install"; test "$1" = ./setup_usb.sh; touch "$FIX/setup"; exit',
        'chmod': 'if [ "$FAULT:$1" = late:+x ]; then exit 1; fi; exec /bin/chmod "$@"',
        'git': '''
if [ "$1" = -c ]; then test "$2" = gc.auto=0; shift 2; fi
case "$1" in
  init|update-ref|read-tree) exit ;;
  remote) echo origin; exit ;;
  fetch) exit ;;
  rev-parse) if [ "$2" = HEAD ]; then printf "%040d" 1; else printf "%040d" 2; fi; exit ;;
  show) exec /bin/cat "$FIX/release/config.yaml" ;;
  ls-tree) if [ "$FAULT" = media ]; then printf "100644 blob x 1234\\tusb_cam.img\\0"; fi
           printf "100644 blob x 1234\\tconfig.yaml\\0"; exit ;;
  reset)
    if [ "$3" = "$(printf '%040d' 1)" ]; then
        printf "old code" > cleanup.sh
        exit
    fi
    [ "$3" = "$(printf '%040d' 2)" ]
    [ "$FAULT" != reset_fail ] || exit 1
    /bin/cp "$FIX/release/config.yaml" "$FIX/release/cleanup.sh" . ;;
  ls-files) exit ;;
  *) exit 1 ;;
esac
''',
        'curl': 'test "$2" = https://github.com/unstatusthequo/TeslaUSB/archive/refs/heads/main.tar.gz; '
                '[ "$FAULT" != fetch ] || exit 1; /bin/cp "$FIX/release.tar.gz" "$4"; exit',
        'cp': '/bin/cp "$@" || exit 1; [ "$1" = -a ] || exit 0',
    }
    for name, command in commands.items():
        path = tmp_path / name
        path.write_text('#!/bin/sh\nset -e\n' + command + """
if [ "$FAULT" = kill ]; then kill -KILL "$UPGRADE_PID"; kill -KILL "$PPID"; fi
if [ "$FAULT" = interrupt ] || [ "$FAULT" = sigint ]; then
    if [ "$FAULT" = sigint ]; then kill -INT "$PPID"; else kill -TERM "$PPID"; fi
    sleep 0.4
    echo orphan > cleanup.sh
fi
if [ "$FAULT" = restore_fail ]; then
    mkdir "$FIX/install/blocked"
    /bin/mv "$FIX/install/config.yaml" "$FIX/install/blocked/"
    mkdir "$FIX/install/config.yaml"
    exit 1
fi
""")
        path.chmod(0o755)
    env = dict(os.environ, PATH=f'{tmp_path}:{Path(sys.executable).parent}:{os.environ["PATH"]}',
               FAULT=fault, FIX=str(tmp_path), TMPDIR=str(tmp_path))
    if fault == 'inside':
        env['TMPDIR'] = str(install)
    if fault == 'dash':
        (tmp_path / '-temp').mkdir()
        env['TMPDIR'] = '-temp'
    if fault in ('space', 'low'):
        env['PYTHONPATH'] = str(tmp_path)
    args = ['--yes']
    if fault in ('clean', 'setup', 'eof', 'spaces'):
        args = []
    if fault in ('preview', 'empty_preview'):
        args = ['--preflight']
    tree = snapshot(install)
    command = ['bash', str(install / 'upgrade.sh'), *args]
    if fault == 'kill':
        command = ['bash', '-c', 'export UPGRADE_PID=$$; exec "$@"', 'bash', *command]
    result = subprocess.run(command, cwd=tmp_path, env=env,
                            input={'setup': 'y\n', 'spaces': ' yes  \n', 'eof': ''}.get(fault, 'n\n'), text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
    output = result.stdout
    assert SECRET not in output
    assert not (tmp_path / 'setup').exists()
    assert not list(install.glob('.config-restore.*'))
    if fault != 'kill':
        assert not list(tmp_path.rglob('teslausb-config.*'))
        assert not list(tmp_path.glob('teslausb-release.*'))
    if fault in ('clean', 'preview', 'empty_preview', 'blocked', 'invalid', 'low'):
        assert tree == snapshot(install)
        assert not (tmp_path / 'install_rollback/current').exists()
    if fault in ('space', 'inside', 'missing', 'empty', 'symlink'):
        assert result.returncode != 0 and not (tmp_path / 'checked').exists()
        message = 'outside the installation' if fault == 'inside' else 'Cannot save'
        assert message in output
    elif fault in ('low', 'blocked'):
        assert not (tmp_path / 'checked').exists()
    else:
        assert (tmp_path / 'checked').exists(), output
    return config, before, original, defaults, result.returncode, output


@pytest.mark.parametrize('fault', ['space', 'inside', 'missing', 'empty', 'symlink'])
def test_input_guards(tmp_path, fault):
    config, _, original, _, _, _ = run_upgrade(tmp_path, 'git', fault)
    if fault == 'missing':
        assert not config.exists()
    else:
        assert config.read_bytes() == (b'' if fault == 'empty' else original)
        assert config.is_symlink() == (fault == 'symlink')


@pytest.mark.parametrize('fault', ['fetch', 'clean', 'reset_fail'])
def test_no_replacement(tmp_path, fault):
    transport = 'curl' if fault == 'fetch' else 'git'
    config, before, original, _, status, output = run_upgrade(tmp_path, transport, fault)
    assert (status == 0) == (fault == 'clean')
    if fault == 'fetch':
        assert 'Failed to download repository archive' in output
        assert 'unbound variable' not in output
    assert config.read_bytes() == original
    assert config.stat().st_ino == before.st_ino
    assert 'Restored original' not in output


@pytest.mark.parametrize('fault', ['longer', 'metadata', 'empty_patch', 'late', 'dash', 'setup'])
def test_publication(tmp_path, fault):
    config, before, _, defaults, status, output = run_upgrade(
        tmp_path, 'git' if fault == 'dash' else 'curl', fault)
    assert (status != 0) == (fault == 'late'), output
    if fault == 'late':
        assert 'Restored original' in output
        assert (config.parent / 'cleanup.sh').read_text() == 'old code'
        return
    merged = yaml.safe_load(config.read_bytes())
    if fault == 'empty_patch':
        assert merged == yaml.safe_load(defaults)
    else:
        assert merged['offline_ap']['passphrase'] == SECRET and 'removed' not in merged
    for path in (config, config.with_suffix('.yaml.previous')):
        info = path.stat()
        assert info.st_mode & 0o777 == 0o600
        assert (info.st_uid, info.st_gid) == (before.st_uid, before.st_gid)


def test_restore_failure(tmp_path):
    _, _, original, _, status, output = run_upgrade(tmp_path, 'curl', 'restore_fail')
    assert (tmp_path / 'install_rollback/current/config.yaml').read_bytes() == original
    assert status != 0 and 'Recovery incomplete' in output


@pytest.mark.parametrize('transport', ['git', 'curl'])
@pytest.mark.parametrize('fault', ['none', 'write', 'interrupt', 'sigint', 'invalid'])
def test_upgrade(tmp_path, transport, fault):
    config, before, original, defaults, status, output = run_upgrade(tmp_path, transport, fault, 0o644)
    if fault == 'none':
        owner = yaml.safe_load(original)
        assert status == 0, output
        merged = yaml.safe_load(config.read_bytes())
        assert merged['offline_ap']['passphrase'] == SECRET
        assert merged['network']['samba_password'] == SECRET
        assert merged['incident'] == {'timezone': 'UTC', 'before_seconds': 120, 'after_seconds': 60}
        assert merged['camera_layout'] == owner['camera_layout']
        assert merged['cleanup']['policies'] == owner['cleanup']['policies']
        assert merged['cloud_archive']['delete_unsynced'] is False
        assert 'removed' not in merged and 'Skipped setting: removed' in output
        assert config.with_suffix('.yaml.previous').stat().st_mode & 0o777 == 0o644
        assert config.with_suffix('.yaml.previous').read_bytes() == defaults
    else:
        assert status != 0
        assert config.read_bytes() == original
        if fault == 'invalid':
            assert '  BLOCK configuration:' in output and 'Restored original' not in output
        else:
            assert 'Restored original config.yaml' in output
            assert (config.parent / 'cleanup.sh').read_text() == 'old code'
    assert (config.stat().st_uid, config.stat().st_gid) == (before.st_uid, before.st_gid)
    # Readers such as the chime scheduler run as another user.
    assert config.stat().st_mode & 0o777 == 0o644


def checks_from(output):
    rows = re.findall(r'^  (OK|WARN|BLOCK) +(\w+):', output, re.M)
    return {name: status.lower() for status, name in rows}


@pytest.mark.parametrize('transport', ['git', 'curl'])
@pytest.mark.parametrize('fault', ['preview', 'empty_preview', 'blocked', 'low'])
def test_preflight(tmp_path, transport, fault):
    _, _, _, _, status, output = run_upgrade(tmp_path, transport, fault)
    if fault in ('low', 'blocked'):
        assert status == 1 and checks_from(output) == {('space' if fault == 'low' else 'rollback'): 'block'}
        return
    assert checks_from(output) == {
        'configuration': 'ok' if fault == 'empty_preview' else 'warn',
        'recording': 'warn' if fault == 'preview' else 'ok',
        'space': 'block' if fault == 'low' else 'ok',
        'rollback': 'block' if fault == 'blocked' else 'ok',
    }
    assert status == int(fault in ('blocked', 'low'))
    fingerprint = r'[0-9a-f]{12}'
    old, new = ('', '') if transport == 'git' else ('local-', 'archive-')
    assert re.search(rf'^Upgrade plan .*: {old}{fingerprint} -> {new}{fingerprint}$', output, re.M)
    assert len(re.findall(r'^  [12]\. .*already done', output, re.M)) == 2
    assert re.search(r'^Disk-writing steps:\n  1\. ', output, re.M)
    if fault == 'preview':
        assert 'parked' in output and 'interrupts recording' in output
        assert re.search(r'^Settings carried: .*offline_ap\.passphrase', output, re.M)
        assert re.search(r'^Settings dropped: .*removed', output, re.M)
        assert re.search(r'^New settings with defaults: .*network\.web_port', output, re.M)
        assert 'Setting not carried: mapping.enabled (type changed from str to bool)' in output


def rerun(tmp_path, option):
    result = subprocess.run(['bash', 'upgrade.sh', option], cwd=tmp_path / 'install',
                            env=dict(os.environ, TMPDIR=str(tmp_path), FIX=str(tmp_path),
                                     FAULT='none', PATH=f'{tmp_path}:{Path(sys.executable).parent}:{os.environ["PATH"]}'),
                            capture_output=True, text=True, timeout=15)
    assert SECRET not in result.stdout + result.stderr
    return result


@pytest.mark.parametrize('transport', ['git', 'curl'])
@pytest.mark.parametrize('fault', ['none', 'kill'])
def test_offline_rollback(tmp_path, transport, fault):
    config, before, original, _, status, output = run_upgrade(tmp_path, transport, fault, 0o640)
    assert (status == -9 if fault == 'kill' else status == 0), output
    code = config.parent / 'cleanup.sh'
    assert code.read_text() == 'new code' and config.read_bytes() != original
    store = tmp_path / 'install_rollback'
    point = store / 'current'
    backup = point / 'config.yaml'
    assert store.stat().st_mode & 0o777 == point.stat().st_mode & 0o777 == 0o700
    assert backup.stat().st_mode & 0o777 == 0o600
    assert backup.stat().st_uid == before.st_uid and backup.read_bytes() == original
    assert SECRET not in (point / 'manifest.json').read_text()
    if transport == 'curl':
        with tarfile.open(point / 'code.tar') as archive:
            assert 'cleanup.sh' in archive.getnames()
            assert not {'config.yaml', 'state.txt', 'usb_cam.img'} & set(archive.getnames())
    if fault == 'kill':
        for leftover in tmp_path.glob('teslausb-release.*'):
            shutil.rmtree(leftover)
        assert rerun(tmp_path, '--yes').returncode == 1
        assert backup.read_bytes() == original
    (config.parent / 'scripts/web/services/network_policy.py').write_text('raise SystemExit(42)')
    for _ in range(2):
        result = rerun(tmp_path, '--rollback')
        assert result.returncode == 0, result.stderr
        assert code.read_text() == 'old code' and config.read_bytes() == original
        assert config.stat().st_mode & 0o777 == 0o640
        assert (config.stat().st_uid, config.stat().st_gid) == (before.st_uid, before.st_gid)
        assert (config.parent / 'usb_cam.img').read_bytes() == b'original image'
        assert (config.parent / 'state.txt').read_text() == 'edit'


def test_replace_point(tmp_path):
    config, _, original, _, status, _ = run_upgrade(tmp_path, 'curl', 'none')
    assert status == 0
    point = tmp_path / 'install_rollback/current'
    first = point.resolve()
    working = config.read_bytes()
    assert working != original
    assert rerun(tmp_path, '--yes').returncode == 0
    assert point.resolve() != first and not first.exists()
    assert (point / 'config.yaml').read_bytes() == working


def test_failed_publication_keeps_last_point(tmp_path, monkeypatch):
    config, _, original, _, status, _ = run_upgrade(tmp_path, 'curl', 'none')
    assert status == 0
    working = snapshot(config.parent)
    point = tmp_path / 'install_rollback/current'
    first = point.resolve()
    (tmp_path / 'sitecustomize.py').write_text("""
import os
from pathlib import Path
replace = os.replace
def fail(src, dest):
    if Path(dest).name == 'current':
        raise OSError('injected publication failure')
    replace(src, dest)
os.replace = fail
""")
    monkeypatch.setenv('PYTHONPATH', str(tmp_path))
    assert rerun(tmp_path, '--yes').returncode == 1
    assert snapshot(config.parent) == working
    assert point.resolve() == first and (point / 'config.yaml').read_bytes() == original
    assert list(point.parent.glob('point-*')) == [first]
    assert rerun(tmp_path, '--rollback').returncode == 0
    assert config.read_bytes() == original


@pytest.mark.parametrize('transport', ['git', 'curl'])
def test_release_cannot_replace_media(tmp_path, transport):
    config, before, original, _, status, _ = run_upgrade(tmp_path, transport, 'media')
    assert status == 1 and config.stat().st_ino == before.st_ino
    assert config.read_bytes() == original
    assert (config.parent / 'usb_cam.img').read_bytes() == b'original image'
    assert not (tmp_path / 'install_rollback').exists()


@pytest.mark.parametrize('fault', ['spaces', 'eof'])
def test_confirmation(tmp_path, fault):
    config, _, original, _, status, output = run_upgrade(tmp_path, 'curl', fault)
    assert status == 0, output
    assert (config.read_bytes() == original) == (fault == 'eof')


def test_launcher_and_recovery_paths():
    launcher = (ROOT / 'upgrade.sh').read_text()
    assert 'exec python3' in launcher and 'git fetch' not in launcher
    assert '$(pwd -P)_rollback' in (ROOT / 'docs/operator/UPGRADE.md').read_text()
    source = (ROOT / 'scripts/web/upgrade.py').read_text()
    ast.parse(source, feature_version=(3, 11))
    assert 'Path.cwd()' not in source


@pytest.mark.parametrize('name,allowed', [
    ('USB.IMG', False), ('data/sub/clip.MP4', False), ('data/db.SQLITE', False),
    ('tests/fixtures/clip.mp4', True), ('scripts/thumbnails/test.py', True),
    ('tests/cert.pem', True), ('../outside', False), ('link', False), ('hard', False),
])
def test_release_path(tmp_path, name, allowed):
    from upgrade import check_path
    (tmp_path / 'target').touch()
    (tmp_path / 'link').symlink_to('target')
    os.link(tmp_path / 'target', tmp_path / 'hard')
    if allowed:
        check_path(tmp_path, name)
    else:
        with pytest.raises(ValueError, match='Unsafe release path'):
            check_path(tmp_path, name)


def test_archive_root_and_atomic_restore(tmp_path, monkeypatch):
    from upgrade import extract
    path = tmp_path / 'file'
    path.write_text('old')
    path.chmod(0o664)
    archive = tmp_path / 'backup.tar'
    with tarfile.open(archive, 'w') as tar:
        tar.add(path, arcname='file')
    with pytest.raises(ValueError, match='archive'):
        extract(tmp_path, archive, tmp_path, release=True)
    path.write_text('new')
    path.chmod(0o444)
    with path.open() as original:
        monkeypatch.delattr(tarfile, 'data_filter', raising=False)
        extract(tmp_path, archive, tmp_path)
        assert original.read() == 'new'
    assert path.read_text() == 'old' and path.stat().st_mode & 0o777 == 0o664


@pytest.mark.parametrize('drop', [True, False])
def test_warning_only_names_relevant_changes(tmp_path, drop):
    from upgrade import configuration_detail
    detail = configuration_detail({'dropped': ['x'] if drop else [], 'skipped': [] if drop else ['x']})
    assert ('Dropped' in detail) == drop
    assert ('type changes' in detail) != drop
