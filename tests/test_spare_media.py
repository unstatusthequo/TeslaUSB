"""Exercise the offline CLI against synthetic sysfs and mock block I/O only."""
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_spare_media as check
sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux block I/O")


ARGS = ["--confirm-spare", "/dev/mmcblk0"]


@pytest.fixture
def card(tmp_path, monkeypatch):
    disk = tmp_path / "sys/devices/pci0000:00/0000:00:12.0/mmc_host/mmc0/mmc0:1234/block/mmcblk0"
    partition = disk / "mmcblk0p1"
    for directory in ("sys/dev/block", "sys/block/loop0", "sys/class", "sys/kernel/config",
                      "etc/systemd/system", "proc/self", "sys/module"):
        (tmp_path / directory).mkdir(parents=True)
    (tmp_path / "sys/dev/block/179:0").symlink_to(disk)
    (tmp_path / "proc/self/mountinfo").write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n")
    (partition / "holders").mkdir(parents=True)
    (disk / "holders").mkdir()
    (disk / "device").symlink_to(disk.parents[1])
    (disk / "device/type").write_text("SD\n")
    (disk / "dev").write_text("179:0\n")
    (disk / "diskseq").write_text("77\n")
    (disk / "ro").write_text("1\n")
    (disk / "inflight").write_text("0 0\n")
    (partition / "dev").write_text("179:1\n")
    (partition / "partition").write_text("1\n")

    io = SimpleNamespace(
        major=os.major, minor=os.minor, O_RDONLY=os.O_RDONLY, O_EXCL=os.O_EXCL,
        O_NOFOLLOW=os.O_NOFOLLOW, O_DIRECT=os.O_DIRECT,
    )
    for name in ("uname", "lstat", "fstat", "open", "readv", "close"):
        setattr(io, name, Mock())
    io.uname.return_value = SimpleNamespace(sysname="Linux", machine="x86_64")
    io.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(179, 0))
    io.fstat.return_value = io.lstat.return_value
    io.open.return_value = 123
    io.readv.return_value = 1024 * 1024
    io.close.return_value = None
    monkeypatch.setattr(check, "ROOT", tmp_path)
    monkeypatch.setattr(check, "os", io)
    monkeypatch.setattr(check, "ioctl", Mock(return_value=(77).to_bytes(8, "little")))
    monkeypatch.setattr(check, "monotonic", Mock(side_effect=[1, 3]))
    return SimpleNamespace(io=io, disk=disk, root=tmp_path)


def test_reads_only_confirmed_spare(card, capsys):
    def read(fd, buffers):
        assert fd == 123
        assert len(buffers) == 1 and len(buffers[0]) == 1024 * 1024
        return len(buffers[0])

    card.io.readv.side_effect = read
    assert check.main(ARGS) == 0
    card.io.open.assert_called_once_with(
        card.root / "dev/mmcblk0", os.O_RDONLY | os.O_EXCL | os.O_NOFOLLOW | os.O_DIRECT
    )
    assert card.io.readv.call_count == 16
    card.io.close.assert_called_once_with(123)
    assert capsys.readouterr().out == "Sequential read (16 MiB): 8.0 MiB/s\n"


@pytest.mark.parametrize("args", [
    [], [ARGS[1]], ["--confirm", ARGS[1]], [*ARGS, "extra"],
    [ARGS[0], "/dev/sda"], [ARGS[0], "/dev/mmcblk0p1"], [ARGS[0], "/dev/loop0"],
    [ARGS[0], "/private/spare.img"], [ARGS[0], "/dev/mmcblk0/../mmcblk1"],
])
def test_requires_explicit_whole_sd(card, args, capsys):
    assert check.main(args) == 2
    card.io.open.assert_not_called()
    assert "/private/" not in capsys.readouterr().err


@pytest.mark.parametrize("marker", [
    "sys/block/loop0/loop", "sys/class/udc", "sys/kernel/config/usb_gadget", "sys/module/g_mass_storage",
    "etc/systemd/system/teslausb-safe-mode.service",
])
def test_gadget_or_installed_host(card, marker):
    (card.root / marker).mkdir()
    assert check.main(ARGS) == 1
    card.io.open.assert_not_called()


