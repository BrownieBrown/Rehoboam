"""The flip book in the replay (M2-17): a toy world with one riser that turns."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

from rehoboam.desk import drift
from rehoboam.sim import engine
from rehoboam.sim.engine import Event, Policy, SimState, World
from rehoboam.sim.history import Listing, Prediction, Round

UTC = timezone.utc
D0 = date(2026, 10, 1)
START = datetime(2026, 10, 1, 22, 0, tzinfo=UTC)  # an evening session (desk/schedule.py)
KICKOFF = datetime(2026, 10, 9, 18, 30, tzinfo=UTC)
END = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
CORE = {"g": "Goalkeeper", **{f"d{i}": "Defender" for i in range(4)}}
CORE |= {f"m{i}": "Midfielder" for i in range(4)} | {"f0": "Forward", "f1": "Forward"}
DAYS = [D0 + timedelta(days=i) for i in range(-25, 16)]


def _riser(day: date) -> int:
    """+5% a night until 10-06, then -4% a night: the turn is the night of 10-07."""
    peak = D0 + timedelta(days=5)
    if day <= peak:
        return round(500_000 * 1.05 ** (day - (D0 - timedelta(days=25))).days)
    return round(_riser(peak) * 0.96 ** (day - peak).days)


def _star(day: date) -> int:
    """Flat at 4m, then falling from 10-06: a turn that must not sell a core player."""
    return 4_000_000 if day <= D0 + timedelta(days=4) else 3_800_000


def _world(with_star: bool = False) -> World:
    paths = {pid: dict.fromkeys(DAYS, 5_000_000) for pid in CORE}
    paths["bench"] = dict.fromkeys(DAYS, 2_000_000)
    paths["riser"] = {d: _riser(d) for d in DAYS}
    if with_star:
        paths["star"] = {d: _star(d) for d in DAYS}
    moves = drift.market_moves(paths)

    def table(lag):
        samples = drift.training_samples(
            paths, moves, lag=lag, horizon=7, first_day=DAYS[0], last_day=D0 - timedelta(days=8)
        )
        return drift.fit(samples, lag=lag, horizon=7)

    seen = datetime(2026, 10, 3, 8, 0, tzinfo=UTC)
    listing = Listing(
        "riser",
        listed_at=datetime(2026, 10, 2, 8, 30, tzinfo=UTC),
        expires_at=datetime(2026, 10, 3, 13, 0, tzinfo=UTC),
        last_seen=seen,
        market_value=_riser(D0 + timedelta(days=1)),
    )
    star = Listing(
        "star",
        listed_at=datetime(2026, 10, 2, 8, 30, tzinfo=UTC),
        expires_at=datetime(2026, 10, 3, 13, 0, tzinfo=UTC),
        last_seen=seen,
        market_value=4_000_000,
    )
    eps = dict.fromkeys(CORE, 60.0) | {"bench": 5.0, "riser": 20.0, "star": 140.0}
    before = START - timedelta(days=1)
    return World(
        paths=paths,
        moves=moves,
        hold_table=table(0),
        buy_table=table(1),
        listings=(listing, star) if with_star else (listing,),
        rivals={},
        predictions={pid: (Prediction(before, ep, 1),) for pid, ep in eps.items()},
        positions=CORE | {"bench": "Midfielder", "riser": "Forward", "star": "Forward"},
        points={},
        rounds=(Round(1, KICKOFF),),
        rival_buys=tuple((START - timedelta(days=10), 3_000_000, 0.05) for _ in range(25)),
        eur_per_point=200_000.0,
        reset_at=datetime(2026, 12, 20, tzinfo=UTC),
    )


def _run():
    state = SimState(cash=-1_000_000, held=frozenset({*CORE, "bench"}))
    policy = Policy(flipbook=True, planned_debt=True)
    return engine.run(_world(), state, START, END, policy)


def test_the_bench_is_sold_and_the_riser_is_bought_on_debt():
    events = _run().events

    assert ("sell", "bench") in {(e.kind, e.player_id) for e in events if e.at == START}
    assert [e.kind for e in events if e.player_id == "riser"][:2] == ["bid", "won"]


def test_the_riser_is_sold_by_the_first_session_that_sees_his_turn():
    # 22:00 UTC is midnight Berlin in October: the 22:00 Berlin values are in force.
    sale = next(e for e in _run().events if e.kind == "sell" and e.player_id == "riser")

    assert sale.at == datetime(2026, 10, 7, 22, 0, tzinfo=UTC)
    assert sale.amount == _riser(date(2026, 10, 7))


def test_the_wallet_is_never_negative_at_the_kickoff():
    final = _run()

    assert final.violations == ()
    assert [m.cash_at_kickoff >= 0 for m in final.matchdays] == [True]


ON_THE_MARKET = datetime(2026, 10, 2, 22, 0, tzinfo=UTC)  # both listings open


def _bids(world: World, policy: Policy) -> set[str]:
    state = SimState(cash=-1_000_000, held=frozenset({*CORE, "bench"}))
    return {o.player.player_id for o in engine.decide(world, state, ON_THE_MARKET, policy).bids}


def test_no_bid_on_a_club_we_already_hold_three_of():
    """The league's rule (3 a club; the gate's `MAX_PLAYERS_PER_CLUB`): the engine must not
    plan a buy the gate refuses (Ljubičić, 2026-11-30: a fourth Schalke player)."""
    policy = Policy(flipbook=True, planned_debt=True)
    clubs = {"d0": "8", "d1": "8", "d2": "8", "riser": "8"}

    assert "riser" in _bids(_world(), policy)
    assert "riser" not in _bids(replace(_world(), clubs=clubs), policy)


def test_one_session_never_picks_a_fourth_player_from_a_club():
    """Two from the club held: the core's upgrade takes the third slot and the flip book,
    which picks after it, must not take a fourth."""
    policy = Policy(flipbook=True, planned_debt=True, core_upgrades=True)
    clubs = {"d0": "8", "d1": "8", "star": "8", "riser": "8"}

    assert {"star", "riser"} <= _bids(_world(with_star=True), policy)
    assert _bids(replace(_world(with_star=True), clubs=clubs), policy) & {"star", "riser"} == {
        "star"
    }


CORE_TURN = Policy(flipbook=True, planned_debt=True, core_turn_exit=True)


def _core_faller(with_star: bool = False) -> tuple[World, SimState]:
    """Our eleven, all flat but m3 (no appearances, all 60 EP: the top six on the
    tie-break are d0-d3, f0, f1), who falls 2% a night from 10-01."""
    world = _world(with_star)
    paths = {
        **world.paths,
        "m3": {d: round(5_000_000 * 0.98 ** max(0, (d - D0).days)) for d in DAYS},
    }
    world = replace(world, paths=paths, moves=drift.market_moves(paths))
    return world, SimState(cash=1_000_000, held=frozenset(CORE))


def test_a_falling_core_player_outside_the_top_scorers_is_sold_with_the_flag():
    """M4-9: the core used to hold every starter whatever his price did (ADR-0008);
    El-Faouzi and Lemperle fell 26% and 20% from 11-30 to 12-06 with nothing sold."""
    world, state = _core_faller()

    off = engine.decide(world, state, ON_THE_MARKET, Policy(flipbook=True, planned_debt=True))
    on = engine.decide(world, state, ON_THE_MARKET, CORE_TURN)

    assert "m3" not in {p.player_id for p in off.sells}
    assert [p.player_id for p in on.sells] == ["m3"]
    assert on.core_turns == ("m3",)


def test_a_core_player_won_this_week_is_held_through_a_fall_with_a_minimum_hold():
    world, state = _core_faller()
    state = replace(
        state, events=(Event(ON_THE_MARKET - timedelta(days=2), "won", "m3", 0, "core"),)
    )
    held_a_week = replace(CORE_TURN, core_turn_min_hold_days=7)

    assert engine.decide(world, state, ON_THE_MARKET, CORE_TURN).core_turns == ("m3",)
    assert engine.decide(world, state, ON_THE_MARKET, held_a_week).core_turns == ()


def test_the_last_session_before_a_kickoff_sells_no_core_player_at_the_turn():
    """A starter sold then would leave a slot no auction can refill before the lock."""
    world, state = _core_faller()
    last = KICKOFF - timedelta(hours=10, minutes=30)  # Friday 08:00 UTC: the repayment

    decision = engine.decide(world, state, last, CORE_TURN)

    assert decision.repaying and decision.core_turns == ()


SWAP = Policy(flipbook=True, planned_debt=True, core_swaps=True)
RISING_FLIPS = {f"s{i}": "Midfielder" for i in range(4)}


def _full_squad(world: World, state: SimState) -> tuple[World, SimState]:
    """Four flips still rising 0.3% a night beside the eleven: 15 of 15."""
    rising = {
        pid: {d: round(2_000_000 * 1.003 ** (d - DAYS[0]).days) for d in DAYS}
        for pid in RISING_FLIPS
    }
    paths = {**world.paths, **rising}
    seen = START - timedelta(days=1)
    world = replace(
        world,
        paths=paths,
        moves=drift.market_moves(paths),
        predictions={**world.predictions, **{p: (Prediction(seen, 5.0, 1),) for p in RISING_FLIPS}},
        positions={**world.positions, **RISING_FLIPS},
    )
    won = tuple(Event(START - timedelta(days=2), "won", p, 2_000_000, "flip") for p in RISING_FLIPS)
    return world, replace(state, held=state.held | set(RISING_FLIPS), events=won)


def test_a_full_squad_swaps_a_falling_weak_starter_in_one_session():
    """M4-10: at 15/15 the faller's sale is the slot, and he goes only with a replacement
    that is at least as good for points (the star, 140 EP, 4m) bid in the same session."""
    world, state = _full_squad(*_core_faller(with_star=True))

    d = engine.decide(world, state, ON_THE_MARKET, SWAP)

    assert "m3" in {p.player_id for p in d.sells}
    assert "star" in {o.player.player_id for o in d.bids}
    assert dict(d.core_swaps) == {"m3": "star"}


def test_with_a_free_slot_the_faller_stays_until_his_replacement_arrives():
    world, state = _core_faller(with_star=True)

    d = engine.decide(world, state, ON_THE_MARKET, SWAP)

    assert "m3" not in {p.player_id for p in d.sells}
    assert dict(d.core_swaps) == {"m3": "star"}


def test_a_full_squad_swap_waits_when_a_lost_auction_could_not_be_retried():
    """ON_THE_MARKET is 6.9 days before the kickoff: a 7-day minimum keeps the faller."""
    world, state = _full_squad(*_core_faller(with_star=True))

    d = engine.decide(world, state, ON_THE_MARKET, replace(SWAP, core_swap_sell_min_days=7.0))

    assert "m3" not in {p.player_id for p in d.sells} and dict(d.core_swaps) == {}
    assert "star" not in {o.player.player_id for o in d.bids}


def test_without_a_replacement_a_falling_starter_is_not_sold():
    """The difference from M4-9: no listing that keeps the eleven's points, no sale."""
    world, state = _full_squad(*_core_faller())

    d = engine.decide(world, state, ON_THE_MARKET, SWAP)

    assert "m3" not in {p.player_id for p in d.sells} and dict(d.core_swaps) == {}


