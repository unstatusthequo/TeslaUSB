import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from flask import Flask

import config
from blueprints.fsck import fsck_bp
from services import analytics_service, fsck_service, mode_service


REPAIR_COMMAND = 'python3 scripts/web/helpers/repair_copy.py SOURCE DEST --confirm'


@pytest.fixture
def client(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(fsck_bp)
    monkeypatch.setattr(fsck_service, '_pending_history', None)
    monkeypatch.setattr(fsck_service, '_status', {'running': False})
    monkeypatch.setattr(fsck_service, 'FSCK_STATUS_FILE', tmp_path / 'status.json')
    monkeypatch.setattr(fsck_service, 'FSCK_HISTORY_FILE', tmp_path / 'history.json')
    monkeypatch.setattr(fsck_service, 'PRESENTATION_FILE', tmp_path / 'presentation.json')
    monkeypatch.setattr(fsck_service, 'IMAGE_CHECK_SCRIPT', tmp_path / 'checker.py')
    monkeypatch.setattr(analytics_service, 'get_partition_usage', lambda: {})
    monkeypatch.setattr(analytics_service, 'MUSIC_ENABLED', False)
    for name in ('CAM', 'LIGHTSHOW', 'MUSIC'):
        image = tmp_path / f'custom {name}; test.img'
        image.write_bytes(b'original')
        monkeypatch.setattr(config, f'IMG_{name}_PATH', str(image))
    return app.test_client()


def test_repair_is_rejected_even_in_edit_mode(client, monkeypatch, tmp_path):
    mode = tmp_path / 'state.txt'
    mode.write_text('edit')
    monkeypatch.setattr(mode_service, 'STATE_FILE', mode)
    response = client.post('/fsck/api/start', json={'partition': 1, 'mode': 'repair'})
    assert response.status_code == 400
    assert REPAIR_COMMAND in response.json['message']
    assert client.get('/fsck/api/history').json == []
    assert not client.get('/fsck/api/status').json['running']
    assert mode.read_text() == 'edit'


def test_settings_offers_only_quick_checks_and_offline_recovery():
    template = Path(__file__).parents[1] / 'scripts/web/templates/index.html'
    text = template.read_text()
    assert 'Check & Repair' not in text
    assert REPAIR_COMMAND in text
    assert 'startFsckWithModeSwitch' not in text
    for partition in (1, 2, 3):
        assert f'btn-fsck-part{partition}-quick' in text


def test_status_shows_current_presentation_separately_from_history(client):
    report = {
        'context': 'boot', 'previous': 'interrupted',
        'checks': [{'partition': 'part1', 'outcome': 'errors', 'reason': 'errors found',
                    'elapsed_ms': 22, 'filesystem': 'vfat', 'rc': 4}],
    }
    path = fsck_service.PRESENTATION_FILE
    path.write_text(json.dumps(report))
    assert client.get('/fsck/api/status').json.get('presentation') == report
    assert client.get('/fsck/api/history').json == []
    path.write_text('{')
    assert client.get('/fsck/api/status').json['presentation'] is None
    path.unlink()
    assert client.get('/fsck/api/status').json['presentation'] is None


def manual_results(result, age_hours=1):
    ts = (datetime.now() - timedelta(hours=age_hours)).isoformat()
    fsck_service.FSCK_HISTORY_FILE.write_text(json.dumps([
        {'timestamp': ts, 'partition': part, 'mode': 'quick', 'result': result, 'details': ''}
        for part in ('part1', 'part2')
    ]))


@pytest.mark.parametrize('outcome', [
    'failed', 'dirty', 'errors', 'busy', 'inconclusive', 'timeout', 'unsupported',
    'skipped', 'unknown', 'recording', 'repaired', 'cancelled',
])
def test_recent_unresolved_check_is_not_healthy(client, outcome):
    manual_results(outcome)
    health = analytics_service.get_storage_health()
    assert health['status'] == 'warning'
    assert health['alerts']
    assert health['fsck_status']['part1']['result'] == outcome


def wait_until(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    pytest.fail('Timed out waiting for the checker')


def finished(client):
    def poll():
        status = client.get('/fsck/api/status').json
        return status if not status['running'] and status.get('result') else None
    return wait_until(poll)


@pytest.mark.parametrize(('partition', 'image_name', 'outcome', 'rc'), [
    (1, 'CAM', 'errors', 1),
    (2, 'LIGHTSHOW', 'inconclusive', 0),
    (3, 'MUSIC', 'clean', 0),
])
def test_only_quick_checker_runs_on_configured_file(
    client, monkeypatch, partition, image_name, outcome, rc,
):
    import subprocess
    import sys

    monkeypatch.setattr(config, 'MUSIC_ENABLED', True)
    image = getattr(config, f'IMG_{image_name}_PATH')
    report = {'outcome': outcome, 'filesystem': 'exfat', 'rc': rc}
    script = fsck_service.IMAGE_CHECK_SCRIPT
    script.write_text(f'print({json.dumps(report)!r})')
    commands = []
    real_popen = subprocess.Popen

    def record(command, **kwargs):
        commands.append([str(arg) for arg in command])
        assert not kwargs.get('shell')
        return real_popen(command, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', record)
    response = client.post('/fsck/api/start', json={'partition': partition})
    assert response.json['success']
    status = finished(client)
    assert commands == [[sys.executable, str(script), 'quick', image]]
    assert (status['result'], status['mode']) == (outcome, 'quick')
    assert client.get(f'/fsck/api/last-check/{partition}').json['result'] == outcome
    assert client.get('/fsck/api/history').json[-1]['result'] == outcome
    assert Path(image).read_bytes() == b'original'


@pytest.mark.parametrize(('report', 'exit_code'), [
    ('no json', 0),
    ({'outcome': 'clean', 'filesystem': 'vfat', 'rc': 0}, 1),
    ({'outcome': 'clean', 'filesystem': 'exfat', 'rc': 4}, 0),
    ({'outcome': 'clean', 'filesystem': 'unknown', 'rc': 0}, 0),
    ({'outcome': 'clean'}, 0),
    ({'outcome': 'repaired', 'filesystem': 'vfat', 'rc': 1}, 0),
])
def test_invalid_checker_response_fails_closed(client, report, exit_code):
    stdout = report if isinstance(report, str) else json.dumps(report)
    fsck_service.IMAGE_CHECK_SCRIPT.write_text(f'print({stdout!r})\nraise SystemExit({exit_code})')
    assert client.post('/fsck/api/start', json={'partition': 1}).json['success']
    assert finished(client)['result'] == 'failed'
    assert client.get('/fsck/api/history').json[-1]['result'] == 'failed'


def test_cancel_stops_checker_and_its_child_and_releases_slot(client, tmp_path):
    import fcntl

    marker = tmp_path / 'child'
    child = f"""
import fcntl, time
with open({str(marker)!r}, 'w') as marker:
    fcntl.flock(marker, fcntl.LOCK_EX)
    marker.write('ready')
    marker.flush()
    time.sleep(10)
"""
    script = fsck_service.IMAGE_CHECK_SCRIPT
    script.write_text(f"""
import subprocess, sys
subprocess.run([sys.executable, '-c', {child!r}])
""")
    assert client.post('/fsck/api/start', json={'partition': 1}).json['success']
    wait_until(lambda: marker.exists() and marker.read_text() == 'ready')
    assert client.get('/fsck/api/status').json['running']
    assert client.post('/fsck/api/start', json={'partition': 2}).status_code == 400
    assert client.post('/fsck/api/cancel').json['success']
    assert finished(client)['result'] == 'cancelled'
    with marker.open() as fp:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert client.post('/fsck/api/cancel').status_code == 400
    script.write_text('print(\'{"outcome":"busy","filesystem":"unknown","rc":null}\')')
    assert client.post('/fsck/api/start', json={'partition': 2}).json['success']
    assert finished(client)['result'] == 'busy'


def test_runaway_checker_times_out(client, monkeypatch):
    monkeypatch.setattr(fsck_service, 'CHECK_TIMEOUT', 0.1)
    fsck_service.IMAGE_CHECK_SCRIPT.write_text('import time; time.sleep(10)')
    assert client.post('/fsck/api/start', json={'partition': 1}).json['success']
    assert finished(client)['result'] == 'timeout'


@pytest.mark.parametrize('payload', [
    {'partition': 0}, {'partition': True}, {'partition': 1.0}, {'partition': 3},
    {'partition': 1, 'mode': 'fix'}, {'partition': 1, 'mode': None}, [],
])
def test_rejects_invalid_input_and_disabled_music(client, monkeypatch, payload):
    monkeypatch.setattr(config, 'MUSIC_ENABLED', False)
    assert client.post('/fsck/api/start', json=payload).status_code == 400
    assert client.get('/fsck/api/history').json == []


def test_analytics_needs_recent_clean_evidence(client):
    assert analytics_service.get_storage_health()['status'] == 'warning'
    manual_results('clean')
    assert analytics_service.get_storage_health()['status'] == 'healthy'
    for age in (-1, 721):
        manual_results('clean', age)
        assert analytics_service.get_storage_health()['status'] == 'warning'


@pytest.mark.parametrize(('automatic', 'manual', 'age_hours', 'expected'), [
    ('failed', 'clean', 2, 'warning'),
    ('skipped', 'clean', 2, 'warning'),
    ('clean', 'failed', 0.5, 'warning'),
    ('clean', 'failed', 2, 'healthy'),
])
def test_analytics_compares_manual_and_presentation_checks(client, automatic, manual, age_hours, expected):
    manual_results(manual, age_hours)
    fsck_service.PRESENTATION_FILE.write_text(json.dumps({
        'context': 'transition', 'previous': 'orderly', 'timestamp': time.time() - 3600,
        'checks': [
            {'partition': part, 'outcome': automatic, 'reason': 'test', 'elapsed_ms': 50,
             'filesystem': 'vfat', 'rc': 0 if automatic == 'clean' else None}
            for part in ('part1', 'part2')
        ]
    }))
    assert analytics_service.get_storage_health()['status'] == expected


@pytest.mark.parametrize('state_path', ['FSCK_STATUS_FILE', 'FSCK_HISTORY_FILE'])
def test_state_writes_cannot_replace_a_configured_image(client, state_path, monkeypatch):
    image = getattr(fsck_service, state_path)
    image.write_bytes(b'original image')
    monkeypatch.setattr(config, 'IMG_CAM_PATH', str(image))
    fsck_service.IMAGE_CHECK_SCRIPT.write_text('raise SystemExit(1)')
    response = client.post('/fsck/api/start', json={'partition': 1})
    if response.json['success']:
        assert finished(client)['result'] == 'failed'
    assert image.read_bytes() == b'original image'


def test_failed_history_write_does_not_reveal_an_older_clean_check(client, monkeypatch):
    import os

    manual_results('clean')
    replace = os.replace

    def full_disk(source, destination):
        if destination == fsck_service.FSCK_HISTORY_FILE:
            raise OSError('No space left on device')
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', full_disk)
        fsck_service.IMAGE_CHECK_SCRIPT.write_text('raise SystemExit(1)')
        assert client.post('/fsck/api/start', json={'partition': 1}).json['success']
        assert finished(client)['result'] == 'failed'
        assert client.get('/fsck/api/last-check/1').json['result'] == 'failed'
        assert analytics_service.get_storage_health()['status'] == 'warning'

    assert client.post('/fsck/api/start', json={'partition': 2}).json['success']
    assert finished(client)['result'] == 'failed'
    saved = json.loads(fsck_service.FSCK_HISTORY_FILE.read_text())
    assert [entry['result'] for entry in saved[-2:]] == ['failed', 'failed']


def test_repeated_service_start_records_interrupted_check_once(tmp_path):
    import os
    import subprocess
    import sys

    status = tmp_path / 'fsck_status.json'
    status.write_text(json.dumps({'running': True, 'partition': 'part1', 'mode': 'quick'}))
    for _ in range(2):
        subprocess.run(
            [sys.executable, '-c', 'import config; config.GADGET_DIR = "."; from services import fsck_service'],
            env={**os.environ, 'PYTHONPATH': str(Path(config.__file__).parent)}, cwd=tmp_path, check=True,
        )
        assert not json.loads(status.read_text())['running']
    history = json.loads((tmp_path / 'fsck_history.json').read_text())
    assert [entry['result'] for entry in history] == ['failed']


def test_malformed_clean_cannot_reach_settings_or_analytics(client):
    fsck_service.PRESENTATION_FILE.write_text(json.dumps({
        'context': 'boot', 'previous': 'unknown', 'timestamp': time.time(),
        'checks': [dict(partition='part1', outcome='clean', filesystem='exfat', rc=4)],
    }))
    assert client.get('/fsck/api/status').json['presentation']['checks'][0]['outcome'] == 'failed'
    assert analytics_service.get_storage_health()['fsck_status']['part1']['result'] == 'failed'


@pytest.mark.parametrize('failure', ['history', 'status'])
def test_restart_after_one_failed_write_preserves_latest_result(client, monkeypatch, failure):
    manual_results('clean')
    save = fsck_service._save_json

    def selective_failure(path, obj):
        if failure == 'history' and path == fsck_service.FSCK_HISTORY_FILE:
            return False
        if failure == 'status' and path == fsck_service.FSCK_STATUS_FILE and not obj['running']:
            return False
        return save(path, obj)

    with monkeypatch.context() as patch:
        patch.setattr(fsck_service, '_save_json', selective_failure)
        fsck_service.IMAGE_CHECK_SCRIPT.write_text('raise SystemExit(1)')
        assert client.post('/fsck/api/start', json={'partition': 1}).json['success']
        assert finished(client)['result'] == 'failed'
    for _ in range(2):
        fsck_service._pending_history = None
        fsck_service._restore_status()
        assert fsck_service.get_last_check(1)['result'] == 'failed'
        assert len(fsck_service.get_history()) == 3
        assert analytics_service.get_storage_health()['status'] == 'warning'


def test_check_over_remaining_budget_on_interrupted_boot_stays_pending(client, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from helpers import image_check as checker

    elapsed = 0.0
    trace = []

    def inspect(fd, deadline, *, memory_limit):
        nonlocal elapsed
        trace.append('fsck')
        elapsed += 1.9
        return dict(outcome='clean', filesystem='vfat', rc=0)

    def previous(deadline):
        nonlocal elapsed
        elapsed += 0.1
        return 'interrupted', 'validated'

    monkeypatch.delenv('TESLAUSB_CHECK_START', raising=False)
    monkeypatch.setattr(checker, 'time', SimpleNamespace(monotonic=lambda: elapsed, time=time.time))
    monkeypatch.setattr(checker, 'previous_session', previous)
    monkeypatch.setattr(checker, '_reserve_for_presentation', lambda *_: True)
    monkeypatch.setattr(checker, 'fcntl', SimpleNamespace(F_GETLEASE=1, F_RDLCK=2, fcntl=lambda *_: 2))
    monkeypatch.setattr(checker, 'inspect_fd', inspect)
    monkeypatch.setattr(checker, 'REPORT', fsck_service.PRESENTATION_FILE)
    ledger = tmp_path / 'image-checks-pending.json'
    monkeypatch.setattr(checker, 'LEDGER', ledger, raising=False)
    images = [config.IMG_CAM_PATH, config.IMG_LIGHTSHOW_PATH]
    report = checker.presentation('boot', True, images)
    checker.REPORT.write_text(json.dumps(report))
    if report['safe_to_bind']:
        trace.append('bind')
    assert trace == ['fsck', 'bind']
    assert report['elapsed_ms'] < 3000
    light = report['checks'][1]
    assert (light['outcome'], light['reason']) == ('timeout', 'budget exhausted')
    checker.record('boot', True, images)
    assert list(json.loads(ledger.read_text())['pending']) == ['part2']
    assert fsck_service.latest_result(2, fsck_service.get_presentation())[0] == 'pending'


def automatic(outcome, context='boot'):
    check = dict(partition='part1', reason='interrupted', outcome=outcome,
                 filesystem='vfat', elapsed_ms=1840)
    return dict(context=context, previous='interrupted', checks=[check])


def test_manual_clean_never_clears_or_hides_pending(client, monkeypatch, tmp_path):
    from helpers import image_check

    monkeypatch.setattr(image_check, 'LEDGER', tmp_path / 'ledger.json')
    updated = time.time() - 7200
    entry = image_check.reconcile({}, automatic('timeout'), updated)
    image_check._save_ledger(entry, [])
    manual_results('clean', 3)
    result, age = fsck_service.latest_result(1, None)
    assert result == 'pending' and age == pytest.approx(2, abs=0.01)
    assert client.get('/fsck/api/status').json['pending'] == entry
    assert any('Filesystem check pending.' in a for a in analytics_service.get_storage_health()['alerts'])
    manual_results('clean', 1)
    assert fsck_service.latest_result(1, None)[0] == 'pending'
    assert client.get('/fsck/api/status').json['pending'] == entry
    assert image_check.load_ledger(['part1']) == entry
    assert any('Filesystem check pending.' in a for a in analytics_service.get_storage_health()['alerts'])


def test_transition_timeout_creates_no_entry_but_clean_clears_one():
    from helpers.image_check import reconcile

    assert reconcile({}, automatic('timeout', 'transition'), 1) == {}
    owed = reconcile({}, automatic('busy'), 2)
    assert reconcile(owed, automatic('clean', 'transition'), 3) == {}


@pytest.mark.parametrize('outcome', ['timeout', 'failed', 'unsupported', 'errors', 'dirty',
                                     'busy', 'inconclusive', 'skipped'])
def test_reconcile_is_idempotent(outcome):
    from helpers.image_check import reconcile

    owed = reconcile({}, automatic('timeout'), 1)
    attempt = automatic(outcome, 'edit')
    updated = reconcile(owed, attempt, 2)
    assert reconcile(updated, attempt, 2) == updated
    assert owed['part1']['updated'] == updated['part1']['since'] == 1
    assert updated['part1']['updated'] == (1 if outcome == 'skipped' else 2)
    assert updated['part1']['outcome'] not in ('clean', 'skipped')


@pytest.mark.parametrize('malformed', ['{', ' ' * 4097, '{"version":2,"pending":{}}',
                                       '{"version":1,"pending":{"part4":{}}}',
                                       '{"version":1,"pending":{"part1":{"outcome":"clean"}}}'])
def test_bad_ledger_cannot_be_overridden_by_history(client, tmp_path, monkeypatch, malformed):
    from helpers import image_check

    monkeypatch.setattr(image_check, 'LEDGER', tmp_path / 'ledger.json')
    image_check.LEDGER.write_text(malformed)
    manual_results('clean')
    assert fsck_service.latest_result(1, None) == ('pending', None)
    assert set(client.get('/fsck/api/status').json['pending']) == set(config.USB_PARTITIONS)


@pytest.mark.parametrize('fault', ['alias', 'tmp-alias', 'replace', 'fsync'])
def test_failed_save_preserves_images_and_existing_debt(tmp_path, monkeypatch, fault, capsys):
    import os
    from helpers import image_check

    path = tmp_path / 'ledger.json'
    monkeypatch.setattr(image_check, 'LEDGER', path)
    entry = image_check.reconcile({}, automatic('timeout'), 1)
    image_check._save_ledger(entry, [])
    assert path.stat().st_mode & 0o777 == 0o644
    image = tmp_path / 'cam.img'
    if fault == 'alias':
        os.link(path, image)
    elif fault == 'tmp-alias':
        image.write_bytes(b'original')
        os.link(image, path.with_suffix('.tmp'))
    else:
        def fail(*args):
            raise OSError('out of space')
        monkeypatch.setattr(os, fault, fail)
        image.write_bytes(b'original')
    before = image.read_bytes()
    image_check._save_ledger(image_check.reconcile(entry, automatic('errors'), 2), [image])
    assert 'WARNING: pending image checks were not saved' in capsys.readouterr().err
    assert image.read_bytes() == before
    assert image_check.load_ledger(['part1']) == entry


def test_settle_rechecks_lease_and_respects_disabled(client, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from helpers import image_check

    monkeypatch.setattr(image_check, 'LEDGER', tmp_path / 'ledger.json')
    monkeypatch.setattr(image_check, 'REPORT', fsck_service.PRESENTATION_FILE)
    images = [config.IMG_CAM_PATH, config.IMG_LIGHTSHOW_PATH]
    entry = image_check.reconcile({}, automatic('timeout'), 1)
    image_check._save_ledger(entry, images)
    assert image_check.settle(False, images) is None
    assert image_check.load_ledger(['part1']) == entry
    monkeypatch.setattr(image_check, '_try_reserve_idle_image', lambda *_: True)
    monkeypatch.setattr(image_check, 'fcntl', SimpleNamespace(F_GETLEASE=1, F_RDLCK=2, fcntl=lambda *_: 0))

    def inspect(fd, deadline, *, memory_limit):
        assert 89 < deadline - time.monotonic() <= 90
        assert memory_limit == image_check.CHECKER_MEMORY
        return dict(outcome='clean', filesystem='vfat', rc=0)

    monkeypatch.setattr(image_check, 'inspect_fd', inspect)
    image_check.settle(True, images)
    status = client.get('/fsck/api/status').json
    assert status['pending']['part1']['outcome'] == 'busy'
    assert status['presentation']['context'] == 'edit'
    assert status['presentation']['checks'][1]['reason'] == 'not pending'
    monkeypatch.setattr(image_check.fcntl, 'fcntl', lambda *_: 2)
    image_check.settle(True, images)
    assert not image_check.LEDGER.exists()
    assert fsck_service.latest_result(1, fsck_service.get_presentation())[0] == 'clean'
    assert image_check.settle(True, images) is None


@pytest.fixture
def automatic_checks(client, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from helpers import image_check

    monkeypatch.setattr(image_check, 'LEDGER', tmp_path / 'ledger.json')
    monkeypatch.setattr(image_check, 'REPORT', fsck_service.PRESENTATION_FILE)
    monkeypatch.setattr(image_check, 'fcntl', SimpleNamespace(F_GETLEASE=1, F_RDLCK=2, fcntl=lambda *_: 2))
    monkeypatch.setattr(image_check, '_try_reserve_idle_image', lambda *_: True)
    images = [config.IMG_CAM_PATH, config.IMG_LIGHTSHOW_PATH]
    for path in images:
        Path(path).write_bytes(bytes(512))
    return image_check, images


def test_undated_manual_clean_cannot_mask_pending_or_break_status(automatic_checks, client, monkeypatch):
    checker, images = automatic_checks
    entry = checker.reconcile({}, automatic('timeout'), 1)
    checker._save_ledger(entry, images)
    monkeypatch.setattr(fsck_service, 'get_last_check', lambda _: dict(result='clean', age_hours=None))
    checker._publish(dict(automatic('timeout'), timestamp=time.time()))
    assert client.get('/fsck/api/status').json['pending'] == entry
    assert fsck_service.latest_result(1, fsck_service.get_presentation())[0] == 'pending'


@pytest.mark.parametrize('contents', [None, '{', 'null', 'incomplete', 'transition'])
def test_missing_or_invalid_boot_report_owes_each_enabled_drive(automatic_checks, contents):
    checker, images = automatic_checks
    if contents in ('transition', 'incomplete'):
        report = dict(automatic('clean', 'transition'), timestamp=time.time())
        report['checks'][0]['rc'] = 0
        report['checks'].append(dict(report['checks'][0], partition='part2'))
        if contents == 'incomplete':
            report['context'] = 'boot'
            del report['checks'][1]['rc']
        checker._publish(report)
    elif contents is not None:
        checker.REPORT.write_text(contents)
    checker.record('boot', False, images)
    checker.record('transition', True, images)
    assert not checker.LEDGER.exists()
    checker.record('boot', True, images)
    pending = checker.load_ledger([])
    assert set(pending) == {'part1', 'part2'}
    assert all((e['reason'], e['outcome']) == ('unknown', 'failed') for e in pending.values())


@pytest.mark.parametrize('outcome, expected, hours', [
    ('timeout', 'pending', 4), ('dirty', 'dirty', 1), ('errors', 'errors', 1)])
def test_pending_age_tracks_origin_and_errors_track_attempt(automatic_checks, outcome, expected, hours):
    checker, images = automatic_checks
    for offset in (1, -1):
        now = time.time()
        pending = checker.reconcile({}, automatic('timeout'), now - offset * 4 * 3600)
        checker._save_ledger(checker.reconcile(pending, automatic(outcome), now - offset * 3600), images)
        result, age = fsck_service.latest_result(1, None)
        assert result == expected
        assert age == (pytest.approx(hours, abs=0.01) if offset == 1 else None)


def test_disabled_music_stays_pending_without_replacing_report(automatic_checks, client):
    checker, images = automatic_checks
    entry = checker.reconcile({}, automatic('timeout'), 1)['part1']
    checker._save_ledger({'part3': entry}, images)
    checker.REPORT.write_text('{}')
    assert checker.settle(True, images) is None
    assert checker.REPORT.read_text() == '{}'
    assert client.get('/fsck/api/status').json['pending'] == {'part3': entry}


def test_settle_does_not_open_next_image_after_deadline(automatic_checks, monkeypatch):
    from types import SimpleNamespace

    checker, images = automatic_checks
    checker.record('boot', True, images)
    clock = [0]
    monkeypatch.setattr(checker, 'time', SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    original = checker._open_image

    def opened(path, stack):
        assert path != images[1]
        return original(path, stack)

    def inspect(*args, **kwargs):
        clock[0] += 90
        return dict(outcome='clean', filesystem='vfat', rc=0)

    monkeypatch.setattr(checker, '_open_image', opened)
    monkeypatch.setattr(checker, 'inspect_fd', inspect)
    row = checker.settle(True, images)['checks'][1]
    assert (row['outcome'], row['reason']) == ('timeout', 'budget exhausted')
    assert checker.load_ledger([])['part2']['outcome'] == 'timeout'


def test_mid_check_timeout_settles_without_refreshing_other_clean_drive(
        automatic_checks, monkeypatch, client):
    import subprocess
    from types import SimpleNamespace
    from services import storage_health

    checker, images = automatic_checks
    elapsed = 0
    now = time.time()
    monkeypatch.delenv('TESLAUSB_CHECK_START', raising=False)
    monkeypatch.setattr(checker, 'previous_session', lambda _: ('interrupted', 'validated'))
    monkeypatch.setattr(checker, 'time', SimpleNamespace(monotonic=lambda: elapsed, time=lambda: now))
    attempts = []

    def run(command, deadline, **kwargs):
        nonlocal elapsed
        if command[0] == 'blkid':
            return SimpleNamespace(returncode=0, stdout=b'vfat')
        attempts.append(deadline - elapsed)
        if len(attempts) == 2:
            elapsed = deadline
            raise subprocess.TimeoutExpired(command, attempts[-1])
        elapsed += 1.5
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(checker, '_run', run)
    now -= 7200
    checker._publish(checker.presentation('boot', True, images))
    checker.record('boot', True, images)
    status = client.get('/fsck/api/status').json
    assert attempts == [2, 0.5]
    assert status['pending']['part2']['outcome'] == 'timeout'
    assert storage_health._image('LightShow', 2, status['presentation'])['level'] == 'warning'
    stale = checker.LEDGER.with_suffix('.tmp')
    stale.write_text('interrupted write')
    now += 7200
    checker.settle(True, images)
    assert attempts == [2, 0.5, 90]
    assert not checker.LEDGER.exists() and not stale.exists()
    status = client.get('/fsck/api/status').json
    assert status['pending'] == {}
    report = status['presentation']
    assert fsck_service.latest_result(1, report) == ('clean', pytest.approx(2, abs=0.01))
    assert fsck_service.latest_result(2, report) == ('clean', pytest.approx(0, abs=0.01))


def test_copied_clean_music_row_cannot_clear_unattempted_debt(automatic_checks, monkeypatch):
    checker, images = automatic_checks
    entry = checker.reconcile({}, automatic('timeout'), 1)['part1']
    checker._save_ledger({'part1': entry, 'part3': entry}, images)
    report = dict(automatic('clean'), timestamp=100)
    report['checks'][0].update(partition='part3', rc=0, timestamp=50)
    checker._publish(report)
    monkeypatch.setattr(checker, 'inspect_fd', lambda *a, **kw: dict(outcome='clean', filesystem='vfat', rc=0))
    merged = checker.settle(True, images)
    assert merged['checks'][-1] == report['checks'][0]
    assert checker.load_ledger([]) == {'part3': entry}
