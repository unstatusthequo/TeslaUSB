"""Card replacement on disposable installs with synthetic settings."""
import json
import re
import runpy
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


@pytest.fixture
def shipped_git(tmp_path_factory, monkeypatch):
    # The Linux runner unpacks a source archive without Git metadata.
    tools = tmp_path_factory.mktemp('tools')
    git = tools / 'git'
    git.write_text("""#!/bin/sh
case "$*" in
    "-c safe.directory=* rev-parse HEAD") echo synthetic ;;
    "-c safe.directory=* show HEAD:config.yaml") cat "$SHIPPED_CONFIG" ;;
    *) exit 1 ;;
esac
""")
    git.chmod(0o700)
    monkeypatch.setenv('SHIPPED_CONFIG', str(ROOT / 'config.yaml'))
    monkeypatch.setenv('PATH', str(tools), prepend=':')


def inject(settings):
    for path in migration.EXCLUDED:
        *parents, key = path.split('.')
        target = settings
        for parent in parents:
            target = target.setdefault(parent, {})
        target[key] = SECRET if parents else {'target_user': SECRET}


@pytest.fixture
def export(tmp_path_factory, monkeypatch, card, shipped_git):
    tmp_path = tmp_path_factory.mktemp('backup')
    old = tmp_path / 'old'
    old.mkdir()
    (old / '.git').mkdir()
    (card.parent / '.git').mkdir()
    owner = yaml.safe_load(card.read_bytes())
    inject(owner)
    owner['web']['legacy_token'] = SECRET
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
    data = json.loads(export.read_bytes())
    assert data['excluded'] == migration.EXCLUDED
    assert set(data['excluded'].values()) == {'setup', 'device', 'secret'}
    assert SECRET not in export.read_text() + capsys.readouterr().out
    assert data['settings']['camera_layout'] == ['front', 'back']
    assert data['settings']['incident']['timezone'] == 'UTC'
    for key in migration.EXCLUDED:
        with pytest.raises(KeyError):
            migration.lookup(data['settings'], key)
    assert stat.S_IMODE(export.stat().st_mode) == 0o600
    before = snapshot(export.parent)
    with pytest.raises(FileExistsError):
        migration.export_settings(export)
    assert snapshot(export.parent) == before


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
    inject(data['settings'])
    data['excluded'] = {}
    export.write_text(json.dumps(data))
    respond(monkeypatch, ['yes'])
    migration.restore_settings(export)
    out = capsys.readouterr().out
    source = data['source']
    assert source['config'] == str((export.parent / 'old/config.yaml').resolve())
    assert source['hostname'] == migration.socket.gethostname()
    origin = next(line for line in out.splitlines() if line.startswith('From:'))
    assert str(export.resolve()) in origin and all(value in origin for value in source.values())
    assert 'disk_images.boot_fsck_enabled: True -> False' in out
    for step in ('Cloud', 'Wi-Fi', 'trusted', 'Hotspot', 'zero', 'status and alert',
                 'incident.py setup', 'Swissbit'):
        assert step in out
    assert f'To: {card.parent}' in out and 'first recording check' in out
    assert SECRET not in out
    assert card.with_suffix('.yaml.previous').read_bytes() == original
    expected['disk_images']['boot_fsck_enabled'] = False
    expected['cloud_archive'].update(provider='s3', remote_path='Synthetic')
    expected['camera_layout'] = ['front', 'back']
    expected['incident']['timezone'] = 'UTC'
    assert yaml.safe_load(card.read_bytes()) == expected


@pytest.mark.parametrize('fault', ['truncated', 'missing', 'version', 'bool', 'format'])
def test_invalid_export(card, export, fault):
    data = json.loads(export.read_bytes())
    if fault == 'missing':
        del data['settings']
    elif fault == 'version':
        data['version'] = 2
    elif fault == 'bool':
        data['version'] = True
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
    assert card.with_suffix('.yaml.previous').read_bytes() == original
    assert export.read_bytes() == raw
    before = snapshot(card.parent)
    capsys.readouterr()
    migration.restore_settings(export)
    output = capsys.readouterr().out
    assert 'Nothing to change' in output and 'restart gadget' not in output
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


def test_cli(tmp_path, shipped_git):
    install = tmp_path / 'install'
    web = install / 'scripts/web'
    (web / 'helpers').mkdir(parents=True)
    for name in ('carry_settings.py', 'config.py', 'helpers/config_yaml.py', 'helpers/config_updater.py'):
        shutil.copy(ROOT / 'scripts/web' / name, web / name)
    (install / '.git').mkdir()
    card = install / 'config.yaml'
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
    assert not list(web.rglob('*.pyc'))


def test_secret_inventory(card):
    def check(mapping, prefix=''):
        for key, value in mapping.items():
            path = prefix + key
            if path in migration.EXCLUDED:
                continue
            if isinstance(value, dict):
                check(value, path + '.')
            else:
                assert not re.search('password|passphrase|secret|token|key|cid|serial|salt|ssid', key, re.I)
    check(yaml.safe_load(card.read_bytes()))


def test_nested_filter(monkeypatch, card, export):
    monkeypatch.setitem(migration.EXCLUDED, 'mapping.event_detection.speed_limit_mps', 'device')
    owner = yaml.safe_load(card.read_bytes())
    owner['web']['legacy'] = SECRET
    owner['cleanup']['policies'] = {'legacy': SECRET}
    owner['cloud_archive']['sync_folders'] = [{'token': SECRET}]
    before = yaml.safe_dump(owner)
    result = migration.portable(owner)
    assert 'speed_limit_mps' not in result['mapping']['event_detection']
    assert SECRET not in str(result)
    assert yaml.safe_dump(owner) == before


