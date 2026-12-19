"""Same late-sync contract, using the draft's activation and completed record."""
import os, stat, pytest
from helpers import safe_mode as safe
from test_safe_mode import run

@pytest.mark.parametrize("finish_ms", [140000, 149999, 150000, 150001])
def test_completion_sync(run, monkeypatch, tmp_path, finish_ms):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    original = os.fsync
    seen = []
    delayed = []
    def finish(fd):
        original(fd)
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            return
        assert os.path.samestat(os.fstat(fd), tmp_path.stat())
        state = safe._read_state()
        flags = (state.get("stable"), state.get("complete"))
        seen.append(flags)
        if flags == (True, True) and not delayed:
            safe.time.time = lambda: 1700000060 + finish_ms / 1000
            safe._boot_seconds = lambda: finish_ms / 1000
            delayed.append(len(seen))
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", finish)
        result = run(2, 195, f"stable {activation}")
    before = safe._read_state()
    outcome = (*run(3, 240), safe._read_state()["count"])
    print("TIMING", finish_ms, seen, delayed, result, before.get("complete"), outcome)
    assert delayed, "no directory sync of completed record observed"
    if finish_ms < 150000:
        assert result == (0, False) and outcome == (0, False, 1)
    else:
        assert outcome == (2, True, 3), "late final sync suppressed recovery"

