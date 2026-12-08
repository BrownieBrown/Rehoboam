"""The replay beside live, round by round (M4-12, `rehoboam desk-reconcile`).

Live and the replay run the same `engine.decide`. Started from our real squad, wallet and books
at a moment, a faithful simulator holds the squad live held at each kickoff and scores what live
scored. Each round is split three ways:

- ``live``: the eleven we fielded, in the replay's own points data (``live_official`` is
  Kickbase's total; a gap between the two is our points data, not the simulator);
- ``scored_real_squad``: the replay's kickoff scoring applied to the squad we really held
  (a gap to ``live`` is the lineup choice);
- ``replay``: the replay's own squad (a gap to ``scored_real_squad`` is the trading: the players
  in ``only_replay`` and ``only_live`` say where live and the replay parted).

Run it after every round: where live and the replay part, the simulator has a defect, and every
scorecard verdict reads it (2026-12-08: the replay was +141.5 pts/MD over live until the books
and the listings a session records itself were fixed).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from rehoboam.desk.eleven import ELEVEN
from rehoboam.sim import backtest, engine
from rehoboam.sim.engine import EMPTY_SLOT_POINTS, Policy, World

Lineups = Mapping[int, tuple[float | None, Sequence[str]]]  # round -> (Kickbase total, eleven)


@dataclass(frozen=True)
class RoundCheck:
    day_number: int
    live_official: float | None
    live: float
    scored_real_squad: float
    replay: float
    only_replay: tuple[str, ...]
    only_live: tuple[str, ...]


def reconcile(
    world: World,
    league: backtest.League,
    policy: Policy,
    start: datetime,
    end: datetime,
    lineups: Lineups,
) -> tuple[RoundCheck, ...]:
    """Every round that kicked off in (start, end], live beside the replay from our state at start."""
    final = engine.run(world, backtest.start_state(league, start), start, end, policy)
    us = backtest._us(league)
    rounds = {r.day_number: r for r in world.rounds}
    checks = []
    for md in final.matchdays:
        rnd = rounds[md.day_number]
        held = backtest.holdings_at(league, us, rnd.kickoff)
        official, fielded = lineups.get(md.day_number, (None, ()))
        live = sum(world.points.get((pid, md.day_number), 0.0) for pid in fielded)
        live += EMPTY_SLOT_POINTS * (ELEVEN - len(fielded))
        scored, _, _ = engine.score_squad(world, held, rnd)
        checks.append(
            RoundCheck(
                day_number=md.day_number,
                live_official=official,
                live=live,
                scored_real_squad=scored,
                replay=md.points,
                only_replay=tuple(sorted(set(md.squad) - held)),
                only_live=tuple(sorted(held - set(md.squad))),
            )
        )
    return tuple(checks)
