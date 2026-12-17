"""Tests for issue #184 Wave 3 — Phase H (atomic-copy staging dir).

Covers the new ``<archive_root>/.staging/`` layout for in-flight
``.partial`` files. Pre-Wave-3 archive_worker tests already exercise
the legacy fallback (no ``staging_root`` arg → ``dest + '.partial'``);
this file extends the coverage to the new staging-dir mode that
production now uses.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from services import archive_queue, archive_worker
from test_archive_worker import replay


_FTYP_HEADER = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
_MOOV_HEADER = b"\x00\x00\x00\x10moov\x00\x00\x00\x00\x00\x00\x00\x00"
_MDAT_HEADER = b"\x00\x00\x00\x10mdat\x00\x00\x00\x00\x00\x00\x00\x00"


def _write_valid_mp4(path: str, payload: bytes = b"frame_data" * 64) -> None:
    """Write the smallest possible MP4 that ``_atomic_copy``'s
    moov/mdat verifier accepts."""
    with open(path, 'wb') as f:
        f.write(_FTYP_HEADER)
        f.write(_MOOV_HEADER)
        # mdat header + payload
        size = 8 + len(payload)
        f.write(size.to_bytes(4, 'big') + b'mdat' + payload)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class TestStagingPathHelpers:
    def test_staging_root_resolves_under_archive(self, tmp_path):
        root = str(tmp_path / "ArchivedClips")
        result = archive_worker._staging_root(root)
        assert result == os.path.join(root, '.staging')

    def test_staging_partial_path_is_unique_per_dest(self, tmp_path):
        root = str(tmp_path / "ArchivedClips")
        d1 = os.path.join(root, '2026-05-04_08-00-00', 'front.mp4')
        d2 = os.path.join(root, '2026-05-05_09-00-00', 'front.mp4')
        p1 = archive_worker._staging_partial_path(os.path.join(root, ".staging"), d1)
        p2 = archive_worker._staging_partial_path(os.path.join(root, ".staging"), d2)
        # Same basename — but the hash prefix MUST differ so two
        # in-flight copies of differently-located ``front.mp4`` clips
        # cannot clobber each other in the staging dir.
        assert p1 != p2
        assert os.path.basename(p1).endswith('-front.mp4.partial')
        assert os.path.basename(p2).endswith('-front.mp4.partial')

    def test_staging_partial_path_is_stable_for_same_dest(self, tmp_path):
        root = str(tmp_path / "ArchivedClips")
        d = os.path.join(root, 'sub', 'clip.mp4')
        p1 = archive_worker._staging_partial_path(os.path.join(root, ".staging"), d)
        p2 = archive_worker._staging_partial_path(os.path.join(root, ".staging"), d)
        assert p1 == p2


# ---------------------------------------------------------------------------
# _atomic_copy with staging_root — partials live in .staging, not
# the destination directory.
# ---------------------------------------------------------------------------

class TestAtomicCopyWithStaging:
    def test_partial_lands_in_staging_dir_not_dest(self, tmp_path,
                                                   monkeypatch):
        archive = tmp_path / "ArchivedClips"
        archive.mkdir()
        staging = archive_worker._staging_root(str(archive))

        sub = archive / "2026-05-04_08-00-00"
        sub.mkdir()
        src = tmp_path / "src.mp4"
        _write_valid_mp4(str(src))
        dest = sub / "front.mp4"

        # Spy on the open call to capture the partial filename.
        seen_paths = []
        real_open = archive_worker.open if hasattr(archive_worker, 'open') else open

        def spy_open(p, mode='r', *a, **kw):
            seen_paths.append((p, mode))
            return real_open(p, mode, *a, **kw)

        monkeypatch.setattr('builtins.open', spy_open)
        try:
            published = archive_worker._atomic_copy(
                str(src), str(dest), chunk_size=4096,
                staging_root=staging,
            )
        finally:
            monkeypatch.setattr('builtins.open', real_open)

        assert published == archive_worker._stamp(dest.stat())
        # Final dest exists.
        assert os.path.isfile(str(dest))
        # No .partial in the dest tree.
        for entry in os.listdir(str(sub)):
            assert not entry.endswith('.partial')
        # Staging dir was created.
        assert os.path.isdir(staging)
        # At least one open call wrote into the staging dir.
        write_targets = [p for p, m in seen_paths if 'w' in m]
        assert any(staging in p for p in write_targets), (
            f"expected a write inside {staging}, saw {write_targets}"
        )

    def test_legacy_mode_unchanged_when_staging_root_none(self, tmp_path):
        # Back-compat: without ``staging_root`` the partial still lands
        # at ``dest + '.partial'`` so the existing test suite passes.
        archive = tmp_path / "ArchivedClips"
        archive.mkdir()
        sub = archive / "subdir"
        sub.mkdir()
        src = tmp_path / "src.mp4"
        _write_valid_mp4(str(src))
        dest = sub / "front.mp4"

        published = archive_worker._atomic_copy(
            str(src), str(dest), chunk_size=4096,
        )
        assert published == archive_worker._stamp(dest.stat())
        assert os.path.isfile(str(dest))
        # No .partial leftover anywhere.
        assert not (sub / "front.mp4.partial").exists()


def test_interrupted_recovery_preserves_same_named_partials(tmp_path, monkeypatch):
    archive = tmp_path / "ArchivedClips"
    staging = archive / ".staging"
    staging.mkdir(parents=True)
    (staging / "front.mp4.partial").write_bytes(b"staged")
    (staging / "keep.txt").write_bytes(b"metadata")
    event = archive / "event"
    event.mkdir()
    (event / "front.mp4.partial").write_bytes(b"legacy")
    rename = os.rename

    def cut_after_rename(*args, **kwargs):
        rename(*args, **kwargs)
        raise SystemExit

    with monkeypatch.context() as m:
        m.setattr(os, "rename", cut_after_rename)
        with pytest.raises(SystemExit):
            archive_worker._preserve_partial_copies(str(archive))

    assert archive_worker._preserve_partial_copies(str(archive)) == 2
    (staging / "front.mp4.partial").write_bytes(b"again")
    for _ in range(2):
        assert archive_worker._preserve_partial_copies(str(archive)) == 3
    assert (staging / "keep.txt").read_bytes() == b"metadata"
    saved = (staging / "recovered").rglob("*.partial")
    assert sorted(f.read_bytes() for f in saved) == [b"again", b"legacy", b"staged"]


@pytest.mark.parametrize("directory", [".staging", ".staging/recovered"])
def test_sweep_refuses_symlinked_directories(tmp_path, directory):
    archive = tmp_path / "archive"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "clip.partial").write_bytes(b"outside")
    link = archive / directory
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    (archive / "clip.partial").write_bytes(b"inside")
    with pytest.raises(OSError):
        archive_worker._preserve_partial_copies(str(archive))
    assert (outside / "clip.partial").read_bytes() == b"outside"
    assert (archive / "clip.partial").read_bytes() == b"inside"


def test_sweep_skips_symlinks(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    outside = tmp_path / "clip.partial"
    outside.write_bytes(b"outside")
    link = archive / "clip.partial"
    link.symlink_to(outside)
    assert archive_worker._preserve_partial_copies(str(archive)) == 0
    assert link.is_symlink()
    assert link.read_bytes() == b"outside"


def test_new_copy_never_overwrites_an_unrecovered_partial(tmp_path):
    archive = tmp_path / "archive"
    staging = archive / ".staging"
    staging.mkdir(parents=True)
    destination = archive / "clip.mp4"
    destination.write_bytes(b"previous")
    source = tmp_path / "source.mp4"
    partial = Path(archive_worker._staging_partial_path(str(staging), str(destination)))
    partial.write_bytes(b"interrupted")

    def copy():
        archive_worker._atomic_copy(str(source), str(destination), 64, staging_root=str(staging))

    with pytest.raises(FileNotFoundError):
        copy()
    assert partial.read_bytes() == b"interrupted"
    _write_valid_mp4(str(source))
    with pytest.raises(FileExistsError):
        copy()
    assert partial.read_bytes() == b"interrupted"
    assert destination.read_bytes() == b"previous"
    assert archive_worker._preserve_partial_copies(str(archive)) == 1
    with pytest.raises(archive_worker._CopyDeferred):
        copy()
    saved, = (staging / "recovered").rglob("*.partial")
    assert saved.read_bytes() == b"interrupted"
    assert destination.read_bytes() == b"previous"


def test_cut_during_copy_keeps_previous_archive_and_source(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    source = tmp_path / "source.mp4"
    _write_valid_mp4(str(source), b"a" * 1024 * 1024)
    expected = source.read_bytes()
    destination = archive / "clip.mp4"
    destination.write_bytes(b"previous")
    staging = archive / ".staging"

    child = """
