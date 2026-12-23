"""After the soft reset's bookkeeping, the dealt squad reads clean through every reader."""

from __future__ import annotations

import time
from types import SimpleNamespace

from rehoboam.learning.tracker import FlipIntent, LearningTracker
from rehoboam.live.v3 import CORE, books_from_store
from rehoboam.services.reset_books import RESET_SOURCE, plan_reset
from rehoboam.store import connect


def _player(pid: str, value: int = 4_000_000) -> SimpleNamespace:
    return SimpleNamespace(id=pid, first_name="", last_name=pid, price=value, market_value=value)


def test_the_dealt_squad_reads_as_core_with_no_auction_won_and_no_basis_missing(learner, store_dsn):
    tracker = LearningTracker(learner)
    # Before the reset: we hold old_flip as a flip and have an offer open on open_bid.
    learner.add_tracked_purchase(
        player_id="old_flip",
        player_name="old_flip",
        buy_price=900_000,
        buy_date=time.time() - 86_400,
        source="real",
        intent="flip",
    )
    tracker.record_bid_placed(_player("open_bid"), 4_400_000, flip=FlipIntent(12.0, 5))
    reset_at = time.time()
    # Kickbase deals both of them back to us, with thirteen others.
    squad = [_player("old_flip"), _player("open_bid")] + [_player(f"d{i}") for i in range(13)]

    plan = plan_reset(
        squad=squad,
        tracked=learner.tracked_purchase_dates(),
        pending={b["player_id"]: b["timestamp"] for b in learner.get_pending_bids()},
        reset_at=reset_at,
        now=reset_at,
    )
    learner.apply_reset_books(plan)

    with connect(store_dsn) as conn:
        books = books_from_store(conn, ["old_flip", "open_bid"])
    assert books == {"old_flip": CORE, "open_bid": CORE}
    assert learner.get_pending_bids() == []
    assert tracker.reconcile_squad_cost_basis(squad, manager_id="me").still_missing == []
    basis = learner.get_tracked_purchase("old_flip")
    assert (basis["buy_price"], basis["source"], basis["intent"]) == (
        4_000_000,
        RESET_SOURCE,
        None,
    )
