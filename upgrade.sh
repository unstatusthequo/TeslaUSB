#!/bin/bash
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
WEB="$INSTALL_DIR/scripts/web"
POLICY="$WEB/services/network_policy.py"
if (( $# > 1 )); then
    echo "Usage: bash upgrade.sh [--preflight|--yes|--rollback]" >&2
    exit 1
fi
case "${1:-}" in
    --rollback) cd "$INSTALL_DIR"; exec python3 "$WEB/upgrade.py" --rollback ;;
    ""|--yes|--preflight) ;;
    *) echo "Unknown upgrade option" >&2; exit 1 ;;
esac

if [[ -z "${1:-}" && -t 0 && -t 1 ]] && ! python3 "$POLICY"; then
  echo "The Wi-Fi guide can save network policy before the download."
  python3 "${POLICY%/*}/trusted_wifi.py"
fi
python3 "$POLICY"

# Read the exit trap before replacement can change this script.
{
TEMP_ROOT=$(cd -- "${TMPDIR:-/tmp}" && pwd -P)
if [[ "$TEMP_ROOT/" == "$INSTALL_DIR/"* ]]; then
    echo "Choose a temporary directory outside the installation." >&2
    exit 1
fi
echo "Writing private temporary settings and recovery tools. Removing them on exit."
TEMP_DIR=$(mktemp -d "$TEMP_ROOT/teslausb-release.XXXXXXXX")
cleanup_on_error() {
    local status=$?
    trap '' HUP INT TERM
    if (( status != 0 )) && [[ -f "$TEMP_DIR/started" ]]; then
        python3 "$TEMP_DIR/upgrade.py" --rollback || echo "Recovery incomplete. Retry --rollback." >&2
    fi
    rm -rf "$TEMP_DIR"
    exit "$status"
}
trap cleanup_on_error EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
cd "$INSTALL_DIR"
cp "$WEB/upgrade.py" "$TEMP_DIR/"
if [[ ! -f config.yaml || ! -s config.yaml || -L config.yaml ]] ||
   ! (umask 077; cat config.yaml > "$TEMP_DIR/teslausb-config.saved"); then
    echo "Cannot save config.yaml. Upgrade cancelled." >&2
    exit 1
fi
if [[ -e .git ]]; then
    echo "Fetching origin/main into .git and staging defaults in private temporary storage."
    python3 "$POLICY" download git fetch origin
    target=$(git rev-parse --verify origin/main)
    git show "$target:config.yaml" > "$TEMP_DIR/config.yaml"
else
    echo "Downloading and extracting main into private temporary storage."
    target=download
    python3 "$POLICY" download curl -fsSL \
        https://github.com/unstatusthequo/TeslaUSB/archive/refs/heads/main.tar.gz \
        -o "$TEMP_DIR/repo.tar.gz" || { echo "Failed to download repository archive"; exit 1; }
fi
python3 "$TEMP_DIR/upgrade.py" "$TEMP_DIR" "$target" "${1:-}"
exit 0
}
