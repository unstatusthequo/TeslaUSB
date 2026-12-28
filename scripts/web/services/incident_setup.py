"""Read-only checks for parked incident setup."""

import sqlite3
import subprocess
from zoneinfo import available_timezones

import config
from services import camera_layout, incident_vault as vault, incident_window as window

MISSING = 'missing'


def _clock_synced():
    try:
        result = subprocess.run(['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'],
                                capture_output=True, timeout=3, check=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip() == b'yes'


def readiness():
    checks = []

    def check(name, ready, detail, action):
        checks.append(dict(name=name, ready=ready, detail=detail, action='' if ready else action))

    try:
        vault._check_root()
    except OSError:
        check('vault', False, 'unsafe or inaccessible', 'Check sudo access and vault permissions.')
        check('signing_key', False, 'unchecked', 'Resolve the vault check first.')
        check('space', False, 'unchecked', 'Resolve the vault check first.')
    else:
        check('vault', True, 'vault location passed safety checks', '')
        try:
            vault.public_key()
        except FileNotFoundError:
            check('signing_key', False, MISSING, 'Initialize once on a trusted console.')
        except (OSError, ValueError):
            check('signing_key', False, 'unsafe or invalid', 'Check the original key. Do not replace it.')
        else:
            check('signing_key', True, 'key present', '')
        try:
            available = vault._space()['available_bytes']
        except (OSError, ValueError, TypeError):
            check('space', False, 'unknown', 'Check vault contents and recording reserve.')
        else:
            check('space', available >= window.REQUEST_MIN_FREE,
                  f'{available} bytes available after reserves (clip sizes vary)',
                  'Free space without reducing the recording reserve.')

    synced = _clock_synced()
    check('clock', synced, 'synchronized' if synced else 'sync unconfirmed',
          'Check network time (NTP) and the Pi clock.')
    settings = config.config.get('incident')
    zone = settings.get('timezone') if isinstance(settings, dict) else None
    valid = isinstance(zone, str) and zone in available_timezones()
    check('timezone', valid, zone if valid else 'missing or invalid',
          'Confirm Camera filename time zone in Settings > Advanced settings.')
    layout = camera_layout.current()
    check('camera_layout', layout.confirmed,
          ', '.join(layout.angles) if layout.confirmed else 'unconfirmed or invalid',
          'Confirm your cameras in Settings > Recording Status.')
    try:
        saved = window.has_web_token()
    except (OSError, sqlite3.Error, ValueError):
        check('web_token', False, 'unavailable', 'Check the incident request database.')
    else:
        check('web_token', saved, 'configured' if saved else MISSING,
              'Create a token after initializing the key.')
    return checks
