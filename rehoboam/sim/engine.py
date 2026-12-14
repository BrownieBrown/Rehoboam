"""The backtest engine: the `desk` planner replayed session by session (spec v3 §8).

Each session sees only what a live session could have known:

- the value in force (`value_day`);
- the newest live prediction made before it;
- tonight's forecast as the bid's base;
- the band ceilings from rival buys before it;
- drift tables fitted before the window.

Between sessions, events run in time order:

- **auctions** settle against the league's real buyer of that listing (`sim.auction`);
- **kickoffs** field the best eleven by expected points and score it on the real
  points of that matchday.

A negative wallet at kickoff scores zero and is recorded as a violation.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any

from rehoboam.config import MAX_PLAYERS_PER_CLUB
from rehoboam.desk import bids, core, drift, flipbook, planner, schedule, solvency
from rehoboam.desk.eleven import ELEVEN, EMPTY_SLOT_POINTS, best_eleven
from rehoboam.desk.exchange import points_per_euro
from rehoboam.desk.model import MAX_SQUAD, Book, Offer, Player
from rehoboam.desk.points import FORM_MIN_APPS, PriceBlend, fit_blend, fit_form_blend
from rehoboam.scoring.v2.inseason import InSeasonQuality
from rehoboam.scoring.v2.rate import RateModel
from rehoboam.sim import auction
from rehoboam.sim.history import Listing, Prediction, Round, Transfer, ValuePaths, value_day

SESSION_TIMES_UTC = schedule.SESSION_TIMES_UTC  # the live timer's (desk/schedule.py)
CEILING_LOOKBACK = timedelta(days=120)
VALUE_FALLBACK_DAYS = 7
FORECAST_MOMENTUM = 0.95  # services/mv_forecast's rule: 0.95 × the last move, capped at ±30%
FORECAST_CAP = 0.30
ROUND_SPAN = timedelta(days=4)  # a round's matches are over 4 days after its first whistle
SESSION_GAP = timedelta(hours=12)
COMMIT_SPAN = timedelta(days=7)  # the drift horizon a bid's premium paid for (M2-14)
URGENT = timedelta(days=2)  # ADR-0015: inside it a faller may still fill a hole in the eleven
# A listing's `listed_at` is when we first recorded it, and the session that first sees it
# records it minutes after it starts (its own market fetch): it was open when the session began
# (M4-12, Katic: recorded 22:01 by the 22:00 session that bid on him).
SESSION_FETCH = timedelta(minutes=10)
UNKNOWN_DRIFT_LOW = -0.20  # a named sale with no drift estimate is valued 20% down


@dataclass(frozen=True)
class World:
    """Everything the replay reads, loaded once."""

    paths: ValuePaths
    moves: Mapping[date, float]
    hold_table: drift.DriftTable  # lag 0: a holding's path starts now
    buy_table: drift.DriftTable  # lag 1: a listing's path starts after it settles
    listings: tuple[Listing, ...]
    rivals: Mapping[tuple[str, datetime], auction.Rival]
    predictions: Mapping[str, tuple[Prediction, ...]]
    positions: Mapping[str, str]
    points: Mapping[tuple[str, int], float]
    rounds: tuple[Round, ...]
    rival_buys: tuple[tuple[datetime, int, float], ...]  # (at, value, premium), ours excluded
    eur_per_point: float
    reset_at: datetime
    # Walk-forward price blends: (usable from, fit). Empty: raw EP (spec §4.1).
    blends: tuple[tuple[datetime, PriceBlend], ...] = ()
    # Per player, (value day the result is known, points): the LAST_POINTS refinement.
    matches: Mapping[str, drift.Matches] = field(default_factory=dict)
    # Per player, this season's appearances (minutes > 0): (value day known, points).
    appearances: Mapping[str, drift.Matches] = field(default_factory=dict)
    blends_form: bool = False  # the blends carry the form term (desk/points.py)
    # Player -> club: at most `MAX_PLAYERS_PER_CLUB` a club, the league's rule the gate
    # enforces. A player with no club here is not limited (the gate still is).
    clubs: Mapping[str, str] = field(default_factory=dict)
    # M4-16: per-player quality as of any moment (`scoring/v2/inseason`), the quality the
    # stored predictions were made with, and whether `predictions` already carry the first.
    quality: InSeasonQuality | None = None
    scored_with: RateModel | None = None
    quality_applied: bool = False


@dataclass(frozen=True)
class Policy:
    mu_scale: float = 1.0
    limits: planner.Limits = planner.Limits()
    price_blend: bool = False
    planned_debt: bool = False  # debt the bench covers, repaid by the last session before kickoff
    # M2-14: a player we won inside the drift horizon, still expected to rise, is
    # not sold to fund a swap: the bid paid a premium for the whole horizon.
    commit_hold: bool = False
    # M2-15: bid argmax F(p)·(drift − p) on the band's rival premiums, not the median.
    value_bid: bool = False
    # M2-17: the flip book instead of the planner (desk/flipbook.py): keep the
    # eleven, sell the bench, buy risers into the free slots, sell at the turn.
    flipbook: bool = False
    flip_by_euros: bool = False  # M2-18: rank flips by expected euros, not percent
    core_upgrades: bool = False  # ADR-0008: the core bids first for one points upgrade
    core_holds_value: bool = False  # M2-20: only upgrades whose drift covers the premium
    core_capital_neutral: bool = False  # M2-21: an upgrade costs at most what it displaces
    core_spends_surplus: bool = False  # M2-22: ...plus the wallet's positive cash, never debt
    flip_debt_covered: bool = False  # M2-23: flip debt <= what the flips raise at their p10
    # M2-23: the core may fill an empty slot outside capital neutrality: "" never, "core" a
    # hole in the core's own eleven (converts flip slots), "squad" a hole the whole squad has.
    core_fills_holes: str = ""
    cheap_fill: bool = False  # M2-25: fill a hole with the most points per euro
    # 2026-11-11: the price blend also reads real form (points per appearance) against EP
    form_blend: bool = False
    # M4-16: EP at the in-season quality known when each prediction was made
    # (`with_inseason_quality`), before the blend is fitted
    inseason_quality: bool = False
    # M4-9: a core player outside the core's `core_turn_keep` best scorers is sold on a
    # night his value fell (Marco after Marino, 2026-11-11; `core.turn_exits`)
    core_turn_exit: bool = False
    core_turn_keep: int = core.CORE_TURN_KEEP
    core_turn_min_hold_days: int = 0  # a core player won this recently is not sold on a fall
    # M4-10: the same fallers are swapped, never dumped: each goes only with a replacement
    # at least as good for points, bid in the same session (`core.swaps`)
    core_swaps: bool = False
    # ...and at a full squad, where his sale is the slot, only this many days or more before
    # the kickoff, so a lost auction can be retried (inf: make before break only)
    core_swap_sell_min_days: float = 0.0
    # ADR-0015: the flip book leaves this many slots free, so the core can buy before it sells
    flip_free_slots: int = 0
    # ADR-0015: a backbone player (`core.backbone`) the eleven no longer uses stays on the bench
    core_keep_backbone: bool = False
    # M4-13: the repayment sells the backbone (`core.backbone`) only when the rest cannot pay
    repay_protects_backbone: bool = False
    # M4-14: a core buy must survive the repayment before the kickoff, run as if every open
    # bid won: "self" drops a buy it would sell again, "core" one that makes it sell any core
    # player (`core.affordable`)
    core_buys_survive_repay: str = ""


@dataclass(frozen=True)
class Pending:
    listing: Listing
    bid: int
    book: str = ""  # "flip" | "core" (ADR-0008); "" for the planner


@dataclass(frozen=True)
class Event:
    at: datetime
    kind: str  # sell | bid | won | lost | declined
    player_id: str
    amount: int
    book: str = ""  # the bid's book, carried to its outcome (ADR-0008)


@dataclass(frozen=True)
class Matchday:
    day_number: int
    points: float
    cash_at_kickoff: int
    fielded: int
    expected: float = 0.0  # the eleven's EP when it was picked: expected minus points is the curse
    eleven: tuple[str, ...] = ()  # who was fielded
    squad: tuple[str, ...] = ()  # everyone held at the kickoff


@dataclass(frozen=True)
class SimState:
    cash: int
    held: frozenset[str]
    pending: tuple[Pending, ...] = ()
    events: tuple[Event, ...] = ()
    matchdays: tuple[Matchday, ...] = ()
    violations: tuple[str, ...] = field(default_factory=tuple)


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------


def value_at(world: World, player_id: str, day: date) -> int | None:
    path = world.paths.get(player_id, {})
    for back in range(VALUE_FALLBACK_DAYS + 1):
        value = path.get(day - timedelta(days=back))
        if value:
            return value
    return None


def prediction_at(world: World, player_id: str, at: datetime) -> Prediction | None:
    preds = world.predictions.get(player_id, ())
    i = bisect_right([p.at for p in preds], at)
    return preds[i - 1] if i else None


def rescale_predictions(
    predictions: Mapping[str, tuple[Prediction, ...]],
    positions: Mapping[str, str],
    quality: InSeasonQuality,
    scored_with: RateModel,
) -> dict[str, tuple[Prediction, ...]]:
    """Each prediction at the in-season quality known when it was made (M4-16).

    EP is linear in a player's quality multiplier, so a stored prediction moves from the
    quality it was made with to the in-season one as ``ep * new / old``.
    """
    out: dict[str, tuple[Prediction, ...]] = {}
    for pid, preds in predictions.items():
        position = positions.get(pid)
        old = scored_with.multiplier(pid, position)
        out[pid] = tuple(
            replace(p, ep=p.ep * quality.multiplier(p.at, pid, position) / old) if old else p
            for p in preds
        )
    return out


def with_inseason_quality(world: World) -> World:
    """The world whose predictions carry in-season quality (M4-16), once.

    Blends fitted on the old EP are dropped so the caller fits them again on the new one.
    ``scored_with`` must be the quality every loaded prediction was made with: true since
    2026-08-24, the last change to `coefficients.json`'s rate block.
    """
    if world.quality_applied:
        return world
    if world.quality is None or world.scored_with is None:
        raise ValueError("in-season quality asked for, but the world has no quality history")
    predictions = rescale_predictions(
        world.predictions, world.positions, world.quality, world.scored_with
    )
    return replace(world, predictions=predictions, blends=(), quality_applied=True)


def ep_at(world: World, player_id: str, at: datetime) -> float:
    pred = prediction_at(world, player_id, at)
    return pred.ep if pred else 0.0


def blend_at(world: World, at: datetime) -> PriceBlend | None:
    usable = [fit for since, fit in world.blends if since <= at]
    return usable[-1] if usable else None


def form_at(world: World, player_id: str, day: date) -> float | None:
    """This season's points per appearance from the matches known before ``day``;
    None below `FORM_MIN_APPS` appearances."""
    apps = world.appearances.get(player_id, ())
    known = bisect_left(apps, (day,))
    if known < FORM_MIN_APPS:
        return None
    return sum(points for _, points in apps[:known]) / known


def _expected_form(world: World, player_id: str, day: date, pred: Prediction) -> float | None:
    """Real form at the scorer's own chance of playing: points per appearance x P(appears).
    The scorer's per-player quality is fitted on past seasons; its availability is not."""
    form = form_at(world, player_id, day)
    if form is None or pred.p_appear is None:
        return None
    return form * pred.p_appear


