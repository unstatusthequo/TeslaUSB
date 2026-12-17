"""Hardware-bound encryption utilities for TeslaUSB.

Provides key derivation using the Pi's hardware identity (SoC serial +
machine-id) so encrypted credentials cannot be cloned to another device.
"""

import base64
import os

from config import GADGET_DIR


def _get_pi_serial() -> str:
    """Read Pi SoC serial number (hardware-bound, not on SD card)."""
    try:
        with open('/proc/cpuinfo', 'r') as f:
            for line in f:
                if line.startswith('Serial'):
                    return line.split(':')[1].strip()
    except Exception:
        pass
    return 'unknown-serial'


def _get_machine_id() -> str:
    """Read machine-id (unique per OS install)."""
    try:
        with open('/etc/machine-id', 'r') as f:
            return f.read().strip()
    except Exception:
        return 'unknown-machine'


def encryption_inputs(*, create_salt=False) -> tuple[bytes, bytes]:
    """Read the hardware identity and salt used by one derivation."""
    identity = f"{_get_pi_serial()}:{_get_machine_id()}".encode()
    salt_path = os.path.join(GADGET_DIR, 'tesla_salt.bin')
    if not create_salt or os.path.exists(salt_path):
        with open(salt_path, 'rb') as f:
            salt = f.read()
        if not create_salt and len(salt) != 16:
            raise ValueError("Invalid encryption salt")
    else:
        salt = os.urandom(16)
        with open(salt_path, 'wb') as f:
            f.write(salt)
            f.flush()
            os.fsync(f.fileno())
    return identity, salt


def derive_encryption_key(pin: str = '', *, inputs=None) -> bytes:
    """Derive a Fernet key from an optional PIN, hardware identity and salt."""
    identity, salt = inputs if inputs is not None else encryption_inputs(create_salt=True)
    key_material = f"{pin}:".encode() + identity

    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    from cryptography.hazmat.primitives import hashes

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=600_000,
    )
    return base64.urlsafe_b64encode(kdf.derive(key_material))
