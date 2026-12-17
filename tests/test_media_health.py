import json
import os
import subprocess
from types import SimpleNamespace

import pytest

import config
from services import media_health as media, recording_status


def test_cached_recording_context_never_opens_clips(monkeypatch):
    monitor = recording_status.RecordingMonitor()
    monkeypatch.setattr(recording_status.time, 'monotonic', lambda: 300)
    assert monitor.cached_health() is None
    monitor.observed = 280
    monitor.state = 'active'
    monitor.rows = [dict(state='gap', gap_at='private')]
    assert monitor.cached_health() == dict(state='active', age_seconds=20, gaps=1)
    monitor.state = 'inaccessible'
    assert monitor.cached_health() is None
    monitor.state = 'active'
    monitor.observed = 1
    assert monitor.cached_health() is None
    with monitor.lock:
        assert monitor.cached_health() is None


def event(stamp, message, invocation=None):
    return dict(__MONOTONIC_TIMESTAMP=str(stamp * 1000000), MESSAGE=message,
                _SYSTEMD_INVOCATION_ID=invocation, __CURSOR=f'{stamp} {message}')


@pytest.fixture
def device(tmp_path, monkeypatch):
    disk = tmp_path / 'mmc1' / 'mmc1:aaaa' / 'block' / 'mmcblk0'
    (disk / 'mmcblk0p2').mkdir(parents=True)
    (disk / 'device').mkdir()
    (disk / 'device' / 'cid').write_text('private')
    (disk / 'diskseq').write_text('5')
    (disk / 'stat').write_text('0 0 0 0 100 1 200 500 0 0 0')
    (tmp_path / '179:2').symlink_to(disk / 'mmcblk0p2')
    monkeypatch.setattr(media, 'SYS_DEV', tmp_path)
    info = SimpleNamespace(f_flag=0, f_bavail=10**7, f_frsize=4096)
    monkeypatch.setattr(media, '_filesystem', lambda path: ('179:2', info))
    kernel = [event(1, 'boot')]
    repairs = []

    def journal(cmd, **kwargs):
        assert '-b' in cmd and '-n' in cmd and kwargs['timeout'] <= 2
        records = kernel if '-k' in cmd else repairs
        return SimpleNamespace(stdout=b'\n'.join(json.dumps(row).encode() for row in records))

    monkeypatch.setattr(media.subprocess, 'run', journal)
    monkeypatch.setattr(media.recording_status.monitor, 'cached_health',
                        lambda: dict(state='active', age_seconds=2, gaps=1))
    monkeypatch.setattr(config, 'MUSIC_ENABLED', False)
    return SimpleNamespace(monitor=media.Monitor(), disk=disk, info=info,
                           kernel=kernel, repairs=repairs)


def codes(sample):
    return {item['code'] for item in sample['alerts']}


def test_group_bursts_replay_and_replacement(device):
    device.kernel.extend([
        event(91, 'mmc1: Timeout waiting for hardware interrupt.'),
        event(92, 'mmcblk0: error -110 transferring data'),
        event(93, 'mmc1: error -84 whilst initialising SD card'),
        event(94, 'mmcblk0: CRC error'),
        event(95, 'Buffer I/O error on dev mmcblk0p2, logical block 42'),
        event(96, 'Under-voltage detected!'),
    ])
    first = device.monitor.sample(100)
    assert len(first['devices']) == 1
    assert first['recording']['gaps'] == 1
    assert codes(first) == {'crc', 'timeout', 'io', 'power'}
    assert all(value not in json.dumps(first) for value in ('private', 'mmcblk0', 'mmc1:', 'logical block'))
    replay = device.monitor.sample(160)
    assert [a['id'] for a in first['alerts']] == [a['id'] for a in replay['alerts']]
    (device.disk / 'diskseq').write_text('6')
    (device.disk / 'stat').write_text('0 0 0 0 150 1 200 5500 0 0 0')
    replaced = device.monitor.sample(220)
    assert codes(replaced) == {'power'}
    assert replaced['devices'][0]['write_latency_ms'] is None
    device.kernel.append(event(250, 'blk_update_request: I/O error, dev mmcblk0, sector 1'))
    again = device.monitor.sample(280)
    assert codes(again) == {'io', 'power'}
    assert codes(device.monitor.sample(600)) == {'io', 'power'}
    assert not codes(device.monitor.sample(660))


