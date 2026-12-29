"""Blueprint for mode control routes (present/edit mode switching)."""

import os
import subprocess
import threading
import time
import unicodedata
import logging
from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify

from config import GADGET_DIR, TARGET_USER
from utils import get_base_context
from helpers.admin_gate import admin_json
from services import mode_switch, network_policy, shutdown
from services.mode_service import classify, mode_display, observe
from services.partition_mount_service import check_operation_in_progress
from services.ap_service import ap_status, ap_force, get_ap_config, update_ap_config
from services.wifi_service import get_current_wifi_connection, update_wifi_credentials, get_available_networks, get_wifi_status, clear_wifi_status, get_saved_networks, forget_network, reorder_networks, connect_to_network

mode_control_bp = Blueprint('mode_control', __name__, url_prefix='/settings')

logger = logging.getLogger(__name__)

# How long we'll wait for the indexing worker to finish its current
# file before refusing the mode switch. The longest plausible parse on
# a Pi Zero 2 W is ~10 s; 30 s is comfortably above that without
# making the user click a stuck button.
_PAUSE_TIMEOUT_SECONDS = 30.0
_mode_lock = threading.Lock()
_waiting_for_mount = threading.Event()
_stopping = threading.Event()
# The switch this process is running or watching, and why its last request
# never reached the script. The script's own record is in services.mode_switch.
_switch_guard = threading.Lock()
_pending = None
_refused = None

_MODE_NAMES = {'present': 'Tesla USB', 'edit': 'Network Sharing'}


def startup_teslacam_path():
    from services.video_service import get_teslacam_path
    if mode_switch.read()[0]:
        return None  # A switch is moving the mounts.
    try:
        return get_teslacam_path()
    except (OSError, UnicodeError):
        return None


def stop_mount_watch():
    _stopping.set()


def watch_for_mount(on_attached):
    """Retry attachment after boot or a mode switch. Only boot starts workers."""
    _waiting_for_mount.set()

    def wait():
        while not _stopping.wait(1):
            with _mode_lock:
                path = startup_teslacam_path()
                if _stopping.is_set():
                    return
                if not path or not attach_watcher(path):
                    continue
                _waiting_for_mount.clear()
                if not _stopping.is_set():
                    on_attached(path)
                return

    threading.Thread(target=wait, name="teslacam-mount", daemon=True).start()


def _pause_worker_for_mode_switch(before_start=False) -> bool:
    """Pause the indexing worker between files. Returns True on success.

    ``before_start`` also pauses workers that have not started. A later start
    keeps the pause.

    On timeout (worker mid-file longer than ``_PAUSE_TIMEOUT_SECONDS``)
    we refuse the mode switch — unmounting while a clip is being parsed
    would either fail (busy) or corrupt the in-flight write. We also
    immediately clear the pause flag in the timeout path so the worker
    keeps making progress instead of staying frozen until the next
    successful mode switch.

    Phase 2b (issue #76): the archive worker is paused with the same
    contract — its mid-file copies must complete before we can swap
    the RO USB mount. If either worker fails to pause, the mode switch
    is refused; both are immediately resumed so neither stays frozen.

    Issue #89: the cleanup is centralized at the end so a partial
    success — one worker pauses OK but the other fails — fully
    unwinds the side that did pause. Before this, an indexer pause
    success followed by an archive pause failure would leave the
    indexer frozen until the next successful mode switch (and vice
    versa). For the archive worker this was a bounded data-loss path
    because Tesla rotates RecentClips after ~60 minutes.

    Failure semantics: if mapping is enabled and the pause API itself
    raises an unexpected exception, we treat that as a failure and
    refuse the mode switch — better to surface a 503 to the user than
    to let an unmount race a worker thread we can't see. If mapping is
    disabled (so there is no worker), we fail open.
    """
    try:
        from config import MAPPING_ENABLED
    except ImportError:
        MAPPING_ENABLED = False  # noqa: N806

    indexer_ok = True
    archive_ok = True
    indexer_paused = False
    archive_paused = False
    indexing_worker = None
    archive_worker = None

    try:
        from services import indexing_worker
        if before_start or indexing_worker.is_running():
            if indexing_worker.pause_worker(
                timeout=_PAUSE_TIMEOUT_SECONDS,
            ):
                indexer_paused = True
            else:
                indexing_worker.resume_worker()
                indexer_ok = False
    except ImportError as e:
        logger.debug("indexing_worker module not available: %s", e)
        indexing_worker = None
    except Exception as e:  # noqa: BLE001
        if MAPPING_ENABLED:
            logger.error(
                "Pause indexing worker failed (mapping enabled): %s", e,
            )
            indexer_ok = False
        else:
            logger.warning("Failed to pause indexing worker: %s", e)

    try:
        from services import archive_worker
        if before_start or archive_worker.is_running():
            if archive_worker.pause_worker(
                timeout=_PAUSE_TIMEOUT_SECONDS,
            ):
                archive_paused = True
            else:
                archive_worker.resume_worker()
                archive_ok = False
    except ImportError as e:
        logger.debug("archive_worker module not available: %s", e)
        archive_worker = None
    except Exception as e:  # noqa: BLE001
        # Archive failure is still a refusal — a mid-copy unmount can
        # produce a 0-byte ArchivedClips file (we'd lose the source
        # too if Tesla rotates it before the next archive cycle).
        logger.error("Pause archive worker failed: %s", e)
        archive_ok = False

    if not (indexer_ok and archive_ok):
        # Issue #89: unwind whichever side actually paused so neither
        # worker stays frozen after a refused mode switch.
        if indexer_paused and indexing_worker is not None:
            try:
                indexing_worker.resume_worker()
            except Exception as e:  # noqa: BLE001
                logger.exception(
                    "Failed to resume indexer after partial pause: %s", e,
                )
        if archive_paused and archive_worker is not None:
            try:
                archive_worker.resume_worker()
            except Exception as e:  # noqa: BLE001
                logger.exception(
                    "Failed to resume archive worker after partial pause: %s",
                    e,
                )
        return False

    return True


