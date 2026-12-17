from __future__ import annotations

import sqlite3
from typing import List
from unittest.mock import patch

import pytest

from services import cloud_archive_service as svc


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _seed(conn, rows):
    """rows: (file_path, status, synced_at)"""
    for fp, st, sa in rows:
        conn.execute(
            "INSERT INTO cloud_synced_files (file_path, status, synced_at) "
            "VALUES (?, ?, ?)",
            (fp, st, sa),
        )
        if st == "synced":
            conn.execute(
                """INSERT INTO cloud_verification
                   (file_path, inventory, target, level, checked_at)
                   VALUES (?, '{"front.mp4":[1]}', ?, 'size', 0)""", (fp, svc._target()),
            )
    conn.commit()


@pytest.fixture
def cloud_db(tmp_path, monkeypatch):
    """Build a real cloud_sync.db on disk and point the service at it
    so ``_init_cloud_tables`` returns this DB on connect.
    """
    db_path = str(tmp_path / "cloud_sync.db")
    conn = svc._init_cloud_tables(db_path)
    conn.commit()
    conn.close()
    monkeypatch.setattr(svc, "CLOUD_ARCHIVE_DB_PATH", db_path, raising=True)
    monkeypatch.setattr(svc, "_load_provider_creds", lambda: {"fake": True})
    return db_path


