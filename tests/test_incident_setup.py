from contextlib import contextmanager
import os
import sqlite3
import subprocess
import sys

import pytest

import config
import incident
from services import file_safety, incident_setup as setup, incident_vault as vault, incident_window as window


@pytest.fixture(autouse=True)
def parked(tmp_path, monkeypatch):
    monkeypatch.setattr(file_safety, 'VAULT', tmp_path.resolve() / 'vault')
    monkeypatch.setattr(vault, '_OWNER', os.geteuid())
    monkeypatch.setattr(vault, '_floor', lambda: 1)
    monkeypatch.setitem(config.config, 'incident', {'timezone': 'UTC'})
    monkeypatch.setitem(config.config, 'camera_layout', ['front'])
    monkeypatch.setattr(setup.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess(a, 0, b'yes\n'))
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: False)
    if not hasattr(os, 'O_TMPFILE'):
        @contextmanager
        def publish(directory, name):
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                yield fd
            finally:
                os.close(fd)
        monkeypatch.setattr(vault, '_publish', publish)


def console(monkeypatch, *answers):
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(sys.stdout, 'isatty', lambda: True)
    replies = iter(answers)
    monkeypatch.setattr('builtins.input', lambda prompt: next(replies))


def test_first_visit_and_return(monkeypatch, capsys):
    assert incident.main(['setup']) == 1
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[0] for line in lines] == [
        'vault', 'signing_key', 'space', 'clock', 'timezone', 'camera_layout', 'web_token']
    assert 'missing' in lines[1] and 'missing' in lines[-1]
    assert not file_safety.incident_requests().exists()
    console(monkeypatch, 'y')
    assert incident.main(['setup']) == 1
    assert not file_safety.incident_key().exists()
    capsys.readouterr()
    console(monkeypatch, 'yes', 'yes')
    assert incident.main(['setup']) == 0
    result = capsys.readouterr()
    public = vault.public_key()['public_key']
    assert public in result.out and 'off the Pi' in result.out
    assert vault._seed().hex() not in result.out
    token = result.out.split('shown only once.\n')[1].splitlines()[0]
    assert window.authorized(token) and token not in result.err
    assert result.out.count(token) == 1
    assert 'Setup ready.' in result.out and 'status <id>' in result.out
    assert '127.0.0.1:8080/incident' in result.out and 'Unlock' in result.out
    assert window.latest() is None
    console(monkeypatch)
    assert incident.main(['setup']) == 0
    repeat = capsys.readouterr().out
    assert public in repeat and token not in repeat and 'invalidates' in repeat
    assert window.authorized(token)
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: False)
    assert incident.main(['setup']) == 0
    assert public not in capsys.readouterr().out


def test_existing_invalid_key(monkeypatch, capsys):
    key = file_safety.incident_key()
    key.write_bytes(b'broken')
    key.chmod(0o600)
    console(monkeypatch)
    assert incident.main(['setup']) == 1
    output = capsys.readouterr().out
    assert 'signing_key [not ready]' in output
    assert key.read_bytes() == b'broken'


def test_low_space_before_first_use(monkeypatch, capsys):
    monkeypatch.setattr(vault, '_free', lambda: 1)
    console(monkeypatch)
    assert incident.main(['setup']) == 1
    assert 'space [not ready]' in capsys.readouterr().out
    assert not file_safety.incident_key().exists()


def test_unknown_prerequisites(monkeypatch):
    monkeypatch.delitem(config.config, 'camera_layout')
    monkeypatch.setitem(config.config, 'incident', {})
    def unavailable(*args, **kwargs):
        raise FileNotFoundError
    monkeypatch.setattr(setup.subprocess, 'run', unavailable)
    file_safety.VAULT.mkdir(mode=0o755)
    file_safety.VAULT.chmod(0o755)
    checks = setup.readiness()
    assert all(not item['ready'] and item['action'] for item in checks)


def test_racing_token_creation():
    vault.init_key()
    assert not window.has_web_token()
    first = window.web_token()['token']
    with pytest.raises(sqlite3.IntegrityError):
        window.web_token(replace=False)
    assert window.authorized(first)
    assert window.authorized(window.web_token()['token'])
    assert not window.authorized(first)


def test_redirected_output(monkeypatch):
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(sys.stdout, 'isatty', lambda: False)
    assert incident.main(['setup']) == 1
    assert not file_safety.incident_key().exists()


def test_failed_unlock_and_reconnect():
    from web_control import app

    vault.init_key()
    headers = {'Authorization': 'Bearer ' + window.web_token()['token']}
    client = app.test_client()
    wrong = {'Authorization': 'Bearer ' + '0' * 64}
    assert client.get('/api/incident', headers=wrong).status_code == 401
    assert window.latest() is None
    client.post('/api/incident', headers=headers)
    client = app.test_client()
    assert client.get('/api/incident').status_code == 401
    pending = client.get('/api/incident', headers=headers).json
    assert pending['state'] == 'received' and pending['taps'] == 1
    assert pending['ids'] == []


def test_shipped_zone_requires_confirmation(monkeypatch):
    from pathlib import Path
    import yaml

    shipped = yaml.safe_load((Path(__file__).parents[1] / 'config.yaml').read_text())
    monkeypatch.setattr(config, 'config', shipped)
    assert not next(item for item in setup.readiness() if item['name'] == 'timezone')['ready']
