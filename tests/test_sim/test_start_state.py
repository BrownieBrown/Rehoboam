"""The replay starts from our real squad with its real books (M4-12).

Reconciling the replay with live from go-live (2026-11-23 15:36 UTC): live's first session
sold Adeline, Amaimouni and Agu at their turn because the legacy bot had bought them as flips;
the replay started every inherited player as core and kept them. From there the squads
diverged (live filled the core's hole on debt and the Friday repayment sold Tietz).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from rehoboam.sim import backtest
from rehoboam.sim.history import SquadSnapshot, WalletReading

UTC = timezone.utc
BOUGHT = datetime(2026, 11, 12, 9, 0, tzinfo=UTC)
START = datetime(2026, 11, 23, 15, 36, tzinfo=UTC)


def _league(intents) -> backtest.League:
    return backtest.League(
        snapshots=(SquadSnapshot("me", BOUGHT, {"adeline": 5_500_000, "tietz": 24_000_000}),),
        transfers=(),
        matchday_points={},
        names={"me": "Brownie"},
        self_ids=frozenset({"me"}),
        wallet=(WalletReading(BOUGHT, 1_436_800),),
        intents=intents,
    )


def test_a_player_we_bought_as_a_flip_starts_the_replay_as_a_flip():
    state = backtest.start_state(
        _league({"adeline": ((BOUGHT, "flip"),), "tietz": ((BOUGHT, "points"),)}), START
    )

    flips = {e.player_id for e in state.events if e.kind == "won" and e.book == "flip"}
    assert state.held == {"adeline", "tietz"}
    assert flips == {"adeline"}


def test_only_the_purchase_before_the_start_decides_the_book():
    later = START + timedelta(days=3)  # bought again as a flip after the start: not yet
    intents = {"adeline": ((BOUGHT, "points"), (later, "flip"))}

    state = backtest.start_state(_league(intents), START)

    assert not [e for e in state.events if e.book == "flip"]


def test_without_recorded_intents_every_player_starts_as_core():
    assert backtest.start_state(_league({}), START).events == ()
