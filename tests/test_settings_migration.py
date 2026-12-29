"""Card replacement on disposable installs with synthetic settings."""
import json
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

import carry_settings as migration
from helpers import config_updater
from test_setup_guide import ANSWERS, card, guide, respond
from test_upgrade_settings import ROOT, SECRET, snapshot


def lookup(settings, path):
    for key in path.split('.'):
        settings = settings[key]
    return settings


@pytest.fixture
def export(tmp_path, monkeypatch, card):
    old = tmp_path / 'old'
    old.mkdir()
    owner = yaml.safe_load(card.read_bytes())
    for path in migration.EXCLUDED:
        section, dot, key = path.partition('.')
        if dot:
            owner[section][key] = SECRET
        else:
            owner[section] = {'target_user': SECRET}
    owner['disk_images']['boot_fsck_enabled'] = False
    owner['cloud_archive'].update(provider='s3', remote_path='Synthetic')
    owner['camera_layout'] = ['front', 'back']
    owner['incident']['timezone'] = 'UTC'
    (old / 'config.yaml').write_text(yaml.safe_dump(owner))
    before = snapshot(old)
    path = tmp_path / 'settings.json'
    monkeypatch.setattr(migration, 'ROOT', old)
    migration.export_settings(path)
    assert snapshot(old) == before
    monkeypatch.setattr(migration, 'ROOT', card.parent)
    return path


def test_inventory_and_redaction(card, export, capsys):
    shipped = yaml.safe_load(card.read_bytes())
    data = json.loads(export.read_bytes())
    assert data['excluded'] == migration.EXCLUDED
    assert set(data['excluded'].values()) == {'setup', 'device', 'secret'}
    for key in migration.EXCLUDED:
        lookup(shipped, key)
        with pytest.raises(KeyError):
            lookup(data['settings'], key)
    assert SECRET not in export.read_text() + capsys.readouterr().out
    assert stat.S_IMODE(export.stat().st_mode) == 0o600
    before = snapshot(card.parent)
    with pytest.raises(FileExistsError):
        migration.export_settings(export)
    assert snapshot(card.parent) == before


def test_low_space(card, export, monkeypatch):
    before = snapshot(card.parent)
    monkeypatch.setattr(shutil, 'disk_usage', lambda path: SimpleNamespace(free=16 * 1024**2 - 1))
    with pytest.raises(SystemExit, match='16 MiB'):
        migration.restore_settings(export)
    assert snapshot(card.parent) == before


@pytest.mark.parametrize('answers', [[], ['no'], ['y']])
def test_cancel(card, export, monkeypatch, answers):
    before = snapshot(card.parent)
    respond(monkeypatch, answers)
    with pytest.raises(SystemExit, match='cancelled'):
        migration.restore_settings(export)
    assert snapshot(card.parent) == before


def test_round_trip_after_setup(card, export, monkeypatch, capsys):
    respond(monkeypatch, ANSWERS)
    guide.main()
    original = card.read_bytes()
    expected = yaml.safe_load(original)
    data = json.loads(export.read_bytes())
    data['settings']['web']['secret_key'] = SECRET
    data['settings']['installation'] = {'target_user': SECRET}
    data['excluded'] = {}
    export.write_text(json.dumps(data))
    respond(monkeypatch, ['yes'])
    migration.restore_settings(export)
    out = capsys.readouterr().out
    assert 'From: local-' in out and data['source']['exported_at'] in out
    assert f'To: {card.parent}' in out and 'first recording check' in out
    assert SECRET not in out
    assert card.with_suffix('.yaml.previous').read_bytes() == original
    expected['disk_images']['boot_fsck_enabled'] = False
    expected['cloud_archive'].update(provider='s3', remote_path='Synthetic')
    expected['camera_layout'] = ['front', 'back']
    expected['incident']['timezone'] = 'UTC'
    assert yaml.safe_load(card.read_bytes()) == expected


