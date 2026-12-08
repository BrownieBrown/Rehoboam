"""`desk-reconcile` (M4-12): the replay beside live, round by round, from our real state.

Live and the replay run the same `engine.decide`, so where their squads part the simulator's
world differs from the league's. Two such defects made the replay +141.5 pts/MD optimistic
(books dropped at the start; listings a session's own fetch recorded were invisible to it).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from rehoboam.sim import backtest, reconcile
from rehoboam.sim.engine import Policy
from rehoboam.sim.history import SquadSnapshot, WalletReading
from tests.test_sim.test_flipbook_engine import CORE, END, START, _world

SEEN = START - timedelta(days=2)


def _league() -> backtest.League:
    squad = {**dict.fromkeys(CORE, 5_000_000), "bench": 2_000_000}
    return backtest.League(
        snapshots=(SquadSnapshot("me", SEEN, squad),),
        transfers=(),
        matchday_points={},
        names={"me": "Brownie"},
        self_ids=frozenset({"me"}),
        wallet=(WalletReading(SEEN, -1_000_000),),
    )


def test_each_round_compares_live_the_replay_and_the_replays_scoring_of_our_squad():
    world = replace(_world(), points={("f0", 1): 50.0, ("bench", 1): 9.0})
    live = {1: (60.0, tuple(CORE))}  # Kickbase's total and the eleven we fielded

    (check,) = reconcile.reconcile(
        world, _league(), Policy(flipbook=True, planned_debt=True), START, END, live
    )

    assert check.day_number == 1
    assert check.live_official == 60.0
    assert check.live == 50.0  # our eleven in the replay's points data
    assert check.scored_real_squad == 50.0  # the replay's scoring on the squad we held
    assert check.replay == 50.0  # the replay sold the bench, and the riser turned before
    assert check.only_live == ("bench",) and check.only_replay == ()