def fit_blends(world: World, *, form: bool = False) -> tuple[tuple[datetime, PriceBlend], ...]:
    """One fit per finished round, on every round up to it, usable once it has finished.

    With ``form``, each row carries the player's form as known at that round's
    kickoff, and the blend learns how far it corrects the scorer."""
    rows: list[tuple[float, int, float | None, float]] = []
    out: list[tuple[datetime, PriceBlend]] = []
    for rnd in world.rounds:
        day = value_day(rnd.kickoff)
        for pid in world.predictions:
            pred = prediction_at(world, pid, rnd.kickoff)
            points = world.points.get((pid, rnd.day_number))
            value = value_at(world, pid, day)
            if pred and pred.day_number == rnd.day_number and points is not None and value:
                rows.append(
                    (
                        pred.ep,
                        value,
                        _expected_form(world, pid, day, pred) if form else None,
                        points,
                    )
                )
        fit = fit_form_blend(rows) if form else fit_blend([(e, v, p) for e, v, _, p in rows])
        if fit is not None:
            out.append((rnd.kickoff + ROUND_SPAN, fit))
    return tuple(out)


def _drift(world: World, table: drift.DriftTable, player_id: str, day: date) -> float:
    return _drift_estimate(world, table, player_id, day)[0]


def _drift_estimate(
    world: World, table: drift.DriftTable, player_id: str, day: date
) -> tuple[float, float]:
    """(mean, p10); (0, UNKNOWN_DRIFT_LOW) without three nights of history."""
    path = world.paths.get(player_id)
    played = world.matches.get(player_id, ())
    points = drift.last_points_at(played, day) if played else None
    features = (
        drift.features_at(path, day, drift.market_falling(world.moves, day), points)
        if path
        else None
    )
    if features is None:
        return 0.0, UNKNOWN_DRIFT_LOW
    estimate = table.predict(features)
    low = estimate.low if estimate.low == estimate.low else UNKNOWN_DRIFT_LOW  # NaN guard
    return estimate.mean, low


