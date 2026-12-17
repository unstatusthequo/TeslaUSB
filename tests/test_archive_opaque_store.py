"""Opaque originals stay private and byte-exact across interruptions."""
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from services import archive_versions, archive_worker

DATA = b'\0opaque\xff' * 100


@pytest.fixture
def clip(tmp_path, monkeypatch):
    monkeypatch.setattr(archive_worker, '_pause_event', threading.Event())
    monkeypatch.setattr(archive_worker, '_stop_event', threading.Event())
    source = tmp_path / 'TeslaCam' / 'RecentClips' / 'front.mp4'
    source.parent.mkdir(parents=True)
    source.write_bytes(DATA)
    root = tmp_path / 'archive'
    dest = root / 'RecentClips' / source.name
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b'normal archive')
    stamp = archive_worker._stamp(source.stat())

    def preserve():
        path, check = archive_versions.preserve_opaque(str(source), str(dest), str(root), stamp)
        return Path(path), check

    return SimpleNamespace(source=source, root=root, dest=dest, preserve=preserve)


def test_private_original_and_retry(clip):
    output, check = clip.preserve()
    assert output.parent.parent == clip.root / '.opaque'
    assert len(output.parent.name) == 64
    assert output.name == 'front.mp4.clip'
    assert all(not p.stat().st_mode & 0o077 for p in (output, output.parent, output.parent.parent))
    inode = output.stat().st_ino
    assert output.read_bytes() == DATA
    assert check()
    assert clip.preserve()[0].stat().st_ino == inode
    assert clip.dest.read_bytes() == b'normal archive'
    assert clip.source.read_bytes() == DATA


def test_stale_stamp_rejected_before_creating_output(clip):
    clip.source.write_bytes(b'x' * len(DATA))
    with pytest.raises(OSError):
        clip.preserve()
    assert not (clip.root / '.opaque').exists()


@pytest.mark.parametrize('failure', ['corrupt', 'pause', 'space', 'source_swap', 'directory_swap'])
def test_failed_copy_never_publishes(clip, monkeypatch, failure):
    write = os.write

    def inject(fd, data):
        if failure == 'corrupt':
            data = b'x' * len(data)
        elif failure == 'pause':
            archive_worker._pause_event.set()
        elif failure == 'source_swap':
            # Swapping the parent leaves the open source inode and its ctime intact.
            clip.source.parent.rename(clip.source.parent.with_name('old'))
            clip.source.parent.mkdir()
            clip.source.write_bytes(b'replacement')
        elif failure == 'directory_swap':
            folder, = (clip.root / '.opaque').iterdir()
            folder.rename(clip.root / 'moved')
            folder.mkdir(mode=0o700)
        return write(fd, data)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'write', inject)
        if failure == 'space':
            patch.setattr(archive_worker, '_check_disk_space_guard', lambda *_: 'insufficient')
        with pytest.raises(OSError):
            clip.preserve()
    assert not list(clip.root.rglob('*.clip'))
    assert clip.dest.read_bytes() == b'normal archive'
    if failure != 'source_swap':
        archive_worker._pause_event.clear()
        assert clip.preserve()[0].read_bytes() == DATA


def test_failed_directory_sync_reuses_verified_original_on_retry(clip, monkeypatch):
    sync = os.fsync

    def fail(fd):
        if any(os.path.samestat(p.parent.stat(), os.fstat(fd)) for p in clip.root.rglob('*.clip')):
            raise OSError('directory sync failed')
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'fsync', fail)
        with pytest.raises(OSError, match='directory sync failed'):
            clip.preserve()
    published, = clip.root.rglob('*.clip')
    inode = published.stat().st_ino
    assert clip.preserve()[0].stat().st_ino == inode
    assert published.read_bytes() == DATA


def test_collision_and_same_size_corrupt_retry_never_overwrite(clip, monkeypatch):
    link = os.link
    other = b'x' * len(DATA)

    def collide(src, name, **kwargs):
        folder, = (clip.root / '.opaque').iterdir()
        (folder / name).write_bytes(other)
        (folder / name).chmod(0o600)
        return link(src, name, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'link', collide)
        with pytest.raises(FileExistsError):
            clip.preserve()
    with pytest.raises(OSError):
        clip.preserve()
    existing, = clip.root.rglob('*.clip')
    assert existing.read_bytes() == other
    assert clip.source.read_bytes() == DATA


@pytest.mark.parametrize('where', ['source', 'source_parent', 'root', 'private', 'revision', 'output'])
def test_redirects_to_same_original_rejected(clip, where):
    output, check = clip.preserve()
    path = {
        'source': clip.source, 'source_parent': clip.source.parent, 'root': clip.root,
        'private': output.parent.parent, 'revision': output.parent, 'output': output,
    }[where]
    moved = path.rename(path.with_name('moved'))
    path.symlink_to(moved)
    with pytest.raises(OSError):
        check()
    with pytest.raises(OSError):
        clip.preserve()
    assert output.read_bytes() == DATA


@pytest.mark.parametrize('which', ['source', 'output'])
@pytest.mark.parametrize('when', ['sync', 'commit'])
def test_post_publication_change_rejects_completion(clip, monkeypatch, which, when):
    def change(output):
        path = clip.source if which == 'source' else output
        path.write_bytes(b'x' * len(DATA))

    sync = os.fsync

    def mutate_after_sync(fd):
        sync(fd)
        for output in clip.root.rglob('*.clip'):
            if os.path.samestat(output.parent.stat(), os.fstat(fd)):
                change(output)

    if when == 'sync':
        monkeypatch.setattr(os, 'fsync', mutate_after_sync)
        with pytest.raises(OSError):
            clip.preserve()
    else:
        output, check = clip.preserve()
        change(output)
        with pytest.raises(OSError):
            check()


@pytest.mark.parametrize('change', ['path', 'size', 'mtime'])
def test_distinct_revisions_do_not_collide(clip, change):
    first, _ = clip.preserve()
    before = clip.source.stat()
    dest = clip.dest
    if change == 'path':
        dest = clip.root / 'SavedClips' / clip.source.name
    elif change == 'size':
        clip.source.write_bytes(DATA + b'new')
        os.utime(clip.source, ns=(before.st_atime_ns, before.st_mtime_ns))
    else:
        os.utime(clip.source, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    path, check = archive_versions.preserve_opaque(
        str(clip.source), str(dest), str(clip.root), archive_worker._stamp(clip.source.stat()),
    )
    assert Path(path).parent != first.parent
    assert first.read_bytes() == DATA
    assert Path(path).read_bytes() == clip.source.read_bytes()
    assert check()
    assert clip.dest.read_bytes() == b'normal archive'


def test_unprotected_directory_is_never_used(clip):
    (clip.root / '.opaque').mkdir()
    (clip.root / '.opaque').chmod(0o755)
    with pytest.raises(OSError):
        clip.preserve()
    assert not list((clip.root / '.opaque').iterdir())


def test_nested_archive_root_can_be_created_durably(clip):
    root = clip.root / 'new' / 'nested' / 'archive'
    output, check = archive_versions.preserve_opaque(
        str(clip.source), str(root / 'RecentClips' / clip.source.name),
        str(root), archive_worker._stamp(clip.source.stat()),
    )
    assert Path(output).read_bytes() == DATA
    assert check()
