import errno
import json
import subprocess
import sys
from configparser import ConfigParser
from pathlib import Path
from uuid import UUID

import pytest

from helpers import session


@pytest.fixture
def boot(tmp_path, monkeypatch):
    monkeypatch.setattr(session, 'RECORD', tmp_path / 'session.json')
    monkeypatch.setattr(session, 'UDC', tmp_path / 'UDC')
    monkeypatch.setattr(session, 'SYNCED', tmp_path / 'synchronized')
    monkeypatch.setattr(session.os, 'sync', lambda: None)

    def begin(number):
        monkeypatch.setattr(session, '_boot_id', lambda: str(UUID(int=number)))
        session.begin()
        return session.status()['result']

    return begin


@pytest.mark.parametrize('raw', [None, '{', 'null', '[]', '{"stable": true}', '0' * 8192])
def test_unknown_state_never_means_clean_or_interrupted(boot, raw):
    if raw is not None:
        session.RECORD.write_text(raw)
    assert boot(1) == 'unknown'
    assert boot(1) == 'unknown'
    assert session.status()['time_confidence'] == 'unverified'


def test_unreadable_record_can_be_replaced_on_writable_storage(boot, monkeypatch):
    boot(1)
    shutdown(monkeypatch)
    original = Path.open

    def fail_read(path, mode='r', *args, **kwargs):
        if path == session.RECORD and mode == 'rb':
            raise OSError(errno.EIO, 'unreadable session')
        return original(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'open', fail_read)
        assert boot(2) == 'unknown'
    assert boot(2) == 'unknown'
    assert boot(3) == 'interrupted'


def test_cut_during_start_recording_and_recovery(boot, monkeypatch):
    counter = session.RECORD.with_name('boot_count')
    counter.write_text('stable startup')
    assert boot(1) == 'unknown'
    assert boot(2) == 'interrupted'
    observation = session.status()
    monkeypatch.setattr(session.time, 'time', lambda: 10)
    session.SYNCED.touch()
    assert boot(2) == 'interrupted'
    assert session.status() == observation
    session.UDC.write_text('controller')
    assert boot(3) == 'interrupted'
    assert session.status()['time_confidence'] == 'synchronized'
    assert counter.read_text() == 'stable startup'


def shutdown(monkeypatch, system='stopping', writer='inactive', result='success', exit_status=0):
    def run(cmd, **kwargs):
        if 'is-system-running' in cmd:
            return subprocess.CompletedProcess(cmd, 1, system)
        states = []
        for name in cmd:
            if name.endswith('.service'):
                active = writer if name == 'gadget_web.service' else 'inactive'
                states.append(f'Id={name}\nActiveState={active}\nResult={result}\nExecMainStatus={exit_status}')
        return subprocess.CompletedProcess(cmd, 0, '\n\n'.join(states))

    monkeypatch.setattr(session.subprocess, 'run', run)
    session.finish()


@pytest.mark.parametrize('system,writer', [
    ('running', 'inactive'), ('stopping', 'deactivating'), ('stopping', 'failed'),
])
def test_restart_or_incomplete_stop(boot, monkeypatch, system, writer):
    boot(1)
    session.UDC.write_text('controller')
    shutdown(monkeypatch, system, writer)
    assert session.UDC.read_text() == 'controller'
    assert boot(2) == 'interrupted'


@pytest.mark.parametrize('hang', [False, True])
def test_shutdown_unbinds_when_deactivate_fails(boot, monkeypatch, hang):
    boot(1)
    session.UDC.write_text('controller')
    flushed = []
    monkeypatch.setattr(session.os, 'sync', lambda: flushed.append(session.UDC.read_text()))

    def run(cmd, **kwargs):
        if 'deactivate' in cmd:
            assert cmd[:2] == [sys.executable, '-I']
            assert flushed == ['\n']
            assert kwargs['timeout'] <= 5
            if hang:
                raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])
            return subprocess.CompletedProcess(cmd, 1, '', 'bookkeeping failed')
        if 'is-system-running' in cmd:
            return subprocess.CompletedProcess(cmd, 1, 'stopping')
        states = []
        for name in cmd:
            if name.endswith('.service'):
                states.append(f'Id={name}\nActiveState=inactive\nResult=success\nExecMainStatus=0')
        return subprocess.CompletedProcess(cmd, 0, '\n\n'.join(states))

    monkeypatch.setattr(session.subprocess, 'run', run)
    session.finish()
    assert session.UDC.read_text() == '\n'
    assert flushed == ['\n']
    assert boot(2) == 'orderly'


def test_orderly_shutdown_follows_writer_stop_and_flush(boot, monkeypatch):
    boot(1)
    session.UDC.write_text('controller')
    flushed = []
    monkeypatch.setattr(session.os, 'sync', lambda: flushed.append(session.UDC.read_text()))
    shutdown(monkeypatch)
    assert flushed == ['\n']
    assert boot(2) == 'orderly'
    assert boot(2) == 'orderly'
    assert boot(3) == 'interrupted'


def test_cut_during_shutdown_leaves_open_record(boot, monkeypatch):
    boot(1)
    with monkeypatch.context() as patch:
        patch.setattr(session.os, 'replace', lambda *_: pytest.exit('cut'))
        with pytest.raises(pytest.exit.Exception):
            shutdown(patch)
    assert boot(2) == 'interrupted'


def test_low_space_does_not_replay_previous_orderly_stop(boot, monkeypatch):
    boot(1)
    shutdown(monkeypatch)

    def full(*args):
        raise OSError(errno.ENOSPC, 'disk full')

    with monkeypatch.context() as patch:
        patch.setattr(session.os, 'replace', full)
        with pytest.raises(OSError):
            boot(2)
        assert session.status()['result'] == 'unknown'
    assert boot(3) == 'unknown'


