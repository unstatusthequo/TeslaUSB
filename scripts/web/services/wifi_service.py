import json
import logging
import subprocess
import re
import os
import threading
import time
from datetime import datetime
from uuid import uuid4

from services.network_policy import active_uuid, secure_station

logger = logging.getLogger(__name__)

# File to store WiFi change history/status
WIFI_STATUS_FILE = "/tmp/teslausb_wifi_status.json"

# Runtime-only AP force mode file (does NOT persist to config.sh).
# Used by the manual "Connect Now" flow so a worker crash cannot disable
# the AP across reboots.
_RUNTIME_FORCE_DIR = "/run/teslausb-ap"
_RUNTIME_FORCE_FILE = "/run/teslausb-ap/force.mode"

# Serializes user-initiated connect attempts. Two simultaneous Connect
# clicks would otherwise fight over the radio and the AP state machine.
_CONNECT_LOCK = threading.Lock()


def _save_wifi_status(status: dict):
    """Save WiFi status to a temp file for displaying on the settings page."""
    try:
        status["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(WIFI_STATUS_FILE, "w") as f:
            json.dump(status, f)
    except Exception:
        pass  # Best effort - don't fail if we can't save status


def get_wifi_status():
    """Get the last WiFi change status for display on the settings page."""
    try:
        if os.path.exists(WIFI_STATUS_FILE):
            with open(WIFI_STATUS_FILE, "r") as f:
                return json.load(f)
    except Exception:
        pass
    return None


def clear_wifi_status():
    """Clear the WiFi status file (called after user acknowledges the message)."""
    try:
        if os.path.exists(WIFI_STATUS_FILE):
            os.remove(WIFI_STATUS_FILE)
    except Exception:
        pass


def get_current_wifi_connection():
    """Get currently connected WiFi network information."""
    try:
        # Try to get active WiFi connection via NetworkManager
        result = subprocess.run(
            ["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )

        if result.returncode == 0:
            for line in result.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 2 and parts[0] == "yes":
                    return {
                        "connected": True,
                        "current_ssid": parts[1] if len(parts) > 1 else "Unknown",
                        "signal": parts[2] if len(parts) > 2 else "0",
                    }

        # Fallback: check with iw
        result = subprocess.run(
            ["iw", "dev", "wlan0", "link"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )

        if result.returncode == 0 and "Connected to" in result.stdout:
            # Extract SSID from iw output
            ssid_match = re.search(r"SSID:\s*(.+)", result.stdout)
            ssid = ssid_match.group(1).strip() if ssid_match else "Unknown"
            return {
                "connected": True,
                "current_ssid": ssid,
                "signal": "Unknown",
            }

        return {
            "connected": False,
            "current_ssid": None,
            "signal": None,
        }
    except Exception as e:
        return {
            "connected": False,
            "current_ssid": None,
            "signal": None,
            "error": str(e),
        }


def _activate_connection(connection_name: str, timeout: int = 30):
    """Try to activate a NetworkManager connection. Returns success boolean."""
    if not secure_station("id", connection_name):
        return False
    import time
    try:
        result = subprocess.run(
            ["sudo", "-n", "nmcli", "connection", "up", connection_name],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        if result.returncode == 0:
            # Give it a moment to stabilize
            time.sleep(3)
            current = get_current_wifi_connection()
            return current.get("connected", False)

        # Even if returncode != 0, wait and check if connection happened
        # NetworkManager can be finicky with reporting
        for _ in range(5):  # Check up to 5 times over 10 seconds
            time.sleep(2)
            current = get_current_wifi_connection()
            if current.get("connected", False):
                return True
        return False
    except Exception:
        return False


def _promote_new_connection(uid: str):
    """Set uid to priority 100 and decrement all other wireless connections by 10."""
    try:
        # Set new connection to highest priority
        subprocess.run(
            ["sudo", "-n", "nmcli", "connection", "modify", "uuid", uid,
             "connection.autoconnect", "yes",
             "connection.autoconnect-priority", "100"],
            capture_output=True, text=True, check=True, timeout=5,
        )
        # Get all wireless connections and decrement others
        result = subprocess.run(
            ["nmcli", "-t", "-f", "UUID,TYPE,AUTOCONNECT-PRIORITY", "connection", "show"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 3 and "wireless" in parts[1].lower() and parts[0] != uid:
                    try:
                        old_pri = int(parts[2]) if parts[2] else 0
                    except ValueError:
                        old_pri = 0
                    new_pri = max(0, old_pri - 10)
                    subprocess.run(
                        ["sudo", "-n", "nmcli", "connection", "modify", "uuid", parts[0],
                         "connection.autoconnect-priority", str(new_pri)],
                        capture_output=True, text=True, check=False, timeout=5,
                    )
    except Exception:
        logger.warning("Failed to promote connection priority")


def _start_fallback_ap():
    """Start the fallback AP when WiFi connection fails."""
    try:
        from services.ap_service import ap_force
        ap_force("force-on")
        return True
    except Exception:
        return False


def _save_station(ssid, password):
    """Send the PSK to NetworkManager without exposing it in process arguments."""
    import dbus

    bus = dbus.SystemBus()
    service = "org.freedesktop.NetworkManager"
    settings = dbus.Interface(bus.get_object(service, "/org/freedesktop/NetworkManager/Settings"),
                              service + ".Settings")
    wifi = "802-11-wireless"
    security = "802-11-wireless-security"
    # Policy grants trust by UUID. A matching SSID is not proof of identity.
    uid = str(uuid4())
    settings.AddConnection(dbus.Dictionary({
        "connection": {"type": wifi, "id": f"WiFi-{uid}", "uuid": uid,
                       "interface-name": "wlan0", "autoconnect": False},
        wifi: {"ssid": dbus.ByteArray(ssid.encode()), "mode": "infrastructure"},
        security: {"key-mgmt": "wpa-psk", "psk": password},
    }, signature="sa{sv}"))
    return uid


def _discard_candidate(uid):
    try:
        subprocess.run(["nmcli", "connection", "delete", "uuid", uid],
                       capture_output=True, check=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        logger.warning("Could not remove inactive Wi-Fi candidate")


def _activate_uuid(uid):
    try:
        subprocess.run(
            ["nmcli", "connection", "up", "uuid", uid, "ifname", "wlan0"],
            capture_output=True, timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError):
        pass
    # NetworkManager can finish asynchronously after nmcli times out.
    for delay in (0, 2, 2, 2, 2, 2):
        if delay:
            time.sleep(delay)
        if active_uuid() == uid:
            return True
    return False


def update_wifi_credentials(ssid: str, password: str):
    """Try a distinct secured profile and restore the previous station on failure."""
    if not ssid or len(ssid) > 32:
        raise ValueError("SSID must be 1-32 characters")
    if not password or not 8 <= len(password) <= 63:
        raise ValueError("Password must be 8-63 characters")

    previous = active_uuid()
    previous_ssid = get_current_wifi_connection().get("current_ssid")
    try:
        uid = _save_station(ssid, password)
    except Exception:
        raise RuntimeError("Could not save secured Wi-Fi profile") from None

    if not secure_station("uuid", uid):
        _discard_candidate(uid)
        raise ValueError("Secured Wi-Fi profile unavailable")

    connected = _activate_uuid(uid)
    if not connected:
        _discard_candidate(uid)

    if connected:
        _promote_new_connection(uid)
        action = "connected"
        message = f"Successfully connected to '{ssid}'"
    elif previous and secure_station("uuid", previous) and (
            active_uuid() == previous or _activate_uuid(previous)):
        action = "reverted"
        message = f"Failed to connect to '{ssid}'. Restored the previous Wi-Fi profile."
    elif _start_fallback_ap():
        action = "ap_started"
        message = f"Failed to connect to '{ssid}'. Fallback AP has been started for direct access."
    else:
        action = "failed"
        message = f"Failed to connect to '{ssid}'. Please connect to the fallback AP to reconfigure."

    status = {"success": connected, "message": message, "action": action,
              "new_ssid": ssid, "previous_ssid": previous_ssid}
    if not connected:
        status["error"] = "Connection verification failed"
    _save_wifi_status(status)
    return status


def get_saved_networks():
    """Get all saved WiFi networks with SSID, priority, signal, and active status.

    Returns list of dicts sorted by priority (highest first):
    [{"name": "WiFi-Trez_EXT", "ssid": "Trez_EXT", "priority": 100, "active": True, "signal": "67", "in_range": True}, ...]
    """
    try:
        # 1. Get all wireless connections with priority
        conn_result = subprocess.run(
            ["nmcli", "-t", "-f", "NAME,TYPE,AUTOCONNECT-PRIORITY", "connection", "show"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        if conn_result.returncode != 0:
            return []

        wireless_conns = []
        for line in conn_result.stdout.splitlines():
            parts = line.split(":")
            if len(parts) >= 3 and "wireless" in parts[1].lower():
                try:
                    priority = int(parts[2]) if parts[2] else 0
                except ValueError:
                    priority = 0
                wireless_conns.append({"name": parts[0], "priority": priority})

        if not wireless_conns:
            return []

        # 2. Get visible networks with signal strength
        scan_result = subprocess.run(
            ["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi", "list"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        visible = {}
        if scan_result.returncode == 0:
            for line in scan_result.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 3 and parts[1]:
                    ssid = parts[1]
                    signal = parts[2]
                    # Keep the strongest signal if duplicates
                    if ssid not in visible or int(signal or 0) > int(visible[ssid] or 0):
                        visible[ssid] = signal

        # 3. Get current active connection on wlan0
        active_result = subprocess.run(
            ["nmcli", "-t", "-f", "NAME,DEVICE", "connection", "show", "--active"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        active_name = None
        if active_result.returncode == 0:
            for line in active_result.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 2 and parts[1] == "wlan0":
                    active_name = parts[0]
                    break

        # 4. For each connection, get its SSID
        networks = []
        for conn in wireless_conns:
            ssid_result = subprocess.run(
                ["nmcli", "-e", "no", "-g", "802-11-wireless.ssid", "connection", "show", conn["name"]],
                capture_output=True, text=True, check=False, timeout=5,
            )
            ssid = ssid_result.stdout.rstrip("\n") if ssid_result.returncode == 0 else ""
            in_range = ssid in visible
            signal = visible.get(ssid, "0") if in_range else "0"

            networks.append({
                "name": conn["name"],
                "ssid": ssid or conn["name"],
                "priority": conn["priority"],
                "active": conn["name"] == active_name,
                "signal": signal,
                "in_range": in_range,
            })

        # 5. Sort by priority descending
        networks.sort(key=lambda n: n["priority"], reverse=True)
        return networks

    except Exception:
        logger.error("Error getting saved networks")
        return []


def _set_runtime_force_mode(mode: str) -> bool:
    """Write force mode to /run only (no config.sh edit) and wake wifi-monitor.

    Unlike ap_control.sh's set_force_mode which persists to config.sh via sed,
    this is intentionally transient: if our worker crashes, a reboot resets
    the runtime file and wifi-monitor falls back to the persistent config.
    """
    if mode not in ("auto", "force_on", "force_off"):
        raise ValueError(f"invalid force mode: {mode}")
    try:
        os.makedirs(_RUNTIME_FORCE_DIR, exist_ok=True)
        tmp = _RUNTIME_FORCE_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(mode + "\n")
        os.replace(tmp, _RUNTIME_FORCE_FILE)
    except Exception as e:
        logger.warning("Failed to write runtime force mode %s: %s", mode, e)
        return False
    # Wake wifi-monitor so it observes the change immediately (best-effort).
    # No sudo: gadget_web.service runs as root (port 80 binding requirement,
    # see copilot-instructions.md "Web App Patterns"). Any future privilege
    # drop would have to add sudo here AND update the sudoers policy.
    try:
        subprocess.run(
            ["systemctl", "kill", "-s", "SIGUSR1", "wifi-monitor.service"],
            capture_output=True, check=False, timeout=5,
        )
    except Exception:
        pass
    return True


def _wait_for_ap_down(timeout_s: int = 15) -> bool:
    """Poll until the AP is confirmed down (hostapd/dnsmasq stopped)."""
    from services.ap_service import ap_status
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not bool(ap_status().get("ap_active")):
            return True
        time.sleep(0.5)
    return False


def _get_active_wlan0_connection_name():
    """Return the NetworkManager connection name currently active on wlan0, or None."""
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "NAME,DEVICE", "connection", "show", "--active"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 2 and parts[1] == "wlan0":
                    return parts[0]
    except Exception:
        pass
    return None


def _wlan0_has_ipv4() -> bool:
    """True if wlan0 has an IPv4 address bound (basic connectivity check)."""
    try:
        result = subprocess.run(
            ["ip", "-4", "-br", "addr", "show", "wlan0"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        if result.returncode != 0:
            return False
        # Brief format example: "wlan0            UP             192.168.1.42/24"
        return bool(re.search(r"\d+\.\d+\.\d+\.\d+", result.stdout))
    except Exception:
        return False


def _wait_for_target_connection(target_name: str, timeout_s: int = 60) -> bool:
    """Poll until wlan0 is associated with target_name AND has an IPv4 address."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        active = _get_active_wlan0_connection_name()
        if active == target_name and _wlan0_has_ipv4():
            return True
        time.sleep(1)
    return False


def _normalize_force_mode_for_runtime(status_value):
    """Normalize ap_status() force_mode field to a runtime-file value."""
    if status_value in ("auto", "force_on", "force_off"):
        return status_value
    return "auto"


def _connect_worker(connection_name: str, original_force_mode: str, ap_was_up: bool):
    """Background worker that drops the AP, runs nmcli, and restores force mode."""
    success = False
    error_msg = None
    final_active = None
    try:
        if ap_was_up:
            logger.info("Dropping AP for Wi-Fi reconnect")
            _set_runtime_force_mode("force_off")
            if not _wait_for_ap_down(timeout_s=15):
                error_msg = "AP did not stop within 15s; aborting"
                logger.warning(error_msg)
                return
            time.sleep(1)  # brief settle so the radio releases the channel

        logger.info("Reconnecting saved Wi-Fi profile")
        try:
            result = subprocess.run(
                ["sudo", "-n", "nmcli", "connection", "up",
                 "id", connection_name, "ifname", "wlan0"],
                capture_output=True, text=True, check=False, timeout=45,
            )
            if result.returncode != 0:
                logger.warning("Wi-Fi activation returned %d", result.returncode)
        except subprocess.TimeoutExpired:
            logger.warning("nmcli connection up timed out (45s)")

        # Verify the actual outcome regardless of nmcli return code: NM is finicky.
        if _wait_for_target_connection(connection_name, timeout_s=60):
            success = True
        final_active = _get_active_wlan0_connection_name()
    except Exception:
        error_msg = "Wi-Fi reconnect failed"
        logger.warning(error_msg)
    finally:
        # Always restore the user's original force mode so a worker crash cannot
        # leave the AP permanently disabled.
        try:
            _set_runtime_force_mode(_normalize_force_mode_for_runtime(original_force_mode))
        except Exception:
            logger.exception("Failed to restore force mode to %r", original_force_mode)

        _save_wifi_status({
            "type": "manual_connect",
            "target": connection_name,
            "success": success,
            "active_after": final_active,
            "message": (
                f"Connected to '{connection_name}'." if success
                else (error_msg or f"Could not connect to '{connection_name}'.")
            ),
        })
        # Release the connect lock so further attempts are allowed.
        try:
            _CONNECT_LOCK.release()
        except RuntimeError:
            # Already released or never held - shouldn't happen, but log it.
            logger.warning("Connect lock release: already released")


def connect_to_network(connection_name: str) -> dict:
    """User-initiated reconnect to a saved WiFi network.

    Drops the offline AP if it is currently up (radio is single-channel on Pi
    Zero 2 W, so STA cannot associate while hostapd holds uap0). Restores the
    user's original AP force mode in a finally block.

    Validation: connection_name must match a known saved network exactly. The
    name is then passed verbatim to nmcli as a list arg (no shell).

    Returns immediately with `started: True` if a worker was spawned; the
    caller (route handler) should map this to HTTP 202. Final result is
    written to WIFI_STATUS_FILE for the settings page to display.
    """
    # 1. Allowlist validation against currently-saved networks.
    saved = get_saved_networks()
    target = next((n for n in saved if n["name"] == connection_name), None)
    if target is None:
        return {
            "success": False, "started": False,
            "message": f"Network '{connection_name}' is not in the saved list",
        }

    if not secure_station("id", connection_name):
        return {"success": False, "started": False, "message": "Choose a secured Wi-Fi profile"}

    # 2. Already connected to this network and IP is live? No-op.
    if target.get("active") and _wlan0_has_ipv4():
        return {
            "success": True, "started": False,
            "message": f"Already connected to '{connection_name}'",
            "ap_will_drop": False,
        }

    # 3. Serialize: only one connect attempt at a time.
    if not _CONNECT_LOCK.acquire(blocking=False):
        return {
            "success": False, "started": False, "in_progress": True,
            "message": "Another connect attempt is in progress. Please wait.",
        }

    # 4. Capture state and spawn worker. From here the lock will be released by
    #    the worker's finally block (or by us on the immediate-failure path).
    try:
        from services.ap_service import ap_status
        status = ap_status()
        ap_was_up = bool(status.get("ap_active"))
        original_force_mode = status.get("force_mode") or "auto"

        worker = threading.Thread(
            target=_connect_worker,
            args=(connection_name, original_force_mode, ap_was_up),
            name=f"wifi-connect-{connection_name[:20]}",
            daemon=True,
        )
        worker.start()
    except Exception as e:
        # Spawn failed: release lock so future attempts work.
        try:
            _CONNECT_LOCK.release()
        except RuntimeError:
            pass
        logger.exception("Failed to start connect worker: %s", e)
        return {"success": False, "started": False, "message": f"Failed to start: {e}"}

    return {
        "success": True, "started": True,
        "ap_will_drop": ap_was_up,
        "target": connection_name,
        "message": (
            f"Reconnect to '{connection_name}' started. "
            "AP will drop for ~30-60 seconds while we attempt the connection."
            if ap_was_up else
            f"Reconnect to '{connection_name}' started."
        ),
    }


def forget_network(connection_name: str) -> dict:
    """Remove a saved WiFi network.

    Safety guards:
    - Refuse to delete the only saved network
    - If deleting the active connection, connect to next-priority first
    - If all else fails, start AP fallback

    Returns dict with success, message, and any failover actions.
    """
    import time as _time

    # 1. Count total wireless connections
    saved = get_saved_networks()
    if len(saved) <= 1:
        return {"success": False, "message": "Cannot forget the only saved network"}

    # 2. Check if this is the active connection
    target = next((n for n in saved if n["name"] == connection_name), None)
    if target is None:
        return {"success": False, "message": f"Network '{connection_name}' not found"}

    is_active = target.get("active", False)

    # 3. If active, switch to next-priority network first
    if is_active:
        alternatives = [n for n in saved if n["name"] != connection_name]
        switched = False
        for alt in alternatives:
            if _activate_connection(alt["name"], timeout=15):
                switched = True
                break
            _time.sleep(1)

        if not switched:
            # Start AP fallback
            _start_fallback_ap()

    # 4. Delete the connection
    try:
        result = subprocess.run(
            ["sudo", "-n", "nmcli", "connection", "delete", connection_name],
            capture_output=True, text=True, check=False, timeout=10,
        )
        if result.returncode != 0:
            return {"success": False, "message": f"Failed to delete: {result.stderr.strip()}"}
    except subprocess.TimeoutExpired:
        return {"success": False, "message": "Delete command timed out"}

    msg = f"Network '{connection_name}' forgotten"
    if is_active:
        msg += " (switched to alternate network)"
    return {"success": True, "message": msg}


def reorder_networks(ordered_names: list) -> dict:
    """Set priorities based on list order (first = highest priority).

    Args:
        ordered_names: List of connection names in desired priority order.

    Returns dict with success and message.
    """
    errors = []
    for idx, name in enumerate(ordered_names):
        priority = 100 - (idx * 10)
        if priority < 0:
            priority = 0
        try:
            result = subprocess.run(
                ["sudo", "-n", "nmcli", "connection", "modify", name,
                 "connection.autoconnect-priority", str(priority)],
                capture_output=True, text=True, check=False, timeout=5,
            )
            if result.returncode != 0:
                errors.append(f"{name}: {result.stderr.strip()}")
        except subprocess.TimeoutExpired:
            errors.append(f"{name}: timed out")

    if errors:
        return {"success": False, "message": "Some networks failed: " + "; ".join(errors)}
    return {"success": True, "message": "Network priorities updated"}


def get_available_networks(rescan: bool = True):
    """
    Get list of available WiFi networks.

    Args:
        rescan: If True, trigger a new scan before listing (takes ~2-4 seconds)
                If False, return cached results quickly

    Returns:
        List of network dictionaries with 'ssid', 'signal', and 'secured' keys
    """
    try:
        if rescan:
            # Trigger a new scan - this makes nmcli actually look for networks
            # Use --rescan yes to force a fresh scan
            subprocess.run(
                ["sudo", "-n", "nmcli", "dev", "wifi", "rescan"],
                capture_output=True,
                check=False,
                timeout=10,
            )
            # Small delay to let scan complete
            import time
            time.sleep(1)

        # List available networks
        result = subprocess.run(
            ["sudo", "-n", "nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )

        if result.returncode != 0:
            return []

        networks = []
        seen_ssids = set()

        for line in result.stdout.splitlines():
            parts = line.split(":")
            if len(parts) >= 2:
                ssid = parts[0].strip()
                signal = parts[1].strip() if len(parts) > 1 else "0"
                security = parts[2].strip() if len(parts) > 2 else ""

                # Skip duplicates and hidden networks (empty SSID)
                if ssid and ssid not in seen_ssids:
                    seen_ssids.add(ssid)
                    networks.append({
                        "ssid": ssid,
                        "signal": signal,
                        "secured": bool(security),
                    })

        # Sort by signal strength (descending)
        networks.sort(key=lambda x: int(x["signal"]) if x["signal"].isdigit() else 0, reverse=True)

        return networks
    except Exception:
        return []
