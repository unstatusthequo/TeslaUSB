"""Bounded read-only scans that release the producer database between pages."""

from contextlib import closing
from pathlib import Path
import sqlite3
import stat


def read_pages(path, high_water_sql, page_sql):
    """Read through the initial high-water mark. Each page starts with rowid."""
    path = Path(path)
    if stat.S_ISLNK(path.lstat().st_mode):
        raise OSError('Unexpected database link')
    uri = path.as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
        last = db.execute(high_water_sql).fetchone()[0]
    cursor = 0
    while last and cursor < last:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
            rows = db.execute(page_sql, (cursor, last, 256)).fetchall()
        if not rows:
            break
        cursor = rows[-1][0]
        for row in rows:
            yield row[1:]
