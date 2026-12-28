"""Settings page where the owner confirms which cameras the vehicle records."""

import logging

from flask import Blueprint, flash, redirect, render_template, request, url_for

import config
from services import camera_layout, recording_status
from utils import get_base_context

camera_layout_bp = Blueprint('camera_layout', __name__, url_prefix='/settings/cameras')

logger = logging.getLogger(__name__)


def _label(camera):
    return camera.replace('_', ' ').capitalize()


def _names(cameras):
    return ', '.join(map(_label, camera_layout.ordered(cameras) or ())) or 'None'


def _suggestion(seen, expected):
    if seen & camera_layout.PILLARS:
        return 6
    if seen.issuperset(camera_layout.FOUR) and not camera_layout.PILLARS & expected:
        return 4
    return None


@camera_layout_bp.get('/')
def index():
    recording_status.monitor.snapshot()
    layout = camera_layout.current()
    seen, expected = recording_status.monitor.cameras()
    if layout.confirmed:
        suggested, checked = None, set(layout.angles)
    else:
        suggested = _suggestion(seen, expected)
        checked = expected | set(config.CAMERA_ANGLES[:suggested or 0])
    return render_template(
        'camera_layout.html',
        page='settings',
        layout=layout,
        cameras=[(camera, _label(camera)) for camera in config.CAMERA_ANGLES],
        checked=checked,
        suggested=suggested,
        observed=_names(seen),
        expected=_names(expected),
        missing=_names(expected - seen) if seen else None,
        unexpected=_names(seen - expected),
        legacy={name: _names(cameras) for name, cameras in layout.legacy.items()},
        **get_base_context(),
    )


@camera_layout_bp.post('/')
def save():
    from helpers.config_updater import update_config_yaml

    angles = camera_layout.ordered(request.form.getlist('camera'))
    if not angles:
        flash('Select at least one camera. Nothing was saved.', 'danger')
        return redirect(url_for('camera_layout.index'))
    removed = recording_status.monitor.cameras()[1] - set(angles)
    try:
        update_config_yaml({'camera_layout': list(angles)})
    except Exception:  # noqa: BLE001
        logger.exception('Failed to save the camera layout')
        flash('Could not save the camera layout. Check the web service log.', 'danger')
        return redirect(url_for('camera_layout.index'))

    # Apply now, without a web restart.
    config.config['camera_layout'] = list(angles)
    recording_status.monitor.reload_layout()
    message = f'Camera layout confirmed: {_names(angles)}.'
    if removed:
        message += f' No longer expected: {_names(removed)}.'
    flash(message, 'success')
    return redirect(url_for('camera_layout.index'))
