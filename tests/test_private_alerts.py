import json
import sqlite3
from contextlib import closing
from unittest.mock import MagicMock, Mock

import pytest

from helpers import progress_status
from services import alert_sources, network_policy as network, recording_status
from services.private_alerts import AlertQueue, Event, Subscription


@pytest.fixture
def clock(monkeypatch, tmp_path):
    monkeypatch.setattr(network, 'LEDGER', tmp_path / 'usage.sqlite')
    monkeypatch.setattr(network, 'current', lambda: network.Link('unmetered'))
    return Mock(return_value=1704067200)


@pytest.fixture
def queue(tmp_path, clock):
    return AlertQueue(tmp_path / 'alerts.db', clock=clock)


def test_restart_after_lost_ack(tmp_path, clock):
    accepted = {}
    attempts = []

    def endpoint(key, body):
        attempts.append(key)
        accepted.setdefault(key, json.loads(body))
        if len(attempts) == 1:
            raise TimeoutError('lost reply')
        return 204

    for _ in range(3):
        queue = AlertQueue(tmp_path / 'alerts.db', clock=clock)
        key = queue.record(Event('sentry', 'private-folder', 'detected'))
        queue.deliver(Subscription(endpoint))
        clock.return_value += 120

    assert attempts == [key, key]
    assert accepted == {key: dict(id=key, kind='sentry', state='detected', delayed=False)}
    assert b'private-folder' not in (tmp_path / 'alerts.db').read_bytes()


def capture():
    messages = []

    def send(key, body):
        data = json.loads(body)
        assert key == data['id']
        messages.append(data)
        return 200

    return Subscription(send), messages


@pytest.fixture
def sources(tmp_path, monkeypatch):
    import config
    from services import file_safety, incident_vault

    monkeypatch.setattr(progress_status, 'PATH', tmp_path / 'progress.json')
    monkeypatch.setattr(file_safety, 'VAULT', tmp_path / 'vault')
    monkeypatch.setattr(incident_vault, '_OWNER', tmp_path.stat().st_uid)
    monkeypatch.setattr(config, 'RO_MNT_DIR', str(tmp_path / 'mount'))
    monkeypatch.setattr(config, 'MAPPING_DB_PATH', str(tmp_path / 'mapping.db'))
    monkeypatch.setattr(config, 'CLOUD_ARCHIVE_DB_PATH', str(tmp_path / 'cloud.db'))
    monkeypatch.setattr(recording_status.monitor, 'snapshot', lambda: None)
    monkeypatch.setattr(config, 'MNT_DIR', str(tmp_path / 'mount'))
    root = file_safety.incident_requests()
    root.mkdir(mode=0o700)
    return root


@pytest.mark.parametrize('first,second', [('_sentry', '_archive'), ('_archive', '_sentry')])
@pytest.mark.parametrize('late,age,expected', [
    (False, 0, 0), (True, 86400, 0), (True, 14 * 3600 + 1, 0), (True, 14 * 3600, 1), (True, 0, 1)])
def test_sentry_catchup(tmp_path, clock, monkeypatch, sources, first, second, late, age, expected):
    path = tmp_path / 'alerts.db'
    sub, _ = capture()
    event = Event('sentry', 'park', 'detected', clock() - age)
    monkeypatch.setattr(alert_sources, second, lambda: iter(()))

    def poll():
        queue = AlertQueue(path, clock=clock)
        assert not alert_sources.collect(queue)
        return queue.deliver(sub)

    if late:
        assert poll() == 0
    monkeypatch.setattr(alert_sources, first, lambda: iter([event]))
    assert poll() == 0
    monkeypatch.setattr(alert_sources, second, lambda: iter([event]))
    assert poll() == expected
    assert poll() == 0


