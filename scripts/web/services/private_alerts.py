"""Opt-in owner alerts. Run collection and delivery outside the web and archive workers."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import time
from urllib.parse import urlsplit

from services import network_policy
from services.recorded_position import shareable_position, validated_zones


_STATES = {
    'sentry': ('detected',),
    'incident': ('received', 'collecting', 'protected', 'partial', 'failed'),
    'recording': ('gap',),
    'archive': ('failed',),
    'cloud': ('failed',),
    'service': ('action_needed',),
}


@dataclass(frozen=True)
class Event:
    kind: str
    source: str
    state: str
    observed_at: int | None = None

    def __post_init__(self):
        if not self.source or self.state not in _STATES.get(self.kind, ()):
            raise ValueError('Invalid alert event')

    def current_at(self, started):
        return self.kind in ('recording', 'service') or (self.kind == 'incident' and (
            self.state in ('received', 'collecting') or
            self.observed_at is not None and self.observed_at >= started))


def webhook(url):
    """Build a sender for a private HTTPS receiver that deduplicates by key."""
    if not isinstance(url, str) or not url.isascii() or any(c.isspace() for c in url):
        raise ValueError('Invalid HTTPS endpoint')
    target = urlsplit(url)
    if (target.scheme != 'https' or not target.hostname or target.username is not None
            or target.query or target.fragment):
        raise ValueError('Expected a private HTTPS endpoint without credentials or query')

    port = target.port

    def send(key, body):
        with closing(http.client.HTTPSConnection(target.hostname, port, timeout=5)) as conn:
            conn.request('POST', target.path or '/', body, {
                'Content-Type': 'application/json', 'Idempotency-Key': key,
            })
            return conn.getresponse().status

    return send


class Subscription:
    """A trusted owner keeps the sender and grants in memory for one recipient."""

    def __init__(self, send, *, quiet=None, clock=time.monotonic):
        if quiet is not None:
            start, end = quiet
            if start == end or any(type(h) is not int or not 0 <= h < 24 for h in quiet):
                raise ValueError('Expected distinct start and end hours in UTC')
            quiet = (start, end)
        self.send = send
        self.quiet = quiet
        self._clock = clock
        self._grants = {}
        self.active = True

    def muted(self, now):
        if self.quiet is None:
            return False
        start, end = self.quiet
        hour = datetime.fromtimestamp(now, timezone.utc).hour
        return (hour - start) % 24 < (end - start) % 24

    def share(self, key, *, position, private_zones, ttl_seconds, location=False,
              thumbnail=None, footage=None):
        """Issue an event-scoped token separately from the links in the alert."""
        self.expire()
        self._grants.pop(key, None)
        if not self.active or type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400:
            raise ValueError('Invalid grant')
        if position is None:
            return None
        lat, lon = position
        if not shareable_position(lat, lon, validated_zones(private_zones)):
            return None
        resources = {}
        if location is True:
            resources['location'] = (lat, lon)
        if any(data is not None and not isinstance(data, bytes) for data in (thumbnail, footage)):
            raise ValueError('Supply only approved media bytes')
        if thumbnail is not None:
            resources['thumbnail'] = thumbnail
        if footage is not None:
            resources['footage'] = footage
        retained = sum(len(value) for _, _, items in self._grants.values()
                       for value in items.values() if isinstance(value, bytes))
        added = sum(len(value) for value in resources.values() if isinstance(value, bytes))
        if not resources or len(self._grants) >= 64 or retained + added > 8 * 1024**2:
            return None
        token = secrets.token_hex(32)
        digest = hashlib.sha256(token.encode()).digest()
        self._grants[key] = (self._clock() + ttl_seconds, digest, resources)
        return token

    def revoke(self, key=None):
        if key is None:
            self.active = False
            self._grants.clear()
        else:
            self._grants.pop(key, None)

    def expire(self):
        now = self._clock()
        self._grants = {key: grant for key, grant in self._grants.items() if now < grant[0]}

    def _grant(self, key):
        self.expire()
        return self._grants.get(key)

    def links(self, key):
        grant = self._grant(key)
        return {name: f'/alerts/{key}/{name}' for name in grant[2]} if grant else {}

    def resolve(self, link, token):
        """Resolve a relative link inside the trusted owner. Never serve a file path."""
        parts = link.split('/')
        if len(parts) != 4 or parts[:2] != ['', 'alerts']:
            return None
        grant = self._grant(parts[2])
        if not grant or not isinstance(token, str) or len(token) != 64 or not token.isascii():
            return None
        if secrets.compare_digest(grant[1], hashlib.sha256(token.encode()).digest()):
            return grant[2].get(parts[3])
        return None


@contextmanager
def exclusive(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class AlertQueue:
    def __init__(self, path, *, clock=time.time):
        self.path = Path(path).absolute()
        parent = self.path.parent.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid()
                or parent.st_mode & 0o077 or self.path.is_symlink()):
            raise PermissionError('Use a private local directory for alerts')
        self.clock = clock
        with closing(self._connect()) as db, db:
            if db.execute("""
                SELECT 1 FROM sqlite_master
                WHERE type='table' AND name NOT IN ('alerts', 'identity', 'baselines', 'sentry_history', 'installation', 'drive_scan')
            """).fetchone():
                raise ValueError('Use a dedicated alert database')
            db.executescript("""
                CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY, salt BLOB);
                INSERT OR IGNORE INTO identity VALUES (1, randomblob(32));
                CREATE TABLE IF NOT EXISTS baselines (source TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS drive_scan (id INTEGER PRIMARY KEY, started INTEGER);
                CREATE TABLE IF NOT EXISTS sentry_history (
                    source TEXT, id TEXT, PRIMARY KEY(source, id)
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS alerts (
                    id TEXT PRIMARY KEY, kind TEXT, state TEXT, first_seen INTEGER,
                    due INTEGER, attempts INTEGER DEFAULT 0, delayed INTEGER DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS pending ON alerts(due) WHERE due IS NOT NULL;
            """)
            db.execute('CREATE TABLE IF NOT EXISTS installation AS SELECT ? AS started', (int(clock()),))
            self.started = db.execute('SELECT started FROM installation').fetchone()[0]
            self._salt = db.execute('SELECT salt FROM identity WHERE id=1').fetchone()[0]

    def _connect(self):
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            self.path.touch(mode=0o600, exist_ok=False)
        else:
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise PermissionError('Unsafe alert database')
        db = sqlite3.connect(self.path, timeout=1)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA max_page_count=4096')
        return db

    def record(self, event):
        return self.record_many([event])[0]

    def baselines(self):
        with closing(self._connect()) as db:
            return {row[0] for row in db.execute('SELECT source FROM baselines')}

    def finish_baseline(self, source):
        with closing(self._connect()) as db, db:
            db.execute('INSERT OR IGNORE INTO baselines VALUES (?)', (source,))

    def start_drive_scan(self, ready):
        """Return the original cutoff only when retrying an interrupted initial scan."""
        with closing(self._connect()) as db, db:
            row = db.execute('SELECT started FROM drive_scan').fetchone()
            if row:
                return row[0]
            if 'archive' not in ready:
                db.execute('INSERT OR IGNORE INTO drive_scan VALUES (1,?)', (int(self.clock()),))

    def _record_sentry_history(self, db, source, ready, event, key, cutoff):
        stamp = event.observed_at
        if source in ready or (cutoff is not None and stamp is not None and cutoff < stamp <= self.clock()):
            return db.execute("SELECT 1 FROM sentry_history WHERE source IN (?, 'both') AND id=?",
                              (source, key)).fetchone() is not None
        # Only a genuinely late scan needs the FAT local-time margin.
        late = cutoff is None and not ready.isdisjoint(('sentry', 'archive'))
        scope = source if late and (stamp is None or stamp >= self.started - 14 * 3600) else 'both'
        db.execute('INSERT OR IGNORE INTO sentry_history VALUES (?,?)', (scope, key))
        return True

    def event_id(self, event):
        identity = f'{event.kind}:{event.source}'.encode()
        return hmac.new(self._salt, identity, hashlib.sha256).hexdigest()[:32]

    def record_many(self, events, *, source=None, ready=frozenset(), cutoff=None):
        baseline = source is not None and source not in ready
        now = int(self.clock())
        keys = []
        with closing(self._connect()) as db, db:
            for event in events:
                key = self.event_id(event)
                keys.append(key)
                due = first = now
                if event.kind == 'sentry':
                    if source and self._record_sentry_history(db, source, ready, event, key, cutoff):
                        continue
                    if source != 'sentry' and event.observed_at is not None:
                        first = min(now, event.observed_at)
                elif baseline and not event.current_at(self.started):
                    due = None
                db.execute("""
                    INSERT INTO alerts(id, kind, state, first_seen, due) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET state=excluded.state,
                    first_seen=min(alerts.first_seen, excluded.first_seen)
                    WHERE alerts.due IS NOT NULL AND
                        (alerts.state != excluded.state OR alerts.first_seen > excluded.first_seen)
                """, (key, event.kind, event.state, first, due))
        return keys

    def cancel_pending(self, kind, keep_ids, *, held_ids=()):
        """Retain open retries. Recording the event again releases a hold."""
        with closing(self._connect()) as db, db:
            pending = db.execute(
                'SELECT id, state FROM alerts WHERE kind=? AND due IS NOT NULL', (kind,)
            ).fetchall()
            for key, state in pending:
                if key in held_ids:
                    if state != 'held':
                        db.execute("UPDATE alerts SET state='held' WHERE id=? AND due IS NOT NULL", (key,))
                elif key not in keep_ids:
                    db.execute('DELETE FROM alerts WHERE id=? AND due IS NOT NULL', (key,))

    def _attempt(self, db, subscription, key):
        now = int(self.clock())
        if not subscription.active or subscription.muted(now):
            return None
        row = db.execute("SELECT * FROM alerts WHERE id=? AND due<=? AND state!='held'", (key, now)).fetchone()
        if row is None:
            return False
        data = dict(id=key, kind=row['kind'], state=row['state'],
                    delayed=bool(row['delayed'] or now - row['first_seen'] >= 60))
        links = subscription.links(key)
        if links:
            data['links'] = links
        body = json.dumps(data, separators=(',', ':')).encode()
        try:
            link = network_policy.require_upload()
            network_policy.reserve_upload(len(body), link)
        except network_policy.Paused:
            return None
        retry = min(3600, 30 << min(row['attempts'], 7))
        with db:
            claimed = db.execute("""
                UPDATE alerts SET delayed=1, attempts=attempts+1, due=?
                WHERE id=? AND due<=? AND state=?
            """, (now + retry, key, now, row['state']))
            if not claimed.rowcount:
                return False
        if (not subscription.active or subscription.muted(self.clock())
                or links != subscription.links(key)):
            return None
        try:
            status = subscription.send(key, body)
        except (OSError, http.client.HTTPException):
            return False
        if status in (401, 403):
            subscription.revoke()
            return None
        if 200 <= status < 300:
            with db:
                db.execute('UPDATE alerts SET due=NULL WHERE id=?', (key,))
            return True
        return False

    def deliver(self, subscription, *, limit=8):
        """Run one bounded pass. Only a receiver acknowledgement retires a key."""
        subscription.expire()
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Expected a batch of 1 to 100 alerts')
        lock_path = self.path.with_name(self.path.name + '.lock')
        with exclusive(lock_path), closing(self._connect()) as db:
            now = int(self.clock())
            with db:
                db.execute('UPDATE alerts SET due=?, delayed=1 WHERE due>?', (now, now + 3600))
            keys = db.execute("""
                SELECT id FROM alerts WHERE due <= ? AND state!='held' ORDER BY due, rowid LIMIT ?
            """, (now, limit)).fetchall()
            sent = 0
            for key, in keys:
                accepted = self._attempt(db, subscription, key)
                if accepted is None:
                    break
                sent += accepted
            with db:
                db.execute('UPDATE alerts SET delayed=1 WHERE due<=? AND delayed=0',
                           (int(self.clock()),))
            return sent