def _catch_up_after_switch(teslacam):
    """Index archive arrivals missed while the watcher was detached."""
    from config import MAPPING_ENABLED, MAPPING_DB_PATH
    if not MAPPING_ENABLED:
        return

    from services import indexing_worker
    from services.mapping_service import boot_catchup_scan
    if teslacam:
        try:
            summary = boot_catchup_scan(MAPPING_DB_PATH, teslacam)
            logger.info(
                "Post-mode-switch catch-up: scanned=%d, enqueued=%d",
                summary['scanned'], summary['enqueued'],
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("Catch-up after mode switch failed: %s", e)
    indexing_worker.ensure_worker_started()


def _resume_worker_after_mode_switch() -> None:
    """Resume both workers now. A pending attachment owns its catch-up scan."""
    try:
        from services import indexing_worker
        if not _waiting_for_mount.is_set():
            _catch_up_after_switch(startup_teslacam_path())
        indexing_worker.resume_worker()
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to resume indexing worker: %s", e)
    # Resume the archive worker independently so a failure to resume
    # the indexer doesn't leave the archive frozen (and vice-versa).
    try:
        from services import archive_worker
        archive_worker.ensure_worker_started()
        archive_worker.resume_worker()
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to resume archive worker: %s", e)


def _restart_watcher_after_mode_switch() -> None:
    """Re-attach the file watcher to whatever mount paths now exist.

    Mode switches swap which directories are mounted RO/RW. The
    pre-switch inotify watches still point at the old (now-unmounted)
    inodes, so we tear them down and re-add fresh watches on whatever
    is mounted now.
    """
    if _waiting_for_mount.is_set():
        return
    if not attach_watcher(startup_teslacam_path()):
        watch_for_mount(_catch_up_after_switch)


def _finish_switch(succeeded):
    """Watch the new mounts after a switch that worked, then resume the workers."""
    try:
        if succeeded:
            _restart_watcher_after_mode_switch()
    finally:
        _resume_worker_after_mode_switch()


def attach_watcher(teslacam):
    """Keep the archive watched and report whether all recording paths are covered."""
    try:
        from services import file_watcher_service
        from config import ARCHIVE_DIR, ARCHIVE_ENABLED
        if teslacam and not os.path.isdir(teslacam):
            return False
        paths = [teslacam] if teslacam else []
        archive = ARCHIVE_ENABLED and os.path.isdir(ARCHIVE_DIR)
        if archive:
            paths.append(ARCHIVE_DIR)
        if not paths:
            return False
        # The mount loop already retries. Never wait for a vanished path
        # while holding the mode lock.
        restarted = file_watcher_service.restart_watcher(paths, mount_wait_seconds=0)
        status = file_watcher_service.get_watcher_status()
        if archive and not status['running']:
            file_watcher_service.start_watcher([ARCHIVE_DIR])
        return (restarted and status['running'] and teslacam in paths
                and set(paths).issubset(status['watch_paths']))
    except Exception as e:
        logger.warning("Failed to restart file watcher: %s", e)
    return False


def _request_switch(target):
    """Start a switch unless one is already running."""
    global _pending, _refused
    with _switch_guard:
        running, before, _ = mode_switch.read()
        if _pending or running or shutdown.is_active():
            return False
        shutdown.state = shutdown.State('idle')
        _pending, _refused = target, None
    threading.Thread(target=_run_switch, args=(target, before),
                     name="mode-switch", daemon=True).start()
    return True


def _run_switch(target, before):
    """Pause the workers, run the switch unit, then resume them."""
    global _pending, _refused
    not_started = (
        f"The switch to {_MODE_NAMES[target]} did not start. Another USB operation may be "
        "running. If it keeps failing, run sudo journalctl -u "
        f"{mode_switch.UNIT.format(target)}. After an upgrade, run setup_usb.sh."
    )
    try:
        with _mode_lock:
            # Unmounting while a clip is being parsed or copied would fail or
            # corrupt it, so a worker that will not pause refuses the switch.
            if not _pause_worker_for_mode_switch():
                _refused = ("Cannot switch modes while clips are being indexed or archived. "
                            "Wait a few seconds, then retry.")
                return
            succeeded = False
            try:
                succeeded = mode_switch.start(target)
                if not succeeded:
                    # A script that ran explains itself in its record.
                    after = mode_switch.read()[1]
                    if not after or (before and after['attempt'] == before['attempt']):
                        _refused = not_started
            finally:
                _finish_switch(succeeded)
    except Exception:  # noqa: BLE001
        logger.exception("Mode switch to %s failed", target)
        _refused = not_started
    finally:
        _pending = None


def adopt_running_switch():
    """After a dashboard restart, hold the workers off a switch still running.

    Call this before anything starts a worker: the pause is set before it
    returns, so none can open a drive the switch is moving.
    """
    global _pending
    running, record, _ = mode_switch.read()
    if not running:
        return
    _pending = record['target'] if record else 'present'
    _pause_worker_for_mode_switch(before_start=True)

    def watch():
        global _pending
        try:
            with _mode_lock:
                succeeded = False
                try:
                    mode_switch.wait()
                    after = mode_switch.read()[1]
                    succeeded = bool(after) and after['outcome'] == 'succeeded'
                finally:
                    _finish_switch(succeeded)
        finally:
            _pending = None

    threading.Thread(target=watch, name="mode-switch", daemon=True).start()


def switch_pending():
    return bool(_pending or mode_switch.read()[0])


def mode_state():
    """What the drives are really doing, and how the latest switch went."""
    running, record, last_failure = mode_switch.read()
    switching = _pending
    if running and not switching:
        switching = record['target'] if record else 'present'
    verified, disagreements = classify(observe())
    return {
        "verified_mode": verified,
        "disagreements": disagreements,
        "switching": switching,
        "switch": record,
        "last_failure": last_failure,
        "refused": _refused,
        "file_operation": check_operation_in_progress()['in_progress'],
    }


def _status_card(state):
    """Pick the Settings device card and the note shown under it."""
    # A mixed state never gets a healthy card: a quick edit or a refused
    # connection adds its explanation to the list of disagreements.
    card = 'switching' if state['switching'] else state['verified_mode']

    record = state['switch']
    notice = None
    if not state['switching']:
        notice = state['refused']
        if not notice and record and record['error']:
            what = 'was interrupted' if record['outcome'] == 'interrupted' else 'failed'
            notice = (f"The last switch to {_MODE_NAMES[record['target']]} {what} while "
                      f"{record['step_label']}. {record['error']}")
    step = ''
    if state['switching'] and record and record['outcome'] == 'running':
        step = record['step_label']
    return {
        'card_mode': card,
        'switch_notice': notice,
        'switch_step': step,
        'switch_name': _MODE_NAMES.get(state['switching']),
        'retry_target': record['target'] if record and record['error'] else 'present',
        'disagreements': state['disagreements'],
        'file_operation': state['file_operation'],
        'last_mode': mode_display()[1],
    }


def _trigger_cloud_sync_after_mode_switch():
    """Wake the continuous cloud archive worker after a mode switch.

    Phase 3b (#99): the worker is always alive; this just nudges it
    so it re-checks the queue immediately rather than waiting for the
    next idle timeout. Tesla may have written new events while the
    USB gadget was in edit mode (gadget unbound), so the next drain
    needs to discover them.
    """
    try:
        from config import CLOUD_ARCHIVE_ENABLED, CLOUD_ARCHIVE_DB_PATH
        if not CLOUD_ARCHIVE_ENABLED:
            return
        from services.video_service import get_teslacam_path
        from services.cloud_archive_service import trigger_auto_sync
        teslacam = get_teslacam_path()
        if teslacam:
            trigger_auto_sync(teslacam, CLOUD_ARCHIVE_DB_PATH)
    except Exception as e:
        logger.warning("Cloud sync after mode switch failed: %s", e)


def _get_system_info():
    """Gather device information for the System settings section."""
    import socket
    import platform

    info = {
        'hostname': socket.gethostname(),
        'platform': platform.machine(),
        'python': platform.python_version(),
    }

    # IP addresses
    try:
        result = subprocess.run(
            ['hostname', '-I'], capture_output=True, text=True, timeout=3
        )
        info['ip_addresses'] = result.stdout.strip().split() if result.returncode == 0 else []
    except Exception:
        info['ip_addresses'] = []

    # Uptime
    try:
        with open('/proc/uptime', 'r') as f:
            secs = float(f.read().split()[0])
        days, rem = divmod(int(secs), 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        parts = []
        if days > 0:
            parts.append(f"{days}d")
        if hours > 0:
            parts.append(f"{hours}h")
        parts.append(f"{mins}m")
        info['uptime'] = ' '.join(parts)
    except Exception:
        info['uptime'] = 'unknown'

    # Disk image sizes
    from config import IMG_CAM_PATH, IMG_LIGHTSHOW_PATH, IMG_MUSIC_PATH, MUSIC_ENABLED
    images = [
        ('TeslaCam', IMG_CAM_PATH),
        ('LightShow', IMG_LIGHTSHOW_PATH),
    ]
    if MUSIC_ENABLED:
        images.append(('Music', IMG_MUSIC_PATH))
    info['disk_images'] = []
    for label, path in images:
        try:
            size = os.path.getsize(path)
            info['disk_images'].append({
                'label': label,
                'size_gb': round(size / (1024 ** 3), 1),
            })
        except OSError:
            pass

    # Git version
    try:
        result = subprocess.run(
            ['git', '-c', f'safe.directory={GADGET_DIR}',
             '--no-pager', 'log', '--oneline', '-1'],
            capture_output=True, text=True, timeout=3,
            cwd=GADGET_DIR,
        )
        if result.returncode == 0 and result.stdout.strip():
            info['version'] = result.stdout.strip()
        else:
            info['version'] = 'unknown'
    except Exception:
        info['version'] = 'unknown'

    # Memory
    try:
        with open('/proc/meminfo', 'r') as f:
            meminfo = {}
            for line in f:
                k, _, v = line.partition(':')
                if v:
                    meminfo[k.strip()] = v.strip()
            total_kb = int(meminfo.get('MemTotal', '0').split()[0])
            avail_kb = int(meminfo.get('MemAvailable', '0').split()[0])
            info['mem_total_mb'] = round(total_kb / 1024)
            info['mem_avail_mb'] = round(avail_kb / 1024)
    except Exception:
        info['mem_total_mb'] = 0
        info['mem_avail_mb'] = 0

    return info


@mode_control_bp.route("/")
def index():
    """Main page with control buttons."""
    start_time = time.time()
    timings = {}

    # Measure get_base_context (includes mode_display)
    t0 = time.time()
    ctx = get_base_context()
    timings['mode_display'] = time.time() - t0

    # Measure ap_status
    t0 = time.time()
    ap = ap_status()
    timings['ap_status'] = time.time() - t0

    # Measure get_ap_config
    t0 = time.time()
    ap_config = get_ap_config()
    timings['get_ap_config'] = time.time() - t0

    # Measure get_current_wifi_connection
    t0 = time.time()
    wifi_status = get_current_wifi_connection()
    timings['wifi_status'] = time.time() - t0

    # Get any pending WiFi change status (for displaying alerts)
    wifi_change_status = get_wifi_status()

    total_time = time.time() - start_time
    timings['total'] = total_time

    # Log performance metrics
    logger.info(f"Settings page load times: mode={timings['mode_display']:.3f}s, "
                f"ap_status={timings['ap_status']:.3f}s, "
                f"ap_config={timings['get_ap_config']:.3f}s, "
                f"wifi={timings['wifi_status']:.3f}s, "
                f"total={total_time:.3f}s")

    return render_template(
        'index.html',
        page='settings',
        **ctx,
        **_status_card(mode_state()),
        ap_status=ap,
        ap_config=ap_config,
        wifi_status=wifi_status,
        wifi_change_status=wifi_change_status,
        system_info=_get_system_info(),
        auto_refresh=False,
        # Config settings for editable sections
        cfg_archive=_get_archive_config(),
        cfg_mapping=_get_mapping_config(),
        cfg_network=_get_network_config(),
    )

def _switch_response(target):
    """202 when a switch starts, 409 when one is already running."""
    started = _request_switch(target)
    return jsonify(mode_state()), 202 if started else 409


@mode_control_bp.route("/present_usb", methods=["POST"])
def present_usb():
    """Switch to USB gadget presentation mode."""
    return _switch_response('present')


@mode_control_bp.route("/edit_usb", methods=["POST"])
def edit_usb():
    """Switch to edit mode with local mounts and Samba."""
    return _switch_response('edit')


@mode_control_bp.get("/shutdown")
def shutdown_status():
    response = jsonify(shutdown.preview())
    response.cache_control.no_store = True
    return response


@mode_control_bp.post("/shutdown")
@admin_json()
def shutdown_device():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get('confirm') is not True:
        return jsonify(error='Confirmation required.'), 400
    return shutdown.start()


@mode_control_bp.route("/mode_status")
def mode_status():
    """Light enough to poll during a switch."""
    return jsonify(mode_state())


@mode_control_bp.route("/status")
def status():
    """Simple status endpoint for health checks."""
    ctx = get_base_context()
    ap = ap_status()
    return {
        "status": "running",
        "gadget_dir": GADGET_DIR,
        "mode": ctx['mode_token'],
        "mode_label": ctx['mode_label'],
        "mode_class": ctx['mode_class'],
        "share_paths": ctx['share_paths'],
        "ap": ap,
        **mode_state(),
    }


@mode_control_bp.route("/ap/force", methods=["POST"])
def force_ap():
    """Force the fallback AP on/off/auto via web UI.

    - Start AP Now: Sets force-on mode (persists across reboot)
    - Stop AP: Returns to auto mode (persists, AP only starts if WiFi fails)
    """
    action = request.form.get("mode", "auto")
    allowed = {
        "on": "force-on",
        "off": "force-auto",  # Stop AP and return to auto mode
    }
    if action not in allowed:
        flash("Invalid AP action", "error")
        return redirect(url_for("mode_control.index"))

    try:
        ap_force(allowed[action])
        if action == "on":
            flash("AP forced on - will remain on even after reboot", "success")
        elif action == "off":
            flash("AP stopped and auto mode restored - AP will only start if WiFi becomes unavailable", "info")
    except Exception as exc:  # noqa: BLE001
        flash(f"Failed to update AP state: {exc}", "error")

    return redirect(url_for("mode_control.index"))


@mode_control_bp.route("/ap/configure", methods=["POST"])
def configure_ap():
    """Update AP SSID and password."""
    ssid = request.form.get("ssid", "").strip()
    passphrase = request.form.get("passphrase", "").strip()

    if not ssid:
        flash("SSID cannot be empty", "error")
        return redirect(url_for("mode_control.index"))

    try:
        update_ap_config(ssid, passphrase)
        flash(f"AP credentials updated. New SSID: {ssid}. Please reconnect if currently connected to the AP.", "success")
    except ValueError as exc:
        flash(f"Validation error: {exc}", "error")
    except Exception as exc:  # noqa: BLE001
        flash(f"Failed to update AP credentials: {exc}", "error")

    return redirect(url_for("mode_control.index"))


@mode_control_bp.route("/wifi/configure", methods=["POST"])
def configure_wifi():
    """Update WiFi client credentials."""
    ssid = request.form.get("wifi_ssid", "").strip()
    password = request.form.get("wifi_password", "").strip()

    if not ssid:
        flash("WiFi SSID cannot be empty", "error")
        return redirect(url_for("mode_control.index"))

    try:
        result = update_wifi_credentials(ssid, password)

        if result.get("success"):
            flash(f"✓ {result.get('message', 'WiFi updated successfully')}", "success")
        else:
            flash(f"⚠ {result.get('message', 'Failed to connect to WiFi network')}", "warning")

    except ValueError as exc:
        flash(f"Validation error: {exc}", "error")
    except Exception as exc:  # noqa: BLE001
        flash(f"Error updating WiFi: {exc}", "error")

    return redirect(url_for("mode_control.index"))


@mode_control_bp.route("/wifi/scan", methods=["GET"])
def scan_wifi_networks():
    """Scan for available WiFi networks and return as JSON."""
    try:
        networks = get_available_networks()
        return {
            "success": True,
            "networks": networks,
        }
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Error scanning WiFi networks: {exc}")
        return {
            "success": False,
            "error": str(exc),
            "networks": [],
        }


@mode_control_bp.route("/wifi/dismiss-status", methods=["POST"])
def dismiss_wifi_status():
    """Dismiss the WiFi change status alert."""
    clear_wifi_status()
    return {"success": True}


@mode_control_bp.get("/api/wifi/policy")
def wifi_policy():
    from services.recording_status import monitor

    health = monitor.cached_health()
    recording = {key: health.get(key) for key in ("state", "age_seconds", "gaps")} if health else None
    response = jsonify(**network_policy.status(), recording=recording)
    response.cache_control.no_store = True
    return response


@mode_control_bp.route("/api/wifi/saved")
def api_wifi_saved():
    """List saved WiFi networks with signal and priority."""
    try:
        return jsonify(get_saved_networks())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@mode_control_bp.route("/api/wifi/reorder", methods=["POST"])
def api_wifi_reorder():
    """Reorder WiFi network priorities."""
    data = request.get_json(silent=True) or {}
    networks = data.get("networks", [])
    if not networks:
        return jsonify({"success": False, "message": "No networks provided"}), 400
    try:
        result = reorder_networks(networks)
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@mode_control_bp.route("/api/wifi/forget", methods=["POST"])
def api_wifi_forget():
    """Forget a saved WiFi network."""
    data = request.get_json(silent=True) or {}
    name = data.get("name", "")
    if not name:
        return jsonify({"success": False, "message": "No network name provided"}), 400
    try:
        result = forget_network(name)
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@mode_control_bp.route("/api/wifi/connect", methods=["POST"])
def api_wifi_connect():
    """Manually reconnect to a saved WiFi network.

    Drops the offline AP if it is currently up so the single-radio chip can
    associate. Returns 202 Accepted with `started: True` when a worker was
    spawned; the actual outcome is written to the WiFi status file. Returns
    409 Conflict if another connect attempt is already in progress.
    """
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"success": False, "message": "No network name provided"}), 400
    try:
        result = connect_to_network(name)
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500

    if result.get("started"):
        return jsonify(result), 202
    if result.get("in_progress"):
        return jsonify(result), 409
    if not result.get("success"):
        # Validation failure (unknown network) or already-connected no-op.
        return jsonify(result), 400 if "saved list" in result.get("message", "") else 200
    return jsonify(result), 200