@pytest.mark.parametrize('mount_first', [True, False])
def test_poll_and_refresh_before_delivery(tmp_path, clock, monkeypatch, mount_first, sources):
    request = sources / 'requests.db'
    local = tmp_path / 'mapping.db'
    cloud = tmp_path / 'cloud.db'
    assert not alert_sources.collect(AlertQueue(tmp_path / 'alerts.db', clock=clock))
    with closing(sqlite3.connect(request)) as db, db:
        db.executescript("""
            CREATE TABLE requests(id INTEGER, state TEXT, problem TEXT, start INTEGER);
            INSERT INTO requests VALUES(1,'collecting','sensitive',10);
            INSERT INTO requests VALUES(2,'failed','sensitive',20);
        """)
    with closing(sqlite3.connect(local)) as db:
        db.executescript("""
            CREATE TABLE archive_queue(source_path TEXT, status TEXT, enqueued_at TEXT);
            INSERT INTO archive_queue VALUES('/part1-ro/TeslaCam/SentryClips/park/front.mp4','pending','2020-01-01');
            INSERT INTO archive_queue VALUES('/part1/TeslaCam/SentryClips/park/back.mp4','dead_letter','2020-01-01');
            INSERT INTO archive_queue VALUES('/part1/TeslaCam/SentryClips/park/left.mp4','dead_letter','2020-01-01');
            INSERT INTO archive_queue VALUES('/part1/TeslaCam/RecentClips/file.mp4','pending','2020-01-01');
        """)
    with closing(sqlite3.connect(cloud)) as db:
        db.executescript("""
            CREATE TABLE cloud_synced_files(file_path TEXT, status TEXT);
            INSERT INTO cloud_synced_files VALUES('SentryClips/park','dead_letter');
            INSERT INTO cloud_synced_files VALUES('SavedClips/trip','failed');
        """)
    snapshot = dict(state='active', observation_age_seconds=10,
                    angles=[dict(state='gap', gap_at='private-time')] * 2)
    monkeypatch.setattr(recording_status.monitor, 'snapshot', lambda: snapshot)
    queue = AlertQueue(tmp_path / 'alerts.db', clock=clock)
    sub, messages = capture()
    assert not alert_sources.collect(queue)
    assert [e.source for e in alert_sources._archive() if e.kind == 'sentry'] == ['park']
    mount = tmp_path / 'mount/part1-ro'
    monkeypatch.setattr('os.path.ismount', lambda p: p == mount)
    (mount / 'TeslaCam/SentryClips/new').mkdir(parents=True)
    if mount_first:
        assert not alert_sources.collect(queue)
        queue = AlertQueue(queue.path, clock=clock)
    with closing(sqlite3.connect(local)) as db, db:
        db.execute("INSERT INTO archive_queue VALUES('/SentryClips/new/file.mp4','dead_letter','2020-01-01')")
    with closing(sqlite3.connect(cloud)) as db, db:
        db.execute("INSERT INTO cloud_synced_files VALUES('SentryClips/new','dead_letter')")
    with closing(sqlite3.connect(request)) as db, db:
        db.execute("INSERT INTO requests VALUES(3,'failed','sensitive',30)")
        db.execute("UPDATE requests SET state='partial' WHERE id=1")
    assert not alert_sources.collect(queue)
    assert queue.deliver(sub) == 6
    assert sorted((m['kind'], m['state']) for m in messages) == [
        ('archive', 'failed'), ('cloud', 'failed'), ('incident', 'failed'),
        ('incident', 'partial'), ('recording', 'gap'), ('sentry', 'detected')]
    assert next(m for m in messages if m['kind'] == 'sentry')['delayed']
    assert all(word not in json.dumps(messages) for word in ('park', 'private', 'sensitive'))
    assert not alert_sources.collect(queue)
    assert queue.deliver(sub) == 0

    local.unlink()
    assert alert_sources.collect(queue) == ['archive']


@pytest.mark.parametrize('state,age', [('sleeping', 0), ('stale', 0), ('inaccessible', 0),
                                       ('active', 151), ('active', None)])
def test_no_unconfirmed_gaps(state, age, monkeypatch):
    monkeypatch.setattr(recording_status.monitor, 'snapshot', lambda: dict(
        state=state, observation_age_seconds=age,
        angles=[dict(state='gap', gap_at='old'), dict(state='pending', gap_at=None)]))
    assert list(alert_sources._recording()) == []


