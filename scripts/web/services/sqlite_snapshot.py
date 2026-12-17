"""Publish a standalone migration snapshot including committed WAL pages."""
from contextlib import closing
import os
import sqlite3
import tempfile


def _check_progress(status, remaining, total):
    # Connection.backup retries BUSY and LOCKED indefinitely by default.
    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        raise sqlite3.OperationalError("migration snapshot busy")


def snapshot(db_path: str, destination: str) -> None:
    directory = os.path.dirname(destination) or "."
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".snapshot-") as temp:
        with closing(sqlite3.connect(db_path)) as source, closing(sqlite3.connect(temp.name)) as copy:
            source.execute("BEGIN")
            pages = source.execute("PRAGMA page_count").fetchone()
            source.backup(copy, progress=_check_progress)
            copy.execute("PRAGMA journal_mode=DELETE")
            if (copy.execute("PRAGMA page_count").fetchone() != pages
                    or copy.execute("PRAGMA integrity_check").fetchone() != ("ok",)):
                raise sqlite3.DatabaseError("invalid migration snapshot")
        os.fsync(temp.fileno())
        os.link(temp.name, destination)
        fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
