"""Owner review of unresolved local TeslaCam archive pairs."""

import sqlite3
from contextlib import closing
from pathlib import Path

_OPEN = """
    FROM archive_reviews r
    JOIN archive_queue a ON (a.id,a.source_path)=(r.first_id,r.first_path)
    JOIN archive_queue b ON (b.id,b.source_path)=(r.second_id,r.second_path)
    WHERE (a.status IN ('pending','claimed','reviewing')
        OR b.status IN ('pending','claimed','reviewing'))
"""


def _reader(db_path):
    conn = sqlite3.connect(Path(db_path).absolute().as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def count(db_path):
    with closing(_reader(db_path)) as conn:
        return conn.execute('SELECT COUNT(*) ' + _OPEN).fetchone()[0]
