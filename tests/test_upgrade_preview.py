"""Settings preview reports leaf paths and type changes without values."""
from carry_settings import carry_settings


def test_preview_new_sections():
    defaults = {'incident': {'expected_cameras': ['front'], 'limits': {'before': 30}},
                'options': {}, 'existing': {'extra': {'enabled': True}}}
    preview = carry_settings({'existing': {}}, defaults, preview=True)
    assert preview['new'] == ['existing.extra.enabled', 'incident.expected_cameras',
                              'incident.limits.before', 'options']


def test_preview_skipped_types():
    owner = {'mapping': {'enabled': 'synthetic-private-value'}}
    defaults = {'mapping': {'enabled': True}}
    preview = carry_settings(owner, defaults, preview=True)
    assert preview['skipped'] == [{'key': 'mapping.enabled', 'reason': 'type changed from str to bool'}]
    assert 'synthetic-private-value' not in repr(preview)
    assert carry_settings(owner, defaults) == ({}, ['mapping.enabled'])
