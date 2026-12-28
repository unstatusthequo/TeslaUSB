"""Exercise offline recovery against the disposable download installation."""
import fcntl
import os

import pytest

from test_upgrade_settings import SECRET, rerun, run_upgrade, snapshot


@pytest.fixture
def point(tmp_path):
    *_, status, output = run_upgrade(tmp_path, 'curl', 'none')
    assert status == 0, output
    return tmp_path / 'install_rollback/current'


@pytest.mark.parametrize('backup,kind', [('config.yaml', 'settings'), ('code.tar', 'code')])
def test_damaged_backup_rejected_before_replacement(tmp_path, point, backup, kind):
    (point / backup).write_text(SECRET)
    install = tmp_path / 'install'
    before = snapshot(install)
    result = rerun(tmp_path, '--rollback')
    assert result.returncode == 1 and f'Damaged {kind} backup' in result.stderr
    assert snapshot(install) == before
    assert not (point / 'pending').exists()


def test_no_rollback_point(tmp_path):
    *_, status, output = run_upgrade(tmp_path, 'curl', 'preview')
    assert status == 0, output
    result = rerun(tmp_path, '--rollback')
    assert result.returncode == 1 and 'No rollback point' in result.stderr


@pytest.mark.parametrize('lock', ['.', '.config.yaml.lock'])
@pytest.mark.parametrize('option', ['--yes', '--rollback'])
def test_busy_lock_blocks_before_transfer_or_replacement(tmp_path, point, lock, option):
    install = tmp_path / 'install'
    checked = tmp_path / 'checked'
    checked.unlink()
    fd = os.open(install / lock, os.O_RDONLY if lock == '.' else os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        before = snapshot(install)
        result = rerun(tmp_path, option)
        assert result.returncode == 1 and not checked.exists()
        assert any(word in result.stderr.lower() for word in ('busy', 'locked', 'in progress', 'another'))
        assert snapshot(install) == before
    finally:
        os.close(fd)


def test_pending_prevents_another_download(tmp_path, point):
    checked = tmp_path / 'checked'
    checked.unlink()
    (point / 'pending').touch()
    result = rerun(tmp_path, '--yes')
    assert result.returncode == 1 and '--rollback' in result.stdout + result.stderr
    assert not checked.exists()


def test_manual_edit_during_publication_preserves_previous_point(tmp_path, point, monkeypatch):
    previous = point.resolve()
    (tmp_path / 'sitecustomize.py').write_text("""
import os, shutil
from pathlib import Path
copy = shutil.copyfile
def edit(src, dst, **kwargs):
    result = copy(src, dst, **kwargs)
    path = Path(dst)
    if path.name == 'config.yaml' and path.parent.name.startswith('point-'):
        (Path(os.environ['FIX']) / 'install/config.yaml').write_text('manual: true')
    return result
shutil.copyfile = edit
""")
    monkeypatch.setenv('PYTHONPATH', str(tmp_path))
    result = rerun(tmp_path, '--yes')
    assert result.returncode == 1 and 'Settings changed' in result.stderr
    assert (tmp_path / 'install/config.yaml').read_text() == 'manual: true'
    assert point.resolve() == previous


@pytest.mark.parametrize('option', ['--yes', '--rollback'])
def test_retire_abandoned_points_and_links_only(tmp_path, point, option):
    orphan = point.parent / 'point-abandoned'
    orphan.mkdir(mode=0o700)
    (orphan / 'config.yaml').write_text(SECRET)
    link = point.parent / 'point-abandoned.link'
    link.symlink_to(orphan.name)
    unrelated = point.parent / 'notes'
    unrelated.touch()
    result = rerun(tmp_path, option)
    assert result.returncode == 0, result.stderr
    assert not orphan.exists() and not link.is_symlink()
    assert unrelated.exists() and (point / 'manifest.json').is_file()


def test_refuse_unsafe_recovery_copy(tmp_path, point):
    (tmp_path / 'install/scripts/web/upgrade.py').unlink()
    (point / 'upgrade.py').write_text("from pathlib import Path\nPath('executed').touch()")
    point.chmod(0o755)
    result = rerun(tmp_path, '--rollback')
    assert result.returncode != 0 and not (tmp_path / 'install/executed').exists()


@pytest.mark.parametrize('contents,interrupted', [(None, False), ('edited', False), ('ad', True)])
def test_remove_added_files_after_download(tmp_path, point, contents, interrupted):
    added = tmp_path / 'install/new/module.py'
    assert added.read_text() == 'added'
    if contents:
        added.write_text(contents)
    if interrupted:
        (point / 'pending').touch()
    result = rerun(tmp_path, '--rollback')
    assert result.returncode == 0, result.stderr
    if contents and not interrupted:
        assert added.read_text() == contents
    else:
        assert not added.exists()
        assert not added.parent.exists()
    assert not (point / 'pending').exists()


def test_publication_exception_after_pointer_switch(tmp_path, point, monkeypatch):
    """Even a noncanonical staging path must not delete the newly active point."""
    from pathlib import Path
    import tempfile
    from upgrade import Upgrade

    store = point.parent
    alias = tmp_path / 'alias'
    alias.symlink_to(store)
    operation = Upgrade(tmp_path / 'install')
    mkdtemp, replace = tempfile.mkdtemp, os.replace

    def through_alias(**kwargs):
        return alias / Path(mkdtemp(**kwargs)).name

    def after_replace(src, dest):
        replace(src, dest)
        if dest == point:
            raise OSError('after switch')

    previous = point.resolve()
    monkeypatch.setattr(tempfile, 'mkdtemp', through_alias)
    monkeypatch.setattr(os, 'replace', after_replace)
    with pytest.raises(OSError, match='after switch'):
        operation.publish({'method': 'download', 'from': 'local'}, operation.config, [], tmp_path)
    assert point.resolve() != previous and (point / 'config.yaml').is_file()


def test_wrong_group_blocks_before_saving(tmp_path, monkeypatch):
    from upgrade import Upgrade, UpgradeError

    from unittest.mock import Mock
    operation = Upgrade(tmp_path)
    operation.config = Mock()
    operation.config.is_symlink.return_value = False
    operation.config.stat.return_value.st_uid = 501
    operation.config.stat.return_value.st_gid = 99
    monkeypatch.setattr(os, 'geteuid', lambda: 501)
    monkeypatch.setattr(os, 'getegid', lambda: 20)
    monkeypatch.setattr(os, 'getgroups', lambda: [20, 80])
    with pytest.raises(UpgradeError, match='BLOCK rollback.*group'):
        operation.save_settings(tmp_path / 'saved')


def test_same_owner_needs_no_chown(tmp_path, monkeypatch):
    from upgrade import set_owner

    def forbidden(*args):
        pytest.fail('unnecessary ownership change')

    monkeypatch.setattr(os, 'chown', forbidden)
    set_owner(tmp_path, tmp_path.stat().st_uid, tmp_path.stat().st_gid)


def test_only_known_git_diagnostic_reaches_operator(tmp_path, monkeypatch):
    from upgrade import UpgradeError, git

    command = tmp_path / 'git'
    command.write_text(f'#!/bin/sh\necho "fatal: Permission denied {SECRET}" >&2\nexit 1\n')
    command.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path))
    with pytest.raises(UpgradeError, match='Permission denied') as failure:
        git('reset', '--hard')
    assert SECRET not in str(failure.value)


def test_writer_rejects_wrong_inherited_lock(tmp_path):
    from helpers.config_updater import config_transaction

    (tmp_path / '.config.yaml.lock').touch()
    with (tmp_path / 'other').open('w') as other:
        with pytest.raises(OSError, match='Unsafe configuration lock'):
            with config_transaction(tmp_path / 'config.yaml', other.fileno()):
                pytest.fail('wrong lock accepted')


def test_writer_keeps_matching_owner_without_fchown(tmp_path, monkeypatch):
    from helpers.config_updater import publish_config, config_transaction

    def forbidden(*args):
        pytest.fail('unnecessary ownership change')

    config = tmp_path / 'config.yaml'
    config.write_text('old: true')
    monkeypatch.setattr(os, 'fchown', forbidden)
    with config_transaction(config):
        publish_config(config, {'new': True})
