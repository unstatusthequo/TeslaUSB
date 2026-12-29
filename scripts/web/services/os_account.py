"""The installed Raspberry Pi OS account. Never return password material."""

import os
import pwd
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Optional

import config

SHADOW = Path('/etc/shadow')
_change_lock = Lock()


@dataclass(frozen=True)
class AccountView:
    username: str
    uid: int
    home: str
    account_state: Optional[str]
    ssh_password_login: Optional[bool]
    authorized_keys: Optional[int]


class AccountError(Exception):
    """Only fixed, public messages may cross the dashboard boundary."""


class InvalidPassword(ValueError):
    """A validation failure safe to show in the form."""


def target():
    name = config.TARGET_USER
    if not isinstance(name, str) or name in ('root', 'nobody') or not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]*', name):
        raise AccountError('Invalid installation account.')
    try:
        user = pwd.getpwnam(name)
    except (KeyError, OSError):
        raise AccountError('Installation account unavailable.') from None
    if not 1000 <= user.pw_uid <= 60000 or user.pw_name != name:
        raise AccountError('Invalid installation account.')
    return user


def _key_count(home):
    if not home or not os.path.isabs(home):
        return None
    # The account controls .ssh. Do not follow links or block on a pipe as root.
    try:
        directory = os.open(Path(home) / '.ssh', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            fd = os.open('authorized_keys', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(fd, 'rb') as keys:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            limit = 1024 * 1024
            data = keys.read(limit + 1)
            if len(data) > limit:
                return None
            return sum(1 for line in data.splitlines() if line.strip() and not line.lstrip().startswith(b'#'))
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def _output(command):
    try:
        result = subprocess.run(command, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return result.stdout.decode('utf-8', 'replace') if result.returncode == 0 else ''


def account_view():
    user = target()
    name = user.pw_name
    fields = _output(['/usr/bin/passwd', '-S', name]).split()
    state = fields[1] if len(fields) >= 2 and fields[0] == name and fields[1] in ('P', 'L', 'NP') else None
    policy = _output(['/usr/sbin/sshd', '-T', '-C', f'user={name},host=localhost,addr=127.0.0.1'])
    match = re.search(r'^passwordauthentication[ \t]+(yes|no)$', policy, re.MULTILINE)
    return AccountView(name, user.pw_uid, user.pw_dir, state,
                       match.group(1) == 'yes' if match else None, _key_count(user.pw_dir))


def _shadow_field(name):
    with SHADOW.open('rb') as shadow:
        for line in shadow:
            fields = line.rstrip(b'\n').split(b':')
            if fields[0] == name.encode() and len(fields) == 9:
                return fields[1]
    raise AccountError('Cannot verify the OS password. Check the account before retrying.')


def change_password(new, confirm):
    name = target().pw_name
    if not isinstance(new, str) or new != confirm:
        raise InvalidPassword('Enter the same password twice.')
    if new.casefold() in (name.casefold(), 'raspberry'):
        raise InvalidPassword('Choose a password other than the username or factory default.')
    if not 12 <= len(new) <= 128:
        raise InvalidPassword('Use 12 to 128 characters.')
    if new != new.strip() or re.search(r'[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]', new):
        raise InvalidPassword('Remove control characters and leading or trailing spaces.')

    with _change_lock:
        try:
            before = _shadow_field(name)
            result = subprocess.run(['/usr/sbin/chpasswd'], input=f'{name}:{new}\n'.encode(),
                                    capture_output=True, timeout=10)
        except (AccountError, OSError):
            raise AccountError('Password update could not start. Your current password was not changed.') from None
        except subprocess.TimeoutExpired:
            raise AccountError('Cannot confirm the change. Check the OS login before retrying.') from None
        try:
            after = _shadow_field(name)
        except (AccountError, OSError):
            raise AccountError('Cannot confirm the change. Check the OS login before retrying.') from None
        if result.returncode:
            if before != after:
                raise AccountError('Password update failed. Check the OS login before retrying.')
            if re.search(rb'bad password|dictionary|pwquality|cracklib|too simple|too short|similar|palindrome',
                         result.stderr, re.IGNORECASE):
                raise AccountError('Rejected by system policy. Your current password still works.')
            raise AccountError('Password update failed. Your current password still works.')
        if before == after:
            raise AccountError('The OS password did not change.')
        if not after or after.startswith((b'!', b'*')):
            raise AccountError('The OS password is empty or locked. Check the OS login before retrying.')
