"""The core book: the eleven, judged on points (ADR-0008).

The core is every player we hold that we did not buy as a flip. Its desired
state is the best legal eleven; the session sells any core player the eleven
no longer uses. This module picks the one upgrade a session may bid on.

An upgrade is a listing that raises the eleven's expected points by at least
`CORE_MIN_GAIN` and pays for itself under the planner's own exchange rate
(ADR-0003, §4.3): the points it adds, plus μ times its expected drift, minus μ
times its premium and the drift of the starter it pushes out. One a session,
and only one that can play the next kickoff, so the gain it is bought for is
real. The displaced starter is sold by the next session, so the core never
sells before its replacement has arrived (C1).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from rehoboam.config import POSITION_MINIMUMS
from rehoboam.desk import flipbook
from rehoboam.desk.eleven import ELEVEN, best_eleven
from rehoboam.desk.model import Offer, Player

# Expected points a matchday an upgrade must add. A premium buys one move; a
# smaller gain is within the scorer's error and invites the churn of M2-13.
CORE_MIN_GAIN = 10.0
HOLE_RANK = 1e9  # a cheap fill outranks every upgrade
# The core's best scorers a falling night never sells (M4-9): the legacy core book's size,
# measured on the leaders, whose 28-day holds number 4-7 (2026-11-01).
CORE_TURN_KEEP = 6


def upgrade(
    squad: Sequence[Player],
    offers: Sequence[Offer],
    mu: float,
    *,
    cash: int,
    allowance: float,
    holds_value: bool = False,
    capital_neutral: bool = False,
    surplus: int = 0,
    fill_holes: bool = False,
    others: Sequence[Player] = (),
    cheap_fill: bool = False,
    fills_only: bool = False,
    urgent: bool = False,
) -> Offer | None:
    """The bid that raises U the most through the eleven, or None.

    ``cash`` is the wallet net of open bids and this session's sales; a bid may
    take it to ``-allowance`` if it can be sold before the kickoff, else to zero.
    ``holds_value`` buys only an upgrade whose expected drift covers its premium:
    points that do not cost money, the leaders' quality buys (M2-16, M2-20).
    ``capital_neutral`` buys only an upgrade whose bid is at most what the
    starters it displaces sell for: the flip book's capital is not drawn on, and
    the core improves by buying points cheaper than it sells them (M2-21). Filling
    an empty slot is exempt: there is nobody to displace, and the slot costs
    -100 points every matchday it stays empty (M2-23). ``fill_holes`` turns the
    exemption on; ``others`` are the rest of the squad (the flips), so only a hole
    in the eleven the whole squad can field counts. Without them a hole the flips
    cover still counts, and the core converts flip slots into core starters.
    ``cheap_fill`` fills a hole with the most expected points per euro of bid,
    not the most utility: a star bought to fill a slot ties up capital the flip
    book trades with (M2-25).
    ``surplus`` is positive cash the core may add on top: the week's flip profit,
    back in the wallet after the repayment before a kickoff. Never debt (M2-22).
    ``urgent`` (the kickoff is close, ADR-0015): a listing that does not hold value
    may still fill a hole, which would otherwise cost -100; never an upgrade.
    """
    base_ep, base = best_eleven(squad)
    starters = {p.player_id for p in base}
    fielded = len(best_eleven([*squad, *others])[1])
    best: tuple[float, Offer] | None = None
    for o in offers:
        loses_value = holds_value and o.player.drift < o.premium
        if not o.arrives_before_kickoff or (loses_value and not urgent):
            continue
        if cash - o.bid < (-allowance if o.sellable_before_kickoff else 0):
            continue
        ep, eleven = best_eleven([*squad, o.player])
        if ep - base_ep < CORE_MIN_GAIN:
            continue
        kept = {p.player_id for p in eleven}
        leaving = [p for p in squad if p.player_id in starters - kept]
        fills_a_hole = (  # an empty slot is -100 every matchday it stays
            fill_holes and len(best_eleven([*squad, *others, o.player])[1]) > fielded
        )
        if (fills_only or loses_value) and not fills_a_hole:
            continue
        if (
            capital_neutral
            and not fills_a_hole
            and o.bid > sum(p.market_value for p in leaving) + max(0, surplus)
        ):
            continue
        displaced = sum(p.market_value * p.drift for p in leaving)
        value = (
            ep - base_ep + mu * (o.player.market_value * o.player.drift - o.premium_eur - displaced)
        )
        if value <= 0:
            continue
        if cheap_fill and fills_a_hole:  # fills outrank upgrades, cheapest per point first
            value = HOLE_RANK + (ep - base_ep) / max(1, o.bid)
        if best is None or value > best[0]:
            best = (value, o)
    return best[1] if best else None


def bids(
    squad: Sequence[Player],
    offers: Sequence[Offer],
    mu: float,
    *,
    cash: int,
    allowance: float,
    others: Sequence[Player] = (),
    pending: Sequence[Player] = (),
    **rules: Any,
) -> tuple[Offer, ...]:
    """The core's bids this session (ADR-0011, M2-26).

    Every slot the squad cannot field is filled now, not one a session: from an
    empty squad (the reset's day 0) the eleven has to stand before the first
    kickoff. Open core bids (``pending``) count as filled, so a slot is not
    bought twice; ``others`` (the flips) count for fielding. Only in a session
    with no hole to fill, one upgrade, as before.
    """
    chosen: list[Offer] = []
    pool = list(offers)
    while True:
        team = [*squad, *pending, *(o.player for o in chosen)]
        if len(best_eleven([*team, *others])[1]) >= ELEVEN:
            break
        fill = upgrade(
            team,
            pool,
            mu,
            cash=cash,
            allowance=allowance,
            others=others,
            fills_only=True,
            **{**rules, "fill_holes": True},
        )
        if fill is None:
            break
        chosen.append(fill)
        pool.remove(fill)
        cash -= fill.bid
    if chosen or not offers:
        return tuple(chosen)
    one = upgrade(squad, pool, mu, cash=cash, allowance=allowance, others=others, **rules)
    return (one,) if one is not None else ()


def backbone(
    players: Sequence[Player], form: Mapping[str, float | None], keep: int = CORE_TURN_KEEP
) -> frozenset[str]:
    """The ``keep`` best scorers by points per appearance (``form``; expected points for a
    player with too few appearances): held through a fall and on the bench (ADR-0015)."""

    def scored(p: Player) -> float:
        f = form.get(p.player_id)
        return f if f is not None else p.ep_next

    ranked = sorted(players, key=lambda p: (-scored(p), p.player_id))
    return frozenset(p.player_id for p in ranked[:keep])


def turn_exits(
    core: Sequence[Player],
    squad: Sequence[Player],
    *,
    last_moves: Mapping[str, float | None],
    form: Mapping[str, float | None],
    keep: int = CORE_TURN_KEEP,
    fresh: Collection[str] = frozenset(),
) -> tuple[Player, ...]:
    """The core players a falling night sells (M4-9; Marco after Marino, 2026-11-11:
    "there are always players on the market to fill a spot").

    A core player outside the core's ``keep`` best scorers, ranked on points per
    appearance (``form``; expected points when he has too few appearances), is sold
    the first session that sees a night his value fell. The best scorers stay through
    any fall, an injured one included, and no sale takes ``squad`` (everyone still
    held) below a position's minimum, so the only keeper stays. A flat night or an
    unknown move holds: the core is held for points, a flip for the rise. A ``fresh``
    player (bought inside the drift horizon) is held too: his first fall is mostly the
    premium settling, and selling it re-buys the slot at another premium (M4-9).
    """

    def scored(p: Player) -> float:
        f = form.get(p.player_id)
        return f if f is not None else p.ep_next

    ranked = sorted(core, key=lambda p: (-scored(p), p.player_id))
    kept = backbone(core, form, keep)
    count = Counter(p.position for p in squad)
    out = []
    for p in reversed(ranked):  # the weakest scorer first
        move = last_moves.get(p.player_id)
        if p.player_id in kept or p.player_id in fresh or move is None or move >= 0:
            continue
        if count[p.position] <= POSITION_MINIMUMS.get(p.position, 0):
            continue
        count[p.position] -= 1
        out.append(p)
    return tuple(out)


def swaps(
    squad: Sequence[Player],
    fallers: Sequence[Player],
    offers: Sequence[Offer],
    *,
    cash: int,
    allowance: float,
    surplus: int = 0,
) -> tuple[tuple[Player, Offer], ...]:
    """Each falling weak starter (``fallers``, `turn_exits`' answer) paired with the
    listing that replaces him (M4-10): make before break, the core's C1.

    M4-9 sold such a starter and refilled the hole afterwards; the sold players kept
    falling (-17% to -23% over a week) but the refills cost 55-147 points a matchday.
    A swap sells nobody without a replacement: the listing must arrive before the
    kickoff, leave the core's eleven with at least the expected points it has now,
    not be expected to fall itself, and cost at most what the faller sells for plus
    ``surplus`` (capital neutral, as `upgrade`). Among those, the most points, then
    the best expected drift net of the premium. Each listing replaces one faller;
    ``cash`` is the wallet net of open bids, with each faller's sale counted.
    """
    team = list(squad)
    pool = list(offers)
    pairs: list[tuple[Player, Offer]] = []
    for faller in fallers:
        base_ep, _ = best_eleven(team)
        without = [p for p in team if p.player_id != faller.player_id]
        best: tuple[tuple[float, float], Offer] | None = None
        for o in pool:
            if not o.arrives_before_kickoff or o.player.drift < 0:
                continue
            if o.bid > faller.market_value + max(0, surplus):
                continue
            if cash + faller.market_value - o.bid < (
                -allowance if o.sellable_before_kickoff else 0
            ):
                continue
            ep, _ = best_eleven([*without, o.player])
            if ep < base_ep:
                continue
            key = (ep - base_ep, o.player.drift - o.premium)
            if best is None or key > best[0]:
                best = (key, o)
        if best is None:
            continue
        chosen = best[1]
        pairs.append((faller, chosen))
        team = [*without, chosen.player]
        pool.remove(chosen)
        cash += faller.market_value - chosen.bid
    return tuple(pairs)


def affordable(
    picks: Sequence[Offer],
    flips: Sequence[Player],
    squad: Sequence[Player],
    *,
    cash: int,
    last_moves: Mapping[str, float | None],
    mode: str = "self",
) -> tuple[Offer, ...]:
    """The core's picks that the repayment before the kickoff would not undo (M4-14).

    ``squad`` is the core as it will stand if every open bid wins, ``flips`` the flips the
    same way, ``cash`` the wallet after those bids; each pick's bid comes off it. The
    repayment is `flipbook.repay` itself, so the check and the sale cannot disagree.
    ``self`` drops a pick the repayment would sell again (Grüll, 2026-12-08: 21.3m on
    Tuesday, sold at 19.6m on Friday); ``core`` drops picks, latest first, while the
    repayment would sell any core player for their debt (Tietz, 2026-11-27).
    ``upgrades`` is ``self`` for upgrades only: a pick that fills a hole the whole squad has
    (the flips count) is kept, because the hole costs -100 either way and the check assumes
    every open bid wins. A hole only the core has is no such excuse (Grüll, 2026-12-08).
    """
    fills: set[str] = set()
    team = [*flips, *squad]
    for o in picks:
        if len(best_eleven([*team, o.player])[1]) > len(best_eleven(team)[1]):
            fills.add(o.player.player_id)
        team.append(o.player)
    kept = list(picks)
    while kept:
        team = [*squad, *(o.player for o in kept)]
        owed = cash - sum(o.bid for o in kept)
        sold = {p.player_id for p in flipbook.repay(flips, team, cash=owed, last_moves=last_moves)}
        if mode in ("self", "upgrades"):
            spared = fills if mode == "upgrades" else set()
            undone = [o for o in kept if o.player.player_id in sold - spared]
        else:
            undone = kept[-1:] if sold & {p.player_id for p in team} else []
        if not undone:
            break
        kept = [o for o in kept if o not in undone]
    return tuple(kept)
