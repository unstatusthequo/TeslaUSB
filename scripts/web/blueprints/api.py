"""Blueprint for API endpoints."""

import json
import os
import sqlite3
from urllib.parse import urlsplit
from flask import Blueprint, Response, abort, jsonify, request

from services.partition_mount_service import check_operation_in_progress
from services.partition_service import get_mount_path
from config import CHIMES_FOLDER

api_bp = Blueprint('api', __name__, url_prefix='/api')


def _origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
            or parsed.path or parsed.query or parsed.fragment):
        raise ValueError('Invalid origin')
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == 'https' else 80
    return parsed.scheme, parsed.hostname, port


@api_bp.route('/first-check', methods=['GET', 'POST'])
def first_check():
    from services import first_check as checks

    if request.method == 'POST':
        try:
            if _origin(request.headers.get('Origin', '')) != _origin(request.host_url[:-1]):
                abort(403)
        except ValueError:
            abort(403)
        body = request.get_json()
        if not isinstance(body, dict) or not isinstance(body.get('clip'), str) or not body['clip'].strip():
            abort(400)
        try:
            if body['clip'] != checks.confirmable_clip():
                abort(409)
            checks.confirm(body['clip'])
        except (OSError, ValueError, sqlite3.Error):
            abort(503)
        return '', 204

    response = jsonify(checks.snapshot())
    response.cache_control.no_store = True
    return response


@api_bp.get("/recording/status")
def recording_status():
    from services.recording_status import monitor

    sample = monitor.snapshot()
    response = jsonify(sample)
    if sample is None:
        response.status_code = 503
    response.cache_control.no_store = True
    return response


@api_bp.get("/storage/health")
def storage_health():
    from services.storage_health import snapshot

    response = jsonify(snapshot())
    response.cache_control.no_store = True
    return response


@api_bp.get("/storage/troubleshooting")
def troubleshooting():
    from services.troubleshooting import snapshot

    report = snapshot()
    # Match the browser's indented preview so the saved file also fits.
    payload = json.dumps(report, indent=2).encode('utf-8')
    if report is None or len(payload) > 4096:
        response = jsonify(None)
        response.status_code = 503
    else:
        response = Response(payload, mimetype='application/json')
    response.cache_control.no_store = True
    return response


@api_bp.get("/storage/forecast")
def storage_forecast():
    from services.storage_forecast import snapshot

    response = jsonify(snapshot())
    response.cache_control.no_store = True
    response.headers['Content-Disposition'] = 'attachment; filename="teslausb-storage.json"'
    return response


@api_bp.route("/operation_status")
def operation_status():
    """
    Check if a file operation is currently in progress.
    
    Used by JavaScript to poll operation status and trigger auto-refresh
    when operations complete.
    
    Returns:
        JSON with operation status details
    """
    status = check_operation_in_progress()
    return jsonify(status)


@api_bp.route("/chime_filenames")
def chime_filenames():
    """
    Get list of existing chime filenames.
    
    Used by JavaScript to avoid filename collisions when uploading.
    
    Returns:
        JSON array of filenames
    """
    filenames = []
    part2_mount = get_mount_path("part2")
    
    if part2_mount:
        chimes_dir = os.path.join(part2_mount, CHIMES_FOLDER)
        if os.path.isdir(chimes_dir):
            try:
                entries = os.listdir(chimes_dir)
                for entry in entries:
                    if entry.lower().endswith(('.wav', '.mp3')):
                        full_path = os.path.join(chimes_dir, entry)
                        if os.path.isfile(full_path):
                            filenames.append(entry)
            except Exception:
                pass
    
    return jsonify({"filenames": filenames})


