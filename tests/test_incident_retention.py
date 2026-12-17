import base64
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
import hashlib
import io
import json
from pathlib import Path

import pytest

import retain_incident as cli
from services import incident_vault as vault
from test_incident_export import archive, export, sealed


class Bucket:
    """A disposable version store. No SDK, credentials or network."""

    def __init__(self):
        self.data = None
        self.calls = []
        self.override = {}
        self.failure = None

    def head_bucket(self, **args):
        return dict(BucketRegion='us-east-1')

    def list_object_versions(self, **args):
        self.calls.append(('list', args))
        if self.failure == 'offline':
            raise ConnectionError('offline')
        listing = dict(Name=args['Bucket'], Prefix=args['Prefix'], IsTruncated=False)
        if self.data is not None:
            listing['Versions'] = [dict(Key=self.key, VersionId='v1')]
        return listing

    def put_object(self, **args):
        self.calls.append(('put', args))
        if self.failure == 'expired':
            raise PermissionError('ExpiredToken private details')
        if self.data is not None and args.get('IfNoneMatch') == '*':
            raise PermissionError('overwrite refused')
        self.data = args['Body'].read()
        self.key = args['Key']
        self.locked = args['ObjectLockMode'] == 'COMPLIANCE'
        self.until = args['ObjectLockRetainUntilDate']
        assert args['ChecksumSHA256'] == base64.b64encode(hashlib.sha256(self.data).digest()).decode()
        if self.failure == 'lost reply':
            raise TimeoutError()
        return dict(VersionId='v1')

    def delete_version(self, version):
        assert version == 'v1'
        if self.locked and self.until > datetime.now(timezone.utc):
            raise PermissionError('retained')
        self.data = None

    def get_object(self, **args):
        self.calls.append(('get', args))
        assert args['Key'] == self.key
        assert args['VersionId'] == 'v1' and args['ChecksumMode'] == 'ENABLED'
        result = dict(ResponseMetadata=dict(HTTPHeaders=dict(date=formatdate(usegmt=True))),
                      VersionId='v1', Body=io.BytesIO(self.data), ContentLength=len(self.data),
                      ChecksumSHA256=base64.b64encode(hashlib.sha256(self.data).digest()).decode(),
                      ObjectLockMode='COMPLIANCE', ObjectLockRetainUntilDate=self.until)
        result.update(self.override)
        return result


@pytest.fixture
def copy(sealed, capsys, monkeypatch):
    package = export(sealed, capsys)
    path = Path(package['path'])
    remote = Bucket()
    until = (datetime.now(timezone.utc) + timedelta(days=10)).strftime('%Y-%m-%dT%H:%M:%SZ')
    flags = ['--bucket', 'example-copy', '--owner', '123456789012', '--region', 'us-east-1',
             '--until', until, '--public-key', sealed['public_key'], '--sha256', package['artifact_sha256']]
    store = ['store', str(path), *flags]
    monkeypatch.setattr(cli, '_client', lambda region: pytest.fail('preview contacted AWS'))
    assert cli.main(store) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan['until'] == until and plan['owner'] == '123456789012'
    assert 'charges' in plan['cost'] and 'delete' in plan['control']
    assert plan['status'] == 'preview' and plan['bytes'] == path.stat().st_size
    monkeypatch.setattr(cli, '_client', lambda region: nullcontext(remote))
    return remote, store + ['--confirm', plan['confirm']], flags, package


@pytest.mark.parametrize('failure', ['offline', 'expired', 'lost reply'])
def test_retry(copy, sealed, capsys, failure):
    remote, store, _, package = copy
    remote.failure = failure
    assert cli.main(store) == 1
    output = capsys.readouterr()
    assert not output.out and 'private details' not in output.err
    assert vault.verify(sealed['id'], sealed['public_key'], package['head'])['state'] == 'protected'
    remote.failure = None
    assert cli.main(store) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt['status'] == 'immutable' and receipt['version'] == 'v1'
    assert receipt['sha256'] == package['artifact_sha256']
    assert receipt['id'] == sealed['id'] and receipt['previous'] == sealed['evidence']['head']
    assert remote.data == Path(package['path']).read_bytes()
    puts = [args for op, args in remote.calls if op == 'put']
    assert len(puts) == (2 if failure == 'expired' else 1)
    assert puts[-1]['IfNoneMatch'] == '*' and remote.locked
    assert all(args['ExpectedBucketOwner'] == '123456789012' and args['Bucket'] == 'example-copy'
               for _, args in remote.calls)


@pytest.mark.parametrize('flag,value', [
    ('--owner', '999999999999'), ('--bucket', 'other-copy'), ('--region', 'us-west-2'),
    ('--until', '2099-12-31T12:00:00Z'), ('--until', '2000-01-01T00:00:00Z'),
    ('--public-key', 'a' * 64), ('--sha256', 'b' * 64), ('--confirm', 'yes'),
])
def test_consent_bound_to_plan(copy, flag, value, capsys):
    remote, store, _, _ = copy
    store[store.index(flag) + 1] = value
    assert cli.main(store) == 1
    assert not capsys.readouterr().out and not remote.calls


