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


@pytest.mark.parametrize('transport', ['git', 'curl'])
@pytest.mark.parametrize('fault', ['none', 'write', 'interrupt', 'invalid', 'space'])
def test_upgrade(tmp_path, transport, fault):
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
    saved, = root.glob('teslausb-config.*')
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
    owner = {'offline_ap': {'passphrase': SECRET}, 'network': {'samba_password': SECRET},
             'incident': {'timezone': 'UTC'}, 'camera_layout': ['front', 'back'],
             'removed': SECRET, 'cleanup': {'policies': {'SavedClips': {'enabled': False}}},
             'cloud_archive': {'delete_unsynced': False}}
    original = yaml.safe_dump(owner).encode()
    if fault == 'invalid':
        original += b'broken: [' + SECRET.encode()
    config.write_bytes(original)
    config.chmod(0o644)
    if fault == 'write':
        (install / 'config.yaml.previous').mkdir()
    if transport == 'git':
        (install / '.git').mkdir()
    else:
        with tarfile.open(tmp_path / 'release.tar.gz', 'w:gz') as archive:
            archive.add(release, arcname='release')

    commands = {
        'cat': 'if [ "$FAULT" = space ]; then echo partial; exit 1; fi; exec /bin/cat "$@"',
        'git': 'if [ "$1" = reset ]; then /bin/cp "$FIX/release/config.yaml" .; else exit 0; fi',
        'curl': '/bin/cp "$FIX/release.tar.gz" "$4"; exit',
        'cp': '/bin/cp "$@" || exit 1; [ "$1" = -a ] || exit 0',
    }
    for name, command in commands.items():
        path = tmp_path / name
        path.write_text('#!/bin/sh\nset -e\n' + command + """
if [ "$FAULT" = interrupt ]; then kill -TERM "$PPID"; fi
""")
        path.chmod(0o755)
    env = dict(os.environ, PATH=f'{tmp_path}:{Path(sys.executable).parent}:{os.environ["PATH"]}',
               FAULT=fault, FIX=str(tmp_path), TMPDIR=str(tmp_path))
    result = subprocess.run(['bash', 'upgrade.sh'], cwd=install, env=env, input='n',
                            text=True, capture_output=True, timeout=15)
    output = result.stdout + result.stderr
    assert not list(tmp_path.glob('teslausb-config.*'))
    assert SECRET not in output
    if fault == 'space':
        assert result.returncode != 0
        assert not (tmp_path / 'checked').exists()
        assert config.read_bytes() == original
        return
    assert (tmp_path / 'checked').exists(), output
    if fault == 'none':
        assert result.returncode == 0, output
        merged = yaml.safe_load(config.read_bytes())
        assert merged['offline_ap']['passphrase'] == SECRET
        assert merged['network']['samba_password'] == SECRET
        assert merged['incident'] == {'timezone': 'UTC', 'before_seconds': 120, 'after_seconds': 60}
        assert merged['camera_layout'] == owner['camera_layout']
        assert merged['cleanup']['policies'] == owner['cleanup']['policies']
        assert merged['cloud_archive']['delete_unsynced'] is False
        assert 'removed' not in merged and 'Skipped setting: removed' in output
        assert config.with_suffix('.yaml.previous').read_bytes() == defaults
    else:
        assert result.returncode != 0
        assert config.read_bytes() == original
        assert 'Restored original config.yaml' in output
    # Readers such as the chime scheduler run as another user.
    assert config.stat().st_mode & 0o777 == 0o644
