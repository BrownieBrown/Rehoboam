"""Day 0 with a dealt squad: the soft reset's random team, drawn like the 2026-08-21 deal."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timezone

import pytest

from rehoboam.config import MAX_PLAYERS_PER_CLUB
from rehoboam.sim import backtest
from rehoboam.sim.engine import World

AT = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)
POSITIONS = ("Goalkeeper", "Defender", "Midfielder", "Forward")


def _world(value_of=lambda i: 500_000 + 425_000 * i) -> World:
    """30 players a position, worth 0.5m .. 12.8m, spread over 18 clubs."""
    day = date(2026, 12, 27)
    positions, paths, clubs = {}, {}, {}
    for pos in POSITIONS:
        for i in range(30):
            pid = f"{pos[0]}{i}"
            positions[pid] = pos
            paths[pid] = {day: value_of(i), date(2026, 12, 28): value_of(i)}
            clubs[pid] = f"c{(i + len(positions)) % 18}"
    return World(
        paths=paths,
        moves={},
        hold_table=None,
        buy_table=None,
        listings=(),
        rivals={},
        predictions={},
        positions=positions,
        points={},
        rounds=(),
        rival_buys=(),
        eur_per_point=200_000.0,
        reset_at=backtest.SEASON_END,
        clubs=clubs,
    )


def _shape(world: World, held) -> tuple[int, ...]:
    count = Counter(world.positions[p] for p in held)
    return tuple(count[pos] for pos in POSITIONS)


def test_a_dealt_squad_is_fifteen_players_and_the_budget():
    state = backtest.random_squad_state(_world(), AT, budget=80_000_000, seed=1)

    assert len(state.held) == 15
    assert state.cash == 80_000_000
    assert state.events == ()


def test_its_value_shape_and_clubs_look_like_the_squads_kickbase_dealt():
    world = _world()
    for seed in range(20):
        held = backtest.random_squad_state(world, AT, seed=seed).held
        values = [world.paths[p][date(2026, 12, 28)] for p in held]
        low, high = backtest.RANDOM_SQUAD_VALUE

        assert low <= sum(values) <= high
        assert max(values) <= backtest.RANDOM_SQUAD_MAX_PLAYER
        assert _shape(world, held) in backtest.RANDOM_SQUAD_SHAPES
        assert max(Counter(world.clubs[p] for p in held).values()) <= MAX_PLAYERS_PER_CLUB


def test_a_seed_deals_the_same_squad_to_every_policy_it_judges():
    world = _world()

    first = backtest.random_squad_state(world, AT, seed=7).held
    again = backtest.random_squad_state(world, AT, seed=7).held
    other = backtest.random_squad_state(world, AT, seed=8).held

    assert first == again
    assert first != other


def test_a_universe_no_dealt_squad_fits_is_an_error_not_a_smaller_squad():
    rich = _world(value_of=lambda i: 20_000_000)  # 15 x 20m can never total ~100m

    with pytest.raises(ValueError, match="no random squad"):
        backtest.random_squad_state(rich, AT, seed=1)