import os, sys
from services.archive_worker import _atomic_copy
_atomic_copy(sys.argv[1], sys.argv[2], 262144, staging_root=sys.argv[3],
             chunk_pause_always=True, sleep_fn=lambda _: os._exit(72))
"""
    result = subprocess.run(
        [sys.executable, "-c", child, source, destination, staging],
        cwd=Path(archive_worker.__file__).parents[1], timeout=10,
    )
    assert result.returncode == 72
    assert source.read_bytes() == expected
    assert destination.read_bytes() == b"previous"
    assert archive_worker._preserve_partial_copies(str(archive)) == 1
    saved, = (staging / "recovered").rglob("*.partial")
    assert saved.read_bytes() == expected[:262144]
    with pytest.raises(archive_worker._CopyDeferred):
        archive_worker._atomic_copy(str(source), str(destination), 65536, staging_root=str(staging))
    assert destination.read_bytes() == b"previous"
    assert source.read_bytes() == expected
    assert archive_worker._preserve_partial_copies(str(archive)) == 1


def test_copy_refuses_redirected_staging(tmp_path):
    source = tmp_path / "source.mp4"
    _write_valid_mp4(str(source))
    outside = tmp_path / "outside"
    outside.mkdir()
    staging = tmp_path / ".staging"
    staging.symlink_to(outside)
    with pytest.raises(OSError):
        archive_worker._atomic_copy(
            str(source), str(tmp_path / "clip.mp4"), 64, staging_root=str(staging),
        )
    assert not (tmp_path / "clip.mp4").exists()


def test_replay_destination_appears_during_publication(replay, monkeypatch):
    job = replay
    link = os.link
    other = b'another recording'

    def race(*args, **kwargs):
        job.dest.write_bytes(other)
        return link(*args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(os, 'link', race)
        assert job.run() == 'pending'
    assert job.dest.read_bytes() == other
    assert not list(Path(job.root).rglob('*.partial'))
    assert job.run() == 'pending'
    assert job.dest.read_bytes() == other
    assert job.report()['count'] == 1


@pytest.mark.parametrize('failure', ['timestamp', 'file', 'staging', 'event', 'folder', 'archive', 'parent'])
def test_replay_requires_durable_publication(replay, monkeypatch, failure):
    import errno
    import sqlite3

    job = replay
    dirs = dict(staging=Path(job.root) / '.staging', event=job.dest.parent,
                folder=job.dest.parents[1], archive=Path(job.root), parent=Path(job.root).parent)
    sync = os.fsync
    synced = []

    def fail(*args, **kwargs):
        raise OSError(errno.EIO, 'synthetic metadata error')

    def intercept(fd):
        path = Path(os.readlink(f'/proc/self/fd/{fd}'))
        if path.name.endswith('.partial'):
            assert os.fstat(fd).st_mtime_ns == job.src.stat().st_mtime_ns
            synced.append('file')
        else:
            synced.extend(name for name, directory in dirs.items() if directory == path)
        if failure in synced:
            fail()
        sync(fd)

    with monkeypatch.context() as fault:
        if failure == 'timestamp':
            fault.setattr(os, 'utime', fail)
        fault.setattr(os, 'fsync', intercept)
        assert job.run() == 'pending'
    with sqlite3.connect(job.db) as db:
        assert db.execute('SELECT file_path FROM indexing_queue').fetchall() == []
    if failure in dirs:
        assert synced[0] == 'file'
        inode = job.dest.stat().st_ino
        assert job.dest.read_bytes() == job.src.read_bytes()
    else:
        assert not job.dest.exists()
    for _ in range(2):
        archive_queue.recover_archive_claims(job.db)
    assert job.run() == 'copied'
    if failure in dirs:
        assert job.dest.stat().st_ino == inode
        assert archive_queue.list_queue(db_path=job.db)[0]['attempts'] == 0
    assert job.dest.stat().st_mtime_ns == job.src.stat().st_mtime_ns


def test_replay_interrupted_between_link_and_staging_cleanup(replay, monkeypatch):
    job = replay
    link = os.link

    def cut(*args, **kwargs):
        link(*args, **kwargs)
        raise SystemExit

    with monkeypatch.context() as fault:
        fault.setattr(os, 'link', cut)
        with pytest.raises(SystemExit):
            job.run()
    inode = job.dest.stat().st_ino
    for _ in range(2):
        assert archive_worker._preserve_partial_copies(job.root) == 1
        archive_queue.recover_archive_claims(job.db)
    assert job.run() == 'copied'
    assert job.dest.stat().st_ino == inode
    assert job.dest.read_bytes() == job.src.read_bytes()
    assert job.claim() is None
