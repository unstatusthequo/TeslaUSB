"""Settings → Network passes the Samba password to smbpasswd on stdin only."""

import subprocess
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from blueprints import mode_control


HOSTILE = "a'b\"c$(touch /tmp/x);`id`;$HOME\\n"


@pytest.fixture
def client():
    app = Flask(__name__)
    app.secret_key = 'test'
    app.register_blueprint(mode_control.mode_control_bp)
    with app.test_client() as c:
        yield c


def _post(client, password, run_result=0):
    run = MagicMock(return_value=subprocess.CompletedProcess([], run_result, '', ''))
    update = MagicMock()
    with patch.object(mode_control.subprocess, 'run', run), \
            patch('helpers.config_updater.update_config_yaml', update):
        response = client.post('/settings/save/network', data={'samba_password': password})
    return response, run, update


def _flashes(client):
    with client.session_transaction() as session:
        return [message for _, message in session.get('_flashes', [])]


def test_password_reaches_smbpasswd_on_stdin_without_a_shell(client):
    response, run, update = _post(client, HOSTILE)

    assert response.status_code == 302
    update.assert_called_once_with({'network.samba_password': HOSTILE})
    args, kwargs = run.call_args
    assert args[0] == ['sudo', '-n', 'smbpasswd', '-s', '-a', mode_control.TARGET_USER]
    assert kwargs['input'] == f'{HOSTILE}\n{HOSTILE}\n'
    assert not kwargs.get('shell')
    assert all(HOSTILE not in part for part in args[0])
    assert _flashes(client) == ['Samba password updated.']


@pytest.mark.parametrize('password', ['line\nbreak', 'carriage\rreturn', 'tab\there', 'del\x7f'])
def test_control_characters_are_rejected_before_anything_is_written(client, password):
    response, run, update = _post(client, password)

    assert response.status_code == 302
    run.assert_not_called()
    update.assert_not_called()
    assert _flashes(client) == ['Samba password cannot contain line breaks or control characters.']


def test_failed_update_message_does_not_echo_the_password(client):
    _, run, _ = _post(client, HOSTILE, run_result=1)

    run.assert_called_once()
    assert all(HOSTILE not in message for message in _flashes(client))