def test_the_flip_book_leaves_one_slot_free_for_the_core():
    """ADR-0015: at 14 of 15 the riser is a flip without the rule, nobody with it."""
    world, state = _full_squad(*_core_faller())
    state = replace(state, held=state.held - {"s3"})  # 14 held, one slot
    plain = Policy(flipbook=True, planned_debt=True)

    assert "riser" in {
        o.player.player_id for o in engine.decide(world, state, ON_THE_MARKET, plain).bids
    }
    assert engine.decide(world, state, ON_THE_MARKET, replace(plain, flip_free_slots=1)).bids == ()


def test_a_benched_backbone_player_is_kept_not_sold():
    """ADR-0015: Urbig (101.7 a match, EP 4.8 while concussed) the eleven no longer uses."""
    world = _world()
    apps = tuple((D0 - timedelta(days=d), 100) for d in (30, 20, 10))
    world = replace(
        world,
        paths={**world.paths, "hurt": dict.fromkeys(DAYS, 10_000_000)},
        predictions={**world.predictions, "hurt": (Prediction(START - timedelta(days=1), 4.8, 1),)},
        positions={**world.positions, "hurt": "Goalkeeper"},
        appearances={"hurt": apps},
    )
    world = replace(world, moves=drift.market_moves(world.paths))
    state = SimState(cash=1_000_000, held=frozenset({*CORE, "hurt"}))
    plain = Policy(flipbook=True, planned_debt=True)

    assert "hurt" in {p.player_id for p in engine.decide(world, state, ON_THE_MARKET, plain).sells}
    kept = engine.decide(world, state, ON_THE_MARKET, replace(plain, core_keep_backbone=True))
    assert "hurt" not in {p.player_id for p in kept.sells}