def _conn_for(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# Behaviour tests
# ---------------------------------------------------------------------------

class TestGetSyncStatusBatched:

    def test_empty_input_returns_empty(self, cloud_db):
        assert svc.get_sync_status_for_events([]) == {}

    def test_single_name_status(self, cloud_db):
        c = _conn_for(cloud_db)
        try:
            _seed(c, [
                ("SentryClips/2026-05-12_10-00-00", "synced", "2026-05-12T11:00:00"),
            ])
        finally:
            c.close()

        out = svc.get_sync_status_for_events(["2026-05-12_10-00-00"])
        assert out == {"2026-05-12_10-00-00": "synced"}

    def test_multiple_names_each_get_own_status(self, cloud_db):
        c = _conn_for(cloud_db)
        try:
            _seed(c, [
                ("SentryClips/2026-05-12_10-00-00", "synced", "2026-05-12T11:00:00"),
                ("SentryClips/2026-05-12_11-00-00", "pending", "2026-05-12T11:30:00"),
                ("SavedClips/2026-05-12_12-00-00", "failed", "2026-05-12T12:30:00"),
            ])
        finally:
            c.close()

        out = svc.get_sync_status_for_events([
            "2026-05-12_10-00-00",
            "2026-05-12_11-00-00",
            "2026-05-12_12-00-00",
        ])
        assert out == {
            "2026-05-12_10-00-00": "synced",
            "2026-05-12_11-00-00": "pending",
            "2026-05-12_12-00-00": "failed",
        }

    def test_unknown_name_is_none(self, cloud_db):
        # Empty DB — every requested name lands as None.
        out = svc.get_sync_status_for_events([
            "2026-05-12_10-00-00",
            "2026-05-12_11-00-00",
        ])
        assert out == {
            "2026-05-12_10-00-00": None,
            "2026-05-12_11-00-00": None,
        }

    def test_child_and_substrings_never_prove_event_completion(self, cloud_db):
        with _conn_for(cloud_db) as conn:
            _seed(conn, [
                ("SentryClips/event/front.mp4", "synced", "2026-05-12"),
                ("SavedClips/event_longer", "synced", "2026-05-12"),
            ])
        assert svc.get_sync_status_for_events(["event"]) == {"event": None}

    def test_identical_event_names_require_the_folder(self, cloud_db):
        with _conn_for(cloud_db) as conn:
            _seed(conn, [
                ("SentryClips/event", "synced", "2026-05-12"),
                ("SavedClips/event", "failed", None),
            ])
        expected = {"event": "pending", "SentryClips/event": "synced", "SavedClips/event": "failed"}
        assert svc.get_sync_status_for_events(list(expected)) == expected

    def test_db_error_returns_skeleton(self, cloud_db, monkeypatch):
        # Simulate a SQL error during the batched query — function must
        # not 500; UI gets the empty-skeleton dict instead.
        class _FailingConn:
            def __init__(self, real):
                self._real = real
                self.row_factory = real.row_factory

            def execute(self, sql, *args, **kwargs):
                if "cloud_synced_files" in sql and "WHERE c.file_path IN" in sql:
                    raise sqlite3.OperationalError("simulated DB busy")
                return self._real.execute(sql, *args, **kwargs)

            def close(self):
                self._real.close()

        original_init = svc._init_cloud_tables

        def fake_init(path):
            return _FailingConn(original_init(path))

        monkeypatch.setattr(svc, "_init_cloud_tables", fake_init, raising=True)

        out = svc.get_sync_status_for_events([
            "2026-05-12_10-00-00",
            "2026-05-12_11-00-00",
        ])
        # Skeleton with all values None.
        assert out == {
            "2026-05-12_10-00-00": None,
            "2026-05-12_11-00-00": None,
        }


# ---------------------------------------------------------------------------
# Single-query invariant — Phase 5.5 contract
# ---------------------------------------------------------------------------

class TestSingleQueryInvariant:

    def test_one_query_against_cloud_synced_files_for_30_names(
        self, cloud_db, monkeypatch,
    ):
        """The win in Phase 5.5: regardless of how many event names the
        UI passes, ``get_sync_status_for_events`` issues exactly ONE
        ``SELECT ... FROM cloud_synced_files`` query. The legacy code
        issued one per name (30 names → 30 round-trips)."""
        # Seed 5 of the 30 names so we exercise the matching code too.
        names = [f"2026-05-12_10-{i:02d}-00" for i in range(30)]
        c = _conn_for(cloud_db)
        try:
            _seed(c, [
                (f"SentryClips/{names[i]}", "synced",
                 f"2026-05-12T11:{i:02d}:00")
                for i in range(5)
            ])
        finally:
            c.close()

        # Wrap the connection returned by _init_cloud_tables so we can
        # trace .execute() without monkeypatching the immutable
        # sqlite3.Connection class.
        executed_sql: List[str] = []

        class _TracingConn:
            def __init__(self, real):
                self._real = real
                self.row_factory = real.row_factory

            def execute(self, sql, *args, **kwargs):
                executed_sql.append(sql)
                return self._real.execute(sql, *args, **kwargs)

            def close(self):
                self._real.close()

        original_init = svc._init_cloud_tables
        monkeypatch.setattr(
            svc, "_init_cloud_tables",
            lambda p: _TracingConn(original_init(p)),
            raising=True,
        )

        out = svc.get_sync_status_for_events(names)

        # Sanity: matched names came back with their statuses.
        for i in range(5):
            assert out[names[i]] == "synced", f"Name {names[i]} should be synced"
        for i in range(5, 30):
            assert out[names[i]] is None, f"Name {names[i]} should be None"

        # Count queries hitting cloud_synced_files. The Phase 5.5
        # contract is ONE — schema/setup queries are allowed (DDL,
        # PRAGMA, sqlite_master) but data queries are not.
        cloud_data_queries = [
            sql for sql in executed_sql
            if "FROM cloud_synced_files" in sql
        ]
        assert len(cloud_data_queries) == 1, (
            f"Expected exactly 1 query against cloud_synced_files for 30 "
            f"names (Phase 5.5 batched), got {len(cloud_data_queries)}. "
            f"Legacy per-name loop must not be reintroduced.\n"
            f"Queries: {cloud_data_queries}"
        )

    def test_query_count_constant_in_input_size(self, cloud_db, monkeypatch):
        """Tripwire: the number of cloud_synced_files queries must be
        the same whether we ask about 1 name or 100 names."""
        original_init = svc._init_cloud_tables

        def count_for(names):
            calls: List[str] = []

            class _TracingConn:
                def __init__(self, real):
                    self._real = real
                    self.row_factory = real.row_factory

                def execute(self, sql, *args, **kwargs):
                    calls.append(sql)
                    return self._real.execute(sql, *args, **kwargs)

                def close(self):
                    self._real.close()

            with monkeypatch.context() as mp:
                mp.setattr(
                    svc, "_init_cloud_tables",
                    lambda p: _TracingConn(original_init(p)),
                    raising=True,
                )
                svc.get_sync_status_for_events(names)
            return sum(1 for sql in calls if "FROM cloud_synced_files" in sql)

        n1 = count_for(["2026-05-12_10-00-00"])
        n100 = count_for([f"2026-05-12_10-{i:02d}-{j:02d}"
                          for i in range(10) for j in range(10)])
        assert n1 == n100, (
            f"Query count grew with input size: 1-name={n1}, 100-name={n100}. "
            f"Phase 5.5 requires a single batched query."
        )


# ---------------------------------------------------------------------------
# Cross-row matching — multiple names hitting the same row
# ---------------------------------------------------------------------------

class TestCrossRowMatching:

    def test_flat_clip_does_not_verify_an_event(self, cloud_db):
        with _conn_for(cloud_db) as conn:
            _seed(conn, [("ArchivedClips/event-front.mp4", "synced", "2026-05-12")])
        assert svc.get_sync_status_for_events(["event"]) == {"event": None}


# ---------------------------------------------------------------------------
# Defensive cap — unbounded callers must not blow Pi Zero 2 W RAM
# ---------------------------------------------------------------------------

class TestMaxBatchCap:

    def test_oversize_input_is_capped_but_returns_full_skeleton(self, cloud_db):
        # Caller posts 1000 names. The cap is 500 (Phase 5.5 review fix);
        # the function MUST still return a dict with all 1000 keys so the
        # UI doesn't see KeyErrors. Capped-out names land as None.
        c = _conn_for(cloud_db)
        try:
            _seed(c, [
                # Match a name within first 500 (index 5).
                ("SentryClips/2026-05-12_10-00-005",
                 "synced", "2026-05-12T11:00:00"),
                # Match a name within first 500 (index 499).
                ("SavedClips/2026-05-12_10-00-499",
                 "synced", "2026-05-12T11:00:00"),
                # Match a name BEYOND the cap (index 700).
                ("SavedClips/2026-05-12_10-00-700",
                 "synced", "2026-05-12T11:00:00"),
            ])
        finally:
            c.close()

        names = [f"2026-05-12_10-00-{i:03d}" for i in range(1000)]
        out = svc.get_sync_status_for_events(names)
        # All 1000 keys present — UI never sees KeyError.
        assert len(out) == 1000
        assert set(out.keys()) == set(names)
        # First 500 names resolve when matched.
        assert out["2026-05-12_10-00-005"] == "synced"
        assert out["2026-05-12_10-00-499"] == "synced"
        # Name beyond the cap is excluded from the query → None.
        assert out["2026-05-12_10-00-700"] is None

    def test_under_cap_input_unaffected(self, cloud_db):
        # Sanity: 100 names < 500 cap → behaves identically to legacy.
        c = _conn_for(cloud_db)
        try:
            _seed(c, [
                ("SentryClips/2026-05-12_10-00-00",
                 "synced", "2026-05-12T11:00:00"),
            ])
        finally:
            c.close()

        names = [f"2026-05-12_10-00-{i:02d}" for i in range(100)]
        out = svc.get_sync_status_for_events(names)
        assert len(out) == 100
        assert out["2026-05-12_10-00-00"] == "synced"
        assert out["2026-05-12_10-00-99"] is None