@mode_control_bp.route("/api/wifi/scan")
def api_wifi_scan():
    """Scan for available WiFi networks (JSON API)."""
    try:
        return jsonify(get_available_networks(rescan=True))
    except Exception:
        return jsonify([])


# ---------------------------------------------------------------------------
# Settings Config Helpers
# ---------------------------------------------------------------------------

def _get_archive_config() -> dict:
    """Read current archive settings for the settings page."""
    from config import (
        ARCHIVE_ENABLED,
        ARCHIVE_RETENTION_DAYS, ARCHIVE_MIN_FREE_SPACE_GB,
    )
    return {
        'enabled': ARCHIVE_ENABLED,
        'retention_days': ARCHIVE_RETENTION_DAYS,
        'min_free_space_gb': ARCHIVE_MIN_FREE_SPACE_GB,
    }


def _get_mapping_config() -> dict:
    """Read current mapping settings for the settings page."""
    from config import (
        MAPPING_ENABLED,
        MAPPING_TRIP_GAP_MINUTES, MAPPING_EVENT_THRESHOLDS,
    )
    return {
        'enabled': MAPPING_ENABLED,
        'trip_gap_minutes': MAPPING_TRIP_GAP_MINUTES,
        'speed_limit_mph': round(MAPPING_EVENT_THRESHOLDS.get('speed_limit_mps', 35.76) * 2.237, 0),
    }


