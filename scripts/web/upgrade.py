"""Plan a local upgrade, publish one private recovery point, or restore it offline."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path.cwd()
CONFIG = ROOT / 'config.yaml'
WEB = ROOT / 'scripts/web'
STORE = ROOT.with_name(ROOT.name + '_rollback')
CURRENT = STORE / 'current'
MARGIN = 16 * 1024 * 1024


def git(*args):
    return subprocess.check_output(['git', *args], stderr=subprocess.DEVNULL)


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def check_path(name):
    path = Path(name)
    if (path.is_absolute() or '..' in path.parts or not path.parts
            or {'.git', 'thumbnails', '__pycache__'} & set(path.parts)
            or path.name in ('state.txt', 'config.yaml.previous', '.config.yaml.lock', 'cleanup_config.json',
                             'fsck_status.json', 'fsck_history.json', 'mode-switch.json')
            or '.db-' in path.name or path.name.endswith(('.img', '.db', '.log', '.mp4', '.pem', '.key', '.bin'))
            or (ROOT / path).resolve() != ROOT / path
            or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1))):
        raise ValueError('Unsafe release path')


def check_index():
    for name in git('ls-files', '-z').decode().split('\0'):
        if name:
            check_path(name)


def git_size(revision):
    if not re.fullmatch('[0-9a-f]{40}|[0-9a-f]{64}', revision):
        raise ValueError('Invalid commit')
    size = 0
    for line in git('ls-tree', '-rlz', revision).decode().split('\0'):
        if line:
            info, name = line.split('\t', 1)
            check_path(name)
            if not info.startswith('100'):
                raise ValueError('Unexpected file type')
            size += int(info.split()[-1]) + 4096
    return size


def extract(archive, dest, *, release=False):
    files = []
    with tarfile.open(archive) as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError('Unexpected archive entry')
            name = member.name.split('/', 1)[1] if release else member.name
            check_path(name)
            member.name = name
            files.append(member)
        for member in files:
            tar.extract(member, dest, filter='data')
    return [entry.name for entry in files]


def current_point():
    if not STORE.exists() and not STORE.is_symlink():
        return None
    if (STORE.is_symlink() or not STORE.is_dir() or STORE.stat().st_uid != os.geteuid()
            or STORE.stat().st_mode & 0o777 != 0o700 or not os.access(STORE, os.W_OK)):
        raise ValueError('Unsafe recovery directory')
    if not CURRENT.is_symlink():
        if CURRENT.exists():
            raise ValueError('Invalid recovery pointer')
        return None
    name = os.readlink(CURRENT)
    if not re.fullmatch(r'point-[a-z0-9_]+', name) or (STORE / name).is_symlink():
        raise ValueError('Invalid recovery directory')
    point = STORE / name
    if (point.stat().st_mode & 0o777 != 0o700 or point.stat().st_uid != os.geteuid()
            or not (point / 'manifest.json').is_file()):
        raise ValueError('Missing manifest')
    return point


def publish(plan, saved, files, source):
    previous = current_point()
    STORE.mkdir(mode=0o700, exist_ok=True)
    point = Path(tempfile.mkdtemp(prefix='point-', dir=STORE))
    pointer = STORE / (point.name + '.link')
    try:
        write_point(point, plan, saved, files, source)
        if CONFIG.is_symlink() or CONFIG.read_bytes() != saved.read_bytes():
            sys.exit('Settings changed during backup. Run preflight again.')
        pointer.symlink_to(point.name)
        os.replace(pointer, CURRENT)
    except BaseException:
        pointer.unlink(missing_ok=True)
        if CURRENT.resolve() != point:
            shutil.rmtree(point, ignore_errors=True)
        raise
    sync(STORE)
    sync(STORE.parent)
    if previous:
        shutil.rmtree(previous, ignore_errors=True)
    return point


def write_point(point, plan, saved, files, source):
    info = CONFIG.stat()
    manifest = dict(method=plan['method'], revision=plan['from'], mode=info.st_mode & 0o777,
                    uid=info.st_uid, gid=info.st_gid, config=digest(saved))
    backup = point / 'config.yaml'
    shutil.copyfile(saved, backup)
    os.chown(backup, info.st_uid, info.st_gid)
    backup.chmod(0o600)
    if digest(backup) != manifest['config']:
        raise ValueError('Incomplete settings backup')
    if plan['method'] == 'download':
        added = {}
        with tarfile.open(point / 'code.tar', 'w') as archive:
            for name in files:
                if name == 'config.yaml':
                    continue
                path = ROOT / name
                if path.is_file():
                    archive.add(path, arcname=name, recursive=False)
                elif not path.exists():
                    added[name] = digest(source / name)
                else:
                    raise ValueError('Conflicting file')
        manifest.update(added=added, archive=digest(point / 'code.tar'))
    shutil.copyfile(__file__, point / 'upgrade.py')
    (point / 'manifest.json').write_text(json.dumps(manifest))
    (point / 'pending').touch()
    for path in [*point.iterdir(), point]:
        sync(path)


def sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def restore_config(backup, manifest):
    if CONFIG.is_file() and not CONFIG.is_symlink():
        info = CONFIG.stat()
        if ((info.st_uid, info.st_gid, info.st_mode & 0o777) ==
                (manifest['uid'], manifest['gid'], manifest['mode']) and
                digest(CONFIG) == manifest['config']):
            return
    with tempfile.NamedTemporaryFile(dir=ROOT, prefix='.config-restore.', delete=False) as out:
        staged = Path(out.name)
        try:
            out.write(backup.read_bytes())
            out.flush()
            os.fchown(out.fileno(), manifest['uid'], manifest['gid'])
            os.fchmod(out.fileno(), manifest['mode'])
            os.fsync(out.fileno())
            os.replace(staged, CONFIG)
            sync(ROOT)
        finally:
            staged.unlink(missing_ok=True)
    print('Restored original config.yaml.')


def rollback():
    point = current_point()
    if not point:
        sys.exit('No rollback point available.')
    manifest = json.loads((point / 'manifest.json').read_text())
    backup = point / 'config.yaml'
    revision = manifest['revision']
    if digest(backup) != manifest['config']:
        sys.exit('Damaged settings backup. Rollback cancelled.')
    if manifest['method'] == 'git':
        check_index()
        git_size(revision)
        git_size(git('rev-parse', 'HEAD').decode().strip())
    else:
        archive = point / 'code.tar'
        if digest(archive) != manifest['archive']:
            sys.exit('Damaged code backup. Rollback cancelled.')
    print('Marking recovery pending. Restoring code and original config.yaml. '
          'Media images stay in place.', flush=True)
    (point / 'pending').touch()
    sync(point)
    try:
        if manifest['method'] == 'git':
            git('reset', '--hard', revision)
        else:
            extract(archive, ROOT)
            for name, expected in manifest['added'].items():
                check_path(name)
                path = ROOT / name
                if path.is_file() and digest(path) == expected:
                    path.unlink()
    finally:
        restore_config(backup, manifest)
    (point / 'pending').unlink(missing_ok=True)
    sync(point)
    print(f'Restored {manifest["method"]} code at {revision}.')


def preflight(tmp, target, saved):
    source = tmp / 'src'
    files = []
    if target == 'download':
        files = extract(tmp / 'repo.tar.gz', source, release=True)
        defaults = source / 'config.yaml'
        size = sum((source / name).stat().st_size + 4096 for name in files)
        size += sum((ROOT / name).stat().st_size + 4096 for name in files if (ROOT / name).is_file())
        local = hashlib.sha256()
        for name in sorted(files):
            if name != 'config.yaml' and (ROOT / name).is_file():
                local.update(name.encode() + b'\0' + digest(ROOT / name).encode())
        old = 'local-' + local.hexdigest()[:12]
        target = 'archive-' + digest(tmp / 'repo.tar.gz')[:12]
        method, preparation = 'download', 'Download and unpack archive in private temporary storage'
    else:
        old = git('rev-parse', 'HEAD').decode().strip()
        check_index()
        git_size(old)
        size = git_size(target)
        defaults = tmp / 'config.yaml'
        method, preparation = 'git', 'Fetch into .git and stage defaults in temporary storage'
    checks = []

    def check(name, status, detail):
        checks.append(dict(name=name, status=status, detail=detail))

    preview = subprocess.run([sys.executable, WEB / 'carry_settings.py', '--preview', saved, defaults],
                             capture_output=True)
    settings = {}
    if preview.returncode:
        check('configuration', 'block', 'Cannot parse owner settings or new defaults')
    else:
        settings = json.loads(preview.stdout)
        warn = settings['dropped'] or settings['skipped']
        check('configuration', 'warn' if warn else 'ok',
              'Dropped keys are omitted. New or renamed keys use defaults. Cancel to review type changes.'
              if warn else 'Compatible settings')
    free = shutil.disk_usage(ROOT).free
    required = size + saved.stat().st_size + MARGIN
    check('space', 'ok' if free >= required else 'block',
          f'{free} bytes free, need {required} including 16 MiB reserve')
    try:
        mode = (ROOT / 'state.txt').read_text().strip()
    except (OSError, UnicodeError):
        mode = 'unknown'
    if mode == 'edit':
        check('recording', 'ok', 'Edit mode')
    else:
        detail = 'Drives presented to car' if mode == 'present' else 'USB mode unknown'
        check('recording', 'warn', detail + '. Setup interrupts recording. Run it only while parked.')
    try:
        previous = current_point()
        parent = STORE if STORE.exists() else STORE.parent
        if previous and (previous / 'pending').exists():
            check('rollback', 'block', 'Interrupted update. Run --rollback first.')
        elif (not os.access(parent, os.W_OK | os.X_OK) or
              not os.access(ROOT, os.W_OK | os.X_OK) or
              (os.geteuid() != 0 and CONFIG.stat().st_uid != os.geteuid()) or
              (parent.stat().st_dev != ROOT.stat().st_dev and shutil.disk_usage(parent).free < required)):
            check('rollback', 'block', 'Cannot store a private backup')
        else:
            check('rollback', 'ok', 'Replace previous point' if previous else 'Create first point')
    except (OSError, ValueError):
        check('rollback', 'block', 'Unsafe or incomplete rollback storage')
    steps = ['Save temporary settings and recovery tools', preparation,
             'Publish private rollback point and retire previous point',
             'Replace code and defaults (overwrites local edits)',
             'Apply compatible settings, restore permissions and mark complete',
             'On failure restore code and settings', 'Remove temporary files']
    return {'method': method, 'from': old, 'to': target, 'checks': checks,
            'settings': settings, 'steps': steps}, files


def render(plan):
    lines = [f"Upgrade plan ({plan['method']}): {plan['from'][:12]} -> {plan['to'][:12]}", 'Checks:']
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


def upgrade(tmp, target, option):
    saved = tmp / 'teslausb-config.saved'
    plan, files = preflight(tmp, target, saved)
    print(render(plan), flush=True)
    if any(item['status'] == 'block' for item in plan['checks']):
        sys.exit(1)
    if option == '--preflight':
        return
    if option != '--yes' and input('Apply this upgrade? [y/N] ').lower() not in ('y', 'yes'):
        return
    if plan['method'] == 'git':
        subprocess.run([sys.executable, WEB / 'services/network_policy.py'], check=True)
    info = CONFIG.stat()
    point = publish(plan, saved, files, tmp / 'src')
    (tmp / 'started').touch()
    if plan['method'] == 'download':
        subprocess.run(['cp', '-a', str(tmp / 'src') + '/.', ROOT], check=True)
    else:
        git('reset', '--hard', target)
    CONFIG.chmod(info.st_mode & 0o777)
    subprocess.run([sys.executable, WEB / 'carry_settings.py', saved], check=True)
    for path in (CONFIG, ROOT / 'config.yaml.previous'):
        if path.is_file() and not path.is_symlink():
            os.chown(path, info.st_uid, info.st_gid)
            path.chmod(info.st_mode & 0o777)
    subprocess.run(['chmod', '+x', 'setup_usb.sh', 'cleanup.sh', 'upgrade.sh'], check=True)
    (point / 'pending').unlink()
    sync(point)
    (tmp / 'started').unlink()
    print('Code updated. Run sudo ./setup_usb.sh separately while parked.')


if __name__ == '__main__':
    try:
        lock = os.open(ROOT, os.O_RDONLY)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if sys.argv[1] == '--rollback':
            rollback()
        else:
            upgrade(Path(sys.argv[1]), *sys.argv[2:])
    except Exception as error:
        sys.exit(f'Upgrade operation failed ({type(error).__name__}).')