@pytest.mark.parametrize('fresh', [True, False])
def test_sentry_without_archive_and_unavailable_source(tmp_path, clock, monkeypatch, fresh, sources):
    monkeypatch.setattr('os.path.ismount', lambda p: False)
    assert not alert_sources.collect(AlertQueue(tmp_path / 'alerts.db', clock=clock))
    monkeypatch.setattr('os.path.ismount', lambda p: p == tmp_path / 'mount/part1-ro')
    directory = tmp_path / 'mount/part1-ro/TeslaCam/SentryClips'
    directory.parent.mkdir(parents=True)
    if not fresh:
        (directory / 'park').mkdir(parents=True)
        (directory / 'link').symlink_to(directory / 'park')
    (tmp_path / 'mapping.db').write_bytes(b'invalid')
    queue = AlertQueue(tmp_path / 'alerts.db', clock=clock)
    sub, messages = capture()
    assert alert_sources.collect(queue) == ['archive']
    assert queue.deliver(sub) == 0
    (directory / 'new').mkdir(parents=True)
    assert alert_sources.collect(queue) == ['archive']
    assert queue.deliver(sub) == 1
    assert messages[0]['kind'] == 'sentry'
    monkeypatch.setattr('os.path.ismount', lambda p: False)
    assert alert_sources.collect(queue) == ['sentry', 'archive']
    assert queue.deliver(sub) == 0
    assert (tmp_path / 'mapping.db').read_bytes() == b'invalid'
    assert not (tmp_path / 'cloud.db').exists()


def test_burst_offline_quiet_then_budget(queue, clock, monkeypatch):
    sub, messages = capture()
    keys = queue.record_many([Event('incident', str(i), 'received') for i in range(19)])
    for kind in ('offline', 'restricted'):
        monkeypatch.setattr(network, 'current', lambda: network.Link(kind))
        assert queue.deliver(sub) == 0
    link = network.Link('metered', 'test', 150)
    monkeypatch.setattr(network, 'current', lambda: link)
    assert queue.deliver(Subscription(sub.send, quiet=(22, 6))) == 0
    assert not network.LEDGER.exists()
    clock.return_value += 6 * 3600
    assert queue.deliver(Subscription(sub.send, quiet=(22, 6))) == 1
    assert queue.deliver(sub) == 0
    assert len(messages) == 1
    assert 0 < network.status()['upload_bytes_remaining'] < 60
    link = network.Link('unmetered')
    assert [queue.deliver(sub) for _ in range(4)] == [8, 8, 2, 0]
    assert [m['id'] for m in messages] == keys
    assert all(m['delayed'] for m in messages)


def test_network_change_at_reservation(queue, monkeypatch):
    queue.record(Event('incident', '1', 'protected'))
    sub, messages = capture()
    monkeypatch.setattr(network, 'current', Mock(side_effect=[
        network.Link('unmetered'), network.Link('restricted')]))
    assert queue.deliver(sub) == 0
    assert not messages


@pytest.mark.parametrize('code', [301, 401, 403, 429, 500])
def test_failure_is_not_success_and_spends_budget(queue, code, clock, monkeypatch):
    key = queue.record(Event('archive', 'file', 'failed'))
    monkeypatch.setattr(network, 'current', lambda: network.Link('metered', 'test', 1024))
    send = Mock(return_value=code)
    sub = Subscription(send)
    assert queue.deliver(sub) == queue.deliver(sub) == 0
    assert sub.active == (code not in (401, 403))
    send.assert_called_once()
    assert network.status()['upload_bytes_remaining'] == 1024 - len(send.call_args.args[1])
    clock.return_value += 30
    replacement, messages = capture()
    assert queue.deliver(replacement) == 1
    assert messages == [dict(id=key, kind='archive', state='failed', delayed=True)]


