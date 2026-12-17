import errno
from hashlib import sha256
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys

import pytest


CLI = Path(__file__).resolve().parents[1] / "scripts/web/helpers/repair_copy.py"
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("losetup"), reason="Linux recovery host required"
)


def run(*args):
    return subprocess.run(
        [sys.executable, CLI, *args], capture_output=True, text=True, timeout=20
    )


@pytest.mark.parametrize("fs,options,offset,dirty", [
    ("fat", ["-F", "16"], 37, 1),
    ("exfat", [], 106, 2),
])
def test_offline_repair_preserves_original(tmp_path, fs, options, offset, dirty):
    checker = "fsck.vfat" if fs == "fat" else "fsck.exfat"
    if not all(shutil.which(cmd) for cmd in (f"mkfs.{fs}", checker, "blkid")):
        pytest.skip(f"missing {fs} tools")
    source = tmp_path / "original.img"
    dest = tmp_path / "recovered.img"
    with source.open("wb") as image:
        image.truncate(16 * 1024 * 1024)
    subprocess.run([f"mkfs.{fs}", *options, source], check=True)
    with source.open("r+b") as image:
        image.seek(offset)
        image.write(bytes([dirty]))
    original = source.read_bytes()
    before = sha256(original).digest()
    child = """
import os, signal, sys
from helpers import repair_copy

inspect = repair_copy.inspect_fd
def cut_after_repair(fd, deadline, *, repair=False):
    result = inspect(fd, deadline, repair=repair)
    if repair and result["outcome"] == "checked":
        print("repair complete", flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
    return result

repair_copy.inspect_fd = cut_after_repair
repair_copy.repair_copy(*sys.argv[1:])
"""
    interrupted = subprocess.run([sys.executable, "-c", child, source, dest],
                                 cwd=CLI.parents[1], capture_output=True, text=True, timeout=20)
    assert interrupted.returncode == -signal.SIGKILL, interrupted.stderr
    assert "repair complete" in interrupted.stdout
    assert list(tmp_path.iterdir()) == [source]
    assert sha256(source.read_bytes()).digest() == before

    missing = run(source, dest)
    assert missing.returncode == 2 and "--confirm" in missing.stderr
    assert not dest.exists()
    result = run(source, dest, "--confirm")
    assert result.returncode == 0, result.stderr
    assert source.read_bytes() == original
    assert dest.stat().st_size == len(original)
    assert dest.stat().st_mode & 0o077 == 0
    with dest.open("rb") as image:
        image.seek(offset)
        assert image.read(1) == b"\0"
    assert run(dest, tmp_path / "clean.img", "--confirm").returncode == 0
    assert not (tmp_path / "clean.img").exists()
    assert run(source, dest, "--confirm").returncode == 1
    assert source.read_bytes() == original


@pytest.fixture
def images(tmp_path):
    source = tmp_path / "original"
    source.write_bytes(b"offline image")
    yield source, tmp_path / "recovered"
    assert source.read_bytes() == b"offline image"


@pytest.mark.parametrize("mode", ["rb", "r+b"])
def test_active_file_even_under_an_alias_is_busy(images, mode):
    source, dest = images
    alias = source.with_suffix(".alias")
    os.link(source, alias)
    with alias.open(mode):
        result = run(source, dest, "--confirm")
    assert result.returncode == 1 and "lease" in result.stderr
    assert not dest.exists()


def test_reject_links_and_nonregular_sources(images):
    source, dest = images
    link = source.with_suffix(".link")
    link.symlink_to(source)
    fifo = source.with_suffix(".fifo")
    os.mkfifo(fifo)
    for unsafe in (link, fifo, source.parent):
        result = run(unsafe, dest, "--confirm")
        assert result.returncode == 1 and "regular file" in result.stderr
    assert not dest.exists()


@pytest.mark.parametrize("command,reason", [("echo /dev/loop7", "loop device"), ("exit 1", "losetup")])
def test_loop_or_uncertain_probe_stops_before_copy(images, monkeypatch, command, reason):
    source, dest = images
    probe = source.parent / "losetup"
    probe.write_text(f"#!/bin/sh\n{command}\n")
    probe.chmod(0o700)
    monkeypatch.setenv("PATH", str(source.parent))
    result = run(source, dest, "--confirm")
    assert result.returncode == 1 and reason in result.stderr
    assert not dest.exists()


@pytest.mark.parametrize("failure", ["space", "lease break", "killed"])
def test_interrupted_copy_leaves_no_files(images, monkeypatch, failure):
    from helpers import repair_copy

    source, dest = images
    send = os.sendfile

    def interrupt(target, src, offset, size):
        assert send(target, src, offset, 1) == 1
        if failure == "space":
            raise OSError(errno.ENOSPC, "full")
        if failure == "killed":
            os.kill(os.getpid(), signal.SIGKILL)
        with pytest.raises(BlockingIOError):
            os.open(source, os.O_RDWR | os.O_NONBLOCK)
        return 1

    monkeypatch.setattr(os, "sendfile", interrupt)
    if failure == "killed":
        pid = os.fork()
        if pid == 0:
            try:
                repair_copy.repair_copy(source, dest)
            finally:
                os._exit(1)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == -signal.SIGKILL
    else:
        with pytest.raises(OSError if failure == "space" else RuntimeError):
            repair_copy.repair_copy(source, dest)
    assert list(source.parent.iterdir()) == [source]


