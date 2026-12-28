"""The cameras this vehicle should record, shared by recording and incident checks.

``camera_layout`` in config.yaml is the owner's confirmed list. Until it exists,
the older ``web.recording_cameras`` and ``incident.expected_cameras`` settings
apply together, so a disagreement never drops a camera from either check.
"""

from typing import NamedTuple

import config

FOUR = config.CAMERA_ANGLES[:4]
PILLARS = frozenset(config.CAMERA_ANGLES[4:])


class Layout(NamedTuple):
    angles: tuple
    confirmed: bool
    legacy: dict  # older setting name -> cameras, only while unconfirmed
    add_pillars: bool  # Recording Status expects both pillars once either records
    invalid: bool

    @property
    def conflict(self):
        return len(set(self.legacy.values())) > 1


def ordered(cameras):
    """Return a valid camera list in the standard order, or None."""
    if (not isinstance(cameras, (list, tuple, set)) or not cameras
            or any(camera not in config.CAMERA_ANGLES for camera in cameras)):
        return None
    return tuple(camera for camera in config.CAMERA_ANGLES if camera in cameras)


def current():
    if 'camera_layout' in config.config:
        angles = ordered(config.config['camera_layout'])
        return Layout(angles or FOUR, angles is not None, {}, False, angles is None)

    legacy, invalid = {}, False
    web = config.config.get('web')
    count = str(web.get('recording_cameras')) if isinstance(web, dict) else None
    if count in ('4', '6'):
        legacy['web.recording_cameras'] = config.CAMERA_ANGLES[:int(count)]
    incident = config.config.get('incident')
    if isinstance(incident, dict) and 'expected_cameras' in incident:
        angles = ordered(incident['expected_cameras'])
        if angles:
            legacy['incident.expected_cameras'] = angles
        else:
            invalid = True
    angles = ordered({camera for cameras in legacy.values() for camera in cameras}) or FOUR
    return Layout(angles, False, legacy, 'web.recording_cameras' not in legacy, invalid)
