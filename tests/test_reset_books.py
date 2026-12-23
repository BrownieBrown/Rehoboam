"""The soft reset's bookkeeping: the store forgets the squad Kickbase took (2026-12-23)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from rehoboam.services.reset_books import Rebook, plan_reset

RESET = 1_798_444_800.0  # 2026-12-28 08:00 UTC
NOW = RESET + 3_600
BEFORE, AFTER = RESET - 86_400, RESET + 600


def _player(pid: str, value: int = 5_000_000) -> SimpleNamespace:
    return SimpleNamespace(id=pid, first_name="First", last_name=pid.upper(), market_value=value)


DEALT = [_player(f"d{i}") for i in range(15)]


def test_every_row_from_before_the_reset_goes():
    plan = plan_reset(
        squad=DEALT,
        tracked={"old_core": BEFORE, "old_flip": BEFORE},
        pending={"open_bid": BEFORE},
        reset_at=RESET,
        now=NOW,
    )

    assert plan.drop_tracked == ("old_core", "old_flip")
    assert plan.drop_pending == ("open_bid",)


def test_every_dealt_player_is_booked_core_at_his_market_value():
    plan = plan_reset(squad=DEALT, tracked={}, pending={}, reset_at=RESET, now=NOW)

    assert len(plan.rebook) == 15
    assert plan.rebook[0] == Rebook("d0", "First D0", 5_000_000)


@pytest.mark.parametrize(
    ("tracked", "pending", "rebooked", "dropped_tracked", "dropped_pending"),
    [
        # dealt back to us after we held him as a flip: his old row goes, he is core again
        ({"d3": BEFORE}, {}, 15, ("d3",), ()),
        # an offer open on him at the reset would read as an auction we won
        ({}, {"d4": BEFORE}, 15, (), ("d4",)),
        # bought after the reset: a real purchase, kept as it is
        ({"d5": AFTER}, {}, 14, (), ()),
        ({}, {"d6": AFTER}, 15, (), ()),
    ],
)
def test_rows_are_judged_by_when_they_were_written(
    tracked, pending, rebooked, dropped_tracked, dropped_pending
):
    plan = plan_reset(squad=DEALT, tracked=tracked, pending=pending, reset_at=RESET, now=NOW)

    assert len(plan.rebook) == rebooked
    assert plan.drop_tracked == dropped_tracked
    assert plan.drop_pending == dropped_pending


def test_a_dealt_player_without_a_value_is_reported_never_booked_at_zero():
    squad = [*DEALT[:14], _player("free", value=0)]

    plan = plan_reset(squad=squad, tracked={}, pending={}, reset_at=RESET, now=NOW)

    assert "free" not in {r.player_id for r in plan.rebook}
    assert plan.unpriced == ("free",)


@pytest.mark.parametrize(
    ("squad", "tracked", "reset_at", "message"),
    [
        (DEALT, {}, NOW + 60, "has not happened"),
        ([], {}, RESET, "empty squad"),
        # run before Kickbase dealt: the squad is still the one we booked
        (DEALT, {f"d{i}": BEFORE for i in range(8)}, RESET, "still looks like"),
    ],
)
def test_it_refuses_a_plan_that_would_rebook_the_wrong_squad(squad, tracked, reset_at, message):
    with pytest.raises(ValueError, match=message):
        plan_reset(squad=squad, tracked=tracked, pending={}, reset_at=reset_at, now=NOW)