def _rival_premiums(world: World, market_value: int, at: datetime) -> list[float]:
    band = drift.band(market_value)
    return [
        p
        for t, v, p in world.rival_buys
        if at - CEILING_LOOKBACK <= t < at and drift.band(v) == band
    ]


def _ceiling(world: World, market_value: int, at: datetime) -> float | None:
    return bids.ceiling(_rival_premiums(world, market_value, at))


def _forecast_at_expiry(
    world: World, player_id: str, day: date, expires_at: datetime
) -> int | None:
    today = value_at(world, player_id, day)
    yesterday = value_at(world, player_id, day - timedelta(days=1))
    if not today:
        return None
    if value_day(expires_at) <= day or not yesterday:
        return today
    move = max(-FORECAST_CAP, min(FORECAST_CAP, today / yesterday - 1))
    return round(today * (1 + FORECAST_MOMENTUM * move))


def matchdays_left(world: World, at: datetime) -> int:
    return sum(1 for r in world.rounds if at < r.kickoff < world.reset_at)


# ---------------------------------------------------------------------------
# The replay
# ---------------------------------------------------------------------------


def session_times(start: datetime, end: datetime) -> list[datetime]:
    out = []
    day = start.date()
    while day <= end.date():
        for t in SESSION_TIMES_UTC:
            at = datetime.combine(day, t, tzinfo=timezone.utc)
            if start <= at <= end:
                out.append(at)
        day += timedelta(days=1)
    return out


