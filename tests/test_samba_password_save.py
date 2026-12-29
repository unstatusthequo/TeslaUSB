"""Settings → Network passes the Samba password to smbpasswd on stdin only."""

import logging
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from flask import Flask

from blueprints import mode_control
from helpers import config_updater


HOSTILE = " a'b\"c$(touch /tmp/x);`id`;$HOME\\n #x: true "
REFUSED = 'Samba password cannot contain line breaks or control characters.'


@pytest.fixture
def client():
    app = Flask(__name__)
    app.secret_key = 'test'
    app.register_blueprint(mode_control.mode_control_bp)
    with app.test_client() as c:
        yield c


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / 'config.yaml'
    shutil.copy(Path(__file__).resolve().parents[1] / 'config.yaml', path)
    monkeypatch.setattr(config_updater, 'CONFIG_YAML', str(path))
    return path


def _post(client, password, run=None):
    run = run or MagicMock(spec=subprocess.run,
                           return_value=subprocess.CompletedProcess([], 0, '', ''))
    with patch.object(mode_control.subprocess, 'run', run), \
            patch.object(mode_control, 'TARGET_USER', 'tesla'):
        response = client.post('/settings/save/network', data={'samba_password': password})
    assert response.status_code == 302
    return run


def _flashes(client):
    with client.session_transaction() as session:
        return [message for _, message in session.get('_flashes', [])]


def _saved(config):
    return yaml.safe_load(config.read_text())['network']['samba_password']


def test_password_reaches_smbpasswd_on_stdin_and_is_stored_as_typed(client, config):
    run = _post(client, HOSTILE)

    args, kwargs = run.call_args
    assert args[0] == ['sudo', '-n', 'smbpasswd', '-s', '-a', 'tesla']
    assert kwargs['input'] == f'{HOSTILE}\n{HOSTILE}\n'
    assert not kwargs.get('shell')
    assert _saved(config) == HOSTILE
    assert _flashes(client) == ['Samba password updated.']


@pytest.mark.parametrize('password', [
    'line\nbreak', 'secret\n', '\tsecret', 'carriage\rreturn', 'nul\x00', 'del\x7f',
    'nel\x85', 'csi\x9b', 'line\u2028sep', 'para\u2029sep',
])
def test_control_characters_are_refused_before_anything_is_written(client, config, password):
    before = config.read_bytes()
    run = _post(client, password)

    run.assert_not_called()
    assert config.read_bytes() == before
    assert _flashes(client) == [REFUSED]


@pytest.mark.parametrize('password, message', [
    ('', 'Samba password cannot be empty.'),
    ('   ', 'Samba password cannot be empty.'),
    ('x' * 129, 'Samba password must be 128 characters or fewer.'),
])
def test_empty_and_oversized_passwords_are_refused(client, config, password, message):
    before = config.read_bytes()
    run = _post(client, password)

    run.assert_not_called()
    assert config.read_bytes() == before
    assert _flashes(client) == [message]


@pytest.mark.parametrize('outcome', [
    subprocess.CompletedProcess([], 1, HOSTILE, HOSTILE),
    subprocess.TimeoutExpired(['smbpasswd'], 10, output=HOSTILE),
    OSError(HOSTILE),
])
def test_failures_never_echo_the_password(client, config, caplog, outcome):
    run = MagicMock(spec=subprocess.run)
    if isinstance(outcome, BaseException):
        run.side_effect = outcome
    else:
        run.return_value = outcome
    caplog.set_level(logging.DEBUG)

    _post(client, HOSTILE, run)

    flashes = _flashes(client)
    assert flashes
    assert all(HOSTILE not in message for message in flashes)
    assert HOSTILE not in caplog.text


def test_config_write_failure_never_echoes_the_password(client, config, caplog):
    caplog.set_level(logging.DEBUG)
    with patch.object(config_updater, 'publish_config', side_effect=OSError(HOSTILE)):
        run = _post(client, HOSTILE)

    run.assert_not_called()
    assert _flashes(client) == ['Failed to save the Samba password. Check the service log.']
    assert HOSTILE not in caplog.text
