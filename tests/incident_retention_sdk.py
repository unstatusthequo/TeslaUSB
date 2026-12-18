"""Run with python -I tests/incident_retention_sdk.py in a workstation environment with boto3."""

import base64
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import boto3
from botocore import UNSIGNED
from botocore.awsrequest import AWSResponse
from botocore.exceptions import ReadTimeoutError
from urllib3.response import HTTPResponse


class PortableRecovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.enterContext(patch.dict(os.environ, {
            'HOME': str(self.root), 'AWS_EC2_METADATA_DISABLED': 'true',
            'AWS_ENDPOINT_URL_S3': 'https://unexpected.invalid',
        }, clear=True))
        for target, name in [(socket, 'getaddrinfo'), (socket.socket, 'connect'), (socket.socket, 'connect_ex')]:
            self.enterContext(patch.object(target, name, side_effect=AssertionError('network blocked')))
        session = boto3.Session()
        session.events.register('choose-signer.s3', lambda **kwargs: UNSIGNED)
        session.events.register('before-send.s3', self.respond)
        self.enterContext(patch.object(boto3, 'Session', return_value=session))
        self.calls = []
        self.fault = None
        self.provider_date = None
        self.source = self.root / 'synthetic.zip'
        seed = evidence.generate()
        item = dict(member='originals/000.mp4', size=4, sha256=hashlib.sha256(b'test').hexdigest())
        manifest = dict(version=1, id='a' * 80, previous='b' * 64, items=[item])
        with self.source.open('w+b') as stream:
            with zipfile.ZipFile(stream, 'w') as package:
                package.comment = b'0' * checker.SIGNATURE_ENVELOPE_SIZE
                package.writestr('manifest.json', evidence.encode(manifest))
                package.writestr(item['member'], b'test')
            checker.seal(stream, seed)
        self.data = self.source.read_bytes()
        self.digest = hashlib.sha256(self.data)
        self.until = (datetime.now(timezone.utc) + timedelta(days=10)).strftime(cli.STAMP)
        self.flags = ['--bucket', 'synthetic-test', '--owner', '123456789012', '--region', 'us-east-1',
                      '--public-key', evidence.public(seed), '--sha256', self.digest.hexdigest(),
                      '--until', self.until]
        self.store = ['store', str(self.source), *self.flags]
        self.preview = self.invoke(self.store, 0)
        self.store.extend(['--confirm', self.preview['confirm']])
        self.assertEqual(self.calls, [])

    def invoke(self, args, expected):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = cli.main(args)
        self.assertEqual(code, expected, errors.getvalue())
        self.assertNotIn('private details', errors.getvalue() + output.getvalue())
        return json.loads(output.getvalue()) if output.getvalue() else None

    def respond(self, request, **kwargs):
        self.calls.append(request.method)
        self.assertTrue(request.url.startswith(('https://synthetic-test.s3.amazonaws.com/',
                                                'https://synthetic-test.s3.us-east-1.amazonaws.com/')))
        self.assertEqual(request.headers['x-amz-expected-bucket-owner'], b'123456789012')
        headers = {'date': formatdate(usegmt=True)}
        status, body = 200, b''
        checksum = base64.b64encode(self.digest.digest())
        if request.method == 'HEAD':
            headers['x-amz-bucket-region'] = 'us-east-1'
        elif 'versions' in request.url:
            body = (f'<ListVersionsResult><Name>synthetic-test</Name><Prefix>{self.preview["key"]}</Prefix>'
                    '<IsTruncated>false</IsTruncated></ListVersionsResult>').encode()
        elif request.method == 'PUT':
            self.assertEqual(request.headers['If-None-Match'], b'*')
            self.assertEqual(request.headers['x-amz-object-lock-mode'], b'COMPLIANCE')
            self.assertEqual(request.headers['x-amz-checksum-sha256'], checksum)
            self.assertEqual(request.body.read(), self.data)
            if self.fault == 'conflict':
                status = 412
                body = b'<Error><Code>PreconditionFailed</Code><Message>private details</Message></Error>'
            else:
                headers['x-amz-version-id'] = 'v1'
        else:
            self.assertIn(self.preview['key'] + '?versionId=v1', request.url)
            self.assertEqual(request.headers['x-amz-checksum-mode'], b'ENABLED')
            if self.provider_date:
                headers['date'] = self.provider_date
            if self.fault == 'timeout':
                raise ReadTimeoutError(endpoint_url='private details')
            body = b'x' + self.data[1:] if self.fault == 'checksum' else self.data
            headers.update({'x-amz-version-id': 'v1', 'x-amz-object-lock-mode': 'COMPLIANCE',
                            'x-amz-object-lock-retain-until-date': self.until.replace('Z', '.000Z'),
                            'x-amz-checksum-sha256': checksum.decode()})
        headers['content-length'] = str(len(body))
        return AWSResponse(request.url, status, headers, HTTPResponse(body=io.BytesIO(body), preload_content=False))

    def test_round_trip(self):
        receipt = self.invoke(self.store, 0)
        self.assertEqual(receipt['status'], 'immutable')
        self.source.unlink()
        path = self.root / 'restored.zip'
        result = self.invoke(['restore', str(path), *self.flags, '--version', receipt['version']], 0)
        self.assertEqual(result['status'], 'immutable')
        self.assertEqual(path.read_bytes(), self.data)
        self.assertEqual(self.calls, ['HEAD', 'GET', 'PUT', 'GET', 'GET'])

    def test_malformed_provider_date(self):
        for index, date in enumerate(['Wed, 01 Jan 2025 00:00:00 GMT garbage',
                                      'Bogus, 01 Jan 2025 00:00:00 GMT',
                                      'Mon, 01 Jan 2025 00:00:00 GMT']):
            with self.subTest(date=date):
                self.provider_date = date
                receipt = self.invoke(self.store, 1)
                self.assertEqual(receipt['status'], 'retention_unverified')
                path = self.root / f'recovered-{index}.zip'
                restored = self.invoke(['restore', str(path), *self.flags, '--version', receipt['version']], 3)
                self.assertEqual(restored['status'], 'restored_only')
                self.assertEqual(path.read_bytes(), self.data)

    def test_conflict(self):
        self.fault = 'conflict'
        self.assertIsNone(self.invoke(self.store, 1))
        self.assertEqual(self.calls, ['HEAD', 'GET', 'PUT'])

    def test_failed_reads(self):
        for fault in ['timeout', 'checksum']:
            with self.subTest(fault=fault):
                self.fault = fault
                receipt = self.invoke(self.store, 1)
                self.assertEqual(receipt['version'], 'v1')
                self.assertEqual(receipt['status'], 'unverified')

    def test_unknown_region(self):
        self.flags[self.flags.index('--region') + 1] = 'unknown'
        args = ['store', str(self.source), *self.flags]
        preview = self.invoke(args, 0)
        self.assertIsNone(self.invoke([*args, '--confirm', preview['confirm']], 1))
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as directory:
        source = Path(__file__).resolve().parents[1] / 'scripts/web'
        (Path(directory) / 'services').mkdir()
        for name in ['retain_incident.py', 'verify_incident.py', 'services/__init__.py', 'services/incident_evidence.py']:
            shutil.copyfile(source / name, Path(directory) / name)
        sys.path.insert(0, directory)
        import retain_incident as cli
        import verify_incident as checker
        from services import incident_evidence as evidence
        unittest.main()
