"""Preview, retain or restore one signed incident ZIP on the owner's computer."""

import argparse
import base64
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time

import verify_incident
from services.incident_evidence import encode

UTC = timezone.utc
STAMP = '%Y-%m-%dT%H:%M:%SZ'
MAX_BYTES = 5 * 1024**3


class RetentionError(ValueError):
    """Only fixed, operator-safe messages may cross the CLI boundary."""


@dataclass(frozen=True)
class Copy:
    bucket: str
    owner: str
    region: str
    until: datetime
    sha256: str
    public_key: str

    @property
    def key(self):
        return f'teslausb/incidents/{self.sha256}.zip'

    @property
    def destination(self):
        return dict(Bucket=self.bucket, ExpectedBucketOwner=self.owner)

    @property
    def checksum(self):
        return base64.b64encode(bytes.fromhex(self.sha256)).decode()

    def identity(self):
        return dict(bucket=self.bucket, owner=self.owner, region=self.region, key=self.key,
                    until=self.until.strftime(STAMP), sha256=self.sha256, public_key=self.public_key)

    def verify(self, stream):
        result = verify_incident.verify(stream, self.public_key)
        if result['artifact_sha256'] != self.sha256:
            raise RetentionError('ZIP differs from the saved export digest')
        manifest = result['manifest']
        return dict(id=manifest['id'], previous=manifest['previous'],
                    bytes=os.fstat(stream.fileno()).st_size, **self.identity())


@contextmanager
def _client(region):
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        session = boto3.Session()
        if region not in session.get_available_regions('s3'):
            raise RetentionError('use a standard AWS region')
        config = Config(ignore_configured_endpoint_urls=True, retries={'total_max_attempts': 1})
        with closing(session.client('s3', region_name=region, config=config)) as client:
            yield client
    except (BotoCoreError, ClientError) as error:
        if isinstance(error, ClientError) and error.response.get('Error', {}).get('Code') in (
                'PreconditionFailed', 'ConditionalRequestConflict'):
            raise RetentionError('concurrent change, inspect version history before retrying') from error
        raise OSError('AWS request failed') from error


def _transfer(source, target, length):
    if type(length) is not int or not 0 < length <= MAX_BYTES:
        raise RetentionError('invalid ZIP length')
    while length:
        chunk = source.read(min(length, verify_incident.CHUNK))
        if not chunk:
            raise RetentionError('short ZIP')
        target.write(chunk)
        length -= len(chunk)
    if source.read(1):
        raise RetentionError('unexpected trailing data')
    target.flush()
    target.seek(0)


def _preview(copy, stream):
    plan = copy.verify(stream)
    plan.update(status='preview', mode='COMPLIANCE', transfer_bytes=2 * plan['bytes'],
                control='The listed AWS account controls access. Even root cannot delete this '
                        'version or shorten its lock before the UTC deadline. New versions and '
                        'delete markers can hide it. Expiry does not delete it.',
                cost='AWS charges for storage through expiry and until removal, requests, '
                     'and applicable data transfer. Budget for a full upload and download. '
                     'Check https://aws.amazon.com/s3/pricing/ for your region.',
                privacy='The ZIP is unencrypted and may include location and telemetry.')
    plan['confirm'] = hashlib.sha256(encode(plan)).hexdigest()
    days = (copy.until - datetime.now(UTC)).total_seconds() / 86400
    plan['days_remaining'] = round(days, 4)
    plan['storage_gib_days_to_expiry'] = round(days * plan['bytes'] / 1024**3, 6)
    return plan


def _retain(client, copy, stream):
    bucket = client.head_bucket(**copy.destination)
    if bucket.get('BucketRegion') != copy.region:
        raise RetentionError('bucket region differs from preview')
    listing = client.list_object_versions(**copy.destination, Prefix=copy.key, MaxKeys=2)
    versions = listing.get('Versions', [])
    if (listing.get('IsTruncated') is not False or listing.get('Name') != copy.bucket
            or listing.get('Prefix') != copy.key or listing.get('DeleteMarkers') or len(versions) > 1):
        raise RetentionError('ambiguous version history, identify the exact version and use restore')
    if versions:
        if versions[0].get('Key') != copy.key:
            raise RetentionError('unexpected object in version history, inspect the bucket before retrying')
        return versions[0].get('VersionId')

    if copy.until <= datetime.now(UTC):
        raise RetentionError('retention deadline has passed')
    stream.seek(0)
    response = client.put_object(**copy.destination, Key=copy.key, Body=stream, IfNoneMatch='*',
                                 ChecksumAlgorithm='SHA256', ChecksumSHA256=copy.checksum,
                                 ObjectLockMode='COMPLIANCE',
                                 ObjectLockRetainUntilDate=copy.until)
    return response.get('VersionId')


def _version(value):
    if not isinstance(value, str) or not value.strip() or value == 'null':
        raise RetentionError('missing version ID, inspect version history before retrying')
    return value