@pytest.mark.parametrize('location,thumbnail', [(True, None), (False, b'image'), (True, b'image')])
def test_private_links_and_revocation(queue, location, thumbnail):
    key = queue.record(Event('sentry', 'park', 'detected'))
    sub, messages = capture()
    grant = dict(position=(10, 20), private_zones=[(35, 40, 200)], ttl_seconds=60)
    token = sub.share(key, **grant, location=location, thumbnail=thumbnail, footage=b'video')
    assert queue.deliver(sub) == 1
    links = messages[0]['links']
    assert ('location' in links) == location
    assert ('thumbnail' in links) == bool(thumbnail)
    assert all(word not in json.dumps(messages) for word in ('video', 'image', token, 'park'))
    for field, link in links.items():
        assert sub.resolve(link, token) == dict(location=(10, 20), thumbnail=thumbnail, footage=b'video')[field]
        assert sub.resolve(link, 'wrong') is None
        assert sub.resolve(link + '?token=' + token, token) is None
    other = sub.share('other', **grant, footage=b'other')
    assert sub.resolve(links['footage'], other) is None
    sub.revoke(key)
    assert sub.resolve(links['footage'], token) is None


@pytest.mark.parametrize('position', [(10, 20), (0, 0), (float('nan'), 0), (91, 10)])
def test_hidden_position_withholds_all_details(position):
    sub = Subscription(Mock())
    grant = dict(private_zones=[(10, 20, 200)], ttl_seconds=60, location=True,
                 thumbnail=b'image', footage=b'video')
    token = sub.share('event', position=(1, 1), **grant)
    link = sub.links('event')['thumbnail']
    assert sub.share('event', position=position, **grant) is None
    assert sub.links('event') == {}
    assert sub.resolve(link, token) is None


def test_expiry_and_revocation_during_admission(queue, clock, monkeypatch):
    key = queue.record(Event('sentry', 'park', 'detected'))
    send = Mock(return_value=200)
    sub = Subscription(send, clock=clock)
    token = sub.share(key, position=(1, 1), private_zones=[], ttl_seconds=1, footage=b'video')
    link = sub.links(key)['footage']
    clock.return_value += 1
    assert sub.resolve(link, token) is None
    monkeypatch.setattr(network, 'reserve_upload', lambda *_: sub.revoke())
    assert queue.deliver(sub) == 0
    send.assert_not_called()


def test_https_request_to_fake_receiver(monkeypatch):
    from services.private_alerts import webhook

    connection = Mock()
    connection.return_value.getresponse.return_value.status = 302
    monkeypatch.setattr('http.client.HTTPSConnection', connection)
    for bad in ('http://example.invalid', 'https://user@example.invalid',
                'https://example.invalid/?secret=1'):
        with pytest.raises(ValueError):
            webhook(bad)
    assert webhook('https://example.invalid/inbox')('key', b'{}') == 302
    connection.assert_called_once_with('example.invalid', None, timeout=5)
    connection.return_value.request.assert_called_once_with(
        'POST', '/inbox', b'{}', {'Content-Type': 'application/json', 'Idempotency-Key': 'key'})
    connection.return_value.close.assert_called_once()


def test_foreground_command(tmp_path, monkeypatch, capsys, clock):
    import alerts

    settings = tmp_path / 'settings.json'
    storage = tmp_path / 'state'
    monkeypatch.setattr(alerts, 'SETTINGS', settings)
    monkeypatch.setattr(alerts, 'STORAGE', storage)

    def collect(q):
        with monkeypatch.context() as patch:
            patch.setattr(alerts, 'collect', lambda _: pytest.fail('second worker collected'))
            assert alerts.main() == 1
        q.record(Event('incident', '1', 'received'))
        return []

    monkeypatch.setattr(alerts, 'collect', collect)
    sender = Mock(return_value=403)
    monkeypatch.setattr(alerts, 'webhook', lambda url: sender)
    assert alerts.main() == 0
    assert not storage.exists()
    settings.write_text(json.dumps(dict(enabled=True, endpoint='https://example.invalid')))
    settings.chmod(0o644)
    assert alerts.main() == 1
    sender.assert_not_called()
    settings.chmod(0o600)
    assert alerts.main() == 1
    assert sender.call_count == 1
    assert 'example.invalid' not in str(capsys.readouterr())


