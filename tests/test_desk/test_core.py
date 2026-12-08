"""The core book (ADR-0008): one points upgrade a session."""

from __future__ import annotations

from rehoboam.desk import core
from rehoboam.desk.model import Offer, Player

MU = 9 / (10 * 200_000)


def _p(pid, position="Midfielder", ep=60.0, value=5_000_000, drift=0.0):
    return Player(pid, position, market_value=value, ep_next=ep, drift=drift)


def _eleven():
    return (
        [_p("g", "Goalkeeper")]
        + [_p(f"d{i}", "Defender") for i in range(4)]
        + [_p(f"m{i}", "Midfielder") for i in range(4)]
        + [_p(f"f{i}", "Forward") for i in range(2)]
    )


def _offer(pid, ep, arrives=True, value=5_000_000, drift=0.0, sellable=True):
    return Offer(
        _p(pid, "Forward", ep=ep, value=value, drift=drift),
        premium=0.05,
        arrives_before_kickoff=arrives,
        sellable_before_kickoff=sellable,
    )


def test_the_upgrade_that_raises_the_eleven_most_is_bid():
    offers = [_offer("good", 75.0), _offer("star", 120.0)]

    assert (
        core.upgrade(_eleven(), offers, MU, cash=0, allowance=10_000_000).player.player_id == "star"
    )


def test_a_gain_below_the_minimum_is_not_worth_a_premium():
    assert core.upgrade(_eleven(), [_offer("meh", 69.0)], MU, cash=0, allowance=10_000_000) is None


def test_an_upgrade_that_cannot_play_the_next_kickoff_waits():
    late = _offer("star", 120.0, arrives=False)

    assert core.upgrade(_eleven(), [late], MU, cash=0, allowance=10_000_000) is None


def test_the_upgrade_must_fit_the_wallet_and_the_allowance():
    star = _offer("star", 120.0)  # bid 5.25m

    assert core.upgrade(_eleven(), [star], MU, cash=0, allowance=5_000_000) is None
    assert core.upgrade(_eleven(), [star], MU, cash=300_000, allowance=5_000_000) == star


def test_the_displaced_starters_drift_counts_against_the_upgrade():
    from dataclasses import replace

    # Whichever starter the formation drops is worth +10m of drift: more than +15 EP.
    rising = [replace(p, market_value=20_000_000, drift=0.5) for p in _eleven()]
    modest = _offer("modest", 75.0)

    assert core.upgrade(rising, [modest], MU, cash=0, allowance=10_000_000) is None


def test_a_core_that_holds_value_skips_an_upgrade_expected_to_lose_its_premium():
    falling_star = _offer("falling", 120.0, drift=0.02)  # +2% expected, 5% premium
    rising_star = _offer("rising", 100.0, drift=0.08)

    pick = core.upgrade(
        _eleven(), [falling_star, rising_star], MU, cash=0, allowance=10_000_000, holds_value=True
    )

    assert pick == rising_star
    assert core.upgrade(_eleven(), [falling_star], MU, cash=0, allowance=10_000_000) == falling_star


def test_a_capital_neutral_core_pays_at_most_what_the_displaced_starter_sells_for():
    dear = _offer("dear", 120.0, value=9_000_000)  # bid 9.45m against a 5m starter
    cheap = _offer("cheap", 100.0, value=4_500_000)  # bid 4.725m: points bought below his price

    pick = core.upgrade(
        _eleven(), [dear, cheap], MU, cash=0, allowance=20_000_000, capital_neutral=True
    )

    assert pick == cheap
    assert core.upgrade(_eleven(), [dear, cheap], MU, cash=0, allowance=20_000_000) == dear


def test_the_core_may_spend_surplus_cash_on_top_of_what_it_displaces():
    dear = _offer("dear", 120.0, value=9_000_000)  # bid 9.45m against a 5m starter

    neutral = core.upgrade(
        _eleven(), [dear], MU, cash=4_000_000, allowance=20_000_000, capital_neutral=True
    )
    surplus = core.upgrade(
        _eleven(),
        [dear],
        MU,
        cash=4_500_000,
        allowance=20_000_000,
        capital_neutral=True,
        surplus=4_500_000,
    )

    assert neutral is None
    assert surplus == dear  # 5m displaced + 4.5m of surplus cover 9.45m


def test_a_capital_neutral_core_still_fills_an_empty_slot():
    ten = [p for p in _eleven() if p.player_id != "f1"]  # a forward short: -100 at kickoff
    forward = _offer("fill", 40.0, value=3_000_000)

    pick = core.upgrade(
        ten, [forward], MU, cash=0, allowance=10_000_000, capital_neutral=True, fill_holes=True
    )

    assert pick == forward


