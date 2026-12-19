#!/bin/bash
# Rerunnable software check for TeslaUSB #61 B1 stability contracts.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
python3 -m pytest -vv --tb=short \
  tests/test_safe_mode_b1.py \
  tests/test_safe_mode.py \
  tests/test_safe_mode_durability.py \
  tests/test_safe_mode_c1.py \
  tests/test_safe_mode_activate.py \
  tests/test_safe_mode_writable.py \
  tests/test_session.py \
  tests/test_image_presentation.py \
  tests/test_hardware_watchdog.py
