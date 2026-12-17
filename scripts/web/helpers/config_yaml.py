"""Read config.yaml without silently turning ambiguous settings into permission to delete."""

import yaml


class _ConfigLoader(yaml.SafeLoader):
    def flatten_mapping(self, node):
        # PyYAML can discard earlier << mappings while expanding inherited keys.
        if sum(key.tag == "tag:yaml.org,2002:merge" for key, _ in node.value) > 1:
            raise ValueError("Duplicate YAML merge key")
        super().flatten_mapping(node)
        seen = set()
        for key, value in node.value:
            if key.value in ("cloud_archive", "provider", "remote_path", "delete_unsynced"):
                if key.value in seen:
                    raise ValueError("Duplicate cloud setting")
                seen.add(key.value)
            if (key.value == "delete_unsynced" and value.tag == "tag:yaml.org,2002:bool"
                    and value.value.lower() not in ("true", "false")):
                raise ValueError("Use true, false or null for delete_unsynced")


def load_config_yaml(stream):
    return yaml.load(stream, Loader=_ConfigLoader)