def test_a_slot_a_flip_already_fills_is_no_hole():
    ten = [p for p in _eleven() if p.player_id != "f1"]
    flip = _p("flip", "Forward", ep=30.0, value=2_000_000)
    forward = _offer("fill", 40.0, value=3_000_000)

    pick = core.upgrade(
        ten,
        [forward],
        MU,
        cash=0,
        allowance=10_000_000,
        capital_neutral=True,
        fill_holes=True,
        others=[flip],
    )

    assert pick is None


def test_a_cheap_fill_takes_the_most_points_per_euro_not_the_star():
    ten = [p for p in _eleven() if p.player_id != "f1"]
    star = _offer("star", 120.0, value=15_000_000)  # 7.6 pts per million
    honest = _offer("honest", 60.0, value=3_000_000)  # 19 pts per million

    rich = core.upgrade(
        ten, [star, honest], MU, cash=0, allowance=30_000_000, capital_neutral=True, fill_holes=True
    )
    cheap = core.upgrade(
        ten,
        [star, honest],
        MU,
        cash=0,
        allowance=30_000_000,
        capital_neutral=True,
        fill_holes=True,
        cheap_fill=True,
    )

    assert rich == star
    assert cheap == honest


def _listing(pid, position, ep, value=3_000_000):
    return Offer(Player(pid, position, value, ep, 0.0), premium=0.05, sellable_before_kickoff=True)


def test_day_zero_fills_every_slot_in_one_session_and_one_upgrade_at_most():
    market = [_listing("g1", "Goalkeeper", 50.0)]
    market += [_listing(f"d{i}", "Defender", 50.0) for i in range(4)]
    market += [_listing(f"m{i}", "Midfielder", 50.0) for i in range(4)]
    market += [_listing(f"f{i}", "Forward", 50.0) for i in range(3)]

    bids = core.bids(
        [],
        market,
        MU,
        cash=200_000_000,
        allowance=0,
        capital_neutral=True,
        fill_holes=True,
        cheap_fill=True,
    )

    assert len(bids) == 11  # a full legal eleven, not one player a session
    assert len({o.player.player_id for o in bids}) == 11


def test_open_core_bids_count_as_filled_so_a_slot_is_not_bought_twice():
    keeper = Player("g0", "Goalkeeper", 3_000_000, 50.0, 0.0)
    market = [_listing("g1", "Goalkeeper", 55.0), _listing("d0", "Defender", 50.0)]

    bids = core.bids(
        [],
        market,
        MU,
        cash=50_000_000,
        allowance=0,
        capital_neutral=True,
        fill_holes=True,
        cheap_fill=True,
        pending=[keeper],
    )

    assert [o.player.player_id for o in bids] == ["d0"]


def test_the_fills_stop_at_the_wallet():
    market = [_listing(f"d{i}", "Defender", 50.0) for i in range(4)]

    bids = core.bids(
        [],
        market,
        MU,
        cash=6_500_000,
        allowance=0,
        capital_neutral=True,
        fill_holes=True,
        cheap_fill=True,
    )

    assert len(bids) == 2  # 3.15m each


# --- M4-9: the core's weak players are sold at the turn (Marco after Marino) -------------

FALLING, RISING = -0.02, 0.02


def _turns(squad, moves, form=None, keep=6):
    exits = core.turn_exits(squad, squad, last_moves=moves, form=form or {}, keep=keep)
    return {p.player_id for p in exits}


def test_a_core_player_outside_the_top_scorers_is_sold_on_a_falling_night():
    squad = [*_eleven()[:-1], _p("weak", "Forward", ep=30.0)]

    assert _turns(squad, {"weak": FALLING}) == {"weak"}


def test_a_rise_a_flat_night_or_an_unknown_move_holds_him():
    squad = [*_eleven()[:-1], _p("weak", "Forward", ep=30.0)]

    for move in (RISING, 0.0, None):
        assert _turns(squad, {"weak": move}) == set(), move


def test_a_top_scorer_is_held_through_a_fall_even_injured():
    """Ranked on points per appearance, not this week's EP: Urbig (101.7 a match, EP 4.8
    while concussed, 2026-12-07) is one of the core's best and stays."""
    squad = [*_eleven(), _p("hurt", "Goalkeeper", ep=4.8)]
    form = {p.player_id: 40.0 for p in squad} | {"hurt": 101.7}
    moves = dict.fromkeys((p.player_id for p in squad), FALLING)

    exits = _turns(squad, moves, form)

    assert exits and "hurt" not in exits


