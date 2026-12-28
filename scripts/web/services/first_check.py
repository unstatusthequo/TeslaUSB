"""First recording evidence. Each stage describes only its own observation."""

import json
import os
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import config
from helpers import session
from services import (archive_watchdog, backup_health, camera_layout, clip_status,
                      cloud_verification, incident_window, recording_status)

RECORD = Path('/var/lib/teslausb/playback.json')


def _clock_matches(clip, zone, now):
    try:
        local = datetime.strptime(Path(clip.path).name[:19], '%Y-%m-%d_%H-%M-%S')
        tolerance = recording_status.COMPARISON_SECONDS
        return any(abs(t.timestamp() - clip.modified) <= tolerance
                   and t.timestamp() <= now + recording_status.CLOCK_TOLERANCE
                   and now - t.timestamp() <= tolerance
                   for t in incident_window.filename_instants(local, ZoneInfo(zone)))
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return False


def build(*, now, connected, sample, expected, zone, container, playback, archive, cloud, proof):
    stages = []

    def add(name, state, at, detail, next_step=''):
        if at is not None and at > now:
            at = None
        age = int(now - at) if at is not None else None
        observed = datetime.fromtimestamp(at, timezone.utc).isoformat(timespec='seconds') if at is not None else None
        stages.append(dict(name=name, state=state, observed_at=observed, age_seconds=age,
                           detail=detail, next_step=next_step))

    if connected is None:
        add('drive_connected', 'unknown', None, 'USB state unavailable.', 'Check the data cable and refresh.')
    elif connected:
        add('drive_connected', 'ok', now, 'A USB host accepted the drive. Check Dashcam in the car.')
    else:
        add('drive_connected', 'missing', now, 'No active USB connection.', 'Connect the USB data port to the awake car.')

    sample = sample or {}
    clip = sample.get('clip')
    angles = sample.get('angles', [])
    checked = archive_watchdog._parse_iso(sample.get('observed_at'))
    retry = 'When parked, wait for another minute of recording and refresh.'
    if sample.get('state') not in ('active', 'waiting', 'stale') or checked is None:
        add('recent_clip', 'unknown', checked, 'Recording view unavailable.', retry)
    elif checked > now or any(item and not _clock_matches(item, zone, now)
                              for item in (sample.get('newest'), clip)):
        add('recent_clip', 'unknown', checked, 'Clip time cannot be reconciled.',
            'Check the Pi clock and Advanced settings → Camera filename time zone.')
    elif (sample['state'] == 'stale' or now - checked > recording_status.STALE_SECONDS
          or (clip and now - clip.modified > recording_status.STALE_SECONDS)):
        add('recent_clip', 'stale', clip.modified if clip else checked, 'No fresh recording observed.', retry)
    elif not expected or set(expected) != {row['camera'] for row in angles}:
        add('recent_clip', 'unknown', checked, 'Expected cameras need confirmation.', 'Confirm your cameras in Recording Status.')
    elif not clip:
        add('recent_clip', 'missing', checked, 'No closed clip yet.', retry)
    else:
        name = Path(clip.path).name
        missing = [row['camera'] for row in angles if row['state'] != 'current'
                   or row['last_closed_clip'] != name[:19]]
        if missing:
            add('recent_clip', 'missing', checked, 'Waiting for matching clips from ' + ', '.join(missing) + '.', retry)
        elif container != 'recognized':
            add('recent_clip', 'unknown' if container in (None, 'writing', 'possibly_encrypted') else 'failed',
                checked, f'Clip check: {container or "unavailable"}.', 'Check the original clip in the car while parked.')
        else:
            add('recent_clip', 'ok', clip.modified, name)

    if playback is None or (playback and playback['confirmed_at'] > now):
        add('playback_confirmed', 'unknown', None, 'Cannot read a valid confirmation.', 'Check the Pi clock and saved state.')
    elif playback:
        add('playback_confirmed', 'ok', playback['confirmed_at'], 'You played ' + playback['clip'] + '.')
    else:
        add('playback_confirmed', 'missing', now, 'No owner confirmation.', 'Play the named recent clip while parked, then confirm below.')

    archive = archive or {}
    checked = archive_watchdog._parse_iso(archive.get('checked_at'))
    copied = archive_watchdog._parse_iso(archive.get('last_successful_copy_at'))
    inspect = 'Check the archive queue in System Health.'
    if (not checked or checked > now or (copied and copied > now)
            or (archive.get('last_successful_copy_at') and not copied)):
        add('local_copy', 'unknown', None, 'Archive status unavailable.', inspect)
    elif now - checked > recording_status.COMPARISON_SECONDS:
        add('local_copy', 'stale', checked, 'Archive status has stopped updating.', inspect)
    elif archive['dead_letter_count'] or (archive['pending_count'] and (
            not archive['worker_running'] or archive['paused'] or archive['severity'] != 'ok')):
        add('local_copy', 'failed', checked, 'Archive copies are delayed or failed.', inspect)
    elif copied:
        add('local_copy', 'ok', copied, 'Latest completed local copy. Check the archive for your specific clip.')
    else:
        add('local_copy', 'missing', checked, 'No completed local copy yet.', inspect)

    if cloud is False:
        add('backup_verified', 'unconfigured', now, 'Optional cloud backup is off.', 'Set up Cloud if you want a separate backup.')
    elif cloud is None or not proof or proof[1] > now:
        add('backup_verified', 'unknown', None, 'No verification available.', 'Check the destination and run verification in Cloud.')
    else:
        level, stamp = proof
        add('backup_verified', 'ok', stamp, f'One cloud item verified by {level}. Check Cloud for your specific clip.')
    return stages


def _playback():
    try:
        with RECORD.open('rb') as stream:
            data = json.loads(stream.read(1024))
        if (isinstance(data, dict) and isinstance(data.get('clip'), str)
                and data['clip'] and type(data.get('confirmed_at')) is int and data['confirmed_at'] > 0):
            return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        pass
    return None


def confirm(name):
    # The root web service creates a private file alongside session.json.
    with tempfile.NamedTemporaryFile('w', dir=RECORD.parent, delete=False) as stream:
        path = Path(stream.name)
        try:
            json.dump(dict(clip=name, confirmed_at=int(time.time())), stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(path, RECORD)
        finally:
            path.unlink(missing_ok=True)


def snapshot():
    try:
        bound = session.UDC.read_text().strip()
        connected = bool(bound and (recording_status.UDC / bound / 'state').read_text().strip() == 'configured')
    except OSError:
        connected = None

    sample = recording_status.monitor.snapshot(include_clip=True)
    clip = (sample or {}).get('clip')
    container = None
    if clip:
        path = Path(clip.path)
        container = clip_status.clip_state(path.parent, path.name)
    layout = camera_layout.current()
    incident = config.config.get('incident') or {}
    settings = cloud_verification.cloud_settings()
    cloud = config.CLOUD_ARCHIVE_ENABLED and bool(settings.provider) if settings.valid else None
    proof = None
    if cloud:
        try:
            proof = backup_health.latest_verified()
        except (OSError, ValueError, sqlite3.Error):
            pass
    return build(now=time.time(), connected=connected, sample=sample,
                 expected=layout.angles if layout.confirmed else None,
                 zone=incident.get('timezone', 'UTC') if isinstance(incident, dict) else None,
                 container=container, playback=_playback(), archive=archive_watchdog.get_health(),
                 cloud=cloud, proof=proof)