def run(world: World, state: SimState, start: datetime, end: datetime, policy: Policy) -> SimState:
    last = start
    for at in session_times(start, end):
        state = advance(world, state, last, at)
        state = session(world, state, at, policy)
        last = at
    return advance(world, state, last, end)


def advance(world: World, state: SimState, after: datetime, until: datetime) -> SimState:
    """Settle the auctions and play the kickoffs in (after, until], in time order."""
    events: list[tuple[datetime, int, object]] = [
        (p.listing.expires_at, 0, p) for p in state.pending if after < p.listing.expires_at <= until
    ]
    events += [(r.kickoff, 1, r) for r in world.rounds if after < r.kickoff <= until]
    for _, _, item in sorted(events, key=lambda e: (e[0], e[1])):
        if isinstance(item, Pending):
            state = settle(world, state, item)
        elif isinstance(item, Round):
            state = kickoff(world, state, item)
    return state


def settle(world: World, state: SimState, pending: Pending) -> SimState:
    listing = pending.listing
    remaining = tuple(p for p in state.pending if p is not pending)
    actual = value_at(world, listing.player_id, value_day(listing.expires_at))
    rival = world.rivals.get((listing.player_id, listing.listed_at), auction.NO_RIVAL)
    if actual is None or pending.bid < actual:
        kind = "declined"
        won = False
    else:
        won = auction.wins(pending.bid / actual - 1, rival) is True
        kind = "won" if won else "lost"
    event = Event(listing.expires_at, kind, listing.player_id, pending.bid, pending.book)
    if not won:
        return replace(state, pending=remaining, events=(*state.events, event))
    return replace(
        state,
        cash=state.cash - pending.bid,
        held=state.held | {listing.player_id},
        pending=remaining,
        events=(*state.events, event),
    )


def score_squad(
    world: World, held: Iterable[str], rnd: Round
) -> tuple[float, float, tuple[Player, ...]]:
    """(points, expected points, the eleven): the best eleven by expected points at the
    kickoff, scored with its players' real points and -100 a slot it cannot field."""
    day = value_day(rnd.kickoff)
    squad = [
        _player(world, pid, rnd.kickoff, value_at(world, pid, day) or 0, 0.0)
        for pid in sorted(held)
    ]
    expected, eleven = best_eleven(p for p in squad if p is not None)
    points = sum(world.points.get((p.player_id, rnd.day_number), 0.0) for p in eleven)
    return points + EMPTY_SLOT_POINTS * (ELEVEN - len(eleven)), expected, eleven


def kickoff(world: World, state: SimState, rnd: Round) -> SimState:
    points, expected, eleven = score_squad(world, state.held, rnd)
    violations = state.violations
    if state.cash < 0:
        points = 0.0
        violations = (*violations, f"MD{rnd.day_number}: negative wallet {state.cash:,} at kickoff")
    record = Matchday(
        rnd.day_number,
        points,
        state.cash,
        len(eleven),
        expected,
        eleven=tuple(p.player_id for p in eleven),
        squad=tuple(sorted(state.held)),
    )
    return replace(state, matchdays=(*state.matchdays, record), violations=violations)


