"""Create portable packages from one signed, protected selection."""

from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import struct
import zipfile

import config
from services import archive_versions as files, file_safety, incident_evidence as evidence
from services import incident_vault as vault
import verify_incident as checker

FIELDS = {
    'metadata': ('timestamp', 'reason', 'camera'),
    'location': ('est_lat', 'est_lon', 'city', 'street'),
    'telemetry': ('speed', 'speed_mps', 'gear', 'brake', 'accelerator', 'steering_angle'),
}
SAMPLES = {
    'location': ('latitude_deg', 'longitude_deg'),
    'telemetry': ('vehicle_speed_mps', 'brake_applied', 'gear_state', 'steering_wheel_angle'),
}


def _first_sample(path, fields):
    try:
        from services.sei_parser import extract_sei_messages

        with closing(extract_sei_messages(str(path), max_walk_bytes=1024**2)) as samples:
            sample = next(samples, None)
    except ImportError as error:
        raise ValueError('SEI decoder unavailable') from error
    except (ValueError, struct.error, IndexError):
        return {}
    if sample is None:
        return {}
    return {field: getattr(sample, field) for field in fields}


def _companion(path, item, fields):
    if item['size'] > 65536:
        raise ValueError('event.json exceeds 64 KiB')
    with path.open('rb') as stream:
        raw = stream.read(item['size'] + 1)
    if hashlib.sha256(raw).hexdigest() != item['sha256']:
        raise ValueError('event.json changed')
    try:
        data = json.loads(raw)
    except RecursionError:
        raise ValueError('invalid event.json') from None
    if not isinstance(data, dict):
        raise ValueError('invalid event.json')
    return {k: data[k] for k in fields if isinstance(data.get(k), (str, int, float))}


def _inventory(data, groups):
    fields = [field for group in groups for field in FIELDS[group]]
    samples = [field for group in groups for field in SAMPLES.get(group, ())]
    sources = {}
    items = []
    companions = {}
    sessions = {}
    for index, (source, item) in enumerate(vault._payloads(data)):
        path = Path(item['name'])
        folder = str(path.parent)
        if path.name == 'event.json' and fields:
            companions[folder] = _companion(source, item, fields)
        if path.suffix.lower() not in config.VIDEO_EXTENSIONS:
            continue
        sessions.setdefault((folder, item['filename_time']), set()).add(item['angle'])
        # Opaque member names keep source paths out of the extraction namespace.
        member = f'originals/{index:03d}{path.suffix.lower()}'
        entry = {k: item[k] for k in ('name', 'size', 'sha256', 'mtime_ns', 'angle',
                                     'filename_time', 'filename_zone', 'playback')}
        entry['member'] = member
        if samples:
            entry['first_sample'] = _first_sample(source, samples) if path.suffix.lower() == '.mp4' else {}
        items.append(entry)
        sources[member] = source
    if not items:
        raise ValueError('no protected videos')
    gaps = [dict(folder=folder, filename_time=stamp,
                 missing_angles=sorted(set(config.CAMERA_ANGLES) - angles))
            for (folder, stamp), angles in sessions.items()]
    manifest = dict(version=1, id=data['id'], previous=data['evidence']['head'],
                    preserved_ns=data['evidence']['preserved_ns'], clock=data['clock'],
                    items=items, gaps=gaps, included_fields=groups, companions=companions,
                    warning=checker.WARNING)
    return manifest, sources


def _copy(source, target, remaining):
    while remaining:
        chunk = source.read(min(checker.CHUNK, remaining))
        if not chunk:
            raise OSError('short read from protected original')
        if vault._free() < len(chunk) + 1024**2:
            raise OSError('recording reserve reached during export')
        target.write(chunk)
        remaining -= len(chunk)
    if source.read(1):
        raise OSError('protected original grew')


def _write(stream, manifest, sources, seed):
    raw = evidence.encode(manifest)
    if len(raw) > checker.MAX_MANIFEST:
        raise ValueError('oversized inventory')
    # Reserve space for ZIP64 headers, directory entries and the vault receipt.
    required = len(raw) + sum(item['size'] for item in manifest['items']) + 1024**2
    if vault._free() < required:
        raise OSError('insufficient space for export')
    with zipfile.ZipFile(stream, 'w') as package:
        package.comment = b'0' * checker.COMMENT_SIZE
        package.writestr(zipfile.ZipInfo('manifest.json'), raw)
        for item in manifest['items']:
            path = sources[item['member']]
            info = zipfile.ZipInfo(item['member'])
            info.file_size = item['size']
            with path.open('rb') as source, package.open(info, 'w') as target:
                _copy(source, target, item['size'])
    checker.seal(stream, seed)


def _verified_digest(stream, manifest, public_key):
    checked = checker.verify(stream, public_key)
    if checked['manifest'] != manifest:
        raise ValueError('existing package differs from requested export')
    return checked['artifact_sha256']


def _publish(root, name, manifest, sources, seed, public_key):
    vault._check_root(root)
    with ExitStack() as stack:
        parent = files._directory(stack, root.parent)
        if not root.exists():
            if vault._free() < 1024**2:
                raise OSError('insufficient space for export')
            root.mkdir(mode=0o700)
        os.fsync(parent)
        directory = files._directory(stack, root)
        if vault._present(root / name):
            # A power cut can leave a complete, verified ZIP without its receipt.
            with (root / name).open('rb') as stream:
                digest = _verified_digest(stream, manifest, public_key)
            os.fsync(directory)
            return digest
        with vault._publish(directory, name) as fd:
            with os.fdopen(fd, 'w+b', closefd=False) as stream:
                _write(stream, manifest, sources, seed)
                return _verified_digest(stream, manifest, public_key)


def export(key, public_key, head, groups):
    with vault._session() as directory:
        data = vault._read(key)
        if not data['evidence'] or data['public_key'] != public_key or data['evidence']['head'] != head:
            raise ValueError('untrusted incident or stale checkpoint')
        seed = vault._seed()
        if evidence.public(seed) != public_key:
            raise ValueError('wrong incident signing key')
        if vault._report(data)['state'] != 'protected':
            raise ValueError('requires signed protected originals')
        space = vault._space()
        if space['available_bytes'] < space['block_bytes']:
            raise OSError('vault full')
        manifest, sources = _inventory(data, groups)
        root = file_safety.VAULT.with_name('teslausb-exports')
        name = f"{key}-{len(data['evidence']['events']) - 1}.zip"
        digest = _publish(root, name, manifest, sources, seed, public_key)
        history = vault._record_export(directory, data, digest)
        return dict(path=str(root / name), artifact_sha256=digest, head=history['head'],
                    included_fields=groups, gaps=manifest['gaps'])
