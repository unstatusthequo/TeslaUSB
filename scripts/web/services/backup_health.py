import sqlite3
import time
from contextlib import closing
from pathlib import Path

import config
from services import cloud_archive_service as cloud


def latest_verified():
    """Return the latest recorded proof for one item at the configured destination."""
    path = Path(config.CLOUD_ARCHIVE_DB_PATH)
    if not path.is_file():
        return None
    destination = cloud.PruneDestination()
    target = destination.current_target()
    if not target:
        return None

    with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=.2)) as conn:
        conn.row_factory = sqlite3.Row
        deadline = time.monotonic() + .5
        conn.set_progress_handler(lambda: time.monotonic() > deadline, 10000)
        row = conn.execute("""
            SELECT c.file_path, c.status, v.level, v.missing, v.mismatched,
                   v.inventory, v.target, v.checked_at
            FROM cloud_verification v JOIN cloud_synced_files c USING(file_path)
            WHERE v.target=? AND c.status='synced' AND v.level IN ('size','hash')
              AND v.missing='[]' AND v.mismatched='[]' AND v.inventory!='{}'
              AND v.checked_at > 0 AND v.checked_at <= ?
            ORDER BY v.checked_at DESC LIMIT 1
        """, (target, time.time())).fetchone()
    if row and cloud._check_details(row, target)['state'] == 'verified' and destination.current_target() == target:
        return row['level'], row['checked_at']
    return None
