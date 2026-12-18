"""Read config.yaml without silently turning ambiguous settings into permission to delete."""

import yaml


def _check_cleanup(node):
    if not isinstance(node, yaml.MappingNode):
        return
    keys = set()
    for key, value in node.value:
        if key.value in keys or key.tag == "tag:yaml.org,2002:merge":
            raise ValueError("Duplicate or inherited cleanup setting")
        keys.add(key.value)
        if (key.value == "enabled" and value.tag == "tag:yaml.org,2002:bool"
                and value.value.lower() not in ("true", "false")):
            raise ValueError("Use true or false for cleanup switches")
        _check_cleanup(value)


class _ConfigLoader(yaml.SafeLoader):
    def flatten_mapping(self, node):
        # PyYAML can discard earlier << mappings while expanding inherited keys.
        if sum(key.tag == "tag:yaml.org,2002:merge" for key, _ in node.value) > 1:
            raise ValueError("Duplicate YAML merge key")
        super().flatten_mapping(node)
        seen = set()
        for key, value in node.value:
            if key.value == "cleanup":
                if key.value in seen:
                    raise ValueError("Duplicate cleanup section")
                seen.add(key.value)
                _check_cleanup(value)
            if key.value in ("cloud_archive", "provider", "remote_path", "delete_unsynced"):
                if key.value in seen:
                    raise ValueError("Duplicate cloud setting")
                seen.add(key.value)
            if (key.value == "delete_unsynced" and value.tag == "tag:yaml.org,2002:bool"
                    and value.value.lower() not in ("true", "false")):
                raise ValueError("Use true, false or null for delete_unsynced")


def load_config_yaml(stream):
    return yaml.load(stream, Loader=_ConfigLoader)