def _before_deadline(date, deadline, elapsed):
    if not isinstance(date, str):
        return False
    try:
        observed = parsedate_to_datetime(date)
        return (format_datetime(observed, usegmt=True) == date
                and (deadline - observed).total_seconds() > elapsed)
    except (ValueError, TypeError, OverflowError):
        return False


def _read_back(client, copy, version, stream):
    started = time.monotonic()
    response = client.get_object(**copy.destination, Key=copy.key, VersionId=version, ChecksumMode='ENABLED')
    with closing(response['Body']) as body:
        if response.get('VersionId') != version or response.get('ChecksumSHA256') != copy.checksum:
            raise RetentionError('version or checksum mismatch')
        _transfer(body, stream, response.get('ContentLength'))
    receipt = copy.verify(stream)
    mode = response.get('ObjectLockMode')
    deadline = response.get('ObjectLockRetainUntilDate')
    date = response.get('ResponseMetadata', {}).get('HTTPHeaders', {}).get('date')
    checked = datetime.now(UTC)
    enforced = (mode == 'COMPLIANCE' and deadline == copy.until and copy.until > checked
                and _before_deadline(date, copy.until, time.monotonic() - started))
    return dict(receipt, version=version, status='immutable' if enforced else 'restored_only',
                observed_mode=mode, observed_until=deadline.astimezone(UTC).strftime(STAMP) if deadline else None,
                checked_at=checked.strftime(STAMP))


def _store(copy, path, confirm):
    if copy.until <= datetime.now(UTC):
        raise RetentionError('retention deadline has passed')
    with tempfile.TemporaryFile() as snapshot:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise RetentionError('expected a regular ZIP')
            _transfer(source, snapshot, info.st_size)
        plan = _preview(copy, snapshot)
        if confirm is None:
            return plan
        if confirm != plan['confirm']:
            raise RetentionError('preview no longer matches')
        with _client(copy.region) as client:
            version = _version(_retain(client, copy, snapshot))
            try:
                snapshot.seek(0)
                snapshot.truncate()
                receipt = _read_back(client, copy, version, snapshot)
            except (Exception, KeyboardInterrupt):
                print(json.dumps(dict(copy.identity(), version=version, status='unverified')), flush=True)
                raise
            if receipt['status'] != 'immutable':
                receipt['status'] = 'retention_unverified'
            return receipt


def _restore(copy, path, version):
    if os.path.lexists(path):
        raise RetentionError('choose a new output name')
    version = _version(version)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.teslausb-restore-') as output:
        with _client(copy.region) as client:
            receipt = _read_back(client, copy, version, output)
        os.fsync(output.fileno())
        os.link(output.name, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('action', choices=['store', 'restore'])
    parser.add_argument('path', type=Path, help='signed ZIP to store or new file to restore')
    for flag in ('bucket', 'owner', 'region', 'until', 'sha256', 'public-key'):
        parser.add_argument('--' + flag, required=True)
    parser.add_argument('--confirm', help='store only, digest from the offline preview')
    parser.add_argument('--version', help='restore only, exact S3 version ID')
    args = parser.parse_args(argv)
    if args.action == 'restore' and (not args.version or args.confirm is not None):
        parser.error('restore requires --version and forbids --confirm')
    if args.action == 'store' and args.version is not None:
        parser.error('store does not take --version')
    if (not re.fullmatch('[0-9]{12}', args.owner)
            or not re.fullmatch('[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', args.bucket)
            or not re.fullmatch('[a-z0-9-]+', args.region)
            or not re.fullmatch('[0-9a-f]{64}', args.public_key)
            or not re.fullmatch('[0-9a-f]{64}', args.sha256)):
        parser.error('check the AWS account, bucket, region, public key and saved SHA-256')
    try:
        until = datetime.strptime(args.until, STAMP).replace(tzinfo=UTC)
        copy = Copy(args.bucket, args.owner, args.region, until, args.sha256, args.public_key)
        if args.action == 'store':
            result = _store(copy, args.path, args.confirm)
        else:
            result = _restore(copy, args.path, args.version)
    except RetentionError as error:
        print(f'Copy unverified. Keep originals. {error}.', file=sys.stderr)
        return 1
    except ImportError:
        print('Install boto3 on the owner computer for AWS access.', file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError):
        if args.action == 'store' and args.confirm is None:
            print('Preview failed. Check the ZIP, digest, key, free space and future UTC deadline.',
                  file=sys.stderr)
        else:
            print('Copy unverified. Keep originals. Check inputs, storage, network, credentials and '
                  'version history before retrying. A paid lock may already exist.', file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    if result['status'] == 'retention_unverified':
        print('Keep originals. Save the version ID and check retention permissions and deadline.', file=sys.stderr)
        return 1
    if result['status'] == 'restored_only':
        print('ZIP restored. Retention unverified.', file=sys.stderr)
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
