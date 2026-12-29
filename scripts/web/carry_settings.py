"""Apply saved owner settings to a newly installed config.yaml."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

if __name__ == '__main__':
    sys.dont_write_bytecode = True

from helpers.config_yaml import load_config_yaml


# Confirmations are absent from shipped settings until the owner opts in.
CONFIRMATIONS = {'camera_layout': list, 'incident.timezone': str}


ROOT = Path(__file__).resolve().parents[2]
EXCLUDED = {
    'network.samba_password': 'setup',
    'offline_ap.passphrase': 'setup',
    'offline_ap.enabled': 'setup',
    'offline_ap.ssid': 'setup',
    'disk_images.music_enabled': 'setup',
    'web.secret_key': 'secret',
    'installation': 'device',
    'setup': 'device',
    'system': 'device',
    'disk_images.cam_name': 'device',
    'disk_images.cam_label': 'device',
    'disk_images.lightshow_name': 'device',
    'disk_images.lightshow_label': 'device',
    'disk_images.music_name': 'device',
    'disk_images.music_label': 'device',
    'disk_images.music_fs': 'device',
    'offline_ap.ipv4_cidr': 'device',
    'offline_ap.interface': 'device',
    'offline_ap.virtual_interface': 'device',
    'web.swissbit_s56u_cid_sha256': 'device',
    'web.nvme_health': 'device',
    'archive.path': 'device',
}


def carry_settings(owner, defaults, *, preview=False):
    patch = {}
    dropped = []
    skipped = {}
    new = []
    missing = object()

    def visit(saved, current, prefix=''):
        if preview and current:
            for key, default in current.items():
                if key in saved:
                    continue
                if isinstance(default, dict) and default:
                    visit({}, default, prefix + key + '.')
                else:
                    new.append(prefix + key)
        for key, value in saved.items():
            if not isinstance(key, str) or not key or '.' in key or not key.isprintable():
                raise ValueError('Invalid settings key')
            path = prefix + key
            default = current.get(key, missing) if current is not None else missing
            if default is missing:
                if current is not None and CONFIRMATIONS.get(path) is type(value):
                    patch[path] = value
                elif isinstance(value, dict) and value:
                    visit(value, None, path + '.')
                else:
                    dropped.append(path)
            elif isinstance(default, dict) and default and isinstance(value, dict):
                visit(value, default, path + '.')
            elif (default is not None and type(value) is not type(default)
                  and not (type(default) is float and type(value) is int)):
                skipped[path] = f'type changed from {type(value).__name__} to {type(default).__name__}'
            elif value != default:
                patch[path] = value

    visit(owner, defaults)
    if preview:
        return {'carried': sorted(patch), 'dropped': sorted(dropped), 'new': sorted(new),
                'skipped': [{'key': key, 'reason': skipped[key]} for key in sorted(skipped)]}
    return patch, sorted([*dropped, *skipped])


def read_settings(path):
    settings = load_config_yaml(Path(path).read_bytes())
    if not isinstance(settings, dict) or not settings:
        raise ValueError('Expected settings mapping')
    return settings


def main(saved, lock_fd=None):
    # Importing config prints a first-install notice when reading shipped defaults.
    with redirect_stdout(io.StringIO()):
        from helpers.config_updater import update_config_yaml

    owner = read_settings(saved)
    dropped = []

    def changes(defaults):
        patch, skipped = carry_settings(owner, defaults)
        dropped[:] = skipped
        return patch

    update_config_yaml(changes, lock_fd=lock_fd)
    for key in dropped:
        print(f'Skipped setting: {key}')


def git(*args):
    if (ROOT / '.git').exists():
        try:
            return subprocess.check_output(['git', '-c', 'safe.directory=*', *args], cwd=ROOT,
                                           stderr=subprocess.DEVNULL, text=True).strip()
        except (OSError, subprocess.CalledProcessError):
            pass
    return ''


def revision():
    return git('rev-parse', 'HEAD') or 'local-' + hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]


def parent_key(settings, path):
    *parents, key = path.split('.')
    for parent in parents:
        settings = settings[parent]
    return settings, key


def lookup(settings, path, missing=KeyError):
    try:
        parent, key = parent_key(settings, path)
        return parent[key]
    except KeyError:
        if missing is KeyError:
            raise
        return missing


def validate(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str) or not key or '.' in key or not key.isprintable():
                raise ValueError('Invalid settings key')
            validate(child)
    elif isinstance(value, list):
        for child in value:
            validate(child)
    elif isinstance(value, str) and not value.isprintable():
        raise ValueError('Invalid settings text')
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError('Invalid settings number')


def portable(settings, dropped=None, leaves=None):
    validate(settings)
    shipped = load_config_yaml(git('show', 'HEAD:config.yaml'))
    if not isinstance(shipped, dict) or not shipped:
        sys.exit('Cannot read shipped config.yaml. Use a current Git checkout with Git installed.')

    for path in EXCLUDED:
        try:
            parent, key = parent_key(shipped, path)
            parent.pop(key, None)
        except KeyError:
            continue

    def select(saved, schema, prefix=''):
        result = {}
        for key, value in saved.items():
            path = prefix + key
            default = schema.get(key)
            if isinstance(default, dict) and isinstance(value, dict):
                children = select(value, default, path + '.')
                if children:
                    result[key] = children
            elif (key in schema and not isinstance(default, dict) and not isinstance(value, dict)
                  and (not isinstance(value, list) or isinstance(default, list)
                       and all(isinstance(item, str) for item in value))):
                result[key] = value
                if leaves is not None:
                    leaves.add(path)
            elif path in CONFIRMATIONS and type(value) is CONFIRMATIONS[path]:
                result[key] = value
                if leaves is not None:
                    leaves.add(path)
            elif dropped is not None and path not in EXCLUDED:
                dropped.append(path)
        return result

    return select(settings, shipped)


def show_exclusions():
    for reason, action in [('setup', 'Keep the new setup answers'),
                           ('secret', 'Let the new install generate its key'),
                           ('device', 'Keep the new hardware settings')]:
        print(f'Excluded ({reason}) — {action}:',
              ', '.join(key for key, why in EXCLUDED.items() if why == reason))


def export_settings(path, config=None):
    config = (ROOT / 'config.yaml' if config is None else Path(config)).resolve()
    path = Path(path)
    parents = path.resolve().parents
    if config.parent in parents or ROOT.resolve() in parents:
        sys.exit('Choose an export path outside the source installation.')
    data = {'format': 'teslausb-settings', 'version': 1,
            'source': {'revision': revision(), 'exported_at': datetime.now(timezone.utc).isoformat(),
                       'hostname': socket.gethostname(), 'config': str(config)},
            'settings': portable(read_settings(config)), 'excluded': EXCLUDED}
    if not data['settings']:
        sys.exit('No portable settings matched.')
    raw = json.dumps(data, allow_nan=False, indent=2).encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        path.unlink()
        raise
    show_exclusions()


def restore_settings(path):
    config = ROOT / 'config.yaml'
    path = Path(path).resolve()
    if path == config.with_suffix('.yaml.previous').resolve():
        sys.exit('Move the export away from the settings backup before restoring.')
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if (data['format'] != 'teslausb-settings' or type(data['version']) is not int
                or data['version'] != 1 or not isinstance(data['settings'], dict)
                or not data['settings']):
            raise ValueError
        source = data['source']
        for key in ('revision', 'exported_at', 'hostname', 'config'):
            if not isinstance(source[key], str) or not source[key].isprintable() or not source[key]:
                raise ValueError
        dropped = []
        leaves = set()
        owner = portable(data['settings'], dropped, leaves)
    except (ValueError, KeyError, TypeError):
        sys.exit('Invalid or unsupported TeslaUSB settings export.')

    if shutil.disk_usage(ROOT).free < 16 * 1024**2:
        sys.exit('Free at least 16 MiB on the new card before restoring.')
    defaults = read_settings(config)
    plan = carry_settings(owner, defaults, preview=True)
    if path.stat().st_mode & 0o044:
        print('Warning: others can read this export. Use chmod 600 on the file.')
    print(f"From: {str(path)!r} ({source['hostname']} {source['config']} "
          f"at {source['revision']} exported {source['exported_at']})")
    print(f'To: {ROOT} on {socket.gethostname()} at {revision()}')
    for key in plan['carried']:
        print(f'{key}: {lookup(defaults, key, None)!r} -> {lookup(owner, key)!r}')
    for item in plan['skipped']:
        print(f"Skipped {item['key']}: {item['reason']}")
    print('Dropped:', ', '.join(sorted(dropped + plan['dropped'])) or 'none')
    show_exclusions()

    if not plan['carried']:
        matched = leaves.difference(plan['dropped'], (item['key'] for item in plan['skipped']))
        print('Nothing to change.' if matched else 'Warning: No portable settings matched.')
        return

    try:
        if input('Type yes to restore on the new card: ').strip() != 'yes':
            sys.exit('Restore cancelled.')
    except (EOFError, KeyboardInterrupt):
        sys.exit('Restore cancelled.')

    with redirect_stdout(io.StringIO()):
        from helpers.config_updater import update_config_yaml

    def changes(latest):
        if latest != defaults:
            sys.exit('Settings changed. Run restore again to review them.')
        return carry_settings(owner, latest)[0]

    update_config_yaml(changes)
    print('1. Run sudo systemctl restart gadget_web.service')
    print('2. Reconnect your cloud provider on the Cloud page.')
    print('3. Reconnect Wi-Fi and confirm trusted networks.')
    print('4. Hotspot usage resets to zero. Lower the limit to your remaining allowance.')
    print('5. Reissue status and alert grants.')
    print('6. Create a new incident key with sudo python3 scripts/web/incident.py setup.')
    print('7. Pin the card ID again only for a confirmed Swissbit S-56u.')
    print('8. Run the first recording check and confirm the cameras and incident time zone.')


def migration_cli(args):
    try:
        if args[0] == '--export' and len(args) == 4 and args[2] == '--config':
            export_settings(args[1], args[3])
        elif len(args) != 2:
            sys.exit('Use --export FILE [--config PATH] or --restore FILE.')
        elif args[0] == '--export':
            export_settings(args[1])
        else:
            restore_settings(args[1])
    except FileExistsError:
        sys.exit('Export already exists. Choose an unused file name.')
    except OSError as exc:
        hint = ' Rerun with sudo.' if isinstance(exc, PermissionError) and args[0] == '--restore' else ''
        sys.exit(f'Cannot access settings file: {exc.strerror or type(exc).__name__}.{hint}')
    except (TypeError, ValueError):
        sys.exit('Cannot read or serialize settings. Check config.yaml for invalid keys or values.')


if __name__ == '__main__':
    try:
        if sys.argv[1] in ('--export', '--restore'):
            migration_cli(sys.argv[1:])
        elif sys.argv[1] == '--preview':
            print(json.dumps(carry_settings(read_settings(sys.argv[2]),
                                            read_settings(sys.argv[3]), preview=True)))
        else:
            main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else None)
    except Exception as exc:
        # Parser errors may quote an entire line containing a secret.
        sys.exit(type(exc).__name__)
