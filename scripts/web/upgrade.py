"""Plan a local upgrade, publish one private recovery point, or restore it offline."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile

MARGIN = 16 * 1024 * 1024
ARCHIVE = 'https://github.com/unstatusthequo/TeslaUSB/archive/refs/heads/main.tar.gz'


class UpgradeError(ValueError):
    """Only fixed, public diagnostics may reach the terminal."""


def git(*args, cwd=None):
    result = subprocess.run(['git', *args], cwd=cwd, capture_output=True)
    if result.returncode:
        raise UpgradeError(git_error(result.stderr))
    return result.stdout


def git_error(stderr):
    # Git can include remote credentials and arbitrary file contents in errors.
    for reason in ('Permission denied', 'No space left on device', 'index file corrupt',
                   'index.lock', 'not a git repository', 'unable to resolve reference',
                   'Could not resolve host', 'Authentication failed', 'bad object'):
        if reason.encode() in stderr:
            return 'Git failed: ' + reason
    return 'Git command failed. Check the local repository and origin.'


@contextmanager
def locked(path, *, directory=False, create=False):
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT | os.O_RDWR if create else os.O_RDONLY)
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise UpgradeError('Unsafe configuration lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def set_owner(path, uid, gid):
    info = path.stat()
    if (info.st_uid, info.st_gid) != (uid, gid):
        os.chown(path, uid, gid)


def can_preserve(info):
    return os.geteuid() == 0 or (info.st_uid == os.geteuid()
                                 and info.st_gid in [os.getegid(), *os.getgroups()])


def runtime_file(path):
    parts = path.as_posix().lower().split('/')
    if len(parts) > 1 and parts[0] not in ('data', 'thumbnails', '__pycache__'):
        return False
    name = parts[-1]
    return ('thumbnails' in parts or '__pycache__' in parts
            or name in ('state.txt', 'config.yaml.previous', '.config.yaml.lock', 'cleanup_config.json',
                        'fsck_status.json', 'fsck_history.json', 'mode-switch.json')
            or '.db-' in name or name.endswith(('.img', '.db', '.sqlite', '.log', '.mp4', '.pem', '.key', '.bin')))


def check_path(root, name):
    path = Path(name)
    dest = root / path
    if (path.is_absolute() or '..' in path.parts or not path.parts
            or '.git' in name.lower().split('/') or runtime_file(path)
            or dest.resolve() != dest or dest.is_symlink()
            or (dest.exists() and (not dest.is_file() or dest.stat().st_nlink != 1))):
        raise UpgradeError('Unsafe release path')


def extract(root, archive, dest, *, release=False):
    files = []
    with tarfile.open(archive) as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isfile() or (release and '/' not in member.name):
                raise UpgradeError('Unexpected archive entry')
            name = member.name.split('/', 1)[1] if release else member.name
            check_path(root, name)
            files.append((name, member))
        for name, member in files:
            path = dest / name
            path.parent.mkdir(parents=True, exist_ok=True)
            # Stream regular files only. No tar extraction filters or link handling needed.
            with tar.extractfile(member) as src, tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
                staged = Path(out.name)
                try:
                    shutil.copyfileobj(src, out)
                    out.flush()
                    if not release and os.geteuid() == 0:
                        set_owner(staged, member.uid, member.gid)
                    staged.chmod(member.mode & 0o777)
                    os.replace(staged, path)
                finally:
                    staged.unlink(missing_ok=True)
    return [name for name, _ in files]


def configuration_detail(settings):
    messages = []
    if settings['dropped']:
        messages.append('Dropped keys are omitted. New or renamed keys use defaults.')
    if settings['skipped']:
        messages.append('Cancel to review type changes.')
    return ' '.join(messages) or 'Compatible settings'


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def render(plan):
    old, new = plan['from'], plan['to']
    if plan['method'] == 'git':
        old, new = old[:12], new[:12]
    lines = [f"Upgrade plan ({plan['method']}): {old} -> {new}", 'Checks:']
    lines += [f"  {c['status'].upper():5} {c['name']}: {c['detail']}" for c in plan['checks']]
    settings = plan['settings']
    for label, key in (('Settings carried', 'carried'), ('Settings dropped', 'dropped'),
                       ('New settings with defaults', 'new')):
        if settings.get(key):
            lines.append(f"{label}: {', '.join(settings[key])}")
    for item in settings.get('skipped', []):
        lines.append(f"Setting not carried: {item['key']} ({item['reason']})")
    lines.append('Disk-writing steps:')
    lines += [f'  {number}. {step}' for number, step in enumerate(plan['steps'], 1)]
    return '\n'.join(lines)


class Upgrade:
    def __init__(self, root):
        self.root = root.resolve()
        self.config = self.root / 'config.yaml'
        self.web = self.root / 'scripts/web'
        self.store = self.root.with_name(self.root.name + '_rollback')
        self.current = self.store / 'current'
        self.writer = self.root / '.config.yaml.lock'

    def check_index(self):
        for name in git('ls-files', '-z').decode().split('\0'):
            if name:
                check_path(self.root, name)

    def git_size(self, revision, cwd=None):
        if not re.fullmatch('[0-9a-f]{40}|[0-9a-f]{64}', revision):
            raise UpgradeError('Invalid commit')
        size = 0
        for line in git('ls-tree', '-rlz', revision, cwd=cwd).decode().split('\0'):
            if line:
                info, name = line.split('\t', 1)
                check_path(self.root, name)
                if not info.startswith('100'):
                    raise UpgradeError('Unexpected file type')
                size += int(info.split()[-1]) + 4096
        return size

    def current_point(self):
        if not self.store.exists() and not self.store.is_symlink():
            return None
        if (self.store.is_symlink() or not self.store.is_dir() or self.store.stat().st_uid != os.geteuid()
                or self.store.stat().st_mode & 0o777 != 0o700 or not os.access(self.store, os.W_OK)):
            raise UpgradeError('Unsafe recovery directory')
        if not self.current.is_symlink():
            if self.current.exists():
                raise UpgradeError('Invalid recovery pointer')
            return None
        name = os.readlink(self.current)
        if not re.fullmatch(r'point-[a-z0-9_]+', name) or (self.store / name).is_symlink():
            raise UpgradeError('Invalid recovery directory')
        point = self.store / name
        if (point.stat().st_mode & 0o777 != 0o700 or point.stat().st_uid != os.geteuid()
                or not (point / 'manifest.json').is_file()):
            raise UpgradeError('Missing manifest')
        return point

    def publish(self, plan, saved, files, source):
        self.store.mkdir(mode=0o700, exist_ok=True)
        point = Path(tempfile.mkdtemp(prefix='point-', dir=self.store))
        pointer = self.store / (point.name + '.link')
        try:
            self.write_point(point, plan, saved, files, source)
            if self.config.is_symlink() or self.config.read_bytes() != saved.read_bytes():
                sys.exit('Settings changed during backup. Run preflight again.')
            if plan['method'] == 'git':
                git('update-ref', 'refs/teslausb/rollback', plan['from'])
            pointer.symlink_to(point.name)
            os.replace(pointer, self.current)
        except BaseException:
            pointer.unlink(missing_ok=True)
            if self.current.resolve() != point.resolve():
                shutil.rmtree(point, ignore_errors=True)
            raise
        sync(self.store)
        sync(self.store.parent)
        self.sweep(point)
        return point

    def sweep(self, point):
        for path in self.store.iterdir():
            if path == point:
                continue
            if path.name.endswith('.link') and (path.is_symlink() or path.is_file()):
                path.unlink()
            elif re.fullmatch('point-[a-z0-9_]+', path.name) and not path.is_symlink() and path.is_dir():
                shutil.rmtree(path)

    def write_point(self, point, plan, saved, files, source):
        info = self.config.stat()
        manifest = dict(method=plan['method'], revision=plan['from'], mode=info.st_mode & 0o777,
                        uid=info.st_uid, gid=info.st_gid, config=digest(saved))
        backup = point / 'config.yaml'
        shutil.copyfile(saved, backup)
        set_owner(backup, info.st_uid, info.st_gid)
        backup.chmod(0o600)
        if digest(backup) != manifest['config']:
            raise UpgradeError('Incomplete settings backup')
        if plan['method'] == 'download':
            added = {}
            directories = set()
            with tarfile.open(point / 'code.tar', 'w') as archive:
                for name in files:
                    if name == 'config.yaml':
                        continue
                    path = self.root / name
                    if path.is_file():
                        archive.add(path, arcname=name, recursive=False)
                    elif not path.exists():
                        added[name] = digest(source / name)
                        directories.update(str(d) for d in Path(name).parents if not (self.root / d).exists())
                    else:
                        raise UpgradeError('Conflicting file')
            manifest.update(added=added, directories=sorted(directories), archive=digest(point / 'code.tar'))
        shutil.copyfile(__file__, point / 'upgrade.py')
        (point / 'upgrade.py').chmod(0o600)
        (point / 'manifest.json').write_text(json.dumps(manifest))
        (point / 'pending').touch()
        for path in [*point.iterdir(), point]:
            sync(path)

    def restore_config(self, backup, manifest):
        if self.config.is_file() and not self.config.is_symlink():
            info = self.config.stat()
            if ((info.st_uid, info.st_gid, info.st_mode & 0o777) ==
                    (manifest['uid'], manifest['gid'], manifest['mode']) and
                    digest(self.config) == manifest['config']):
                return
        with tempfile.NamedTemporaryFile(dir=self.root, prefix='.config-restore.', delete=False) as out:
            staged = Path(out.name)
            try:
                out.write(backup.read_bytes())
                out.flush()
                set_owner(staged, manifest['uid'], manifest['gid'])
                os.fchmod(out.fileno(), manifest['mode'])
                os.fsync(out.fileno())
                os.replace(staged, self.config)
                sync(self.root)
            finally:
                staged.unlink(missing_ok=True)
        print('Restored original config.yaml.')

    def rollback(self):
        point = self.current_point()
        if not point:
            sys.exit('No rollback point available.')
        manifest = json.loads((point / 'manifest.json').read_text())
        backup = point / 'config.yaml'
        revision = manifest['revision']
        if digest(backup) != manifest['config']:
            sys.exit('Damaged settings backup. Rollback cancelled.')
        if manifest['method'] == 'git':
            self.git_size(revision)
            print('Checking Git for stale locks and repairing the index if needed.', flush=True)
            self.prepare_index()
        else:
            archive = point / 'code.tar'
            if digest(archive) != manifest['archive']:
                sys.exit('Damaged code backup. Rollback cancelled.')
        print('Marking recovery pending. Restoring code and original config.yaml. '
              'Media images stay in place.', flush=True)
        interrupted = (point / 'pending').exists()
        (point / 'pending').touch()
        sync(point)
        try:
            if manifest['method'] == 'git':
                git('reset', '--hard', revision)
            else:
                extract(self.root, archive, self.root)
                for name, expected in manifest['added'].items():
                    check_path(self.root, name)
                    path = self.root / name
                    if path.is_file() and (interrupted or digest(path) == expected):
                        path.unlink()
                for name in reversed(manifest.get('directories', [])):
                    path = self.root / name
                    if (path.is_relative_to(self.root) and path.resolve() == path and path != self.root
                            and path.is_dir() and not any(path.iterdir())):
                        path.rmdir()
            self.executable_scripts()
        finally:
            self.restore_config(backup, manifest)
        (point / 'pending').unlink(missing_ok=True)
        sync(point)
        self.sweep(point)
        print(f'Restored {manifest["method"]} code at {revision}.')

    def preflight(self, tmp, target, saved, previous):
        source = tmp / 'src'
        files = []
        if target == 'download':
            files = extract(self.root, tmp / 'repo.tar.gz', source, release=True)
            defaults = source / 'config.yaml'
            size = sum((source / name).stat().st_size + 4096 for name in files)
            size += sum((self.root / name).stat().st_size + 4096 for name in files if (self.root / name).is_file())
            local = hashlib.sha256()
            for name in sorted(files):
                if name != 'config.yaml' and (self.root / name).is_file():
                    local.update(name.encode() + b'\0' + digest(self.root / name).encode())
            old = 'local-' + local.hexdigest()[:12]
            target = 'archive-' + digest(tmp / 'repo.tar.gz')[:12]
            method, preparation = 'download', 'Download and unpack archive in private temporary storage'
        else:
            old = git('rev-parse', 'HEAD').decode().strip()
            self.check_index()
            self.git_size(old)
            size = self.git_size(target, tmp / 'repo')
            defaults = tmp / 'config.yaml'
            method, preparation = 'git', 'Fetch Git revision and defaults in private temporary storage'
        checks = []

        def check(name, status, detail):
            checks.append(dict(name=name, status=status, detail=detail))

        preview = subprocess.run([sys.executable, self.web / 'carry_settings.py', '--preview', saved, defaults],
                                 capture_output=True)
        settings = {}
        if preview.returncode:
            check('configuration', 'block', 'Cannot parse owner settings or new defaults')
        else:
            settings = json.loads(preview.stdout)
            warn = settings['dropped'] or settings['skipped']
            check('configuration', 'warn' if warn else 'ok', configuration_detail(settings))
        free = shutil.disk_usage(self.root).free
        required = size + saved.stat().st_size + MARGIN
        check('space', 'ok' if free >= required else 'block',
              f'{free} bytes free, need {required} including 16 MiB reserve')
        try:
            mode = (self.root / 'state.txt').read_text().strip()
        except (OSError, UnicodeError):
            mode = 'unknown'
        if mode == 'edit':
            check('recording', 'ok', 'Edit mode')
        else:
            detail = 'Drives presented to car' if mode == 'present' else 'USB mode unknown'
            check('recording', 'warn', detail + '. Setup interrupts recording. Run it only while parked.')
        parent = self.store if self.store.exists() else self.store.parent
        if (not os.access(parent, os.W_OK | os.X_OK) or not os.access(self.root, os.W_OK | os.X_OK)
                or (parent.stat().st_dev != self.root.stat().st_dev and shutil.disk_usage(parent).free < required)):
            check('rollback', 'block', 'Cannot store a private backup')
        else:
            check('rollback', 'ok', 'Replace previous point' if previous else 'Create first point')
        steps = ['Save private temporary settings (already done)', preparation + ' (already done)',
                 'Lock settings and import staged Git objects if applicable',
                 'Publish private rollback point and retire previous point',
                 'Replace code and defaults (overwrites local edits)',
                 'Apply compatible settings, restore permissions and mark complete',
                 'On failure restore code and settings', 'Remove temporary files']
        return {'method': method, 'from': old, 'to': target, 'checks': checks,
                'settings': settings, 'steps': steps}, files

    def prepare_index(self):
        directory = self.root / '.git'
        lock = directory / 'index.lock'
        if lock.exists():
            if shutil.which('lsof'):
                probe = subprocess.run(['lsof', '-t', lock], capture_output=True)
                busy = probe.returncode != 1 or probe.stderr
            else:
                processes = subprocess.check_output(['ps', '-A', '-o', 'comm=']).decode().splitlines()
                busy = any(Path(p.strip()).name == 'git' for p in processes)
            if busy:
                raise UpgradeError('Git is busy. Retry rollback when it exits.')
            if lock.is_symlink() or not lock.is_file():
                raise UpgradeError('Unsafe Git index lock')
            lock.unlink()
        index = directory / 'index'
        if index.exists() and subprocess.run(['git', 'ls-files'], stdout=subprocess.DEVNULL,
                                              stderr=subprocess.DEVNULL).returncode:
            # Rebuild the file list so reset can also remove release-only files.
            with tempfile.TemporaryDirectory(dir=directory) as tmp:
                fresh = Path(tmp) / 'index'
                result = subprocess.run(['git', 'read-tree', 'HEAD'], capture_output=True,
                                        env=dict(os.environ, GIT_INDEX_FILE=str(fresh)))
                if result.returncode:
                    index.unlink()
                else:
                    os.replace(fresh, index)

    def executable_scripts(self):
        paths = [self.root / name for name in ('setup_usb.sh', 'cleanup.sh', 'upgrade.sh')]
        scripts = [p for p in paths if p.is_file() and not p.is_symlink()]
        if scripts:
            subprocess.run(['chmod', '+x', *scripts], check=True)

    def network_gate(self, interactive):
        policy = self.web / 'services/network_policy.py'
        if (interactive and sys.stdin.isatty() and sys.stdout.isatty()
                and subprocess.run([sys.executable, policy]).returncode):
            print('The Wi-Fi guide can save network policy before the download.')
            subprocess.run([sys.executable, policy.with_name('trusted_wifi.py')], check=True)
        subprocess.run([sys.executable, policy], check=True)

    def prepare(self, tmp):
        policy = [sys.executable, self.web / 'services/network_policy.py', 'download']
        if not (self.root / '.git').exists():
            print('Downloading and extracting main into private temporary storage.', flush=True)
            result = subprocess.run([*policy, 'curl', '-fsSL', ARCHIVE, '-o', tmp / 'repo.tar.gz'],
                                    capture_output=True)
            if result.returncode:
                raise UpgradeError('Failed to download repository archive')
            return 'download'
        print('Fetching origin/main into private temporary storage.', flush=True)
        repo = tmp / 'repo'
        repo.mkdir()
        git('init', '--bare', cwd=repo)
        url = git('remote', 'get-url', 'origin').decode().strip()
        env = dict(os.environ, GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='remote.origin.url',
                   GIT_CONFIG_VALUE_0=url)
        result = subprocess.run([*policy, 'git', '-c', 'gc.auto=0', 'fetch', '--no-tags',
                                 'origin', 'refs/heads/main:refs/heads/main'],
                                cwd=repo, env=env, capture_output=True)
        if result.returncode:
            raise UpgradeError(git_error(result.stderr))
        target = git('rev-parse', '--verify', 'refs/heads/main', cwd=repo).decode().strip()
        (tmp / 'config.yaml').write_bytes(git('show', target + ':config.yaml', cwd=repo))
        return target

    def save_settings(self, saved):
        if self.config.is_symlink() or not self.config.is_file() or not self.config.stat().st_size:
            raise UpgradeError('Cannot save config.yaml. Upgrade cancelled.')
        if not can_preserve(self.config.stat()):
            raise UpgradeError('  BLOCK rollback: Cannot preserve config.yaml owner or group')
        try:
            saved.touch(mode=0o600)
            shutil.copyfile(self.config, saved)
        except OSError:
            raise UpgradeError('Cannot save config.yaml. Upgrade cancelled.') from None

    def upgrade(self, tmp, options, previous):
        saved = tmp / 'teslausb-config.saved'
        # A first preview must not create the writer's lock in the install tree.
        if self.writer.exists() or self.writer.is_symlink():
            with locked(self.writer):
                self.save_settings(saved)
        else:
            self.save_settings(saved)
            if self.writer.exists():
                raise UpgradeError('Settings changed during preview. Retry.')
        target = self.prepare(tmp)
        plan, files = self.preflight(tmp, target, saved, previous)
        print(render(plan), flush=True)
        if any(item['status'] == 'block' for item in plan['checks']):
            sys.exit(1)
        if options.preflight:
            return
        if not options.yes:
            try:
                if input('Apply this upgrade? [y/N] ').strip().lower() not in ('y', 'yes'):
                    return
            except EOFError:
                return
        self.apply(tmp, plan, files, saved)

    def apply(self, tmp, plan, files, saved):
        with locked(self.writer, create=True) as fd:
            info = self.config.stat()
            if not can_preserve(info):
                raise UpgradeError('Cannot preserve config.yaml owner or group')
            if plan['method'] == 'git':
                git('-c', 'gc.auto=0', 'fetch', '--no-tags', str(tmp / 'repo'), plan['to'])
            point = self.publish(plan, saved, files, tmp / 'src')
            try:
                if plan['method'] == 'download':
                    subprocess.run(['cp', '-a', str(tmp / 'src') + '/.', self.root], check=True)
                else:
                    git('reset', '--hard', plan['to'])
                self.config.chmod(info.st_mode & 0o777)
                subprocess.run([sys.executable, self.web / 'carry_settings.py', saved, str(fd)],
                               pass_fds=(fd,), check=True)
                for path in (self.config, self.root / 'config.yaml.previous'):
                    if path.is_file() and not path.is_symlink():
                        set_owner(path, info.st_uid, info.st_gid)
                        path.chmod(info.st_mode & 0o777)
                self.executable_scripts()
                (point / 'pending').unlink()
                sync(point)
            except BaseException:
                for sig in SIGNALS:
                    signal.signal(sig, signal.SIG_IGN)
                try:
                    self.rollback()
                except BaseException:
                    sys.exit('Recovery incomplete. Retry --rollback.')
                raise
        print('Code updated. Run sudo ./setup_usb.sh separately while parked.')

    def run(self, options):
        if options.rollback:
            print('Checking private rollback point and locking settings.', flush=True)
            if not self.current_point():
                raise UpgradeError('No rollback point available.')
            with locked(self.writer, create=True):
                self.rollback()
            return
        try:
            point = self.current_point()
        except (OSError, UpgradeError):
            raise UpgradeError('  BLOCK rollback: Unsafe or incomplete rollback storage') from None
        if point and (point / 'pending').exists():
            raise UpgradeError('  BLOCK rollback: Interrupted update. Run --rollback first.')
        if shutil.disk_usage(self.root).free < MARGIN:
            raise UpgradeError('  BLOCK space: Need at least 16 MiB free before downloading')
        base = options.temp_root
        if base.is_relative_to(self.root):
            raise UpgradeError('Choose a temporary directory outside the installation.')
        self.network_gate(not options.preflight and not options.yes)
        print('Saving private temporary settings. Removing temporary files on exit.', flush=True)
        with tempfile.TemporaryDirectory(prefix='teslausb-release.', dir=base) as tmp:
            self.upgrade(Path(tmp), options, point)


SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)


def interrupted(signum, frame):
    # subprocess.run kills and waits for its child before propagating SystemExit.
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser(prog='upgrade.sh')
    parser.add_argument('root', type=Path)
    group = parser.add_mutually_exclusive_group()
    for option in ('--preflight', '--yes', '--rollback'):
        group.add_argument(option, action='store_true')
    options = parser.parse_args()
    options.temp_root = Path(os.getenv('TMPDIR') or '/tmp').resolve()
    operation = Upgrade(options.root)
    for sig in SIGNALS:
        signal.signal(sig, interrupted)
    with locked(operation.root, directory=True):
        os.chdir(operation.root)
        operation.run(options)


if __name__ == '__main__':
    try:
        main()
    except BlockingIOError:
        sys.exit('Another upgrade or settings update is in progress.')
    except UpgradeError as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit(f'Upgrade operation failed ({type(error).__name__}).')