def _player(
    world: World,
    player_id: str,
    at: datetime,
    value: int,
    drift_mean: float,
    drift_low: float = 0.0,
) -> Player | None:
    position = world.positions.get(player_id)
    if position is None:
        return None
    ep = ep_at(world, player_id, at)
    blend = blend_at(world, at)
    if blend is not None:
        pred = prediction_at(world, player_id, at) if blend.form_weight else None
        form = _expected_form(world, player_id, value_day(at), pred) if pred else None
        ep = blend.apply(ep, value, form)
    return Player(player_id, position, value, ep, drift_mean, drift_low)


def session(world: World, state: SimState, at: datetime, policy: Policy) -> SimState:
    if policy.flipbook:
        return _flipbook_session(world, state, at, policy)
    day = value_day(at)
    held = _held_players(world, state, at, day, commit=policy.commit_hold)
    offers = _offers(world, state, at, day, value_bid=policy.value_bid)
    kickoff_at = next_kickoff(world, at)
    book = Book(
        held=tuple(held),
        cash=state.cash,
        committed=sum(p.bid for p in state.pending),
        open_bids=len(state.pending),
        last_before_kickoff=(
            not policy.planned_debt or kickoff_at is None or kickoff_at <= at + SESSION_GAP
        ),
        open_bid_cover=_open_bid_cover(world, state, day, kickoff_at),
    )
    mu = points_per_euro(
        max(1, matchdays_left(world, at)), world.eur_per_point, scale=policy.mu_scale
    )
    result = planner.plan(book, list(offers), mu, policy.limits)
    listing_of = {o.player.player_id: listing for o, listing in offers.items()}
    return _apply(state, at, result.sells, result.bids, listing_of)


def _sellable(listing: Listing, kickoff_at: datetime | None) -> bool:
    """Settles at least one session gap before the kickoff, so a session can sell it."""
    return kickoff_at is not None and listing.expires_at <= kickoff_at - SESSION_GAP


def _open_bid_cover(
    world: World, state: SimState, day: date, kickoff_at: datetime | None, book: str | None = None
) -> int:
    """The p10 resale of the open bids that settle in time (M2-13); one book's with ``book``."""
    cover = 0
    for pending in state.pending:
        if not _sellable(pending.listing, kickoff_at):
            continue
        if book is not None and (pending.book or "flip") != book:
            continue
        pid = pending.listing.player_id
        value = value_at(world, pid, day) or 0
        _, low = _drift_estimate(world, world.buy_table, pid, day)
        cover += round(value * (1 + min(0.0, low)))
    return cover


@dataclass(frozen=True)
class Decision:
    """What one two-book session does: the replay applies it, the live session executes it."""

    sells: tuple[Player, ...]
    bids: tuple[Offer, ...]
    books: Mapping[str, str]  # player id -> "core" | "flip", for every bid
    listings: Mapping[str, Listing]  # player id -> the listing each bid is for
    repaying: bool  # the last session before a kickoff: no bids, the wallet back to zero
    core_turns: tuple[str, ...] = ()  # core players sold on a falling night (M4-9)
    # faller -> his replacement's listing (M4-10); a faller in `sells` went to make the slot
    core_swaps: Mapping[str, str] = field(default_factory=dict)


def _flipbook_session(world: World, state: SimState, at: datetime, policy: Policy) -> SimState:
    d = decide(world, state, at, policy)
    return _apply(state, at, d.sells, d.bids, d.listings, d.books)