def test_a_session_sees_the_listings_its_own_market_fetch_recorded():
    """M4-12: a listing's `listed_at` is when we first saw it, and the session that first sees
    it records it a minute or two after it starts (Katic, 2026-11-23: recorded 22:01 by the
    22:00 session that bid on him). The replay's 22:00:00 session must see it too."""
    plain = Policy(flipbook=True, planned_debt=True)

    def bids_with_riser_listed(delay):
        world = _world()
        lst = replace(world.listings[0], listed_at=ON_THE_MARKET + delay)
        state = SimState(cash=-1_000_000, held=frozenset({*CORE, "bench"}))
        world = replace(world, listings=(lst,))
        return {o.player.player_id for o in engine.decide(world, state, ON_THE_MARKET, plain).bids}

    assert "riser" in bids_with_riser_listed(timedelta(minutes=1))
    assert "riser" not in bids_with_riser_listed(timedelta(minutes=15))


def test_the_repayment_sells_the_backbone_only_when_the_rest_cannot_pay():
    """M4-13 (Tietz, 2026-11-27): a top scorer by points per appearance whom the expected
    points rate as cheap to lose is the repayment's last resort, not its first choice."""
    world = _world()
    apps = tuple((D0 - timedelta(days=d), 160) for d in (30, 20, 10))
    world = replace(
        world,
        paths={**world.paths, "star": dict.fromkeys(DAYS, 24_000_000)},
        predictions={
            **world.predictions,
            "star": (Prediction(START - timedelta(days=1), 65.0, 1),),
        },
        positions={**world.positions, "star": "Midfielder"},
        appearances={"star": apps},
    )
    world = replace(world, moves=drift.market_moves(world.paths))
    state = SimState(cash=-20_000_000, held=frozenset({*CORE, "star"}))
    last = KICKOFF - timedelta(hours=10, minutes=30)  # the repayment
    plain = Policy(flipbook=True, planned_debt=True)

    assert "star" in {p.player_id for p in engine.decide(world, state, last, plain).sells}
    kept = engine.decide(world, state, last, replace(plain, repay_protects_backbone=True))
    assert "star" not in {p.player_id for p in kept.sells}


