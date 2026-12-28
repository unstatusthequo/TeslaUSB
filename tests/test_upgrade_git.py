"""Exercise the installed upgrade command against a file-only Git remote."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not shutil.which('git'), reason='Real Git upgrade tests require git')


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.setenv('GIT_ALLOW_PROTOCOL', 'file')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('TMPDIR', str(tmp_path))
    monkeypatch.setenv('PATH', f'{Path(sys.executable).parent}:{os.environ["PATH"]}')
    origin = tmp_path / 'origin.git'
    install = tmp_path / 'install'

    def git(*args, cwd=origin, data=None):
        return subprocess.check_output(['git', *args], cwd=cwd, input=data).decode().strip()

    git('init', '--bare', '-b', 'main', origin, cwd=tmp_path)
    files = {name: (ROOT / name).read_bytes() for name in (
        'config.yaml', 'upgrade.sh', 'scripts/web/upgrade.py', 'scripts/web/config.py',
        'scripts/web/carry_settings.py', 'scripts/web/helpers/config_updater.py',
        'scripts/web/helpers/config_yaml.py')}
    files['scripts/web/services/network_policy.py'] = b"""
import subprocess, sys
if sys.argv[1:2] == ['download']:
    sys.exit(subprocess.call(sys.argv[2:]))
"""
    # Independent histories simulate an upstream force update. Entry scripts
    # deliberately have no executable bit in either tree.
    for branch in ('main', 'replacement'):
        files['setup_usb.sh'] = files['cleanup.sh'] = branch.encode()
        if branch == 'replacement':
            files['release-only.py'] = b'# new module'
        stream = [f'commit refs/heads/{branch}\n'.encode(),
                  b'committer Fixture <test@example.org> 1234567890 +0000\ndata 0\n\n']
        for name, data in files.items():
            stream.extend([f'M 100644 inline {name}\ndata {len(data)}\n'.encode(), data, b'\n'])
        git('fast-import', '--quiet', data=b''.join(stream) + b'\ndone\n')
    old = git('rev-parse', 'main')
    new = git('rev-parse', 'replacement')
    git('clone', '--single-branch', '--no-local', origin, install, cwd=tmp_path)
    git('update-ref', 'refs/heads/main', new)
    config = install / 'config.yaml'
    owner = yaml.safe_load(config.read_bytes())
    owner['network']['web_port'] = 8123
    config.write_text(yaml.safe_dump(owner))
    (install / 'usb_cam.img').write_bytes(b'synthetic media')
    return install, old, new


def run(install, option):
    result = subprocess.run(['bash', 'upgrade.sh', option], cwd=install,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_git_preflight_preserves_entire_checkout(checkout):
    install, old, new = checkout

    def snapshot():
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in install.rglob('*')}

    before = snapshot()
    assert f'{old[:12]} -> {new[:12]}' in run(install, '--preflight')
    assert snapshot() == before


def test_git_pins_previous_revision(checkout):
    install, old, _ = checkout
    run(install, '--yes')
    assert subprocess.check_output(['git', 'rev-parse', 'refs/teslausb/rollback'],
                                   cwd=install, text=True).strip() == old


@pytest.mark.parametrize('damage', ['none', 'index', 'helper'])
def test_git_offline_recovery(checkout, damage):
    install, _, _ = checkout
    config = install / 'config.yaml'
    original = config.read_bytes()
    run(install, '--yes')
    assert (install / 'cleanup.sh').read_text() == 'replacement'
    assert yaml.safe_load(config.read_bytes())['network']['web_port'] == 8123
    assert (install / 'release-only.py').exists()
    (install.parent / 'origin.git').rename(install.parent / 'offline.git')
    if damage == 'helper':
        (install / 'scripts/web/upgrade.py').write_text('broken syntax!')
    if damage == 'index':
        (install / '.git/index').write_bytes(b'truncated')
        (install / '.git/index.lock').touch()
    run(install, '--rollback')
    assert not (install / '.git/index.lock').exists()
    assert not (install / 'release-only.py').exists()
    assert (install / 'cleanup.sh').read_text() == 'main'
    assert config.read_bytes() == original
    assert (install / 'usb_cam.img').read_bytes() == b'synthetic media'
    for name in ('setup_usb.sh', 'cleanup.sh', 'upgrade.sh'):
        assert os.access(install / name, os.X_OK)


def test_rollback_leaves_live_git_writer_alone(checkout):
    import time

    install, _, _ = checkout
    run(install, '--yes')
    lock = install / '.git/index.lock'
    config = install / 'config.yaml'
    config.write_text('later: setting')
    with subprocess.Popen(['git', 'update-index', '--index-info'], cwd=install, stdin=subprocess.PIPE) as writer:
        try:
            deadline = time.monotonic() + 5
            while not lock.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert lock.exists()
            result = subprocess.run(['bash', 'upgrade.sh', '--rollback'], cwd=install,
                                    text=True, capture_output=True, timeout=10)
            assert result.returncode == 1 and 'Git is busy' in result.stderr
            assert lock.exists() and config.read_text() == 'later: setting'
        finally:
            writer.communicate(b'', timeout=5)
