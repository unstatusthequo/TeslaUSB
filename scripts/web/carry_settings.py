"""Apply saved owner settings to a newly installed config.yaml."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

if __name__ == '__main__' and sys.argv[1:2] == ['--export']:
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


def revision():
    if (ROOT / '.git').exists():
        try:
            return subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT,
                                           stderr=subprocess.DEVNULL, text=True).strip()
        except (OSError, subprocess.CalledProcessError):
            pass
    return 'local-' + hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]


def portable(settings):
    for path in EXCLUDED:
        section, dot, key = path.partition('.')
        if not dot:
            settings.pop(section, None)
        elif isinstance(settings.get(section), dict):
            settings[section].pop(key, None)
    return settings


def show_exclusions():
    for reason, action in [('setup', 'Keep the new setup answers'),
                           ('secret', 'Let the new install generate its key'),
                           ('device', 'Keep the new hardware settings')]:
        print(f'Excluded ({reason}) — {action}:',
              ', '.join(key for key, why in EXCLUDED.items() if why == reason))


def export_settings(path):
    data = {'format': 'teslausb-settings', 'version': 1,
            'source': {'revision': revision(), 'exported_at': datetime.now(timezone.utc).isoformat()},
            'settings': portable(read_settings(ROOT / 'config.yaml')), 'excluded': EXCLUDED}
    raw = json.dumps(data, allow_nan=False, indent=2).encode()
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as out:
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())
    show_exclusions()


def restore_settings(path):
    config = ROOT / 'config.yaml'
    if Path(path).resolve() == config.with_suffix('.yaml.previous').resolve():
        sys.exit('Move the export away from the settings backup before restoring.')
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        if (data['format'] != 'teslausb-settings' or type(data['version']) is not int
                or data['version'] != 1 or not isinstance(data['settings'], dict)
                or not data['settings']):
            raise ValueError
        source = data['source']
        for key in ('revision', 'exported_at'):
            if not isinstance(source[key], str) or not source[key].isprintable() or not source[key]:
                raise ValueError
        owner = portable(data['settings'])
    except (ValueError, KeyError, TypeError):
        sys.exit('Invalid or unsupported TeslaUSB settings export.')

    if shutil.disk_usage(ROOT).free < 16 * 1024**2:
        sys.exit('Free at least 16 MiB on the new card before restoring.')
    defaults = read_settings(config)
    plan = carry_settings(owner, defaults, preview=True)
    print(f"From: {source['revision']} exported {source['exported_at']}")
    print(f'To: {ROOT} on {socket.gethostname()} at {revision()}')
    print('Carried:', ', '.join(plan['carried']) or 'none')
    for item in plan['skipped']:
        print(f"Skipped {item['key']}: {item['reason']}")
    print('Dropped:', ', '.join(plan['dropped']) or 'none')
    show_exclusions()

    if plan['carried']:
        try:
            if input('Type yes to restore on the new card: ').strip() != 'yes':
                sys.exit('Restore cancelled.')
        except EOFError:
            sys.exit('Restore cancelled.')

        with redirect_stdout(io.StringIO()):
            from helpers.config_updater import update_config_yaml

        def changes(latest):
            if latest != defaults:
                sys.exit('Settings changed. Run restore again to review them.')
            return carry_settings(owner, latest)[0]

        update_config_yaml(changes)
    else:
        print('Nothing to change.')
    print('1. Run sudo systemctl restart gadget_web.service')
    print('2. Reconnect your cloud provider on the Cloud page.')
    print('3. Run the first recording check and confirm the cameras.')


if __name__ == '__main__':
    try:
        if sys.argv[1] in ('--export', '--restore'):
            if len(sys.argv) != 3:
                sys.exit('Provide one settings file path.')
            if sys.argv[1] == '--export':
                try:
                    export_settings(sys.argv[2])
                except FileExistsError:
                    sys.exit('Export already exists. Choose an unused file name.')
            else:
                restore_settings(sys.argv[2])
        elif sys.argv[1] == '--preview':
            print(json.dumps(carry_settings(read_settings(sys.argv[2]),
                                            read_settings(sys.argv[3]), preview=True)))
        else:
            main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else None)
    except Exception as exc:
        # Parser errors may quote an entire line containing a secret.
        sys.exit(type(exc).__name__)