def test_partial(card, export, monkeypatch):
    defaults = yaml.safe_load(card.read_bytes())
    defaults['web']['legacy'] = 'keep'
    card.write_text(yaml.safe_dump(defaults))
    data = json.loads(export.read_bytes())
    data['settings'] = {'incident': {'before_seconds': 42}, 'web': {'legacy': SECRET}}
    export.write_text(json.dumps(data))
    respond(monkeypatch, ['yes'])
    migration.restore_settings(export)
    defaults['incident']['before_seconds'] = 42
    assert yaml.safe_load(card.read_bytes()) == defaults


@pytest.mark.parametrize('bad', [{'': 0}, {'a\rb': 1}, ['\x1b[2J'], float('nan'), float('inf'), -float('inf')])
def test_invalid_before_preview(export, bad, capsys):
    data = json.loads(export.read_bytes())
    data['settings']['web']['speed_step'] = bad
    export.write_text(json.dumps(data))
    with pytest.raises(SystemExit, match='Invalid'):
        migration.restore_settings(export)
    assert not capsys.readouterr().out


@pytest.mark.parametrize('key', [1, '', 'bad\n'])
def test_invalid_yaml_keys(card, export, key):
    card.write_text(yaml.safe_dump({'web': {key: 1}}))
    with pytest.raises(ValueError):
        migration.export_settings(export.with_suffix('.new'))


@pytest.mark.parametrize('settings', [{'installation': {'target_user': SECRET}},
                                      {'incident': {'before_seconds': 'wrong'}}])
def test_no_match(card, export, settings, capsys):
    data = json.loads(export.read_bytes())
    data['settings'] = settings
    export.write_text(json.dumps(data))
    before = snapshot(card.parent)
    migration.restore_settings(export)
    out = capsys.readouterr().out
    assert 'No portable settings matched' in out
    assert 'restart gadget' not in out and snapshot(card.parent) == before


def test_readable_warning(export, monkeypatch, capsys):
    export.chmod(0o644)
    respond(monkeypatch, ['no'])
    with pytest.raises(SystemExit, match='cancelled'):
        migration.restore_settings(export)
    assert 'chmod 600' in capsys.readouterr().out


def test_failed_export(card, export, monkeypatch):
    def fail(fd):
        raise OSError('full')
    path = export.with_suffix('.new')
    with monkeypatch.context() as patch:
        patch.setattr(migration.os, 'fsync', fail)
        with pytest.raises(OSError, match='full'):
            migration.export_settings(path)
    assert not path.exists()
    migration.export_settings(path)


def test_revision(card, export, monkeypatch):
    calls = []

    def empty(args, **kwargs):
        calls.append(args)
        return '  '

    monkeypatch.setattr(subprocess, 'check_output', empty)
    assert migration.revision().startswith('local-')
    assert 'safe.directory=*' in calls[0]
    with pytest.raises(SystemExit, match='shipped config'):
        migration.export_settings(export.with_suffix('.new'))


def test_source_path(card, export):
    with pytest.raises(SystemExit, match='outside'):
        migration.export_settings(card.parent / 'inside.json')


def test_backup_cli(card, export):
    old = export.parent / 'old'
    before = snapshot(old)
    script = card.parent / 'scripts/web/carry_settings.py'
    (script.parent / 'helpers').mkdir(parents=True)
    shutil.copy(migration.__file__, script)
    shutil.copy(ROOT / 'scripts/web/helpers/config_yaml.py', script.parent / 'helpers')
    command = [sys.executable, script, '--export']
    path = export.parent / 'backup.json'
    for target in (old / 'inside.json', path):
        result = subprocess.run([*command, target, '--config', old / 'config.yaml'], capture_output=True)
        if target == path:
            assert result.returncode == 0 and SECRET not in path.read_text()
            assert json.loads(path.read_bytes())['settings']['cloud_archive']['provider'] == 's3'
        else:
            assert result.returncode and b'outside' in result.stderr
    assert snapshot(old) == before


@pytest.mark.parametrize('fault, message', [('permission', 'sudo'),
                                          ('missing', 'No such file'), ('date', 'serialize'), ('interrupt', 'cancelled')])
def test_cli_error(card, export, monkeypatch, fault, message):
    args = ['--restore', export]
    if fault == 'date':
        card.write_text('incident: {before_seconds: 2020-01-01}')
        args = ['--export', export.with_suffix('.new')]
    elif fault == 'missing':
        args[1] = export.with_suffix('.missing')
    elif fault == 'interrupt':
        respond(monkeypatch, [], stop=KeyboardInterrupt)
    else:
        respond(monkeypatch, ['yes'])
        def denied(*args):
            raise PermissionError()
        monkeypatch.setattr(config_updater, 'update_config_yaml', denied)
    script = card.parent / 'scripts/web/carry_settings.py'
    script.parent.mkdir(parents=True)
    shutil.copy(migration.__file__, script)
    monkeypatch.setattr(sys, 'argv', [str(script), *map(str, args)])
    before = snapshot(card.parent)
    try:
        with pytest.raises(SystemExit, match=message):
            runpy.run_path(str(script), run_name='__main__')
    except KeyboardInterrupt:
        pytest.fail('Ctrl+C escaped the restore prompt')
    assert snapshot(card.parent) == before