def test_without_enough_appearances_he_competes_on_expected_points():
    squad = [*_eleven()[:-1], _p("new", "Forward", ep=200.0)]
    form = {p.player_id: 80.0 for p in squad} | {"new": None}

    assert "new" not in _turns(squad, {"new": FALLING}, form, keep=1)


def test_the_only_keeper_is_never_sold_and_no_position_falls_below_its_minimum():
    squad = _eleven()  # one keeper, four defenders: a fall may take one defender, not two
    moves = {"g": FALLING, "d0": FALLING, "d1": FALLING}

    exits = _turns(squad, moves, keep=0)

    assert "g" not in exits
    assert len(exits & {"d0", "d1"}) == 1


def test_the_weakest_scorer_goes_first_when_a_minimum_allows_only_one():
    squad = [*_eleven()[:-4], _p("d4", "Defender", ep=10.0)]  # five defenders: two may go
    form = {"d0": 90.0, "d1": 80.0, "d2": 70.0, "d3": 60.0, "d4": 20.0}
    moves = dict.fromkeys(("d0", "d1", "d2", "d3", "d4"), FALLING)

    assert _turns(squad, moves, form, keep=0) & set(form) == {"d4", "d3"}


def test_a_player_bought_inside_the_drift_horizon_is_not_sold_on_his_first_fall():
    """M4-9 diagnosis: replacements were re-sold after a median 2.5 days, the premium
    settling rather than a turn, and every round trip paid another premium."""
    squad = [*_eleven()[:-1], _p("weak", "Forward", ep=30.0)]

    exits = core.turn_exits(
        squad, squad, last_moves={"weak": FALLING}, form={}, fresh=frozenset({"weak"})
    )

    assert exits == ()


# --- the swap: a falling weak starter is replaced, never dumped (M4-10) ------------------


def _rep(pid, ep, value=4_000_000, drift=0.02, premium=0.06, arrives=True, position="Midfielder"):
    return Offer(
        _p(pid, position, ep=ep, value=value, drift=drift),
        premium=premium,
        arrives_before_kickoff=arrives,
    )


def _swaps(offers, faller=None, **kw):
    faller = faller or _p("weak", "Midfielder", ep=50.0, value=5_000_000)
    squad = [*_eleven()[:-3], faller, *_eleven()[-2:]]  # m3 out, the faller in
    pairs = core.swaps(squad, [faller], offers, cash=kw.pop("cash", 0), allowance=1e7, **kw)
    return [(f.player_id, o.player.player_id) for f, o in pairs]


def test_a_falling_starter_is_swapped_for_a_listing_at_least_as_good_for_points():
    assert _swaps([_rep("as_good", 50.0), _rep("better", 70.0)]) == [("weak", "better")]


def test_no_swap_into_a_listing_that_costs_the_eleven_points():
    assert _swaps([_rep("worse", 45.0)]) == []


def test_no_swap_into_a_listing_expected_to_fall():
    """The M4-9 dry run bid Machino (-14.0%) and Sylla (-15.6%) to fill holes."""
    assert _swaps([_rep("faller_too", 70.0, drift=-0.05)]) == []


def test_no_swap_into_a_listing_that_arrives_after_the_kickoff():
    assert _swaps([_rep("late", 70.0, arrives=False)]) == []


def test_a_swap_costs_at_most_what_the_faller_sells_for_plus_the_surplus():
    dear = _rep("dear", 70.0, value=5_500_000)

    assert _swaps([dear]) == []
    assert _swaps([dear], surplus=1_000_000, cash=1_000_000) == [("weak", "dear")]


def test_each_listing_replaces_one_faller():
    fallers = [_p("w1", "Midfielder", ep=50.0), _p("w2", "Midfielder", ep=50.0)]
    squad = [*_eleven()[:-4], *fallers, *_eleven()[-2:]]  # m2, m3 out

    pairs = core.swaps(squad, fallers, [_rep("only", 70.0)], cash=0, allowance=1e7)

    assert [(f.player_id, o.player.player_id) for f, o in pairs] == [("w1", "only")]


# --- ADR-0015: one rulebook -----------------------------------------------------------------


def test_the_backbone_is_the_best_scorers_by_points_per_appearance():
    squad = [_p("star", ep=4.8), _p("ok", ep=60.0), _p("new", ep=90.0), _p("weak", ep=70.0)]
    form = {"star": 101.7, "ok": 70.0, "new": None, "weak": 40.0}

    assert core.backbone(squad, form, keep=2) == {"star", "new"}  # no form: EP stands in