def _get_network_config() -> dict:
    """Read current network settings for the settings page."""
    from config import config
    return {
        'samba_password': config.get('network', {}).get('samba_password', ''),
    }


# ---------------------------------------------------------------------------
# Settings Update Routes
# ---------------------------------------------------------------------------

@mode_control_bp.route("/save/archive", methods=["POST"])
def save_archive_settings():
    """Save archive settings from the settings page."""
    from helpers.config_updater import update_config_yaml

    try:
        updates = {
            'archive.enabled': 'enabled' in request.form,
            'archive.retention_days': max(1, int(request.form.get('retention_days', 30))),
            'archive.min_free_space_gb': max(1, int(request.form.get('min_free_space_gb', 10))),
        }
        update_config_yaml(updates)
        flash("Archive settings saved. Restart service to apply.", "success")
    except (ValueError, TypeError) as e:
        flash(f"Invalid value: {e}", "danger")
    except Exception as e:
        flash(f"Failed to save: {e}", "danger")

    return redirect(url_for('mode_control.index'))


@mode_control_bp.route("/save/mapping", methods=["POST"])
def save_mapping_settings():
    """Save mapping/indexing settings from the settings page."""
    from helpers.config_updater import update_config_yaml

    try:
        speed_mph = float(request.form.get('speed_limit_mph', 80))
        speed_mps = round(speed_mph / 2.237, 2)

        updates = {
            'mapping.enabled': 'enabled' in request.form,
            'mapping.trip_gap_minutes': max(1, int(request.form.get('trip_gap_minutes', 5))),
            'mapping.event_detection.speed_limit_mps': speed_mps,
        }
        update_config_yaml(updates)
        flash("Mapping settings saved. Restart service to apply.", "success")
    except (ValueError, TypeError) as e:
        flash(f"Invalid value: {e}", "danger")
    except Exception as e:
        flash(f"Failed to save: {e}", "danger")

    return redirect(url_for('mode_control.index'))