@api_bp.route("/rename_chime/<old_filename>/<new_filename>", methods=['POST'])
def rename_chime(old_filename, new_filename):
    """
    Rename a lock chime file without re-encoding.
    
    Used when user only changes filename in trim editor without modifying audio.
    Uses mode-aware operations for safe renaming.
    
    Args:
        old_filename: Current filename
        new_filename: Desired new filename
    
    Returns:
        JSON with success status
    """
    from services.lock_chime_service import rename_chime_file
    
    try:
        result = rename_chime_file(old_filename, new_filename)
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@api_bp.route("/gadget_state", methods=['GET'])
def gadget_state():
    """
    Check the current USB gadget state.
    
    Returns:
        JSON with state information including:
        - healthy: bool indicating if system is in good state
        - issues_found: list of detected issues
        - fixes_applied: list of automatic fixes applied
        - errors: list of errors encountered
    """
    from services.partition_mount_service import check_and_recover_gadget_state
    
    try:
        state = check_and_recover_gadget_state()
        return jsonify(state)
    except Exception as e:
        return jsonify({
            "healthy": False,
            "issues_found": ["Failed to check state"],
            "fixes_applied": [],
            "errors": [str(e)]
        }), 500


@api_bp.route("/recent_archive/trigger", methods=['POST'])
def recent_archive_trigger():
    """Start a one-shot RecentClips → SD-card archive in gadget_web.

    Designed to be called from the NetworkManager dispatcher script
    (``99-teslausb-cloud-refresh``). The dispatcher process is short
    lived, so any background thread it starts dies when it exits.
    Routing the trigger through this endpoint runs the work inside
    the long-lived ``gadget_web`` service instead, where the
    daemon thread can run to completion.

    Returns:
        JSON ``{started: bool, message: str}``. ``started=False`` is
        not an error — it means archiving is disabled or already in
        progress.
    """
    from services.video_archive_service import (
        trigger_archive_now, get_archive_status,
    )
    try:
        started = trigger_archive_now()
        if started:
            return jsonify({
                "started": True,
                "message": "Recent-clips archive started.",
            })
        status = get_archive_status()
        if status.get("running"):
            return jsonify({
                "started": False,
                "message": "Archive already running.",
            })
        return jsonify({
            "started": False,
            "message": "Archive disabled in config.yaml.",
        })
    except Exception as e:  # noqa: BLE001
        return jsonify({"started": False, "message": str(e)}), 500


@api_bp.route("/recent_archive/status")
def recent_archive_status():
    """Return the current RecentClips → SD-card archive status.

    The dispatcher script polls this to know when the archive run
    has finished so it can move on to triggering cloud sync.
    """
    from services.video_archive_service import get_archive_status
    try:
        return jsonify(get_archive_status())
    except Exception as e:  # noqa: BLE001
        return jsonify({"running": False, "error": str(e)}), 500


@api_bp.route("/recover_gadget", methods=['POST'])
def recover_gadget():
    """
    Manually trigger gadget state recovery.
    
    This endpoint attempts to fix common issues:
    - Empty or incorrect LUN backing file
    - Inconsistent mount states
    - Orphaned loop devices
    
    Returns:
        JSON with recovery results
    """
    from services.partition_mount_service import check_and_recover_gadget_state
    import logging
    
    logger = logging.getLogger(__name__)
    logger.info("Manual gadget recovery triggered via API")
    
    try:
        state = check_and_recover_gadget_state()
        
        if state['errors']:
            return jsonify({
                "success": False,
                "message": "Recovery encountered errors",
                "details": state
            }), 500
        
        if state['fixes_applied']:
            return jsonify({
                "success": True,
                "message": f"Applied {len(state['fixes_applied'])} fixes",
                "details": state
            })
        
        if state['healthy']:
            return jsonify({
                "success": True,
                "message": "System is healthy, no fixes needed",
                "details": state
            })
        
        return jsonify({
            "success": False,
            "message": "Issues found but no fixes could be applied",
            "details": state
        }), 500
        
    except Exception as e:
        logger.error(f"Error during manual recovery: {e}", exc_info=True)
        return jsonify({
            "success": False,
            "message": f"Recovery failed: {str(e)}",
            "details": {"errors": [str(e)]}
        }), 500

