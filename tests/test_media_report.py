import hashlib
import io
import json
import os
import stat
import struct
from array import array
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services import media_report as reader

CID = bytes.fromhex('5d5342') + b'private-card' + b'\x01'
PIN = hashlib.sha256(CID[:15]).hexdigest()


@pytest.fixture
def device(tmp_path, monkeypatch):
    sd = tmp_path / 'platform/mmc_host/mmc1/mmc1:aaaa/block/mmcblk0'
    nvme = tmp_path / 'pci0000:00/0000:01:00.0/nvme/nvme0/nvme0n1'
    for disk in (sd, nvme):
        disk.mkdir(parents=True)
        (disk / 'diskseq').write_text('7\n')
        (disk / 'dev').write_text('179:0' if disk == sd else '259:0')
    card = sd.parent.parent
    (card / 'type').write_text('SD')
    (card / 'cid').write_text(CID.hex())
    (nvme.parent / 'transport').write_text('pcie')
    page = array('B', bytes(512))
    node = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(179, 0))
    fake = Mock(wraps=os, open=Mock(return_value=42), close=Mock(), fstat=Mock(return_value=node),
                O_RDONLY=os.O_RDONLY, O_NOFOLLOW=os.O_NOFOLLOW, O_NONBLOCK=os.O_NONBLOCK,
                O_CLOEXEC=os.O_CLOEXEC)
    state = SimpleNamespace(sd=sd, nvme=nvme, card=card, page=page, node=node, os=fake,
                            seq=7, status=0, response=0x900, requests=[])

    def ioctl(fd, code, command):
        assert fd == 42
        state.requests.append(code)
        if code == 0x80081280:
            command[:] = struct.pack('<Q', state.seq)
            return 0
        ptr, length = page.buffer_info()
        assert length == 512
        if code == 0xc048b300:
            assert command == struct.pack('<16IQ', 0, 0, 56, 0x53420001, 0, 0, 0, 0,
                                          0x35, 512, 1, 0, 0, 0, 0, 0, ptr)
            struct.pack_into('<I', command, 16, state.response)
        else:
            assert code == 0xc0484e41
            assert command == struct.pack('<4IQQ10I', 2, 0xffffffff, 0, 0, 0, ptr, 0, 512,
                                          0x007f8002, 0, 0, 0, 0, 0, 0, 0)
        return state.status

    fake.uname = Mock(return_value=SimpleNamespace(machine='aarch64'))
    monkeypatch.setattr(reader.sys, 'platform', 'linux')
    monkeypatch.setattr(reader, 'SYS_DEVICES', tmp_path)
    monkeypatch.setattr(reader, 'os', fake)
    monkeypatch.setattr(reader, 'ioctl', ioctl)
    monkeypatch.setattr(reader, 'array', lambda *args: page)
    return state