def decide(world: World, state: SimState, at: datetime, policy: Policy) -> Decision:
    """One session of the two books (ADR-0008, M2-17). The core is what we did not
    win as a flip: its best eleven stays, the rest is sold, and with
    `Policy.core_upgrades` it bids first for one points upgrade. The flip book
    exits at the turn, buys into what is left, and repays before the kickoff.

    Pure over (world, state): the replay and the live session call the same code."""
    day = value_day(at)
    held = _held_players(world, state, at, day)
    book_of: dict[str, str] = {}
    for e in state.events:  # the latest win decides: a fact from our own history
        if e.kind == "won":
            book_of[e.player_id] = e.book
    flips = [p for p in held if book_of.get(p.player_id, "core") != "core"]
    rest = [p for p in held if book_of.get(p.player_id, "core") == "core"]
    eleven = {p.player_id for p in best_eleven(rest)[1]}
    core_players = [p for p in rest if p.player_id in eleven]
    benched: list[Player] = []  # backbone players the eleven does not use, kept (ADR-0015)
    if policy.core_keep_backbone:
        form = {p.player_id: form_at(world, p.player_id, day) for p in rest}
        spine = core.backbone(rest, form, policy.core_turn_keep)
        benched = [p for p in rest if p.player_id in spine and p.player_id not in eleven]
    moves = {p.player_id: _last_move(world, p.player_id, day) for p in flips}
    sells = [
        *(p for p in rest if p.player_id not in eleven and p not in benched),
        *flipbook.exits(flips, moves),
    ]
    kickoff_at = next_kickoff(world, at)
    repaying = kickoff_at is None or kickoff_at <= at + SESSION_GAP
    fallers: tuple[Player, ...] = ()
    if (policy.core_turn_exit or policy.core_swaps) and not repaying:
        gone = {p.player_id for p in sells}
        fallers = core.turn_exits(
            core_players,
            [p for p in held if p.player_id not in gone],
            last_moves={p.player_id: _last_move(world, p.player_id, day) for p in core_players},
            form={p.player_id: form_at(world, p.player_id, day) for p in core_players},
            keep=policy.core_turn_keep,
            fresh={
                e.player_id
                for e in state.events
                if e.kind == "won" and at - e.at < timedelta(days=policy.core_turn_min_hold_days)
            },
        )
    turned = fallers if policy.core_turn_exit else ()
    if turned:
        core_players = [p for p in core_players if p not in turned]  # a hole the core refills
        sells += turned
    cash = state.cash + sum(p.market_value for p in sells) - sum(x.bid for x in state.pending)
    offers: dict[Offer, Listing] = {}
    new_bids: tuple[Offer, ...] = ()
    books: dict[str, str] = {}
    swapped: dict[str, str] = {}
    if repaying:
        sold = {p.player_id for p in sells}
        keep = [p for p in flips if p.player_id not in sold]
        protected: frozenset[str] = frozenset()
        if policy.repay_protects_backbone:
            form_now = {p.player_id: form_at(world, p.player_id, day) for p in rest}
            protected = core.backbone(rest, form_now, policy.core_turn_keep)
        repaid = flipbook.repay(
            keep, core_players, cash=cash, last_moves=moves, protected=protected
        )
        if benched and cash + sum(p.market_value for p in repaid) < 0:  # the backbone goes last
            repaid = flipbook.repay(
                keep, [*core_players, *benched], cash=cash, last_moves=moves, protected=protected
            )
        sells += repaid
    else:
        offers = _offers(world, state, at, day, value_bid=policy.value_bid)
        sold = {p.player_id for p in sells}
        squad_value = sum(p.market_value for p in held if p.player_id not in sold)
        allowance = solvency.DEBT_CAP_OF_SQUAD_VALUE * squad_value if policy.planned_debt else 0
        slots = MAX_SQUAD - (len(held) - len(sells)) - len(state.pending)
        taken = Counter(
            world.clubs[pid]
            for pid in [
                *(p.player_id for p in held if p.player_id not in sold),
                *(x.listing.player_id for x in state.pending),
            ]
            if pid in world.clubs
        )
        candidates = list(offers)
        if policy.core_swaps and fallers:
            pairs: list[tuple[Player, Offer]] = []
            surplus = max(0, cash) if policy.core_spends_surplus else 0

            def swap_pick(pool: list[Offer]) -> Sequence[Offer]:
                pairs[:] = core.swaps(
                    core_players, fallers, pool, cash=cash, allowance=allowance, surplus=surplus
                )
                return [o for _, o in pairs]

            _club_legal(world, taken, candidates, swap_pick)
            to_kickoff = (kickoff_at - at).total_seconds() / 86400 if kickoff_at else 0.0
            for faller, o in pairs:
                if slots > 0:  # make before break: he goes once his replacement arrives
                    slots -= 1
                elif to_kickoff < policy.core_swap_sell_min_days:
                    continue  # no time to retry a lost auction before the lock
                else:  # a full squad: his sale is the slot
                    sells.append(faller)
                    cash += faller.market_value
                    if policy.planned_debt:  # Kickbase's cap moves with the squad's value
                        allowance -= solvency.DEBT_CAP_OF_SQUAD_VALUE * faller.market_value
                    taken -= Counter(_club(world, faller.player_id))
                new_bids, cash = (*new_bids, o), cash - o.bid
                books[o.player.player_id] = "core"
                swapped[faller.player_id] = o.player.player_id
                taken += Counter(_club(world, o.player.player_id))
                candidates = [c for c in candidates if c is not o]
            gone_now = {p.player_id for p in sells}
            core_players = [  # the replacements count as held: no hole to fill twice
                *(p for p in core_players if p.player_id not in gone_now),
                *(o.player for f, o in pairs if f.player_id in swapped),
            ]
        if policy.core_upgrades and slots > 0:
            mu = points_per_euro(
                max(1, matchdays_left(world, at)), world.eur_per_point, scale=policy.mu_scale
            )
            rules: dict[str, Any] = {
                "holds_value": policy.core_holds_value,
                "capital_neutral": policy.core_capital_neutral,
                "surplus": max(0, cash) if policy.core_spends_surplus else 0,
                "fill_holes": bool(policy.core_fills_holes),
                "cheap_fill": policy.cheap_fill,
                "urgent": kickoff_at is not None and kickoff_at - at <= URGENT,
            }
            squad_wide = policy.core_fills_holes == "squad"
            others = [p for p in flips if p.player_id not in sold] if squad_wide else []
            if policy.core_fills_holes:
                pending_core, pending_flips = _pending_players(world, state, at, day)

                def pick(pool: list[Offer]) -> Sequence[Offer]:
                    return core.bids(
                        core_players,
                        pool,
                        mu,
                        cash=cash,
                        allowance=allowance,
                        others=[*others, *pending_flips] if squad_wide else others,
                        pending=pending_core,
                        **rules,
                    )[:slots]

            else:

                def pick(pool: list[Offer]) -> Sequence[Offer]:
                    up = core.upgrade(
                        core_players,
                        pool,
                        mu,
                        cash=cash,
                        allowance=allowance,
                        others=others,
                        **rules,
                    )
                    return (up,) if up is not None else ()

            picks = _club_legal(world, taken, candidates, pick)
            if policy.core_buys_survive_repay:
                open_core, open_flips = _pending_players(world, state, at, day)
                picks = core.affordable(
                    picks,
                    [*(p for p in flips if p.player_id not in sold), *open_flips],
                    [*core_players, *open_core],
                    cash=cash,
                    last_moves=moves,
                    mode=policy.core_buys_survive_repay,
                )
            taken += Counter(
                world.clubs[o.player.player_id] for o in picks if o.player.player_id in world.clubs
            )
            for up in picks:
                new_bids, cash, slots = (*new_bids, up), cash - up.bid, slots - 1
                books[up.player.player_id] = "core"
                candidates = [o for o in candidates if o is not up]
        cover = None
        if policy.flip_debt_covered:
            cover = sum(
                p.market_value * (1 + min(0.0, p.drift_low))
                for p in flips
                if p.player_id not in sold
            )
            cover += _open_bid_cover(world, state, day, kickoff_at, book="flip")
        flips_bought = _club_legal(
            world,
            taken,
            candidates,
            lambda pool: flipbook.entries(
                pool,
                cash,
                max(0, slots - policy.flip_free_slots),
                allowance,
                by_euros=policy.flip_by_euros,
                cover=cover,
            ),
        )
        books |= {o.player.player_id: "flip" for o in flips_bought}
        new_bids += flips_bought
    chosen = {o.player.player_id for o in new_bids}
    listing_of = {
        o.player.player_id: lst for o, lst in offers.items() if o.player.player_id in chosen
    }
    return Decision(
        sells=tuple(sells),
        bids=tuple(new_bids),
        books=books,
        listings=listing_of,
        repaying=repaying,
        core_turns=tuple(p.player_id for p in turned),
        core_swaps=swapped,
    )