@mode_control_bp.route("/save/network", methods=["POST"])
def save_network_settings():
    """Save network settings (Samba password) from the settings page."""
    from helpers.config_updater import update_config_yaml

    password = request.form.get('samba_password', '')
    if not password.strip():
        flash("Samba password cannot be empty.", "danger")
        return redirect(url_for('mode_control.index'))
    if any(unicodedata.category(c) in ('Cc', 'Zl', 'Zp') for c in password):
        flash("Samba password cannot contain line breaks or control characters.", "danger")
        return redirect(url_for('mode_control.index'))
    if len(password) > 128:
        flash("Samba password must be 128 characters or fewer.", "danger")
        return redirect(url_for('mode_control.index'))

    try:
        update_config_yaml({'network.samba_password': password})
        result = subprocess.run(
            ["sudo", "-n", "smbpasswd", "-s", "-a", TARGET_USER],
            input=f"{password}\n{password}\n",
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=10,
        )
        if result.returncode == 0:
            flash("Samba password updated.", "success")
        else:
            flash("Password saved to config but Samba update failed. Run setup_usb.sh to apply.", "warning")
    except Exception as e:
        logger.warning("Samba password save failed: %s", type(e).__name__)
        flash("Failed to save the Samba password. Check the service log.", "danger")

    return redirect(url_for('mode_control.index'))

    try:
        update_config_yaml({'network.samba_password': password})
        result = subprocess.run(
            ["sudo", "-n", "smbpasswd", "-s", "-a", TARGET_USER],
            input=f"{password}\n{password}\n",
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            flash("Samba password updated.", "success")
        else:
            flash("Password saved to config but Samba update failed. Run setup_usb.sh to apply.", "warning")
    except Exception as e:
        flash(f"Failed to save: {e}", "danger")

    return redirect(url_for('mode_control.index'))