def test_attempted_overwrite_and_restore_without_pi(copy, capsys, tmp_path, monkeypatch):
    remote, store, flags, package = copy
    assert cli.main(store) == 0
    receipt = json.loads(capsys.readouterr().out)
    source = Path(package['path'])
    expected = source.read_bytes()
    assert remote.data == expected
    with pytest.raises(PermissionError, match='overwrite refused'):
        remote.put_object(Key=remote.key, Body=io.BytesIO(b'changed'), IfNoneMatch='*')
    with pytest.raises(PermissionError, match='retained'):
        remote.delete_version(receipt['version'])

    source.rename(tmp_path / 'unavailable')
    monkeypatch.setattr(vault, '_session', lambda: pytest.fail('accessed vault'))
    destination = tmp_path / 'recovered.zip'
    restore = ['restore', str(destination), *flags, '--version', receipt['version']]
    remote.calls.clear()
    assert cli.main(restore) == 0
    restored = json.loads(capsys.readouterr().out)
    assert restored['status'] == 'immutable'
    assert restored['observed_until'] == receipt['until'] and restored['observed_mode'] == 'COMPLIANCE'
    assert destination.read_bytes() == expected and destination.stat().st_mode & 0o077 == 0
    assert cli.main(restore) == 1
    assert [op for op, _ in remote.calls] == ['get']
    assert destination.read_bytes() == expected


@pytest.mark.parametrize('override', [
    dict(ResponseMetadata={}),
    dict(ResponseMetadata=dict(HTTPHeaders=dict(date='Wed, 01 Jan 2100 00:00:00 GMT'))),
    dict(ObjectLockMode=None), dict(ObjectLockMode='GOVERNANCE'),
    dict(ObjectLockRetainUntilDate=None),
    dict(ObjectLockRetainUntilDate=datetime(2000, 1, 1, tzinfo=timezone.utc)),
])
def test_restore_does_not_imply_retention(copy, capsys, tmp_path, override):
    remote, store, flags, _ = copy
    remote.override = override
    assert cli.main(store) == 1
    assert not capsys.readouterr().out
    destination = tmp_path / 'verified.zip'
    assert cli.main(['restore', str(destination), *flags, '--version', 'v1']) == 0
    assert destination.read_bytes() == remote.data
    assert json.loads(capsys.readouterr().out)['status'] == 'restored_only'


@pytest.mark.parametrize('fault', ['version', 'checksum', 'truncated', 'corrupt', 'no space'])
def test_invalid_restore_never_published(copy, tmp_path, capsys, fault, monkeypatch):
    remote, store, flags, _ = copy
    assert cli.main(store) == 0
    capsys.readouterr()
    if fault == 'no space':
        def no_space(fd):
            raise OSError('disk full')
        monkeypatch.setattr(cli.os, 'fsync', no_space)
    else:
        remote.override = {
            'version': dict(VersionId='v2'),
            'checksum': dict(ChecksumSHA256=None),
            'truncated': dict(Body=io.BytesIO(remote.data[:-1])),
            'corrupt': dict(Body=io.BytesIO(b'x' + remote.data[1:])),
        }[fault]
    before = set(tmp_path.iterdir())
    assert cli.main(['restore', str(tmp_path / 'bad.zip'), *flags, '--version', 'v1']) == 1
    assert not capsys.readouterr().out
    assert set(tmp_path.iterdir()) == before


@pytest.mark.parametrize('history', [
    dict(IsTruncated=None), dict(IsTruncated=True), dict(DeleteMarkers=[dict(VersionId='gone')]),
    dict(Versions=[dict(Key='wrong', VersionId='v2')]), dict(Versions=[{}, {}]),
])
def test_ambiguous_history_blocks_write(copy, capsys, history, monkeypatch):
    remote, store, _, _ = copy
    def listing(**args):
        result = dict(Name=args['Bucket'], Prefix=args['Prefix'], IsTruncated=False)
        result.update(history)
        return result

    monkeypatch.setattr(remote, 'list_object_versions', listing)
    assert cli.main(store) == 1
    assert not remote.calls and not capsys.readouterr().out


def test_wrong_region_blocks_upload(copy, monkeypatch):
    remote, store, _, _ = copy
    monkeypatch.setattr(remote, 'head_bucket', lambda **kwargs: dict(BucketRegion='us-west-2'))
    assert cli.main(store) == 1
    assert not remote.calls


def test_no_snapshot_space_leaves_originals_protected(copy, sealed, monkeypatch):
    remote, store, _, package = copy
    expected = Path(package['path']).read_bytes()

    def full():
        raise OSError('disk full')

    monkeypatch.setattr(cli.tempfile, 'TemporaryFile', full)
    assert cli.main(store) == 1
    assert not remote.calls and Path(package['path']).read_bytes() == expected
    assert vault.verify(sealed['id'], sealed['public_key'], package['head'])['state'] == 'protected'


def test_race_does_not_replace_existing_restore(copy, tmp_path, monkeypatch):
    remote, store, flags, _ = copy
    assert cli.main(store) == 0
    destination = tmp_path / 'restore.zip'
    fetch = remote.get_object

    def race(**args):
        destination.write_bytes(b'keep')
        return fetch(**args)

    monkeypatch.setattr(remote, 'get_object', race)
    assert cli.main(['restore', str(destination), *flags, '--version', 'v1']) == 1
    assert destination.read_bytes() == b'keep'
