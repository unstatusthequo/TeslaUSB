"""Conflict decisions operate on disposable mount and archive trees."""
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from services import archive_versions, archive_worker

REVISION = 'a' * 64
RELATIVE = 'SavedClips/event/front.mp4'


@pytest.fixture
def clips(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'MNT_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'RO_MNT_DIR', str(tmp_path))
    monkeypatch.setattr(archive_worker, '_pause_event', threading.Event())
    monkeypatch.setattr(archive_worker, '_stop_event', threading.Event())
    mounts = [tmp_path / name for name in ('part1-ro', 'part1')]
    mounted = set(mounts)
    monkeypatch.setattr(os.path, 'ismount', lambda path: Path(path) in mounted)
    root = tmp_path / 'archive'
    files = [mount / 'TeslaCam' / RELATIVE for mount in mounts] + [root / RELATIVE]
    for path, data in zip(files, (b'aaaa', b'bbbb', b'cccc')):
        path.parent.mkdir(parents=True)
        path.write_bytes(data)
        os.utime(path, (1000, 1000))
    paths = tuple(map(str, files[:2]))
    return SimpleNamespace(
        original=files, root=root, mounted=mounted, mounts=mounts,
        outputs=root / '.conflicts' / REVISION,
        snapshot=lambda: archive_versions.snapshot(paths, str(root)),
        preserve=lambda view: archive_versions.preserve(paths, str(root), view, REVISION),
    )


def test_preserve_distinct_equal_metadata_clips_and_retry(clips):
    view = json.loads(json.dumps(clips.snapshot()))
    assert view['eligible']
    assert [s['alias'] for s in view['sources']] == ['part1-ro', 'part1']
    assert not clips.outputs.parent.exists()
    outputs = clips.preserve(view)
    assert clips.snapshot() == view
    versions = [clips.root / name for name in outputs]
    assert set(versions) == set(clips.outputs.iterdir())
    assert [p.read_bytes() for p in versions] == [b'aaaa', b'bbbb', b'cccc']
    inodes = [p.stat().st_ino for p in versions]
    assert clips.preserve(view) == outputs
    assert [p.stat().st_ino for p in versions] == inodes
    assert [p.read_bytes() for p in clips.original] == [b'aaaa', b'bbbb', b'cccc']


def test_unmounted_and_missing_versions_are_not_copied(clips):
    clips.mounted.remove(clips.mounts[1])
    view = clips.snapshot()
    assert view['sources'][1]['status'] == 'unmounted'
    assert [Path(p).name for p in clips.preserve(view)] == ['part1-ro.clip', 'archive.clip']
    clips.original[0].unlink()
    missing = clips.snapshot()
    assert missing['sources'][0]['status'] == 'missing'
    assert not missing['eligible']
    with pytest.raises(OSError):
        clips.preserve(missing)


def test_both_sources_without_archive(clips):
    clips.original[2].unlink()
    view = clips.snapshot()
    assert view['archive']['status'] == 'missing'
    assert [Path(p).name for p in clips.preserve(view)] == ['part1-ro.clip', 'part1.clip']
    assert not clips.original[2].exists()


@pytest.mark.parametrize('active', ['legacy', 'staged'])
def test_partial_ownership_is_never_assumed(clips, active):
    staging = clips.root / '.staging'
    dest = str(clips.original[2])
    staged = Path(archive_worker._staging_partial_path(str(staging), dest))
    live = staged if active == 'staged' else Path(dest + '.partial')
    recovered = staging / 'recovered' / ('e' * 32) / live.name
    recovered.parent.mkdir(parents=True)
    live.write_bytes(b'active')
    recovered.write_bytes(b'recovered')
    view = clips.snapshot()
    assert view['active_partial'] and not view['eligible']
    with pytest.raises(OSError):
        clips.preserve(view)
    assert live.read_bytes() == b'active'
    live.unlink()
    view = clips.snapshot()
    assert len(view['partials']) == 1
    assert 'name match only' in view['partials'][0]
    assert str(clips.root) not in json.dumps(view)
    clips.preserve(view)
    assert recovered.read_bytes() == b'recovered'


@pytest.mark.parametrize('change', ['source', 'archive', 'unmount', 'mount_root'])
def test_stale_decisions_never_start_copying(clips, change):
    view = clips.snapshot()
    if change == 'unmount':
        clips.mounted.clear()
    elif change == 'mount_root':
        root = clips.mounts[0]
        moved = root.rename(root.with_name('moved'))
        root.mkdir()
        (moved / 'TeslaCam').rename(root / 'TeslaCam')
    else:
        path = clips.original[0 if change == 'source' else 2]
        path.write_bytes(b'dddd')
        os.utime(path, (1000, 1000))
    assert clips.snapshot() != view
    with pytest.raises(OSError):
        clips.preserve(view)
    assert not clips.outputs.exists()


@pytest.mark.parametrize('where', ['source', 'archive', 'staging', 'outputs', 'target'])
def test_symlinks_do_not_redirect_io(clips, tmp_path, where):
    outside = tmp_path / 'outside'
    outside.mkdir()
    view = clips.snapshot()
    if where in ('source', 'archive'):
        parent = clips.original[0 if where == 'source' else 2].parent
        parent.rename(outside / 'event')
        parent.symlink_to(outside / 'event')
    elif where == 'staging':
        (clips.root / '.staging').symlink_to(outside)
    elif where == 'outputs':
        clips.outputs.parent.symlink_to(outside)
    else:
        clips.preserve(view)
        clip = clips.outputs / 'part1-ro.clip'
        clip.unlink()
        clip.symlink_to(clips.original[0])
    with pytest.raises(OSError):
        clips.preserve(view)
    assert not list(outside.glob('*.clip'))
    if where in ('source', 'archive', 'staging'):
        assert not clips.snapshot()['eligible']


def test_unsafe_paths_never_enter_conflict_storage(clips):
    paths = tuple(str(m / 'TeslaCam/.conflicts/event/name') for m in clips.mounts)
    for path in paths:
        Path(path).parent.mkdir(parents=True)
        Path(path).write_bytes(b'unsafe')
    assert not archive_versions.snapshot(paths, str(clips.root))['eligible']


@pytest.mark.parametrize('reason', ['critical', 'insufficient'])
def test_low_space_does_not_publish(clips, monkeypatch, reason):
    monkeypatch.setattr(archive_worker, '_check_disk_space_guard', lambda *_: reason)
    view = clips.snapshot()
    with pytest.raises(OSError):
        clips.preserve(view)
    assert not list(clips.outputs.glob('*'))
    assert clips.snapshot() == view


@pytest.mark.parametrize('event', ['_pause_event', '_stop_event'])
def test_interruption_during_copy_leaves_no_scratch_and_can_retry(clips, monkeypatch, event):
    signal = getattr(archive_worker, event)
    view = clips.snapshot()
    write = os.write

    def interrupt(fd, data):
        if data == b'bbbb':
            signal.set()
        return write(fd, data)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'write', interrupt)
        with pytest.raises(InterruptedError):
            clips.preserve(view)
    first, = clips.outputs.iterdir()
    assert first.read_bytes() == b'aaaa'
    inode = first.stat().st_ino
    signal.clear()
    assert len(clips.preserve(view)) == 3
    assert first.stat().st_ino == inode
    assert len(list(clips.outputs.iterdir())) == 3


