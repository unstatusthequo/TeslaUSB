"""Apply saved owner settings to a newly installed config.yaml."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys

from helpers.config_yaml import load_config_yaml


# Confirmations are absent from shipped settings until the owner opts in.
CONFIRMATIONS = {'camera_layout': list, 'incident.timezone': str}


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


if __name__ == '__main__':
    try:
        if sys.argv[1] == '--preview':
            print(json.dumps(carry_settings(read_settings(sys.argv[2]),
                                            read_settings(sys.argv[3]), preview=True)))
        else:
            main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else None)
    except Exception as exc:
        # Parser errors may quote an entire line containing a secret.
        sys.exit(type(exc).__name__)