def test_a_falling_upgrade_is_never_bought_when_buys_must_hold_value():
    falling = _offer("star", 120.0, drift=-0.05)

    assert core.upgrade(_eleven(), [falling], MU, cash=0, allowance=1e7) is not None
    assert core.upgrade(_eleven(), [falling], MU, cash=0, allowance=1e7, holds_value=True) is None


def test_a_falling_player_fills_a_hole_only_when_the_kickoff_is_close():
    """A hole costs -100 a matchday; days out, a riser can still be found (Machino, 12-08)."""
    short = _eleven()[:-1]  # no second forward: a 4-4-1, one slot empty
    falling = _offer("only", 70.0, drift=-0.05)
    rules = {"holds_value": True, "fill_holes": True}

    assert core.upgrade(short, [falling], MU, cash=0, allowance=1e7, **rules) is None
    assert (
        core.upgrade(short, [falling], MU, cash=0, allowance=1e7, urgent=True, **rules) is not None
    )


def test_close_to_the_kickoff_a_falling_upgrade_is_still_refused():
    falling = _offer("star", 120.0, drift=-0.05)

    assert (
        core.upgrade(_eleven(), [falling], MU, cash=0, allowance=1e7, holds_value=True, urgent=True)
        is None
    )


# --- M4-14: a core buy must survive the repayment before the kickoff ------------------------


def _dear(pid="dear", ep=75.0, value=20_000_000):
    return Offer(_p(pid, "Midfielder", ep=ep, value=value), premium=0.08)


def _kept(picks, flips=(), cash=-1_000_000, mode="self"):
    kept = core.affordable(picks, flips, _eleven(), cash=cash, last_moves={}, mode=mode)
    return [o.player.player_id for o in kept]


def test_a_core_buy_the_repayment_would_sell_again_is_not_made():
    """Grüll, 2026-12-08: bid 21.3m on Tuesday, and with the open bids won, Friday's
    repayment would sell him at 19.6m: two days, about 1.7m, no match played."""
    assert _kept([_dear()]) == []


def test_a_core_buy_the_flips_can_pay_for_is_made():
    assert _kept([_dear()], flips=[_p("flip", ep=5.0, value=25_000_000)]) == ["dear"]


def test_with_the_core_mode_no_buy_may_make_the_repayment_sell_any_core_player():
    """Tietz, 2026-11-27: the go-live fills (Katic, Lemperle) were kept; the repayment sold
    our best scorer for their debt instead."""
    cheap = _dear("cheap", ep=90.0, value=4_000_000)

    assert _kept([cheap], cash=-1_000_000, mode="self") == ["cheap"]  # he is not the one sold
    assert _kept([cheap], cash=-1_000_000, mode="core") == []
    assert _kept([cheap], flips=[_p("flip", value=6_000_000)], mode="core") == ["cheap"]


def test_a_wallet_that_covers_the_buys_keeps_them_all():
    assert _kept([_dear(), _dear("dear2")], cash=50_000_000, mode="core") == ["dear", "dear2"]


def test_a_hole_fill_is_never_dropped_for_the_repayment_only_an_upgrade():
    """An empty slot costs -100 whether or not the fill survives Friday; the check assumes
    every open bid wins, so it would leave holes the real week fills (M4-14: 0 -> 1 empty)."""
    short = _eleven()[:-1]  # one forward short
    fill = Offer(_p("fill", "Forward", ep=60.0, value=20_000_000), premium=0.08)

    def kept(mode):
        picks = core.affordable([fill], [], short, cash=-1_000_000, last_moves={}, mode=mode)
        return [o.player.player_id for o in picks]

    assert kept("self") == []
    assert kept("upgrades") == ["fill"]
    assert _kept([_dear()], mode="upgrades") == []  # an upgrade is still checked


def test_a_hole_only_the_core_has_is_no_excuse_when_the_flips_field_the_eleven():
    """Grüll, 2026-12-08: the core was short of an eleven, the squad with its flips was not;
    the -100 the exemption guards against never comes (smoke run, frozen-9 candidate)."""
    short = _eleven()[:-1]
    fill = Offer(_p("fill", "Forward", ep=60.0, value=20_000_000), premium=0.08)
    cover = _p("flip_fw", "Forward", ep=30.0, value=1_000_000)

    picks = core.affordable([fill], [cover], short, cash=-1_000_000, last_moves={}, mode="upgrades")

    assert picks == ()