def test_publish_collision_never_overwrites_or_accepts_same_size_bytes(clips, monkeypatch):
    view = clips.snapshot()
    link = os.link

    def collide(src, dst, **kwargs):
        (clips.outputs / dst).write_bytes(b'xxxx')
        return link(src, dst, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'link', collide)
        with pytest.raises(FileExistsError):
            clips.preserve(view)
    with pytest.raises(OSError):
        clips.preserve(view)
    existing, = clips.outputs.iterdir()
    assert existing.read_bytes() == b'xxxx'


def test_source_replacement_during_copy_keeps_original_bytes_and_rejects_completion(
    clips, monkeypatch,
):
    view = clips.snapshot()
    link = os.link

    def replace(src, dst, **kwargs):
        if dst == 'part1-ro.clip':
            clips.original[0].unlink()
            clips.original[0].write_bytes(b'new!')
        return link(src, dst, **kwargs)

    monkeypatch.setattr(os, 'link', replace)
    with pytest.raises(OSError):
        clips.preserve(view)
    assert (clips.outputs / 'part1-ro.clip').read_bytes() == b'aaaa'
    assert clips.original[0].read_bytes() == b'new!'


def test_transaction_recheck_catches_post_copy_changes(clips):
    outputs = json.loads(json.dumps(clips.preserve(clips.snapshot())))
    archive_versions.verify_outputs(str(clips.root), outputs)
    (clips.outputs / 'archive.clip').write_bytes(b'xxxx')
    with pytest.raises(OSError):
        archive_versions.verify_outputs(str(clips.root), outputs)


