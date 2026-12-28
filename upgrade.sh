#!/bin/bash
# Parse the whole launcher before the upgrade can replace it.
{
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
helper="$root/scripts/web/upgrade.py"
if [[ ${1:-} == --rollback && -L ${root}_rollback/current ]]; then
    # The installed helper may have been cut off mid-copy.
    helper=$(python3 - "$root" <<'PY'
import os, re, sys
from pathlib import Path
store = Path(sys.argv[1] + '_rollback')
name = os.readlink(store / 'current')
point = store / name
helper = point / 'upgrade.py'
if (not re.fullmatch('point-[a-z0-9_]+', name)
        or any(p.is_symlink() or p.stat().st_uid != os.geteuid()
               or p.stat().st_mode & 0o777 != 0o700 for p in (store, point))
        or helper.is_symlink() or not helper.is_file()
        or helper.stat().st_uid != os.geteuid() or helper.stat().st_mode & 0o022):
    sys.exit('Unsafe recovery copy')
print(helper)
PY
)
fi
exec python3 "$helper" "$root" "$@"
}
