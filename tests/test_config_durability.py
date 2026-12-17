"""Exercise the runtime settings writers with disposable configuration."""
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest
import yaml

from helpers import config_updater as settings
from services import cleanup_service


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / 'config.yaml'
    path.write_text("policy: old\ncloud_archive: {delete_unsynced: false}\n")
    monkeypatch.setattr(settings, 'CONFIG_YAML', str(path))
    return path


def test_private_stage_and_verified_fallback(config, monkeypatch):
    stale = config.with_suffix('.yaml.tmp')
    stale.write_bytes(b'partial')
    sync = os.fsync

    def collision(fd):
        sync(fd)
        if stale.stat().st_size != len(b'partial'):
            stale.write_bytes(b'')

    before = config.read_bytes()
    monkeypatch.setattr(os, 'fsync', collision)
    settings.update_config_yaml({'policy': 'new'})
    assert yaml.safe_load(config.read_text()) == {'policy': 'new', 'cloud_archive': {'delete_unsynced': False}}
    assert stale.read_bytes() == b'partial'
    fallback = config.with_suffix('.yaml.previous')
    assert fallback.read_bytes() == before
    assert fallback.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize('after', [False, True])
def test_cut_at_publication(config, monkeypatch, after):
    replace = os.replace

    def cut(src, dest):
        if Path(dest) == config:
            if after:
                replace(src, dest)
            raise SystemExit
        replace(src, dest)

    before = config.read_bytes()
    with monkeypatch.context() as fault:
        fault.setattr(os, 'replace', cut)
        with pytest.raises(SystemExit):
            settings.update_config_yaml({'policy': 'new'})
    assert yaml.safe_load(config.read_text())['policy'] == ('new' if after else 'old')
    assert config.with_suffix('.yaml.previous').read_bytes() == before
    settings.update_config_yaml({'policy': 'new'})
    assert not yaml.safe_load(config.read_text())['cloud_archive']['delete_unsynced']


def test_failed_directory_sync_keeps_legacy_until_retry(config, monkeypatch):
    legacy = config.parent / 'cleanup_config.json'
    legacy.write_text(json.dumps({'SavedClips': {'enabled': True, 'age_based': {'days': 7}}}))
    sync = os.fsync

    def fail(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and 'policies' in config.read_text():
            raise OSError(errno.EIO, 'injected directory sync failure')
        sync(fd)

    def migrate():
        return cleanup_service.migrate_legacy_cleanup_config(str(config.parent), str(config))

    with monkeypatch.context() as fault:
        fault.setattr(os, 'fsync', fail)
        for _ in range(2):
            assert not migrate()['migrated']
            assert legacy.exists()
    migrate()
    assert not legacy.exists()
    assert legacy.with_suffix('.json.migrated').is_file()
    assert yaml.safe_load(config.read_text())['cleanup']['policies']['SavedClips']['retention_days'] == 7


def test_reject_truncated_serialization(config, monkeypatch):
    before = config.read_bytes()
    monkeypatch.setattr(yaml, 'safe_dump', lambda *a, **kw: '')
    with pytest.raises(ValueError):
        settings.update_config_yaml({'policy': 'new'})
    assert config.read_bytes() == before


def test_processes_do_not_lose_updates(config):
    script = """
import sys, time
from helpers import config_updater as settings
settings.CONFIG_YAML = sys.argv[1]
def change(data):
    time.sleep(0.08)
    return {sys.argv[2]: True}
settings.update_config_yaml(change)
"""
    children = [subprocess.Popen([sys.executable, '-c', script, str(config), key],
                                 cwd=Path(settings.__file__).parents[1])
                for key in ('first', 'second')]
    assert [child.wait(timeout=10) for child in children] == [0, 0]
    final = yaml.safe_load(config.read_text())
    assert final['first'] and final['second']


def test_disagreeing_reader_keeps_legacy(config, monkeypatch):
    legacy = config.parent / 'cleanup_config.json'
    legacy.write_text(json.dumps({'SavedClips': {'enabled': True, 'age_based': {'days': 7}}}))
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 0, b'{}'))
    result = cleanup_service.migrate_legacy_cleanup_config(str(config.parent), str(config))
    assert not result['migrated']
    assert legacy.exists()


@pytest.mark.parametrize('alias', ['symlink', 'hardlink', 'fifo'])
def test_unsafe_writer_lock_defers_publication(config, alias):
    lock = config.parent / '.config.yaml.lock'
    before = config.read_bytes()
    if alias == 'symlink':
        lock.symlink_to(config)
    elif alias == 'hardlink':
        os.link(config, lock)
    else:
        os.mkfifo(lock)
    with pytest.raises(OSError):
        settings.update_config_yaml({'policy': 'changed'})
    assert config.read_bytes() == before
