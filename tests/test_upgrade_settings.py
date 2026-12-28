"""Run both upgrade transports without network access or setup."""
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

    def retry(callback):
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


def run_upgrade(tmp_path, transport, fault, mode=0o600):
    install = tmp_path / 'install'
    release = tmp_path / 'release'
    web = release / 'scripts/web'
    (web / 'helpers').mkdir(parents=True)
    (web / 'services').mkdir()
    for name in ('config.py', 'carry_settings.py', 'helpers/config_updater.py', 'helpers/config_yaml.py'):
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
    config = install / 'config.yaml'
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
        shutil.copy(web / 'carry_settings.py', install / 'scripts/web')
    if fault == 'clean':
        script = install / 'upgrade.sh'
        script.write_text(script.read_text().replace('git reset --hard origin/$BRANCH', 'exit 0'))

    owner = {'offline_ap': {'passphrase': SECRET}, 'network': {'samba_password': SECRET},
             'incident': {'timezone': 'UTC'}, 'camera_layout': ['front', 'back'],
             'removed': SECRET, 'cleanup': {'policies': {'SavedClips': {'enabled': False}}},
             'cloud_archive': {'delete_unsynced': False}}
    original = yaml.safe_dump(owner).encode()
    if fault == 'invalid':
        original += b'broken: [' + SECRET.encode()
    if fault == 'empty_patch':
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
        'cat': 'if [ "$FAULT" = space ]; then echo partial; exit 1; fi; exec /bin/cat "$@"',
        'stat': 'exit 99',
        'sudo': 'test "$PWD" = "$FIX/install"; test "$1" = ./setup_usb.sh; touch "$FIX/setup"; exit',
        'chmod': 'if [ "$FAULT:$1" = late:+x ]; then exit 1; fi; exec /bin/chmod "$@"',
        'mv': 'test "$(dirname "$2")" = "$FIX/install"; '
              'test -f "$FIX"/teslausb-config.*; exec /bin/mv "$@"',
        'git': '[ "$1" = reset ] || exit 0; [ "$FAULT" != reset_fail ] || exit 1; '
               '/bin/cp "$FIX/release/config.yaml" .',
        'curl': 'test "$2" = https://github.com/unstatusthequo/TeslaUSB/archive/refs/heads/main.tar.gz; '
                '[ "$FAULT" != fetch ] || exit 1; /bin/cp "$FIX/release.tar.gz" "$4"; exit',
        'cp': '/bin/cp "$@" || exit 1; [ "$1" = -a ] || exit 0',
    }
    for name, command in commands.items():
        path = tmp_path / name
        path.write_text('#!/bin/sh\nset -e\n' + command + """
if [ "$FAULT" = interrupt ]; then kill -TERM "$PPID"; fi
if [ "$FAULT" = restore_fail ]; then
    echo '#!/bin/sh' > "$FIX/chmod"
    echo 'exit 1' >> "$FIX/chmod"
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
    reply = 'y' if fault == 'setup' else 'n'
    result = subprocess.run(['bash', str(install / 'upgrade.sh')], cwd=tmp_path, env=env,
                            input=reply, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=15)
    if fault == 'setup':
        assert (tmp_path / 'setup').exists(), result.stdout
    output = result.stdout
    assert SECRET not in output
    assert not list(install.glob('.config-restore.*'))
    if fault == 'restore_fail':
        saved, = tmp_path.glob('teslausb-config.*')
        assert saved.read_bytes() == original and str(saved) in output
    else:
        assert not list(tmp_path.rglob('teslausb-config.*'))
    if fault in ('space', 'inside', 'missing', 'empty', 'symlink'):
        assert result.returncode != 0 and not (tmp_path / 'checked').exists()
        message = 'outside the installation' if fault == 'inside' else 'Cannot save'
        assert message in output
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
    assert config.stat().st_ino == before.st_ino and config.read_bytes() == original
    assert 'Restored original' not in output


@pytest.mark.parametrize('fault', ['longer', 'metadata', 'empty_patch', 'late', 'dash', 'setup'])
def test_publication(tmp_path, fault):
    config, before, _, defaults, status, output = run_upgrade(
        tmp_path, 'git' if fault == 'dash' else 'curl', fault)
    assert (status != 0) == (fault == 'late'), output
    assert 'Restored original' not in output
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
    config, _, _, defaults, status, output = run_upgrade(tmp_path, 'curl', 'restore_fail')
    assert config.read_bytes() == defaults
    assert status != 0 and 'Private copy retained' in output


@pytest.mark.parametrize('transport', ['git', 'curl'])
@pytest.mark.parametrize('fault', ['none', 'write', 'interrupt', 'invalid'])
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
        assert 'Restored original config.yaml' in output
        if fault == 'interrupt' and transport == 'curl':
            assert output.index('Backup directory removed') < output.index('Restored original')
        if fault == 'invalid':
            assert 'ParserError' in output.splitlines()
    assert (config.stat().st_uid, config.stat().st_gid) == (before.st_uid, before.st_gid)
    # Readers such as the chime scheduler run as another user.
    assert config.stat().st_mode & 0o777 == 0o644