def test_late_quiet_hours_and_competing_worker(queue, clock, monkeypatch):
    queue.record(Event('recording', 'stamp', 'gap'))
    clock.return_value += 3599
    send = Mock(return_value=204)
    sub = Subscription(send, quiet=(1, 3))

    def advance(*args):
        with pytest.raises(BlockingIOError):
            queue.deliver(sub)
        clock.return_value += 1

    monkeypatch.setattr(network, 'reserve_upload', advance)
    assert queue.deliver(sub) == 0
    send.assert_not_called()


def test_outbox_rejects_link_to_source(tmp_path, clock):
    path = tmp_path / 'alerts.db'
    source = tmp_path / 'source.db'
    with closing(sqlite3.connect(source)) as db:
        db.execute('CREATE TABLE requests (id INTEGER)')
    before = source.read_bytes()
    path.symlink_to(source)
    with pytest.raises(OSError):
        AlertQueue(path, clock=clock)
    assert source.read_bytes() == before


def test_interrupt_between_acceptance_and_local_commit(tmp_path, clock):
    path = tmp_path / 'alerts.db'
    queue = AlertQueue(path, clock=clock)
    key = queue.record(Event('incident', '1', 'collecting'))
    with pytest.raises(KeyboardInterrupt):
        queue.deliver(Subscription(Mock(side_effect=KeyboardInterrupt)))
    clock.return_value += 30
    sub, messages = capture()
    assert AlertQueue(path, clock=clock).deliver(sub) == 1
    assert messages == [dict(id=key, kind='incident', state='collecting', delayed=True)]


def test_untrusted_payload_never_reaches_receiver(queue):
    with pytest.raises(ValueError):
        queue.record(Event('incident', 'request', 'private exception'))
    sub, messages = capture()
    assert queue.deliver(sub) == 0
    assert not messages


def test_recipient_change_during_delivery(tmp_path, monkeypatch, clock):
    import alerts

    settings = tmp_path / 'settings.json'
    settings.write_text(json.dumps(dict(enabled=True, endpoint='https://example.invalid')))
    settings.chmod(0o600)
    monkeypatch.setattr(alerts, 'SETTINGS', settings)
    monkeypatch.setattr(alerts, 'STORAGE', tmp_path / 'state')

    def collect(queue):
        queue.record(Event('sentry', 'park', 'detected'))
        settings.write_text('{"enabled":false}')
        return []

    monkeypatch.setattr(alerts, 'collect', collect)
    send = Mock()
    monkeypatch.setattr(alerts, 'webhook', lambda url: send)
    reserve = Mock()
    monkeypatch.setattr(network, 'reserve_upload', reserve)
    assert alerts.main() == 0
    reserve.assert_not_called()
    send.assert_not_called()


