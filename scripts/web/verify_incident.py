"""Check a TeslaUSB package offline with an independently saved public key."""

import argparse
import hashlib
import json
import os
import sys
import zipfile

from services import incident_evidence as evidence

CHUNK = 1024**2
MAX_MANIFEST = 2 * 1024**2
WARNING = 'Original videos may contain embedded location and telemetry.'


def _seal_body(digest):
    return dict(event='incident-package', version=1, sha256=digest)


# Only the fixed-size signature envelope itself is outside the signed ZIP bytes.
COMMENT_SIZE = len(evidence.encode(dict(body=_seal_body('0' * 64), signature='0' * 128)))


def _hash_prefix(stream):
    size = stream.seek(0, os.SEEK_END)
    remaining = size - COMMENT_SIZE
    if remaining <= 0:
        raise ValueError('truncated package')
    stream.seek(0)
    digest = hashlib.sha256()
    while remaining:
        chunk = stream.read(min(CHUNK, remaining))
        if not chunk:
            raise ValueError('truncated package')
        digest.update(chunk)
        remaining -= len(chunk)
    return digest


def seal(stream, seed):
    digest = _hash_prefix(stream)
    envelope = evidence.sign(_seal_body(digest.hexdigest()), seed)
    stream.write(evidence.encode(envelope))
    stream.flush()
    os.fsync(stream.fileno())


def _check_inventory(package):
    info = package.getinfo('manifest.json')
    if info.file_size > MAX_MANIFEST:
        raise ValueError('oversized inventory')
    raw = package.read(info)
    manifest = json.loads(raw)
    if manifest['version'] != 1 or evidence.encode(manifest) != raw:
        raise ValueError('unknown or noncanonical inventory')
    items = manifest['items']
    expected = ['manifest.json'] + [item['member'] for item in items]
    if not items or len(set(expected)) != len(expected) or package.namelist() != expected:
        raise ValueError('missing, added, reordered or duplicate package members')
    for item in items:
        info = package.getinfo(item['member'])
        if info.file_size != item['size']:
            raise ValueError('wrong original size')
        digest = hashlib.sha256()
        with package.open(info) as source:
            for chunk in iter(lambda: source.read(CHUNK), b''):
                digest.update(chunk)
        if digest.hexdigest() != item['sha256']:
            raise ValueError('wrong original digest')
    return manifest


def verify(stream, public_key):
    before = os.fstat(stream.fileno())
    digest = _hash_prefix(stream)
    comment = stream.read(COMMENT_SIZE)
    if evidence.authenticate(comment, public_key) != _seal_body(digest.hexdigest()):
        raise ValueError('package contents differ from signature')
    digest.update(comment)
    try:
        with zipfile.ZipFile(stream) as package:
            if package.comment != comment:
                raise ValueError('misplaced package signature')
            manifest = _check_inventory(package)
    except (zipfile.BadZipFile, KeyError, TypeError, RuntimeError) as error:
        raise ValueError('invalid package') from error
    after = os.fstat(stream.fileno())
    if (before.st_size, before.st_ctime_ns) != (after.st_size, after.st_ctime_ns):
        raise ValueError('package changed while checking')
    return dict(manifest=manifest, artifact_sha256=digest.hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('package')
    parser.add_argument('--public-key', required=True)
    args = parser.parse_args()
    try:
        with open(args.package, 'rb') as stream:
            result = verify(stream, args.public_key)
    except (OSError, ValueError) as error:
        print(f'Package verification failed: {error}', file=sys.stderr)
        return 1
    print(WARNING, file=sys.stderr)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
