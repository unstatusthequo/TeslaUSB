import pytest

from services.media_trends import Trends


def test_alerts_are_separate_and_deduplicated_across_samples():
    monitor = Trends()
    signals = dict(space=True, power=True, read_only=True, repairs=True, crc=True, io=True, timeout=True)
    first = monitor.observe(0, None, signals)['alerts']
    assert {alert['code'] for alert in first} == signals.keys()
    assert len(first) == len({alert['id'] for alert in first}) == len(signals)
    assert all(alert['action'] and alert['evidence_current'] for alert in first)
    assert monitor.observe(60, None, signals)['alerts'] == first


@pytest.mark.parametrize('missing', [{}, {'crc': None}])
def test_missing_evidence_interrupts_recovery_and_a_recurrence_gets_a_new_id(missing):
    monitor = Trends()
    incident, = monitor.observe(0, None, {'crc': True})['alerts']
    pending = [dict(incident, evidence_current=False)]
    assert monitor.observe(60, None, {'crc': False})['alerts'] == pending
    assert monitor.observe(120, None, missing)['alerts'] == pending
    assert monitor.observe(180, None, {'crc': False})['alerts'][0]['id'] == incident['id']
    assert monitor.observe(240, None, {'crc': False})['alerts'] == []
    recurrent, = monitor.observe(300, None, {'crc': True})['alerts']
    assert recurrent['id'] != incident['id']


def test_replay_cannot_change_an_incident_or_count_twice_toward_recovery():
    monitor = Trends()
    first = monitor.observe(0, None, {'power': True})
    incident_id = first['alerts'][0]['id']
    first['alerts'][0]['id'] = 'tampered'
    assert monitor.observe(0, None, {})['alerts'][0]['id'] == incident_id
    clean = monitor.observe(60, None, {'power': False})
    assert monitor.observe(60, None, {'power': False}) == clean
    assert monitor.observe(120, None, {'power': True})['alerts'][0]['id'] == incident_id


def test_latency_needs_two_slow_intervals_and_two_clean_intervals_to_recover():
    monitor = Trends()
    assert monitor.observe(0, (0, 0), {}) == dict(write_latency_ms=None, alerts=[])
    assert monitor.observe(60, (10, 999), {}) == dict(write_latency_ms=99.9, alerts=[])
    slow = monitor.observe(210, (20, 1999), {})
    assert slow == dict(write_latency_ms=100, alerts=[])
    assert monitor.observe(210, (20, 1999), {}) == slow
    alert, = monitor.observe(270, (30, 2999), {})['alerts']
    assert alert['code'] == 'latency'
    assert monitor.observe(330, (40, 3998), {})['write_latency_ms'] == 99.9
    assert monitor.observe(390, (50, 4998), {})['alerts'] == [alert]
    assert monitor.observe(450, (60, 5098), {})['alerts']
    assert monitor.observe(510, (70, 5198), {})['alerts'] == []


@pytest.mark.parametrize(('gap', 'counters'), [
    (60, None), (60, (29, 2000)), (60, (20, 1000)), (60, (10, 2000)),
    (60, (30, 500)), (151, (30, 2000)),
])
def test_invalid_interval_breaks_the_slow_streak(gap, counters):
    monitor = Trends()
    monitor.observe(0, (10, 0), {})
    monitor.observe(60, (20, 1000), {})
    assert monitor.observe(60 + gap, counters, {}) == dict(write_latency_ms=None, alerts=[])
    next_sample = monitor.observe(120 + gap, (40, 5000), {})
    assert next_sample['alerts'] == []
    if counters is None:
        assert next_sample['write_latency_ms'] is None
    else:
        assert next_sample['write_latency_ms'] >= 100


def test_idle_intervals_cannot_recover_an_open_latency_alert():
    monitor = Trends()
    monitor.observe(0, (0, 0), {})
    monitor.observe(60, (10, 1000), {})
    alert, = monitor.observe(120, (20, 2000), {})['alerts']
    for now in (180, 240):
        idle = monitor.observe(now, (20, 2000), {})
        assert idle['write_latency_ms'] is None
        assert idle['alerts'] == [dict(alert, evidence_current=False)]