@pytest.mark.parametrize('fault', ['truncated', 'missing', 'version', 'format'])
def test_invalid_export(card, export, fault):
    data = json.loads(export.read_bytes())
    if fault == 'missing':
        del data['settings']
    elif fault == 'version':
        data['version'] = 2
    elif fault == 'format':
        data['format'] = SECRET
    raw = json.dumps(data)
    export.write_text(raw[:-1] if fault == 'truncated' else raw)
    before = snapshot(card.parent)
    with pytest.raises(SystemExit) as exc:
        migration.restore_settings(export)
    assert exc.value.code == 'Invalid or unsupported TeslaUSB settings export.'
    assert snapshot(card.parent) == before


def test_type_change(card, export, monkeypatch, capsys):
    data = json.loads(export.read_bytes())
    data['settings']['disk_images']['boot_fsck_enabled'] = SECRET
    data['settings']['removed'] = SECRET
    export.write_text(json.dumps(data))
    respond(monkeypatch, ['yes'])
    migration.restore_settings(export)
    out = capsys.readouterr().out
    assert 'Skipped disk_images.boot_fsck_enabled: type changed' in out
    assert 'Dropped: removed' in out and SECRET not in out
    saved = yaml.safe_load(card.read_bytes())
    assert saved['disk_images']['boot_fsck_enabled'] is True
    assert saved['cloud_archive']['provider'] == 's3'


def test_interruption_and_retry(card, export, monkeypatch, capsys):
    original, raw = card.read_bytes(), export.read_bytes()
    replace = config_updater.os.replace

    def interrupt(src, dst):
        if dst == card:
            raise OSError('interrupted')
        replace(src, dst)

    respond(monkeypatch, ['yes', 'yes'])
    with monkeypatch.context() as patch:
        patch.setattr(config_updater.os, 'replace', interrupt)
        with pytest.raises(OSError, match='interrupted'):
            migration.restore_settings(export)
    assert card.read_bytes() == original and export.read_bytes() == raw
    migration.restore_settings(export)
    assert yaml.safe_load(card.read_bytes())['cloud_archive']['provider'] == 's3'
    assert export.read_bytes() == raw
    before = snapshot(card.parent)
    capsys.readouterr()
    migration.restore_settings(export)
    assert 'Nothing to change' in capsys.readouterr().out
    assert snapshot(card.parent) == before


def test_export_cannot_be_overwritten_as_previous(card, export):
    previous = card.with_suffix('.yaml.previous')
    shutil.copyfile(export, previous)
    before = snapshot(card.parent)
    with pytest.raises(SystemExit, match='settings backup'):
        migration.restore_settings(previous)
    assert snapshot(card.parent) == before


def test_changed_during_preview(card, export, monkeypatch):
    def concurrent_edit(prompt):
        config_updater.update_config_yaml({'incident.before_seconds': 42})
        return 'yes'

    monkeypatch.setattr('builtins.input', concurrent_edit)
    with pytest.raises(SystemExit, match='Settings changed'):
        migration.restore_settings(export)
    saved = yaml.safe_load(card.read_bytes())
    assert saved['incident']['before_seconds'] == 42
    assert saved['cloud_archive']['provider'] == ''


def test_cli(tmp_path):
    web = tmp_path / 'scripts/web'
    (web / 'helpers').mkdir(parents=True)
    for name in ('carry_settings.py', 'config.py', 'helpers/config_yaml.py', 'helpers/config_updater.py'):
        shutil.copy(ROOT / 'scripts/web' / name, web / name)
    card = tmp_path / 'config.yaml'
    owner = yaml.safe_load((ROOT / 'config.yaml').read_bytes())
    owner['incident']['before_seconds'] = 90
    card.write_text(yaml.safe_dump(owner))
    command = [sys.executable, web / 'carry_settings.py']
    path = tmp_path / 'settings.json'
    subprocess.run([*command, '--export', path], check=True)
    assert not list(web.rglob('*.pyc'))
    shutil.copy(ROOT / 'config.yaml', card)
    subprocess.run([*command, '--restore', path], input=b'yes\n', check=True)
    assert yaml.safe_load(card.read_bytes()) == owner