def _club(world: World, player_id: str) -> list[str]:
    return [world.clubs[player_id]] if player_id in world.clubs else []


def _club_legal(
    world: World,
    taken: Counter[str],
    candidates: Sequence[Offer],
    pick: Callable[[list[Offer]], Sequence[Offer]],
) -> tuple[Offer, ...]:
    """The picker's choice within the league's 3-a-club rule (`MAX_PLAYERS_PER_CLUB`).

    A listing from a club we already hold the limit of is never offered; a pick that
    would be a club's next player past the limit is struck and the picker runs again,
    so its slot and its cash go to the next candidate rather than to a refused bid."""

    def club(o: Offer) -> str | None:
        return world.clubs.get(o.player.player_id)

    pool = [o for o in candidates if (c := club(o)) is None or taken[c] < MAX_PLAYERS_PER_CLUB]
    while True:
        picks = tuple(pick(pool))
        count = Counter(taken)
        for o in picks:
            if (c := club(o)) is None:
                continue
            count[c] += 1
            if count[c] > MAX_PLAYERS_PER_CLUB:
                pool = [x for x in pool if x is not o]
                break
        else:
            return picks


def _pending_players(
    world: World, state: SimState, at: datetime, day: date
) -> tuple[list[Player], list[Player]]:
    """Our open bids' players, counted as won: (core bids, flip bids)."""
    core_side: list[Player] = []
    flip_side: list[Player] = []
    for pending in state.pending:
        pid = pending.listing.player_id
        player = _player(world, pid, at, value_at(world, pid, day) or pending.bid, 0.0)
        if player is not None:
            (core_side if pending.book == "core" else flip_side).append(player)
    return core_side, flip_side


