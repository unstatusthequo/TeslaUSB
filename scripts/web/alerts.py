"""Foreground text alerts for an explicitly configured owner."""

import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time

from services.alert_sources import collect
from services.private_alerts import AlertQueue, Subscription, exclusive, webhook


SETTINGS = Path('/etc/teslausb/alerts.json')
STORAGE = Path('/var/lib/teslausb-alerts')


def _settings():
    try:
        info = SETTINGS.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077 or info.st_size > 4096):
        raise PermissionError('Unsafe settings file')
    settings = json.loads(SETTINGS.read_bytes())
    if not isinstance(settings, dict) or set(settings) - {'enabled', 'endpoint', 'quiet_utc'}:
        raise ValueError('Invalid settings')
    return settings if settings.get('enabled') is True else None


def main():
    try:
        settings = _settings()
        if not settings:
            return 0
        post = webhook(settings['endpoint'])

        def send(key, body):
            if _settings() != settings:
                return 403
            return post(key, body)

        owner = Subscription(send, quiet=settings.get('quiet_utc'))
        STORAGE.mkdir(mode=0o700, exist_ok=True)
        queue = AlertQueue(STORAGE / 'alerts.db')
        with exclusive(STORAGE / 'worker.lock'):
            while _settings() == settings:
                unavailable = collect(queue)
                if unavailable:
                    print('Unavailable alert sources', *unavailable, file=sys.stderr)
                if _settings() != settings:
                    return 0
                queue.deliver(owner)
                if not owner.active:
                    print('Alert access changed or denied. Check settings.', file=sys.stderr)
                    return 1
                time.sleep(30)
        return 0
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, RecursionError):
        print('Alerts stopped. Check private settings and local storage.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