def test_read_only_space_and_reported_repairs_are_independent(device):
    device.info.f_flag = os.ST_RDONLY
    device.info.f_bavail = 0
    message = '/dev/mmcblk0p2: ***** FILE SYSTEM WAS MODIFIED *****'
    device.repairs.extend([event(10, message, 'one'), event(11, message, 'one'),
                           event(12, '/dev/mmcblk0p2: dirty', 'two')])
    sample = device.monitor.sample(60)
    assert codes(sample) == {'read_only', 'space'}
    assert sample['devices'][0]['repairs'] == 1
    device.repairs.append(event(70, message, 'two'))
    assert codes(device.monitor.sample(120)) == {'read_only', 'space', 'repairs'}


def test_denied_journal_and_missing_counters_do_not_clear_alerts(device, monkeypatch):
    device.kernel.append(event(50, 'I/O error, dev mmcblk0'))
    before = device.monitor.sample(60)
    assert codes(before) == {'io'}

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('private', 1)

    monkeypatch.setattr(subprocess, 'run', timeout)
    (device.disk / 'stat').write_text('missing')
    for now in (120, 180):
        sample = device.monitor.sample(now)
        assert sample['devices'][0]['io'] is None
        assert sample['devices'][0]['write_latency_ms'] is None
        assert sample['alerts'][0]['id'] == before['alerts'][0]['id']
        assert not sample['alerts'][0]['evidence_current']


def test_unrelated_disk_ambiguous_and_duplicate_messages(device):
    crc = event(50, 'mmc1: CRC error')
    device.kernel.extend([crc, crc, event(51, 'mmc10: CRC error'),
                          event(52, 'I/O error, dev mmcblk01'),
                          event(53, 'I/O error, dev loop0'), event(54, 'mmcblk0: No space left on device')])
    sample = device.monitor.sample(60)
    assert sample['devices'][0]['crc'] == 1
    assert not codes(sample)


def test_truncated_tail_preserves_positive_evidence_and_never_clears_an_alert(device):
    device.kernel[:] = [event(i, 'other') for i in range(1, 130)]
    device.kernel.extend([event(130, 'mmc1: CRC error'), event(131, 'mmc1: CRC error')])
    assert codes(device.monitor.sample(140)) == {'crc'}
    device.kernel[:] = [event(i, 'other') for i in range(100, 230)]
    device.kernel.append(event(230, 'mmc1: CRC error'))
    for now in (240, 300):
        sample = device.monitor.sample(now)
        assert codes(sample) == {'crc'}
        assert sample['devices'][0]['io'] is None
    assert codes(device.monitor.sample(540)) == {'crc'}
    assert codes(device.monitor.sample(600)) == set()


def test_read_only_remount_is_visible_after_writable_mount_returns(device):
    device.kernel.append(event(50, 'EXT4-fs (mmcblk0p2): Remounting filesystem read-only'))
    sample = device.monitor.sample(60)
    assert codes(sample) == {'read_only'}
    assert not sample['mounts']['os']['read_only']


def test_missing_identity_does_not_close_or_repeat_an_incident(device):
    device.kernel.append(event(50, 'I/O error, dev mmcblk0'))
    incident, = device.monitor.sample(60)['alerts']
    (device.disk / 'diskseq').unlink()
    (device.disk / 'device' / 'cid').unlink()
    for now in (120, 180):
        sample = device.monitor.sample(now)
        assert sample['devices'][0]['identified'] is False
        assert sample['alerts'] == [dict(incident, evidence_current=False)]
    (device.disk / 'diskseq').write_text('5')
    assert device.monitor.sample(240)['alerts'] == [incident]


def test_different_image_disk_and_unknown_mount(device, monkeypatch):
    root = media.SYS_DEV
    disk = root / 'nvme0' / 'nvme0n1'
    disk.mkdir(parents=True)
    (root / '259:0').symlink_to(disk)
    (disk / 'diskseq').write_text('7')

    def filesystem(path):
        if path == config.IMG_LIGHTSHOW_PATH:
            raise OSError('private')
        return ('179:2' if path == '/' else '259:0', device.info)

    monkeypatch.setattr(media, '_filesystem', filesystem)
    device.kernel.extend([event(50, 'I/O error, dev nvme0n1'),
                          event(51, 'I/O error, dev nvme0n10')])
    sample = device.monitor.sample(60)
    assert sample['mounts']['lightshow'] is None
    alert, = sample['alerts']
    assert alert['roles'] == ['camera']
    assert sample['devices'][1]['io'] == 1