def test_torn_or_foreign_record_cannot_authorize_clean_stop(boot, monkeypatch):
    boot(1)
    data = json.loads(session.RECORD.read_text())
    del data['observed_at']
    session.RECORD.write_text(json.dumps(data))
    shutdown(monkeypatch)
    assert boot(2) == 'unknown'
    monkeypatch.setattr(session, '_boot_id', lambda: str(UUID(int=3)))
    assert session.status()['result'] == 'unknown'
    shutdown(monkeypatch)
    assert boot(4) == 'interrupted'


def test_session_spans_the_writer_services():
    unit = ConfigParser()
    unit.read(Path(__file__).parents[1] / 'templates/teslausb-session.service')
    assert set(session.WRITERS) <= set(unit['Unit']['Before'].split())
    assert unit['Service']['RemainAfterExit'] == 'yes'
    assert unit['Service']['ExecStart'].endswith('session.py begin')
    assert unit['Service']['ExecStop'].endswith('session.py finish')


def test_health_reports_interruption_without_exposing_boot_ids(boot, monkeypatch):
    from flask import Flask
    from blueprints import system_health as health

    boot(1)
    boot(2)
    app = Flask(__name__)
    app.register_blueprint(health.system_health_bp)
    monkeypatch.setattr(health, '_BLOCKS', ())
    response = app.test_client().get('/api/system/health')
    assert response.status_code == 200
    report = response.get_json()['session']
    assert report['result'] == 'interrupted'
    assert 'Cause unknown' in report['reason']
    assert report['severity'] == 'warn'
    assert report['message'] == report['reason']
    assert response.get_json()['overall']['severity'] == 'ok'
    assert 'boot_id' not in report
    assert report['observed_at'] > 0
    assert report['time_confidence'] == 'unverified'


def test_read_only_record_blocks_untracked_writers(boot, monkeypatch):
    boot(1)
    shutdown(monkeypatch)
    previous = session.RECORD.read_bytes()

    def read_only(*args, **kwargs):
        raise OSError(errno.EROFS, 'read-only')

    with monkeypatch.context() as patch:
        patch.setattr(session.os, 'replace', read_only)
        patch.setattr(Path, 'unlink', read_only)
        with pytest.raises(OSError):
            boot(2)
        assert session.status()['result'] == 'unknown'
        assert session.RECORD.read_bytes() == previous
    for writer in ('present_usb_on_boot', 'gadget_web', 'chime_scheduler'):
        unit = ConfigParser(strict=False)
        unit.read(Path(__file__).parents[1] / f'templates/{writer}.service')
        assert 'teslausb-session.service' in unit['Unit'].get('Requires', '').split()
    # The skipped boot never presented USB. The next admitted session must
    # consume the old marker before any writer can run.
    boot(3)
    assert boot(4) == 'interrupted'


def test_retry_after_rename_must_confirm_durability(boot, monkeypatch):
    import os
    import stat

    real_fsync = os.fsync

    def fail_dir(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and os.path.samestat(os.fstat(fd), session.RECORD.parent.stat()):
            raise OSError(errno.EIO, 'directory sync failed')
        real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'fsync', fail_dir)
        for _ in range(2):
            with pytest.raises(OSError, match='directory sync failed'):
                boot(1)
    assert boot(1) == 'unknown'
    assert boot(2) == 'interrupted'


def test_failed_controller_detach_leaves_session_interrupted(boot, monkeypatch):
    boot(1)
    session.UDC.write_text('controller')
    with monkeypatch.context() as patch:
        def busy(*args):
            raise OSError(errno.EBUSY, 'controller busy')
        patch.setattr(Path, 'write_text', busy)
        with pytest.raises(OSError, match='controller busy'):
            shutdown(patch)
    assert boot(2) == 'interrupted'


@pytest.mark.parametrize('result,exit_status', [('timeout', 0), ('exit-code', 1), ('success', 15)])
def test_inactive_web_service_must_have_stopped_cleanly(boot, monkeypatch, result, exit_status):
    boot(1)
    shutdown(monkeypatch, result=result, exit_status=exit_status)
    assert boot(2) == 'interrupted'


def test_install_does_not_restart_untracked_writers():
    setup = (Path(__file__).parents[1] / 'setup_usb.sh').read_text()
    before, enable, after = setup.partition('systemctl enable --now teslausb-session.service')
    assert enable
    assert 'MISSING_PACKAGES=()' in after
    for unit in ('chime_scheduler.timer', 'gadget_web.service'):
        assert f'systemctl start {unit}' not in before
        assert f'systemctl enable --now {unit}' in after


def test_manual_presentation_holds_session_open_until_script_exits(tmp_path):
    script = (Path(__file__).parents[1] / 'scripts/present_usb.sh').read_text()
    guard, boundary, _ = script.partition('SCRIPT_START=')
    assert boundary
    state = tmp_path / 'state'
    state.mkdir()
    guard = guard.replace('/var/lib/teslausb', str(state))
    test = """systemctl() { return "$active"; }
""" + guard + """
if flock -n -x "$state" true; then exit 2; fi
"""
    for active in (0, 1):
        result = subprocess.run(['bash', '-c', test],
                                env=dict(active=str(active), state=str(state), PATH='/usr/bin:/bin'),
                                timeout=5)
        assert result.returncode == active
    subprocess.run(['flock', '-n', '-x', state, 'true'], check=True)


def test_reopening_current_boot_never_leaves_an_orderly_marker(boot, monkeypatch):
    boot(1)
    shutdown(monkeypatch)
    assert boot(1) == 'unknown'
    assert boot(2) == 'interrupted'