def test_source_writes_can_finish_during_send(queue, sources):
    path = sources / 'requests.db'
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE requests(id INTEGER PRIMARY KEY, state TEXT, start INTEGER);
            INSERT INTO requests VALUES(1,'received',10);
        """)

    def send(key, body):
        with closing(sqlite3.connect(path, timeout=0)) as db, db:
            db.execute("UPDATE requests SET state='collecting'")
        return 500

    queue.record_many(alert_sources._incidents())
    assert queue.deliver(Subscription(send)) == 0
    assert list(alert_sources._incidents()) == [Event('incident', '1:10', 'collecting', 10)]


def test_outbox_does_not_adopt_another_database(tmp_path, clock):
    path = tmp_path / 'source.db'
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE requests (id INTEGER)')
    path.chmod(0o600)
    before = path.read_bytes()
    with pytest.raises(ValueError):
        AlertQueue(path, clock=clock)
    assert path.read_bytes() == before


def test_outbox_full_aborts_before_network(queue, tmp_path, clock, monkeypatch):
    queue.record(Event('incident', '1', 'partial'))
    original = queue._connect

    def constrained():
        db = original()
        db.execute('PRAGMA max_page_count=1')
        return db

    monkeypatch.setattr(queue, '_connect', constrained)
    with pytest.raises(sqlite3.OperationalError, match='full'):
        queue.record_many(Event('sentry', str(i), 'detected') for i in range(500))
    sub, messages = capture()
    restored = AlertQueue(tmp_path / 'alerts.db', clock=clock)
    assert restored.deliver(sub) == 1
    assert messages[0]['state'] == 'partial'


def test_grants_release_expired_media_without_link_access(queue, clock):
    owner = Subscription(Mock(), clock=clock)
    grant = dict(position=(1, 2), private_zones=[], ttl_seconds=1)
    for i in range(100):
        assert owner.share(str(i), **grant, footage=b'video')
        assert len(owner._grants) == 1
        clock.return_value += 1
    assert queue.deliver(owner) == 0
    assert not owner._grants
    medium = b'x' * (5 * 1024**2)
    assert owner.share('a', **grant, footage=medium)
    assert owner.share('b', **grant, footage=medium) is None
    assert owner.share('a', **grant, thumbnail=medium, footage=medium) is None
    assert owner.links('a') == owner.links('b') == {}


def test_history_paged_and_source_unlocked_between_batches(queue, tmp_path, clock, monkeypatch, sources):
    history = tmp_path / 'mapping.db'
    with closing(sqlite3.connect(history)) as db, db:
        db.execute('CREATE TABLE archive_queue(source_path TEXT, status TEXT, enqueued_at TEXT)')
        db.executemany("INSERT INTO archive_queue VALUES(?,'copied','2021-01-01')",
                       [(f'/SentryClips/park{i}/front.mp4',) for i in range(3000)])
        db.execute("INSERT INTO archive_queue VALUES('/SentryClips/last/file.mp4','copied',NULL)")

    record = queue.record_many
    batches = []

    def concurrent(events, **kwargs):
        batches.append(len(events))
        with closing(sqlite3.connect(history, timeout=0)) as db, db:
            db.execute("INSERT INTO archive_queue VALUES('/RecentClips/new.mp4','pending',NULL)")
        return record(events, **kwargs)

    monkeypatch.setattr(queue, 'record_many', concurrent)
    assert not alert_sources.collect(queue)
    assert sum(batches) == 3001 and max(batches) <= 256
    sub, messages = capture()
    assert queue.deliver(sub) == 0
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("INSERT INTO archive_queue VALUES('/SentryClips/live/file.mp4','copied',NULL)")
    restarted = AlertQueue(tmp_path / 'alerts.db', clock=clock)
    assert not alert_sources.collect(restarted)
    assert restarted.deliver(sub) == 1
    assert messages[0]['kind'] == 'sentry'


def test_later_alert_uses_latest_state_after_earlier_send(queue):
    first = queue.record(Event('sentry', 'first', 'detected'))
    later = queue.record(Event('incident', 'later', 'received'))
    messages = []

    def send(key, body):
        messages.append(json.loads(body))
        if key == first:
            assert queue.record(Event('incident', 'later', 'protected')) == later
        return 204

    receiver = Subscription(send)
    assert queue.deliver(receiver) == 2
    assert [(m['id'], m['state']) for m in messages] == [(first, 'detected'), (later, 'protected')]
    assert queue.deliver(receiver) == 0


def test_update_during_budget_reservation_defers_stale_payload(queue, monkeypatch):
    key = queue.record(Event('incident', 'later', 'collecting'))
    sub, messages = capture()
    with monkeypatch.context() as patch:
        patch.setattr(network, 'reserve_upload',
                      lambda *_: queue.record(Event('incident', 'later', 'partial')))
        assert queue.deliver(sub) == 0
    assert not messages
    assert queue.deliver(sub) == 1
    assert messages == [dict(id=key, kind='incident', state='partial', delayed=True)]


def test_bad_source_and_reused_request_id(queue, monkeypatch, sources):
    monkeypatch.setattr(recording_status.monitor, 'snapshot',
                        lambda: dict(state='active', observation_age_seconds=1))
    sub, messages = capture()
    with closing(sqlite3.connect(sources / 'requests.db', isolation_level=None)) as db:
        db.executescript("""
            CREATE TABLE requests(id INTEGER PRIMARY KEY, start INTEGER, state TEXT);
            INSERT INTO requests VALUES(1, 10, 'cancelled');
            INSERT INTO requests VALUES(2, 20, 'collecting');
        """)
        for start in (20, 40):
            db.execute('DELETE FROM requests WHERE id=2')
            db.execute("INSERT INTO requests(start,state) VALUES(?, 'collecting')", (start,))
            assert alert_sources.collect(queue) == ['recording']
            assert queue.deliver(sub) == 1
    assert messages[0]['id'] != messages[1]['id']


def test_clock_rollback(queue, clock):
    key = queue.record(Event('sentry', 'park', 'detected'))
    assert queue.deliver(Subscription(Mock(return_value=500))) == 0
    clock.return_value -= 86400
    sub, messages = capture()
    assert queue.deliver(sub) == 1
    assert messages[0]['id'] == key and messages[0]['delayed']


def test_late_incident_database(tmp_path, clock, sources):
    path = tmp_path / 'alerts.db'
    alert_sources.collect(AlertQueue(path, clock=clock))
    with closing(sqlite3.connect(sources / 'requests.db')) as db, db:
        db.execute('CREATE TABLE requests(id INTEGER PRIMARY KEY, start INTEGER, state TEXT)')
        db.executemany("INSERT INTO requests(start,state) VALUES(?, 'failed')",
                       [(clock() - 86400,), (clock() + 25,)])
    clock.return_value += 30
    sub, messages = capture()
    for _ in range(2):
        queue = AlertQueue(path, clock=clock)
        alert_sources.collect(queue)
        queue.deliver(sub)
    assert [(m['kind'], m['state']) for m in messages] == [('incident', 'failed')]


@pytest.mark.parametrize('reopen', [False, True])
@pytest.mark.parametrize('failure', ['stat', 'is_dir'])
def test_interrupted_drive_scan(queue, clock, monkeypatch, sources, reopen, failure):
    monkeypatch.setattr('os.path.ismount', lambda p: True)
    archive = []
    monkeypatch.setattr(alert_sources, '_archive', lambda: iter(archive))
    sub, messages = capture()

    def poll():
        q = AlertQueue(queue.path, clock=clock) if reopen else queue
        alert_sources.collect(q)
        return q.deliver(sub)

    entry = Mock()
    entry.name = 'old'
    getattr(entry, failure).side_effect = FileNotFoundError
    with monkeypatch.context() as patch:
        scan = MagicMock()
        scan.__iter__.return_value = [entry]
        patch.setattr('os.scandir', lambda p: scan)
        assert poll() == 0
        getattr(entry, failure).assert_called_once()
    old = Event('sentry', 'old', 'detected', clock() - 7200)
    new = Event('sentry', 'new', 'detected', clock() + 20)
    clock.return_value += 30
    monkeypatch.setattr(alert_sources, '_sentry', lambda: iter([old, new]))
    recovered = poll()
    archive.extend([old, new])
    assert poll() == 0
    assert poll() == 0
    assert recovered == 1 and not messages[0]['delayed']
    assert messages[0]['id'] == queue.record(new)


@pytest.fixture
def progress(sources, tmp_path, monkeypatch):
    monkeypatch.setattr(progress_status, 'BOOT', tmp_path / 'boot')
    progress_status.BOOT.write_text('synthetic')
    monkeypatch.setattr(progress_status, 'boottime', lambda: 500)
    stamp = '2026-12-28T10:00:00+00:00'

    def write(states, *, start=stamp, monitor='running', boot=500):
        rows = []
        for name, state in zip(progress_status.COMPONENTS, states):
            incident = None
            if state in ('action_needed', 'recovering', 'degraded', 'recovered', 'paused'):
                incident = [start, stamp if state == 'recovered' else None, 'no_progress']
            rows.append(dict(component=name, state=state, since=stamp, reason='watching',
                             incident=incident, last_progress_at=None))
        progress_status.PATH.write_text(json.dumps(dict(
            version=1, boot_id='synthetic', monitor=monitor, boottime_s=boot,
            written_at=stamp, components=rows)))
    return write


def test_service_alerts_per_incident(queue, progress, clock):
    owner, messages = capture()
    progress(['action_needed'] * 3)
    alert_sources.collect(queue)
    assert queue.deliver(owner) == 3
    assert len({m['id'] for m in messages}) == 3
    assert all(m['kind'] == 'service' and m['state'] == 'action_needed' for m in messages)
    queue = AlertQueue(queue.path, clock=clock)
    for state in ('action_needed', 'recovering', 'paused', 'degraded', 'action_needed', 'recovered'):
        progress([state] * 3)
        alert_sources.collect(queue)
        assert queue.deliver(owner) == 0
    progress(['ok', 'action_needed', 'idle'], start='2026-12-28T10:01:00+00:00')
    alert_sources.collect(queue)
    assert queue.deliver(owner) == 1
    assert len({m['id'] for m in messages}) == 4


@pytest.mark.parametrize('state', ['starting', 'paused', 'degraded', 'recovering', 'recovered',
                                   'ok', 'idle', 'missing', 'stopping'])
def test_service_suppresses_delayed_alert(queue, progress, state):
    owner, messages = capture()
    progress(['action_needed'] * 3)
    alert_sources.collect(queue)
    if state == 'missing':
        progress_status.PATH.unlink()
    elif state == 'stopping':
        progress(['action_needed'] * 3, monitor='stopping')
    else:
        progress([state] * 3)
    alert_sources.collect(queue)
    assert queue.deliver(owner) == 0
    assert not messages


def test_recovery_clears_only_that_components_retry(queue, progress, clock):
    owner, messages = capture()
    progress(['action_needed'] * 3)
    alert_sources.collect(queue)
    assert queue.deliver(Subscription(lambda key, body: 503)) == 0
    clock.return_value += 60
    progress(['recovered', 'action_needed', 'ok'])
    alert_sources.collect(queue)
    assert queue.deliver(owner) == 1
    assert messages[0]['delayed']


@pytest.mark.parametrize('failure', ['silent', 'corrupt', 'invalid_grace', 'missing_boot_id', 'read', 'write'])
def test_service_unavailable_keeps_pending(queue, progress, monkeypatch, failure):
    progress(['action_needed', 'idle', 'idle'])
    alert_sources.collect(queue)
    queue.record(Event('recording', 'other', 'gap'))
    if failure == 'silent':
        progress(['idle'] * 3, boot=1)
    elif failure == 'corrupt':
        progress_status.PATH.write_bytes(b'{')
    elif failure == 'invalid_grace':
        data = json.loads(progress_status.PATH.read_text())
        data['components'][0]['startup_grace'] = 'false'
        progress_status.PATH.write_text(json.dumps(data))
    elif failure == 'missing_boot_id':
        progress_status.BOOT.unlink()
    elif failure == 'read':
        monkeypatch.setattr(progress_status, 'read', Mock(side_effect=PermissionError))
    else:
        monkeypatch.setattr(queue, 'record_many', Mock(side_effect=sqlite3.OperationalError))
    assert alert_sources.collect(queue) == ['service']
    owner, messages = capture()
    assert queue.deliver(owner) == 2
    assert {m['kind'] for m in messages} == {'service', 'recording'}


@pytest.mark.parametrize('hold', ['paused', 'degraded', 'recovering'])
def test_open_incident_retains_retry(queue, progress, clock, hold):
    progress(['action_needed', 'idle', 'idle'])
    alert_sources.collect(queue)
    assert queue.deliver(Subscription(lambda key, body: 503)) == 0
    owner, messages = capture()
    started = clock()
    for seconds, state in [(10, hold), (10, 'action_needed'), (15, hold)]:
        clock.return_value += seconds
        progress([state, 'idle', 'idle'])
        queue = AlertQueue(queue.path, clock=clock)
        alert_sources.collect(queue)
        assert queue.deliver(owner) == 0
        with closing(sqlite3.connect(queue.path)) as db:
            assert db.execute('SELECT first_seen, attempts, due FROM alerts').fetchall() == [
                (started, 1, started + 30)]
    progress(['action_needed', 'idle', 'idle'])
    alert_sources.collect(queue)
    assert queue.deliver(owner) == 1
    assert messages[0]['delayed']