def test_snapshot_is_a_detached_cache_and_expires(device, monkeypatch):
    monkeypatch.setattr(media, '_latest', (60, device.monitor.sample(60)))
    monkeypatch.setattr(media.time, 'monotonic', lambda: 62)
    media.snapshot()['devices'].clear()
    assert media.snapshot()['age_seconds'] == 2
    assert len(media.snapshot()['devices']) == 1
    monkeypatch.setattr(media.time, 'monotonic', lambda: 211)
    assert media.snapshot() is None


@pytest.mark.skipif(not hasattr(os, 'O_PATH'), reason='requires Linux O_PATH')
def test_linux_filesystem_observation_on_disposable_file_only(tmp_path):
    image = tmp_path / 'test.img'
    image.write_bytes(b'unchanged')
    before = image.stat()
    number, fs = media._filesystem(image)
    assert number == f'{os.major(before.st_dev)}:{os.minor(before.st_dev)}'
    assert fs.f_frsize > 0
    assert image.stat().st_mtime_ns == before.st_mtime_ns
    assert image.read_bytes() == b'unchanged'


def test_worker_retries_after_interrupted_collection_and_starts_once(device, monkeypatch):
    called = []
    monkeypatch.setattr(media, '_latest', None)

    def start():
        called.append('start')
        worker.ident = 7

    worker = SimpleNamespace(ident=None, start=start)
    monkeypatch.setattr(media, '_worker', worker)
    media.start()
    media.start()
    assert called == ['start']

    times = iter([60, 120, 121])
    monkeypatch.setattr(media.time, 'monotonic', lambda: next(times))
    original = media._mounts

    def fail_once():
        monkeypatch.setattr(media, '_mounts', original)
        raise InterruptedError()

    def wait(seconds):
        assert seconds == 60
        if media.snapshot() is not None:
            raise StopIteration('sampled')
        called.append('missing')

    monkeypatch.setattr(media, '_mounts', fail_once)
    monkeypatch.setattr(media.time, 'sleep', wait)
    with pytest.raises(StopIteration, match='sampled'):
        media._run()
    assert called == ['start', 'missing']


def test_replacement_when_image_is_unavailable_drops_the_old_card(device, monkeypatch):
    device.kernel.append(event(50, 'I/O error, dev mmcblk0'))
    assert codes(device.monitor.sample(60)) == {'io'}

    def root_only(path):
        if path != '/':
            raise OSError()
        return '179:2', device.info

    monkeypatch.setattr(media, '_filesystem', root_only)
    (device.disk / 'diskseq').write_text('10')
    assert not codes(device.monitor.sample(120))


def test_latency_uses_the_whole_disk_and_does_not_read_images(device):
    device.monitor.sample(60)
    for index in (1, 2):
        (device.disk / 'stat').write_text(f'0 0 0 0 {100 + 10*index} 1 200 {500 + 1000*index} 0 0 0')
        sample = device.monitor.sample(60 + index * 60)
        assert sample['devices'][0]['write_latency_ms'] == 100
    assert codes(sample) == {'latency'}


def test_missing_journal_cannot_resolve_a_remount_or_duplicate_it_on_replay(device):
    event_row = event(50, 'EXT4-fs (mmcblk0p2): Remounting filesystem read-only')
    device.kernel.append(event_row)
    alert, = device.monitor.sample(60)['alerts']
    device.kernel.clear()
    for now in (120, 180):
        assert device.monitor.sample(now)['alerts'] == [dict(alert, evidence_current=False)]
    device.kernel.append(event_row)
    assert device.monitor.sample(240)['alerts'] == [alert]
    assert codes(device.monitor.sample(360)) == {'read_only'}
    assert not codes(device.monitor.sample(420))


def test_temporary_loss_of_disk_sequence_does_not_replace_the_card(device):
    device.kernel.append(event(50, 'I/O error, dev mmcblk0'))
    alert, = device.monitor.sample(60)['alerts']
    (device.disk / 'diskseq').write_text('')
    assert device.monitor.sample(120)['alerts'][0]['id'] == alert['id']
    (device.disk / 'diskseq').write_text('5')
    assert device.monitor.sample(180)['alerts'] == [alert]