def test_preflight_accounts_for_all_unpublished_versions(clips, monkeypatch):
    free = 8

    def guard(root, remaining):
        return 'ok' if remaining <= free else 'insufficient'

    monkeypatch.setattr(archive_worker, '_check_disk_space_guard', guard)
    view = clips.snapshot()
    with pytest.raises(OSError):
        clips.preserve(view)
    assert not list(clips.outputs.glob('*'))
    existing = clips.outputs / 'part1-ro.clip'
    existing.write_bytes(b'aaaa')
    existing.chmod(0o600)
    outputs = clips.preserve(view)
    assert len(outputs) == 3
    free = 0
    assert clips.preserve(view) == outputs


def test_durable_publish_can_retry_after_directory_sync_failure(clips, monkeypatch):
    view = clips.snapshot()
    sync = os.fsync

    def fail_final_sync(fd):
        if clips.outputs.exists() and os.path.samestat(clips.outputs.stat(), os.fstat(fd)):
            raise OSError('simulated fsync failure')
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'fsync', fail_final_sync)
        with pytest.raises(OSError, match='fsync'):
            clips.preserve(view)
    published = {p: p.stat().st_ino for p in clips.outputs.iterdir()}
    assert len(published) == 3
    assert len(clips.preserve(view)) == 3
    assert published == {p: p.stat().st_ino for p in clips.outputs.iterdir()}


def test_directory_replacement_rejects_the_decision_even_with_same_copies(clips, tmp_path):
    outputs = clips.preserve(clips.snapshot())
    original = clips.outputs.rename(tmp_path / 'original')
    clips.outputs.mkdir(mode=0o700)
    for path in original.iterdir():
        path.rename(clips.outputs / path.name)
    with pytest.raises(OSError):
        archive_versions.verify_outputs(str(clips.root), outputs)


def test_unmounted_symlink_is_unsafe(clips):
    mount = clips.mounts[0]
    clips.mounted.remove(mount)
    mount.symlink_to(mount.rename(mount.with_name('moved')))
    view = clips.snapshot()
    assert view['sources'][0]['status'] == 'unsafe'
    assert not view['eligible']


def test_protected_directory_is_outside_recovery_and_retention(tmp_path):
    from services import archive_watchdog

    folder = tmp_path / '.conflicts' / REVISION
    folder.mkdir(parents=True)
    for name in ('keep.partial', 'keep.mp4'):
        (folder / name).write_bytes(b'protected')
    assert archive_worker._preserve_partial_copies(str(tmp_path)) == 0
    assert not list(archive_watchdog._iter_archive_mp4_files(str(tmp_path)))
    assert len(list(folder.iterdir())) == 2