def test_a_core_upgrade_that_the_repayment_would_pay_for_with_a_core_player_waits():
    """M4-14: on debt with no flips, the star's bid would make Friday sell a starter."""
    state = SimState(cash=-1_000_000, held=frozenset(CORE))
    upgrades = Policy(flipbook=True, planned_debt=True, core_upgrades=True)

    def core_bids(policy):
        d = engine.decide(_world(with_star=True), state, ON_THE_MARKET, policy)
        return {o.player.player_id for o in d.bids if d.books.get(o.player.player_id) == "core"}

    assert core_bids(upgrades) == {"star"}
    assert core_bids(replace(upgrades, core_buys_survive_repay="self")) == {"star"}  # not him
    assert core_bids(replace(upgrades, core_buys_survive_repay="core")) == set()


def test_the_core_buys_a_points_upgrade_sells_who_it_displaces_and_keeps_him_through_a_turn():
    state = SimState(cash=-1_000_000, held=frozenset({*CORE, "bench"}))
    policy = Policy(flipbook=True, planned_debt=True, core_upgrades=True)
    final = engine.run(_world(with_star=True), state, START, END, policy)
    events = final.events

    won = next(e for e in events if e.kind == "won" and e.player_id == "star")
    displaced = [e.player_id for e in events if e.kind == "sell" and e.at > won.at][:1]

    assert won.book == "core"
    assert displaced and displaced[0] in CORE  # whichever 60-pointer the best formation drops
    assert not any(e.kind == "sell" and e.player_id == "star" for e in events)
    assert final.violations == ()


def test_form_is_the_season_average_of_appearances_finished_before_the_day():
    from dataclasses import replace

    apps = {
        "f0": tuple((D0 - timedelta(days=d), pts) for d, pts in ((30, 100), (20, 120), (10, 140)))
    }
    world = replace(_world(), appearances={"f0": tuple(sorted(apps["f0"]))})

    assert engine.form_at(world, "f0", D0) == 120.0
    assert engine.form_at(world, "f0", D0 - timedelta(days=10)) is None  # two before: too few
    assert engine.form_at(world, "g", D0) is None


def test_the_blend_reads_real_form_times_the_chance_of_appearing():
    from dataclasses import replace

    from rehoboam.desk.points import PriceBlend

    apps = tuple((D0 - timedelta(days=d), 120) for d in (30, 20, 10))  # 120 a game
    before = START - timedelta(days=1)
    world = replace(
        _world(),
        appearances={"f0": apps},
        predictions={"f0": (Prediction(before, 60.0, 1, p_appear=0.5),)},
        blends=((before, PriceBlend(0.0, 1.0, 0.0, rows=100, form_weight=1.0)),),
    )

    player = engine._player(world, "f0", START, 5_000_000, 0.0)

    assert player.ep_next == 60.0  # real form x P(appear) = 120 x 0.5 = 60: the model was right
