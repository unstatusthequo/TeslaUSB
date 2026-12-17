"""Exercise setup with saved watchdog observations, never live devices."""
import subprocess
from pathlib import Path



REPO = Path(__file__).resolve().parents[1]


def test_setup_does_not_install_a_second_watchdog():
    setup = (REPO / "setup_usb.sh").read_text()
    packages = setup[setup.index("REQUIRED_PACKAGES=("):].split("\n)", 1)[0] + "\n)"
    result = subprocess.run(
        ["bash", "-ec", packages + '\nprintf "%s\\n" "${REQUIRED_PACKAGES[@]}"'],
        capture_output=True, text=True, check=True,
    )
    assert "watchdog" not in result.stdout.splitlines()
    assert "watchdog.service" not in setup
    assert "dtparam=watchdog" not in setup
    assert "hardware_watchdog.py" in setup
    cleanup = (REPO / "cleanup.sh").read_text()
    assert "/etc/watchdog.conf" not in cleanup
    assert "dtparam=watchdog" not in cleanup