def _last_move(world: World, player_id: str, day: date) -> float | None:
    path = world.paths.get(player_id, {})
    today, yesterday = path.get(day), path.get(day - timedelta(days=1))
    return today / yesterday - 1 if today and yesterday else None


def _held_players(
    world: World, state: SimState, at: datetime, day: date, *, commit: bool = False
) -> list[Player]:
    won_at = {e.player_id: e.at for e in state.events if e.kind == "won"} if commit else {}
    out = []
    for pid in sorted(state.held):
        value = value_at(world, pid, day)
        mean_drift, low = _drift_estimate(world, world.hold_table, pid, day)
        player = _player(world, pid, at, value or 0, mean_drift, low)
        if player is None or not value:
            continue
        bought = won_at.get(pid)
        if bought is not None and at - bought < COMMIT_SPAN and mean_drift >= 0:
            player = replace(player, committed=True)
        out.append(player)
    return out


def next_kickoff(world: World, at: datetime) -> datetime | None:
    later = [r.kickoff for r in world.rounds if r.kickoff > at]
    return min(later) if later else None


def _offers(
    world: World, state: SimState, at: datetime, day: date, *, value_bid: bool = False
) -> dict[Offer, Listing]:
    pending = {p.listing.player_id for p in state.pending}
    kickoff_at = next_kickoff(world, at)
    out: dict[Offer, Listing] = {}
    for listing in world.listings:
        pid = listing.player_id
        if not listing.listed_at <= at + SESSION_FETCH or not at < listing.expires_at:
            continue
        if pid in state.held or pid in pending:
            continue
        base = _forecast_at_expiry(world, pid, day, listing.expires_at)
        if not base:
            continue
        expected = _drift(world, world.buy_table, pid, day)
        premium = (
            bids.value_premium(_rival_premiums(world, base, at), expected)
            if value_bid
            else _ceiling(world, base, at)
        )
        player = _player(world, pid, at, base, expected)
        if premium is None or player is None:
            continue
        arrives = kickoff_at is None or listing.expires_at < kickoff_at
        out[
            Offer(
                player,
                premium,
                arrives_before_kickoff=arrives,
                sellable_before_kickoff=_sellable(listing, kickoff_at),
            )
        ] = listing
    return out


def _apply(
    state: SimState,
    at: datetime,
    sells: Sequence[Player],
    new_bids: Sequence[Offer],
    listing_of: Mapping[str, Listing],
    books: Mapping[str, str] | None = None,
) -> SimState:
    book = books or {}
    events = list(state.events)
    events += [Event(at, "sell", p.player_id, p.market_value) for p in sells]
    events += [
        Event(at, "bid", o.player.player_id, o.bid, book.get(o.player.player_id, ""))
        for o in new_bids
    ]
    return replace(
        state,
        cash=state.cash + sum(p.market_value for p in sells),
        held=state.held - {p.player_id for p in sells},
        pending=(
            *state.pending,
            *(
                Pending(listing_of[o.player.player_id], o.bid, book.get(o.player.player_id, ""))
                for o in new_bids
            ),
        ),
        events=tuple(events),
    )


def net_worth(world: World, state: SimState, at: datetime) -> int:
    day = value_day(at)
    return state.cash + sum(value_at(world, pid, day) or 0 for pid in state.held)


def rival_buys(transfers: Iterable[Transfer], paths: ValuePaths, self_ids: frozenset[str]) -> tuple:
    """(at, value, premium) for every rival buy, priced like `transfer_premiums`."""
    out = []
    for t in transfers:
        if t.kind != 1 or t.price <= 0 or t.manager_id in self_ids:
            continue
        value = paths.get(t.player_id, {}).get(value_day(t.at))
        if value:
            out.append((t.at, value, t.price / value - 1))
    return tuple(out)