def test_card_read_only_matches_pin_and_returns_only_remaining_percent(device, monkeypatch, capsysbinary):
    device.page[:32] = array('B', b'Swissbit' + bytes(8) + CID[:15] + b'\xff')
    device.page[80] = 85
    monkeypatch.setattr(reader.sys, 'stdin', io.StringIO(json.dumps([str(device.sd), '7', PIN])))
    reader.main()
    assert capsysbinary.readouterr() == (b'\x55', b'')
    device.os.open.assert_called_once_with('/dev/mmcblk0',
                                            os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    assert device.requests == [0x80081280, 0xc048b300]
    device.os.close.assert_called_once_with(42)


def test_nvme_retains_events_and_preserves_saturated_usage(device):
    device.node.st_rdev = os.makedev(259, 0)
    device.page[:6] = array('B', [3, 38, 1, 96, 10, 255])
    assert reader.read_report(device.nvme, '7', None) == bytes([255, 3])
    assert device.requests == [0x80081280, 0xc0484e41]
    device.os.close.assert_called_once_with(42)


@pytest.mark.parametrize('bad', ['type', 'cid', 'vendor', 'pin', 'bridge', 'partition', 'generation',
                                 'outside', 'missing', 'wrong_protocol'])
def test_unverified_card_never_opened(device, bad):
    path = device.sd
    pin = PIN
    if bad == 'type':
        (device.card / 'type').write_text('MMC')
    if bad == 'cid':
        (device.card / 'cid').write_text(CID[:15].hex())
    if bad == 'vendor':
        other = b'\0' + CID[1:]
        (device.card / 'cid').write_text(other.hex())
        pin = hashlib.sha256(other[:15]).hexdigest()
    if bad == 'pin':
        pin = 'b' * 64
    if bad == 'bridge':
        root = reader.SYS_DEVICES
        (root / 'platform').rename(root / 'usb2')
        path = root / 'usb2' / path.relative_to(root / 'platform')
    if bad == 'partition':
        path = path / 'mmcblk0p1'
        path.mkdir()
    if bad == 'generation':
        (path / 'diskseq').write_text('8')
    if bad == 'outside':
        reader.SYS_DEVICES = path / 'nested'
    if bad == 'missing':
        (device.card / 'cid').unlink()
    if bad == 'wrong_protocol':
        pin = None
    assert reader.read_report(path, '7', pin) == b''
    device.os.open.assert_not_called()
    assert not device.requests


@pytest.mark.parametrize('parent,rca', [('spi_master/spi0/spi0.0', '0000'), ('platform', '0000'),
                                        ('spi_master/spi0/spi0.0', 'aaaa')])
def test_spi_or_unassigned_card_never_opened(device, parent, rca):
    card = reader.SYS_DEVICES / parent / 'mmc_host/mmc1' / f'mmc1:{rca}'
    card.parent.mkdir(parents=True, exist_ok=True)
    device.card.rename(card)
    assert reader.read_report(card / 'block/mmcblk0', '7', PIN) == b''
    device.os.open.assert_not_called()
    assert not device.requests


def test_unsupported_abi_never_opens_device(device):
    device.os.uname.return_value.machine = 'armv7l'
    assert reader.read_report(device.sd, '7', PIN) == b''
    device.os.open.assert_not_called()


def test_non_pcie_never_opened(device):
    (device.nvme.parent / 'transport').write_text('tcp')
    assert reader.read_report(device.nvme, '7', None) == b''
    device.os.open.assert_not_called()


@pytest.mark.parametrize('bad', ['file', 'dev', 'seq'])
def test_descriptor_must_match_before_read(device, bad):
    if bad == 'file':
        device.node.st_mode = stat.S_IFREG
    if bad == 'dev':
        device.node.st_rdev = os.makedev(179, 1)
    if bad == 'seq':
        device.seq = 8
    assert reader.read_report(device.sd, '7', PIN) == b''
    assert device.requests == ([0x80081280] if bad == 'seq' else [])
    device.os.close.assert_called_once_with(42)


@pytest.mark.parametrize('failure', ['magic', 'cid', 'percent', 'status', 'r1', 'replacement'])
def test_bad_card_reply_is_unknown(device, failure, monkeypatch):
    device.page[:32] = array('B', b'Swissbit' + bytes(8) + CID)
    if failure == 'magic':
        device.page[0] = 0
    if failure == 'cid':
        device.page[30] ^= 1
    if failure == 'percent':
        device.page[80] = 101
    if failure == 'status':
        device.status = 1
    if failure == 'r1':
        device.response |= 1 << 22
    if failure == 'replacement':
        original = reader.ioctl

        def replace(*args):
            result = original(*args)
            (device.sd / 'diskseq').write_text('8')
            return result

        monkeypatch.setattr(reader, 'ioctl', replace)
    assert reader.read_report(device.sd, '7', PIN) == b''
    assert device.requests == [0x80081280, 0xc048b300]


@pytest.mark.parametrize('data,status', [([0] * 6, 0), ([0, 0, 0, 101, 5, 1], 0),
                                        ([0x40, 0, 0, 100, 5, 1], 0),
                                        ([0, 0, 0, 100, 101, 1], 0), ([0, 0, 0, 100, 10, 1], 1)])
def test_malformed_or_failed_smart_log_is_unknown(device, data, status):
    device.node.st_rdev = os.makedev(259, 0)
    device.page[:6] = array('B', data)
    device.status = status
    assert reader.read_report(device.nvme, '7', None) == b''
    assert device.requests == [0x80081280, 0xc0484e41]


@pytest.mark.parametrize('error', [PermissionError, FileNotFoundError, TimeoutError, InterruptedError])
def test_failure_never_echoes_private_data(device, monkeypatch, capsysbinary, error):
    device.os.open.side_effect = error('private')
    monkeypatch.setattr(reader.sys, 'stdin', io.StringIO(json.dumps([str(device.sd), '7', PIN])))
    reader.main()
    device.os.open.assert_called_once()
    assert capsysbinary.readouterr() == (b'', b'')
