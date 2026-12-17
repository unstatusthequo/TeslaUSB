"""
Shared config.yaml update utility.

Provides atomic writes to config.yaml from any blueprint or service.
Uses temp file + os.replace() for crash safety.
"""

from collections.abc import Callable
import os
import threading
import yaml

from config import CONFIG_YAML
from helpers.config_yaml import load_config_yaml


config_update_lock = threading.Lock()


def update_config_yaml(updates: dict | Callable[[dict], dict]) -> None:
    """Atomically update config.yaml with new values.

    Args:
        updates: Dict of dotted-key paths to new values,
                 e.g. ``{'cloud_archive.max_upload_mbps': 10}``, or a function
                 that computes those updates from the config under the lock.
    """
    with config_update_lock:
        with open(CONFIG_YAML, 'r') as f:
            cfg = load_config_yaml(f) or {}

        if callable(updates):
            updates = updates(cfg)
        for key, value in updates.items():
            keys = key.split('.')
            d = cfg
            for k in keys[:-1]:
                d = d.setdefault(k, {})
            d[keys[-1]] = value

        tmp_path = CONFIG_YAML + '.tmp'
        with open(tmp_path, 'w') as f:
            yaml.safe_dump(cfg, f, default_flow_style=False, sort_keys=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, CONFIG_YAML)