@pytest.mark.parametrize("failure", [
    "repair", "sync", "dirty", "timeout", "mismatch", "checker error",
    "truncated", "collision", "source replaced",
])
def test_never_publish_uncertain_or_overwrite_existing(images, monkeypatch, failure):
    from helpers import repair_copy

    source, dest = images
    attempts = []

    def inspect(fd, deadline, *, repair=False):
        assert os.fstat(fd).st_nlink == 0
        attempts.append(repair)
        if len(attempts) == 1:
            assert os.pread(fd, 512, 0) == b"offline image"
            return dict(filesystem="vfat", outcome="dirty", rc=0)
        if repair:
            os.pwrite(fd, b"repaired", 0)
            if failure == "truncated":
                os.ftruncate(fd, 8)
            if failure == "sync":
                def full(fd):
                    raise OSError(errno.ENOSPC, "full")
                monkeypatch.setattr(os, "fsync", full)
            return dict(filesystem="vfat", outcome="checked", rc=8 if failure == "repair" else 1)
        if failure == "collision":
            dest.write_bytes(b"someone else's file")
        if failure == "source replaced":
            source.rename(source.with_suffix(".old"))
            source.write_bytes(b"offline image")
        return dict(filesystem="exfat" if failure == "mismatch" else "vfat",
                    outcome=failure if failure in ("dirty", "timeout") else "clean",
                    rc=1 if failure == "checker error" else 0)

    monkeypatch.setattr(repair_copy, "inspect_fd", inspect)
    with pytest.raises((RuntimeError, OSError)):
        repair_copy.repair_copy(source, dest)
    assert attempts == ([False, True] if failure in ("repair", "sync") else [False, True, False])
    if failure == "collision":
        assert dest.read_bytes() == b"someone else's file"
    elif failure == "source replaced":
        assert source.with_suffix(".old").read_bytes() == b"offline image"
        assert not dest.exists()
    else:
        assert list(source.parent.iterdir()) == [source]


def test_fat_recovery_salvages_an_orphan_chain(tmp_path):
    if not all(shutil.which(cmd) for cmd in ('mkfs.fat', 'fsck.vfat', 'blkid')):
        pytest.skip('requires dosfstools and blkid')
    source, dest = tmp_path / 'source.img', tmp_path / 'rescued.img'
    with source.open('wb') as image:
        image.truncate(16 * 1024 * 1024)
    subprocess.run(['mkfs.fat', '-F', '16', source], check=True)
    data = bytearray(source.read_bytes())
    sector = int.from_bytes(data[11:13], 'little')
    reserved = int.from_bytes(data[14:16], 'little')
    fat_length = int.from_bytes(data[22:24], 'little')
    for index in range(data[16]):
        cluster2 = (reserved + index * fat_length) * sector + 4
        data[cluster2:cluster2 + 2] = b'\xff\xff'
    root = (reserved + data[16] * fat_length) * sector
    payload = root + int.from_bytes(data[17:19], 'little') * 32
    data[payload:payload + 8] = b'footage!'
    source.write_bytes(data)
    result = run(source, dest, '--confirm')
    assert result.returncode == 0, result.stderr
    recovered = dest.read_bytes()
    assert source.read_bytes() == data
    assert recovered[root:root + 4] == b'FSCK'
    assert int.from_bytes(recovered[root + 26:root + 28], 'little') == 2
    assert recovered[payload:payload + 8] == b'footage!'


def test_dirty_exfat_copy_rescues_orphaned_data(tmp_path):
    if not all(shutil.which(cmd) for cmd in ('mkfs.exfat', 'fsck.exfat', 'blkid')):
        pytest.skip('requires exfatprogs and blkid')
    source, dest = tmp_path / 'source.img', tmp_path / 'rescued.img'
    with source.open('wb') as image:
        image.truncate(16 * 1024 * 1024)
    subprocess.run(['mkfs.exfat', source], check=True)
    data = bytearray(source.read_bytes())
    heap = int.from_bytes(data[88:92], 'little') << data[108]
    cluster_size = 1 << (data[108] + data[109])
    data[106] |= 2
    data[heap + 8] |= 1
    offset = heap + 64 * cluster_size
    data[offset:offset + 8] = b'footage!'
    source.write_bytes(data)
    result = run(source, dest, '--confirm')
    assert result.returncode == 0, result.stderr
    assert source.read_bytes() == data
    recovered = dest.read_bytes()
    assert 'LOST+FOUND'.encode('utf-16le') in recovered
    assert recovered[heap + 8] & 1
    assert recovered[offset:offset + 8] == b'footage!'
