"""Published interruption contract applied to both observed directory sync points."""
import os, stat, pytest
from helpers import safe_mode as safe
from test_safe_mode import run

@pytest.mark.parametrize("which", [1, 2])
def test_directory_sync_interruption(run, monkeypatch, tmp_path, which):
    assert run(1, 0) == run(2, 60) == (0, False)
    activation = run.arm(2, 100)
    sync = os.fsync
    trace = []
    def interrupt(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            assert os.path.samestat(os.fstat(fd), tmp_path.stat())
            state = safe._read_state()
            trace.append((state.get("stable"), state.get("complete")))
            if len(trace) == which:
                raise OSError("directory sync interrupted")
        sync(fd)
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupt)
        try:
            result = run(2, 200, f"stable {activation}")
        except OSError as exc:
            assert str(exc) == "directory sync interrupted"
            result = "interrupted"
    assert len(trace) >= which
    before = safe._read_state()
    outcome = (*run(3, 240), safe._read_state()["count"])
    print("INTERRUPT", which, trace, result, before.get("stable"), before.get("complete"), outcome)
    assert outcome == (2, True, 3), "interrupted publication suppressed recovery"

