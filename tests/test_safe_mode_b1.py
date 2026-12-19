"""B1 contract: late primary completion and obsolete same-boot callbacks."""
import pytest

from helpers import safe_mode as safe
from test_safe_mode import finish_primary, run


def next_boot(run, seconds):
    code, recovery = run(3, seconds)
    return code, recovery, safe._read_state()["count"]


def test_no_callback(run):
    assert run(1, 0) == run(2, 60) == (0, False)
    assert next_boot(run, 240) == (2, True, 3)


def test_stale_same_boot_callback(run):
    assert run(1, 0) == run(2, 160) == (0, False)
    old = run.arm(2, 190)
    run.drop(2, 220)
    new = run.arm(2, 230)
    assert new != old
    assert run(2, 286, f"stable {old}") == (1, False)
    assert next_boot(run, 300) == (2, True, 3)


@pytest.mark.parametrize("elapsed, expect_stable", [(94.999, False), (95.000, True)])
def test_continuity_boundary(run, elapsed, expect_stable):
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 60 + 40)
    result = run(2, 60 + 40 + elapsed, f"stable {generation}")
    if result[0] == 0:
        assert run(2, 60 + 40 + elapsed, f"commit {generation}") == (0, False)
    resolved = safe._read_state().get("primary_activation") is not None
    if expect_stable:
        assert resolved is True
        assert next_boot(run, 240) == (0, False, 1)
    else:
        assert resolved is False
        assert next_boot(run, 240) == (2, True, 3)


def test_late_arm_budget_already_impossible(run):
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 60 + 55)
    run(2, 60 + 150, f"stable {generation}")
    assert safe._read_state().get("primary_activation") is None
    assert next_boot(run, 240) == (2, True, 3)


def test_disconnect_during_wait_refuses_primary(run):
    assert run(1, 0) == run(2, 60) == (0, False)
    generation = run.arm(2, 60 + 30)
    run.drop(2, 60 + 60)
    run(2, 60 + 126, f"stable {generation}")
    assert safe._read_state().get("primary_activation") is None
    assert next_boot(run, 240) == (2, True, 3)


def test_duplicate_callback_is_idempotent(run):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 40)
    assert finish_primary(run, 1, 135, generation) == (0, False)
    first = dict(safe._read_state())
    assert finish_primary(run, 1, 136, generation) == (0, False)
    assert safe._read_state()["primary_activation"] == generation
    assert safe._read_state()["count"] == first["count"]
    assert run(2, 240) == (0, False)


def test_rebind_after_primary_keeps_next_boot_clear(run):
    assert run(1, 0) == (0, False)
    generation = run.arm(1, 40)
    assert finish_primary(run, 1, 135, generation) == (0, False)
    run.drop(1, 200)
    rebound = run.arm(1, 210)
    assert rebound != generation
    assert run(2, 240) == (0, False)
    assert safe._read_state()["count"] == 1


def test_rebind_then_new_callback_can_complete(run):
    assert run(1, 0) == run(2, 60) == (0, False)
    old = run.arm(2, 90)
    run.drop(2, 100)
    new = run.arm(2, 110)
    assert new != old
    assert run(2, 186, f"stable {old}") == (1, False)
    assert finish_primary(run, 2, 205, new) == (0, False)
    assert next_boot(run, 240) == (0, False, 1)


def test_legacy_stable_record_still_clears_streak(run):
    from pathlib import Path

    Path(safe.STATE_FILE).write_text(
        '{"boot_id": "00000000-0000-0000-0000-000000000001",'
        ' "count": 2, "first_ts": 1700000000, "stable": true}'
    )
    assert run(2, 120) == (0, False)
    assert safe._read_state()["count"] == 1


def test_published_flag_without_generation_does_not_clear_recovery(run):
    from pathlib import Path

    assert run(1, 0) == run(2, 60) == (0, False)
    state = safe._read_state()
    state["stable"] = True
    Path(safe.STATE_FILE).write_text(__import__("json").dumps(state))
    assert next_boot(run, 240) == (2, True, 3)
