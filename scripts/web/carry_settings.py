"""Apply saved owner settings to a newly installed config.yaml."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import sys

from helpers.config_yaml import load_config_yaml


# Confirmations are absent from shipped settings until the owner opts in.
CONFIRMATIONS = {'camera_layout': list, 'incident.timezone': str}


def carry_settings(owner, defaults):
    patch = {}
    dropped = []
    missing = object()

    def visit(saved, current, prefix=''):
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
        dropped[:] = skipped
        return patch

    update_config_yaml(changes)
    for key in dropped:
        print(f'Skipped setting: {key}')


if __name__ == '__main__':
    try:
        main(sys.argv[1])
    except Exception as exc:
        # Parser errors may quote an entire line containing a secret.
        sys.exit(type(exc).__name__)