@pytest.mark.parametrize("host", [("Linux", "aarch64"), ("Darwin", "x86_64")])
def test_wrong_host(card, host):
    card.io.uname.return_value = SimpleNamespace(sysname=host[0], machine=host[1])
    assert check.main(ARGS) == 1
    card.io.open.assert_not_called()


@pytest.mark.parametrize("mode,major", [(stat.S_IFLNK, 179), (stat.S_IFREG, 179), (stat.S_IFBLK, 7)])
def test_wrong_node(card, mode, major):
    card.io.lstat.return_value = SimpleNamespace(st_mode=mode, st_rdev=os.makedev(major, 0))
    assert check.main(ARGS) == 1
    card.io.open.assert_not_called()


@pytest.mark.parametrize("path,value", [
    ("device/type", "MMC"), ("ro", "0"), ("dev", "179:1"), ("diskseq", None),
    ("inflight", "1 0"), ("mmcblk0p1/partition", None), ("mmcblk0p1/dev", ""),
    ("holders/dm-0", ""), ("mmcblk0p1/holders/dm-1", ""),
])
def test_unavailable_or_unsafe_media(card, path, value):
    target = card.disk / path
    if value is None:
        target.unlink()
    else:
        target.write_text(value)
    assert check.main(ARGS) == 1
    card.io.open.assert_not_called()


@pytest.mark.parametrize("mount", ["", "1 0 179:0 / / rw - ext4 disk rw", "2 1 179:1 / /mnt ro - ext4 part ro"])
def test_mounted_or_unknown(card, mount):
    (card.root / "proc/self/mountinfo").write_text(mount)
    assert check.main(ARGS) == 1
    card.io.open.assert_not_called()


def test_usb_reader(card):
    controller = card.disk.parents[4]
    alternate = controller.with_name("usb1")
    controller.rename(alternate)
    controller.symlink_to(alternate)
    assert check.main(ARGS) == 1
    card.io.open.assert_not_called()


def test_exclusive_access_denied(card, capsys):
    card.io.open.side_effect = OSError("busy /dev/mmcblk0")
    assert check.main(ARGS) == 1
    card.io.open.assert_called_once()
    card.io.readv.assert_not_called()
    assert "/dev/" not in capsys.readouterr().err


@pytest.mark.parametrize("race", ["sequence", "node", "lock", "ioctl"])
def test_changed_during_open(card, race):
    if race == "sequence":
        check.ioctl.return_value = (78).to_bytes(8, "little")
    elif race == "node":
        card.io.fstat.return_value = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(179, 1))
    elif race == "lock":
        def unlock(*args):
            (card.disk / "ro").write_text("0")
            return 123
        card.io.open.side_effect = unlock
    else:
        check.ioctl.side_effect = OSError()
    assert check.main(ARGS) == 1
    card.io.readv.assert_not_called()
    card.io.close.assert_called_once_with(123)


@pytest.mark.parametrize("failure", [KeyboardInterrupt(), OSError("private metadata"), 4096])
def test_failed_read_releases_device_and_allows_retry(card, capsys, failure):
    card.io.readv.side_effect = [1024 * 1024, failure]
    check.monotonic.side_effect = [0, 1, 3]
    assert check.main(ARGS) == 1
    card.io.close.assert_called_once_with(123)
    output = capsys.readouterr()
    assert not output.out and "private" not in output.err
    card.io.readv.side_effect = None
    assert check.main(ARGS) == 0
    assert card.io.close.call_count == 2


def test_discards_result_if_card_changes(card, capsys):
    def swap(*args):
        (card.disk / "diskseq").write_text("78")
        return 1024 * 1024

    card.io.readv.side_effect = swap
    assert check.main(ARGS) == 1
    card.io.close.assert_called_once_with(123)
    assert not capsys.readouterr().out
