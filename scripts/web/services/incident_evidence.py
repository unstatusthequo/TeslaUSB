from datetime import datetime
import hashlib
import json
from pathlib import PurePosixPath
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

_DOMAIN = b'TeslaUSB incident v2\x00'
CLOCK = dict(source='CLOCK_REALTIME', zone='UTC', synchronized='unknown', uncertainty_ns=None)


def encode(data) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def generate() -> bytes:
    return Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())


def public(seed: bytes) -> str:
    key = Ed25519PrivateKey.from_private_bytes(seed).public_key()
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()


def sign(body: dict, seed: bytes, *, domain: bytes = _DOMAIN) -> dict:
    key = Ed25519PrivateKey.from_private_bytes(seed)
    return dict(body=body, signature=key.sign(domain + encode(body)).hex())


def authenticate(raw: bytes, public_key: str, *, domain: bytes = _DOMAIN) -> dict:
    try:
        envelope = json.loads(raw)
        if not isinstance(envelope, dict) or envelope.keys() != {'body', 'signature'}:
            raise ValueError
        body = envelope['body']
        signature = envelope['signature']
        # Byte equality also rejects duplicate keys at any depth.
        if not isinstance(body, dict) or encode(envelope) != raw:
            raise ValueError
        if not re.fullmatch('[0-9a-f]{64}', public_key) or not re.fullmatch('[0-9a-f]{128}', signature):
            raise ValueError
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
        key.verify(bytes.fromhex(signature), domain + encode(body))
        return body
    except (InvalidSignature, ValueError, TypeError, RecursionError):
        raise ValueError('invalid signed incident record') from None


def digest(envelope: dict) -> str:
    return hashlib.sha256(encode(envelope)).hexdigest()


def source(name: str, angles) -> dict:
    from utils import parse_session_from_filename

    path = PurePosixPath(name)
    info = parse_session_from_filename(path.name)
    angle = info['camera'] if info else path.stem
    stamp = None
    if info and info['session'].isascii():
        try:
            stamp = datetime.strptime(info['session'], '%Y-%m-%d_%H-%M-%S').isoformat()
        except ValueError:
            pass
    return dict(angle=angle if angle in angles else None, filename_time=stamp, filename_zone=None)
