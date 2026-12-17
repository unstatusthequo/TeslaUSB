import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which("node"), reason="Map card rendering requires Node.js")
@pytest.mark.parametrize("clips, cameras, size_mb, expected", [
    (1, 1, 0, "1 clip · 1 camera"),
    (1, 6, 0, "1 clip · 6 cameras"),
    (3, 1, 0, "3 clips · 1 camera"),
    (3, 6, 12.5, "3 clips · 6 cameras · 13 MB"),
    (0, 0, 0, "0 clips · 0 cameras"),
    (None, None, None, "? clips · ? cameras"),
])
def test_map_event_card_counts(clips, cameras, size_mb, expected):
    template = Path(__file__).parents[1] / "scripts/web/templates/mapping.html"
    renderer = re.search(
        r"^function startLazyEventDetails\(.*?^\}",
        template.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL,
    )
    assert renderer
    details = {"clip_count": clips, "camera_count": cameras, "size_mb": size_mb}
    script = renderer.group() + """
        const fetch = async () => ({ok: true, json: () => JSON.parse(process.argv[1])});
        const meta = {removeAttribute() {}};
        const card = {
            getAttribute: key => key === 'data-folder' ? 'SavedClips' : '2026-05-04_08-00-00',
            querySelector: () => meta,
        };
        startLazyEventDetails({querySelectorAll: () => [card]});
        setImmediate(() => console.log(meta.textContent));
    """
    text = subprocess.check_output(["node", "-e", script, json.dumps(details)], encoding="utf-8")
    assert text.strip() == expected
