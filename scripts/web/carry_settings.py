"""Apply saved owner settings to a newly installed config.yaml."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import sys

from helpers.config_yaml import load_config_yaml


# A confirmed setting has no shipped value. The two nullable settings
# accept an explicit owner override in place of automatic behavior.
CONFIRMATIONS = {'camera_layout': list, 'incident.timezone': str}
NULLABLE = {'cleanup.policies': dict, 'cloud_archive.delete_unsynced': bool}


def carry_settings(owner, defaults):
    patch = {}
    dropped = []
    missing = object()

    def visit(saved, current, prefix=''):
        for key, value in saved.items():
            if not isinstance(key, str) or not key or '.' in key or not key.isprintable():
                raise ValueError('Invalid settings key')
            path = prefix + key
            default = current.get(key, missing)
            if default is missing and CONFIRMATIONS.get(path) is type(value):
                patch[path] = value
            elif default is None and NULLABLE.get(path) is type(value):
                patch[path] = value
            elif isinstance(value, dict) and value and (
                    default is missing or (isinstance(default, dict) and default)):
                visit(value, current.get(key, {}), path + '.')
            elif type(value) is not type(default):
                dropped.append(path)
            elif value != default:
                patch[path] = value

    visit(owner, defaults)
    return patch, sorted(dropped)


def main(saved):
    # Importing config prints a first-install notice when reading shipped defaults.
    with redirect_stdout(io.StringIO()):
        from helpers.config_updater import update_config_yaml

    owner = load_config_yaml(Path(saved).read_bytes())
    if not isinstance(owner, dict) or not owner:
        raise ValueError('Expected owner settings')
    dropped = []

    def changes(defaults):
        patch, skipped = carry_settings(owner, defaults)
        dropped.extend(skipped)
        return patch

    update_config_yaml(changes)
    for key in dropped:
        print(f'Skipped setting: {key}')


if __name__ == '__main__':
    try:
        main(sys.argv[1])
    except Exception:
        # Parser errors may quote an entire line containing a secret.
        sys.exit('Could not carry forward config.yaml settings.')