def test_opt_in_unconfirmed_card_stays_unknown(device, monkeypatch):
    monkeypatch.setitem(config.config['web'], 'swissbit_s56u_cid_sha256', 'a' * 64)
    sample = device.monitor.sample(60)
    assert sample['devices'][0]['manufacturer_health'] is None


@pytest.fixture
def helper(tmp_path, monkeypatch):
    script = tmp_path / 'synthetic.py'
    monkeypatch.setattr(media, '_REPORT_HELPER', script)
    calls = tmp_path / 'calls'
    script.write_text(f"""
import json
import sys
import time
from pathlib import Path

assert len(sys.argv) == 1
path, generation, pin = json.load(sys.stdin)
with Path({str(calls)!r}).open('a') as log:
    log.write('x')
print('private', file=sys.stderr)
response = (Path(path) / 'response').read_bytes()
if response == b'timeout':
    time.sleep(30)
    response = bytes([99, 1])
if response == b'replace':
    (Path(path) / 'diskseq').write_text('9')
    response = bytes([50])
sys.stdout.buffer.write(response)
""")
    return calls


@pytest.mark.parametrize('pin', [None, True, 'invalid', '0' * 63])
def test_disabled_or_malformed_opt_in_never_launches_helper(device, helper, monkeypatch, pin):
    monkeypatch.setitem(config.config['web'], 'swissbit_s56u_cid_sha256', pin)
    monkeypatch.setitem(config.config['web'], 'nvme_health', 'true')
    assert 'manufacturer_health' not in device.monitor.sample(60)['devices'][0]
    assert not helper.exists()


def test_report_is_cached_per_disk_generation_and_separate_from_latency(device, helper, monkeypatch, capfd):
    pin = 'a' * 64
    monkeypatch.setitem(config.config['web'], 'swissbit_s56u_cid_sha256', pin)
    response = device.disk / 'response'
    response.write_bytes(bytes([62]))
    first = device.monitor.sample(60)
    assert first['devices'][0]['manufacturer_health'] == dict(
        source='swissbit_s56u', remaining_percent=62, age_seconds=0)
    assert 'mmcblk' not in json.dumps(first) and pin not in json.dumps(first)
    (device.disk / 'stat').write_text('0 0 0 0 110 1 200 1500 0 0 0')
    cached = device.monitor.sample(120)['devices'][0]
    assert cached['write_latency_ms'] == 100
    assert cached['manufacturer_health']['age_seconds'] == 60
    assert helper.read_text() == 'x'
    (device.disk / 'diskseq').write_text('6')
    response.write_bytes(bytes([0]))
    assert device.monitor.sample(180)['devices'][0]['manufacturer_health']['remaining_percent'] == 0
    response.write_bytes(b'private')
    failed = device.monitor.sample(3780)
    assert failed['devices'][0]['manufacturer_health'] is None
    assert 'private' not in json.dumps(failed)
    response.write_bytes(b'replace')
    assert device.monitor.sample(7380)['devices'][0]['manufacturer_health'] is None
    assert helper.read_text() == 'xxxx'
    assert capfd.readouterr() == ('', '')


def test_nvme_timeout_preserves_alert_and_recovers_when_due(device, helper, monkeypatch):
    monkeypatch.setitem(config.config['web'], 'nvme_health', True)
    disk = media.SYS_DEV / 'nvme0n1'
    disk.mkdir()
    (disk / 'diskseq').write_text('8')
    (media.SYS_DEV / '259:0').symlink_to(disk)
    monkeypatch.setattr(media, '_filesystem', lambda path: ('259:0', device.info))
    device.info.f_bavail = 0
    (disk / 'response').write_bytes(b'timeout')
    for now in (60, 120):
        sample = device.monitor.sample(now)
        assert codes(sample) == {'space'}
        assert sample['devices'][0]['manufacturer_health'] is None
    assert helper.read_text() == 'x'
    (disk / 'response').write_bytes(bytes([121, 4]))
    report = device.monitor.sample(3660)['devices'][0]['manufacturer_health']
    assert report == dict(source='nvme_smart', percentage_used=121, critical_warning=4, age_seconds=0)
    (disk / 'diskseq').unlink()
    assert device.monitor.sample(3720)['devices'][0]['manufacturer_health'] is None
    assert helper.read_text() == 'xx'
