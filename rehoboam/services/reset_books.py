"""The soft reset's bookkeeping: the store forgets the squad Kickbase took (2026-12-23).

At the winter soft reset Kickbase takes every player and every open offer and deals each
manager a new squad of fifteen; MD15 is the first round played with it (Marco,
2026-12-23). Nothing in the transfer feed records the reset, and three kinds of row
outlive it:

- a `tracked_purchases` row books a dealt player we held before: as a flip if we held him
  as one (`live/v3.books_from_store`), and at the old price, since
  `LearningTracker.reconcile_squad_cost_basis` lets an existing row win;
- a `pending_bids` row whose player is dealt to us reads as an auction we won
  (`LearningTracker.resolve_auctions`), at the old bid and with the old book;
- a dealt player has no purchase at all, so rule I4 fails every session.

`plan_reset` is pure: every row written before the reset goes, and every dealt player is
booked at his market value on the reset, which is what Kickbase pays to take him back
(an instant sale is 100% of market value), as core: no intent, source "reset". A player
without a market value is reported, never booked at zero (a zero basis divides).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

RESET_SOURCE = "reset"


@dataclass(frozen=True)
class Rebook:
    player_id: str
    player_name: str
    market_value: int


@dataclass(frozen=True)
class ResetPlan:
    reset_at: float
    drop_tracked: tuple[str, ...]
    drop_pending: tuple[str, ...]
    rebook: tuple[Rebook, ...]
    unpriced: tuple[str, ...] = ()


def plan_reset(
    *,
    squad: Sequence[Any],
    tracked: Mapping[str, float],
    pending: Mapping[str, float],
    reset_at: float,
    now: float,
) -> ResetPlan:
    """What the store must forget and book after the reset.

    ``squad`` is the squad Kickbase dealt (players with ``id``, ``first_name``,
    ``last_name`` and ``market_value``); ``tracked`` and ``pending`` map player ids to
    the epoch their row was written (`buy_date`, `timestamp`). A row written at or after
    ``reset_at`` is a real post-reset purchase or bid and stays.

    Raises ValueError for a plan that would rebook the wrong squad: a reset still in the
    future, an empty squad (nothing dealt yet, or the read failed), or a squad most of
    whose players carry pre-reset rows (run before Kickbase dealt).
    """
    if reset_at > now:
        raise ValueError("the reset has not happened yet: --reset-at is in the future")
    if not squad:
        raise ValueError("an empty squad: Kickbase has not dealt yet, or the squad read failed")
    ids = {str(p.id) for p in squad}
    pre_reset_held = ids & {pid for pid, at in tracked.items() if at < reset_at}
    if len(pre_reset_held) * 2 > len(ids):
        raise ValueError(
            f"the squad still looks like the one before the reset: {len(pre_reset_held)} of "
            f"{len(ids)} players carry a purchase from before it"
        )
    kept = {pid for pid, at in tracked.items() if at >= reset_at}
    dealt = sorted((p for p in squad if str(p.id) not in kept), key=lambda p: str(p.id))
    return ResetPlan(
        reset_at=reset_at,
        drop_tracked=tuple(sorted(pid for pid, at in tracked.items() if at < reset_at)),
        drop_pending=tuple(sorted(pid for pid, at in pending.items() if at < reset_at)),
        rebook=tuple(
            Rebook(str(p.id), f"{p.first_name} {p.last_name}".strip(), int(p.market_value))
            for p in dealt
            if (p.market_value or 0) > 0
        ),
        unpriced=tuple(str(p.id) for p in dealt if (p.market_value or 0) <= 0),
    )
