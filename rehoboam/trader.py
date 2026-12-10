"""Trader — EP-first orchestration layer for the auto trading pipeline.

This module exposes the methods the `auto` command (and Azure function) need:

- `get_ep_recommendations(league)` — run the full EP scoring pipeline and
  return structured buy/sell/trade-pair recommendations.
- `get_ep_recommendations_with_trends(league)` — wraps the above and wires
  market-value trend data into EP bid calculations (fixes the "permanent 40%
  overbid penalty" when trend_change_pct is None).
- `get_days_until_match(league)` — matchday phase detection.
- `find_profit_opportunities(league)` — short-hold profit flips.
- `optimize_squad_for_gameday(league)` — squad size / negative budget safety.

Everything else from the old trader.py (legacy analyze/trade/display logic)
has been removed.
"""

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import cast

from rich.console import Console

from .api import KickbaseAPI
from .bidding_strategy import (
    BID_FULL_COMMIT_GAIN,
    TIER_MUST_HAVE,
    TIER_SOLID_UPGRADE,
    TIER_STRONG_UPGRADE,
    SmartBidding,
)
from .config import INSTANT_SELL_PCT, Settings
from .formation import can_fill_starting_eleven
from .kickbase_client import League
from .kickoff import (
    MATCHDAY_ROUND_SPAN_DAYS,
    NextKickoff,
    fixtures_from_myeleven,
    matchday_in_progress_from_matchdays,
    next_fixture_from_matchdays,
    rounds_from_matchdays,
)
from .matchup_analyzer import MatchupAnalyzer
from .services.budget import BuyingPower, buying_power
from .services.emergency_window import emergency_fill_due
from .services.entry_direction import EntryDirectionRule
from .services.season import season_label
from .services.trend_service import TrendService
from .value_history import ValueHistoryCache

logger = logging.getLogger(__name__)


#: (store, settings) -> (loaded_at, win curve, profit curve). See Trader._load_curves.
def _berlin_date(now: float):
    """The Berlin calendar day of an epoch timestamp (the update's own day)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.fromtimestamp(now, tz=ZoneInfo("Europe/Berlin")).date()


_CURVE_CACHE: dict = {}
_CURVE_CACHE_TTL_S = 3600.0

console = Console()


#: "The caller did not say" for `days_until_match` -- distinct from None,
#: which is a real answer (the schedule is unknown) and fails toward the
#: emergency. A missing argument asks the schedule instead.
_UNSET: object = object()


def _grade_of(score) -> str | None:
    """The score's data-quality grade, or None when it carries none."""
    quality = getattr(score, "data_quality", None)
    return getattr(quality, "grade", None) if quality is not None else None


def _direction_rule(settings) -> EntryDirectionRule | None:
    """The configured direction rule; anything that is not one (a test double) is off."""
    factory = getattr(settings, "entry_direction_rule", None)
    rule = factory() if callable(factory) else None
    return rule if isinstance(rule, EntryDirectionRule) else None


def _last_move(trend, *, emergency: bool) -> float | None:
    """The last nightly move the direction rule reads, or None when it must not.

    None without history (`TrendAnalysis()` reports 0.0, which would read as
    "did not rise") and in an emergency, where fielding eleven outranks resale.
    """
    if emergency or not getattr(trend, "has_data", False):
        return None
    return getattr(trend, "trend_1d_pct", None)


def _pair_alternatives(pairs: list) -> dict[str, float]:
    """For each swap's buy, the best other swap buying the same position."""
    by_position: dict[str, list[tuple[str, float]]] = {}
    for pair in pairs:
        buy = getattr(pair, "buy_player", None)
        if buy is None:
            continue
        pos = str(getattr(buy, "position", "") or "")
        by_position.setdefault(pos, []).append((buy.id, float(getattr(pair, "ep_gain", 0.0))))
    out: dict[str, float] = {}
    for entries in by_position.values():
        for pid, _gain in entries:
            others = [g for other, g in entries if other != pid]
            out[pid] = max(others) if others else 0.0
    return out


def _determine_emergency(squad: list) -> tuple[bool, str]:
    """Is the squad in a lineup emergency? Position-aware, not headcount-based.

    Emergency means "cannot field a legal starting 11 from the available
    squad" — too few players overall, or too few at some position (e.g. 0
    forwards = an empty slot = -100 pts). This is deliberately NOT a
    comparison against ``Settings.min_squad_size``: that value is a sell
    floor (never sell below 13), and a raw-headcount emergency trigger
    ("squad_size < floor") fires on any squad below the floor regardless of
    whether it can actually field eleven — which, against last season's real
    session data, meant 93% of sessions (squad at 11 or 12, the normal
    range) would have tripped the "buy almost anything" emergency path.
    ``can_fill_starting_eleven`` asks the real question directly.

    Availability caveat: ``squad`` here is whatever the caller passes in —
    typically straight from ``api.get_squad()``, whose ``Player`` objects
    carry no injury/availability status field (only ``MarketPlayer`` has
    ``status``, populated from a different endpoint). So this only catches
    headcount and position-shape emergencies (too few total, or too few at a
    position) — not "12 well-shaped players, one of them injured". Real
    availability filtering needs per-player status/lineup data that isn't
    fetched this early in the pipeline; that arrives with the week-2 scorer.

    Returns:
        ``(is_emergency, reason)`` — reason is empty when not an emergency.
    """
    fieldability = can_fill_starting_eleven(squad)
    if fieldability["ok"]:
        return False, ""
    return True, fieldability["reason"]


def matchday_in_progress(
    fixtures: "list[datetime]",
    now: "datetime",
    *,
    span_days: int = MATCHDAY_ROUND_SPAN_DAYS,
) -> bool:
    """Has the current matchday already kicked off, read off `/myeleven`? (REH-110)

    True when any of our players' fixtures for this round is in the recent
    past. Kickbase locks the fielded eleven at the round's first kickoff and
    every squad change lands on the FOLLOWING matchday, so once that instant
    passes there is no lineup left to protect and trading is free.

    Since 2026-10-12 this is the FALLBACK for when the schedule is
    unreachable: it only sees OUR players' fixtures, so a round whose Friday
    game involved none of them "had not started" until Saturday afternoon
    (2026-10-09/10, two locked sessions). `kickoff.rounds_from_matchdays`
    answers from the whole round and `next_fixture_from_matchdays` skips a
    started round entirely, so the day count itself no longer reads 0 all
    weekend; this flag only still matters for the English-week case (next
    round within a day of the one under way) and the fallback.

    All fixtures in the past also returns True: that is the gap between rounds,
    the safest moment to trade rather than the least.

    Pure, so the round-boundary reasoning is testable without an API.
    """
    cutoff = now - timedelta(days=span_days)
    return any(cutoff <= f < now for f in fixtures)


def flip_entry_rules(settings):
    """The momentum flip entry as configured, or None for the legacy rule.

    A test-double `Settings` without the switch gets the legacy rule, like
    every other optional flip guard read with `getattr`.
    """
    from .profit_trader import FlipEntryRules

    if not bool(getattr(settings, "flip_entry_momentum_enabled", False)):
        return None
    return FlipEntryRules(
        min_3d_move_pct=float(settings.flip_min_3d_move_pct),
        expected_gain_pct=float(settings.flip_expected_gain_pct),
        starter_band_from=int(settings.flip_starter_band_from),
        max_market_value=int(settings.flip_max_market_value),
    )


class Trader:
    """EP-first orchestrator for the auto trading pipeline."""

    def __init__(
        self,
        api: KickbaseAPI,
        settings: Settings,
        verbose: bool = False,
        bid_learner=None,
        activity_feed_learner=None,
    ):
        self.api = api
        self.settings = settings
        self.verbose = verbose
        self.bid_learner = bid_learner
        self.activity_feed_learner = activity_feed_learner
        self.history_cache = ValueHistoryCache()
        self.trend_service = TrendService(self.api.client, self.history_cache)
        self.matchup_analyzer = MatchupAnalyzer()
        # 2026-09-23: the premium the league's winners actually paid in the
        # player's price band (win curve) and where paying more stops paying
        # back (profit curve). None (no store, thin evidence, disabled) leaves
        # the static stack in charge.
        win_curve, profit_curve, eur_per_point = self._load_curves(bid_learner, settings)
        self.mv_forecasts: dict[str, float] = self._load_forecasts(bid_learner, settings)
        self.bidding = SmartBidding(
            bid_learner=bid_learner,
            activity_feed_learner=activity_feed_learner,
            win_curve=win_curve,
            curve_quantiles=(
                settings.curve_quantiles() if hasattr(settings, "curve_quantiles") else None
            ),
            profit_curve=profit_curve,
            urgency_bump=float(getattr(settings, "bid_curve_urgency_bump", 0.15)),
            eur_per_point=eur_per_point,
            # Real-points marginal-gain bands, overridable from `.env` so they
            # can be re-tuned mid-season once the live market gives evidence.
            tier_must_have=getattr(settings, "bid_tier_must_have", TIER_MUST_HAVE),
            tier_strong_upgrade=getattr(settings, "bid_tier_strong_upgrade", TIER_STRONG_UPGRADE),
            tier_solid_upgrade=getattr(settings, "bid_tier_solid_upgrade", TIER_SOLID_UPGRADE),
            full_commit_gain=getattr(settings, "bid_full_commit_gain", BID_FULL_COMMIT_GAIN),
            # REH-99: the same ceiling `safety_gate.check_buy` enforces. Passing
            # it here is the fix for the bug where the bidder used its own 20%/30%
            # caps and Telegram offered buys the gate would then refuse.
            ceiling_policy=settings.bid_ceiling_policy(),
            direction_rule=_direction_rule(settings),
            core_bid_quantile=float(getattr(settings, "core_bid_quantile", 0.75) or 0.75),
            core_bid_max_quantile=float(getattr(settings, "core_bid_max_quantile", 0.90) or 0.90),
        )

    # ------------------------------------------------------------------
    # Matchday timing
    # ------------------------------------------------------------------

    @staticmethod
    def _load_forecasts(bid_learner, settings) -> dict[str, float]:
        """player_id -> forecast move (percent) at the next market-value update.

        Empty in the ambiguous window around the update, when the forecast is
        off, or when anything fails: no forecast means no adjustment. Cached
        per process for an hour, keyed by the update day.
        """
        if bid_learner is None or not getattr(settings, "bid_forecast_enabled", True):
            return {}
        try:
            from .services.mv_forecast import next_update_day
            from .store.mv_forecast_store import MvForecastStore

            now = time.time()
            day = next_update_day(now)
            if day is None:
                # The 22:00 session runs inside the window and bids on the
                # reading it has, which is the pre-update value (verified
                # 2026-10-04). Today's forecast is the move that reading is
                # about to make, so it is the right one to judge against.
                day = _berlin_date(now)
                logger.info(
                    "bid forecast: inside the update window — judging the pre-update "
                    "reading against today's (%s) forecast",
                    day,
                )
            key = ("forecast", str(getattr(bid_learner, "dsn", "")), day.isoformat())
            cached = _CURVE_CACHE.get(key)
            if cached is not None and time.time() - cached[0] < _CURVE_CACHE_TTL_S:
                return cached[1]
            fractions = MvForecastStore(dsn=getattr(bid_learner, "dsn", None)).forecasts_for(day)
            forecasts = {pid: 100.0 * f for pid, f in fractions.items()}
            logger.info("bid forecast: %d players forecast for the %s update", len(forecasts), day)
            _CURVE_CACHE[key] = (time.time(), forecasts)
            return forecasts
        except Exception:
            logger.exception("bid forecast unavailable — no adjustment")
            return {}

    @staticmethod
    def _load_predicted_xi(bid_learner, settings) -> dict[str, int]:
        """player_id -> ligainsider's verdict (`lineup_prob.OUTSIDE_*`) for the upcoming matchday.

        Empty unless `PREDICTED_XI_ENABLED` or `OUTSIDE_LINEUP_FALLBACK`; a club
        without a prediction has no entry (None to the scorer). Cached per
        process for an hour, like the forecasts. Best-effort: a failing read
        scores without it.
        """
        if bid_learner is None or not (
            getattr(settings, "predicted_xi_enabled", False)
            or getattr(settings, "outside_lineup_fallback", False)
        ):
            return {}
        try:
            from .store.lineup_store import PredictedLineupStore

            key = ("predicted_xi",)
            cached = _CURVE_CACHE.get(key)
            if cached is not None and time.time() - cached[0] < _CURVE_CACHE_TTL_S:
                return cached[1]
            store = PredictedLineupStore(dsn=getattr(bid_learner, "dsn", None))
            md = store.upcoming_matchday(time.time())
            codes = (
                store.codes_for(season=str(md["season"]), day_number=int(md["day_number"]))
                if md
                else {}
            )
            logger.info(
                "predicted xi: %d players judged for MD%s", len(codes), md and md["day_number"]
            )
            _CURVE_CACHE[key] = (time.time(), codes)
            return codes
        except Exception:
            logger.exception("predicted xi unavailable — scoring without it")
            return {}

    @staticmethod
    def _load_curves(bid_learner, settings):
        """(win curve, profit curve) from the store, cached per process for an hour.

        The win curve is what the league's winners paid per price band
        (`transfer_premiums`); the profit curve is where paying more stops
        paying back (`transfer_outcomes`). Both are best-effort: a failure is
        logged loudly and the bidder falls back to its typed stack, which is
        exactly the bidder that overbid on 2026-09-22 — the log line is the
        alarm. A session builds several Traders, so the two queries are cached
        by store and settings rather than run each time.
        """
        if bid_learner is None:
            return None, None, None
        want_win = bool(getattr(settings, "bid_curve_enabled", True))
        want_profit = bool(getattr(settings, "bid_profit_cap_enabled", True))
        want_value = want_win and bool(getattr(settings, "bid_value_enabled", True))
        if not (want_win or want_profit):
            return None, None, None
        key = (
            str(getattr(bid_learner, "dsn", "")),
            int(getattr(settings, "bid_curve_lookback_days", 365)),
            tuple(settings.curve_bands()) if hasattr(settings, "curve_bands") else (),
            int(getattr(settings, "bid_curve_min_sample", 30)),
            float(getattr(settings, "bid_profit_step_pct", 3.0)),
            int(getattr(settings, "bid_profit_min_sample", 10)),
            want_win,
            want_profit,
            want_value,
            float(getattr(settings, "bid_value_min_r2", 0.3)),
        )
        cached = _CURVE_CACHE.get(key)
        if cached is not None and time.time() - cached[0] < _CURVE_CACHE_TTL_S:
            return cached[1], cached[2], cached[3]
        try:
            from .services.profit_curve import ProfitCurve
            from .services.win_curve import WinCurve
            from .store.transfer_study import eur_per_point, outcomes_since, winners_since

            since = time.time() - key[1] * 86400
            bands = list(key[2]) or [0]
            win_curve = profit_curve = price_per_point = None
            with bid_learner.connection() as conn:
                if want_win:
                    win_curve = WinCurve.from_rows(
                        winners_since(conn, since), bands=bands, min_sample=key[3]
                    )
                if want_profit:
                    profit_curve = ProfitCurve.from_rows(
                        outcomes_since(conn, since),
                        bands=bands,
                        step_pct=key[4],
                        min_sample=key[5],
                    )
                if want_value:
                    price_per_point = eur_per_point(conn, min_r2=key[9])
            logger.info(
                "bid curves: win=%s priced league buys, profit=%s, eur/point=%s, "
                "last %dd, bands=%s",
                win_curve.total if win_curve is not None else "off",
                "on" if profit_curve is not None else "off",
                f"{price_per_point:,.0f}" if price_per_point else "none (quantile read)",
                key[1],
                bands,
            )
            _CURVE_CACHE[key] = (time.time(), win_curve, profit_curve, price_per_point)
            return win_curve, profit_curve, price_per_point
        except Exception:
            logger.exception("bid curves unavailable — bidding from the static stack")
            return None, None, None

    def next_kickoff(self, league, *, now: datetime | None = None) -> NextKickoff:
        """The next kickoff, schedule-first with `/myeleven` as the cross-check.

        The competition schedule (`get_competition_matchdays`) lists the
        whole season's fixtures and never blanks out between matchdays, so
        it is the primary source. `/myeleven` only carries fixtures for
        players currently on our squad -- it can go empty (new season, squad
        rebuilt after a position was sold off) even though the schedule
        knows perfectly well when the next round kicks off -- so it is kept
        as a fallback when the schedule is unreachable, and always as a
        cross-check either way.

        Each source is fetched in its own try/except: a failure there means
        that source contributes nothing, it does not take the other source
        down with it. `matchday_in_progress` is read from the schedule's
        rounds (2026-10-12) -- the round locks at ITS first kickoff, whether
        or not one of ours plays in it -- and from `/myeleven`'s fixtures
        only when the schedule is unreachable.
        """
        now = now or datetime.now(tz=timezone.utc)

        schedule_at: datetime | None = None
        schedule_fixture = None
        schedule_in_progress: bool | None = None  # None: the schedule had no rounds
        try:
            schedule_payload = self.api.get_competition_matchdays()
            schedule_fixture = next_fixture_from_matchdays(schedule_payload, now)
            schedule_at = schedule_fixture.at if schedule_fixture else None
            if rounds_from_matchdays(schedule_payload, now):
                schedule_in_progress = matchday_in_progress_from_matchdays(schedule_payload, now)
        except Exception:
            logger.warning("next-kickoff: schedule fetch/parse failed", exc_info=True)

        myeleven_fixtures: list[datetime] = []
        myeleven_fetched = False
        try:
            starting_eleven = self.api.get_starting_eleven(league)
            if not isinstance(starting_eleven, dict):
                logger.warning(
                    "next-match: unexpected /myeleven payload type=%s",
                    type(starting_eleven).__name__,
                )
            else:
                myeleven_fetched = True
                myeleven_fixtures = fixtures_from_myeleven(starting_eleven)
        except Exception:
            logger.warning("next-match: /myeleven fetch failed", exc_info=True)

        upcoming_myeleven = [d for d in myeleven_fixtures if d >= now]
        myeleven_at = min(upcoming_myeleven) if upcoming_myeleven else None
        if myeleven_fetched and myeleven_at is None:
            logger.warning(
                "next-match: no upcoming fixture found in /myeleven "
                "(parsed=%d date(s)) - the cross-check has nothing to offer",
                len(myeleven_fixtures),
            )

        if schedule_at is not None:
            at, source, cross_check = schedule_at, "schedule", myeleven_at
        elif myeleven_at is not None:
            at, source, cross_check = myeleven_at, "myeleven", None
        else:
            at, source, cross_check = None, "none", None

        # The schedule answers only when it produced at least one round; a
        # payload with no parseable dates must fall through to `/myeleven`,
        # not read as "no round under way".
        in_progress = (
            schedule_in_progress
            if schedule_in_progress is not None
            else matchday_in_progress(myeleven_fixtures, now)
        )

        logger.info(
            "next-kickoff at=%s source=%s cross_check=%s matchday_in_progress=%s",
            at,
            source,
            cross_check,
            in_progress,
        )
        # While a round is under way `/myeleven` still names our players'
        # fixtures inside it (Saturday 13:30) and the schedule names the
        # NEXT round (Friday) -- a disagreement by construction, not a drift.
        if schedule_at is not None and myeleven_at is not None and not in_progress:
            disagreement_hours = abs((schedule_at - myeleven_at).total_seconds()) / 3600
            if disagreement_hours > 24:
                logger.warning("next-kickoff sources disagree by %.0f h", disagreement_hours)

        return NextKickoff(
            at=at,
            source=source,
            cross_check=cross_check,
            matchday_in_progress=in_progress,
            day_number=schedule_fixture.day_number if source == "schedule" else None,
        )

    def get_days_until_match(self, league, *, now: datetime | None = None) -> int | None:
        """Return days until the next match, or None if genuinely unknown.

        Uses timezone-aware datetime comparison to avoid the naive/aware
        TypeError that silently broke matchday-phase detection in early
        revisions of this code.

        Delegates to `next_kickoff`, which reads the competition schedule
        first and falls back to `/myeleven` -- see that method for why. This
        method keeps its own return contract (days, floored at 0, or None
        when neither source has an answer) and its side effect
        (`self._last_matchday_in_progress`) so every existing caller stays
        unchanged.
        """
        now = now or datetime.now(tz=timezone.utc)
        nk = self.next_kickoff(league, now=now)
        self._last_matchday_in_progress = nk.matchday_in_progress
        if nk.at is None:
            return None
        return max((nk.at - now).days, 0)

    # ------------------------------------------------------------------
    # EP pipeline
    # ------------------------------------------------------------------

    def _build_pacing_context(self, squad_size: int, my_bids: list, current_budget: int):
        """The REH-85 reserve for this session, or None when pacing is off.

        Built once per run rather than per candidate: the median move price is
        a league-level measurement, and recomputing it inside the candidate
        loop would hit the DB once per listing for an identical answer.

        Returns None — pacing disabled — rather than raising when the learning
        DB cannot be read. Pacing is a spending restraint, and the established
        rule in this codebase is that a learning-side failure never blocks the
        EP pipeline. A restraint that cannot be measured is not applied.
        """
        from .services.pacing import (
            PacingContext,
            available_squad_slots,
            capital_reserve,
            median_move_price,
        )

        if not getattr(self.settings, "pacing_enabled", True):
            return None
        if self.bid_learner is None:
            return None
        try:
            prices = self.bid_learner.recent_buy_prices(
                window_days=int(self.settings.pacing_window_days)
            )
        except Exception:
            logger.exception("pacing: could not read recent buy prices — pacing disabled")
            return None

        median_move = median_move_price(
            prices, floor_eur=int(self.settings.pacing_median_floor_eur)
        )
        open_offers = sum(int(getattr(b, "user_offer_price", 0) or 0) for b in my_bids)
        slots_to_fill = available_squad_slots(squad_size, len(my_bids))
        max_reserve_fraction = float(getattr(self.settings, "pacing_max_reserve_fraction", 0.5))
        min_spendable_moves = float(getattr(self.settings, "pacing_min_spendable_moves", 1.0))
        reserve = capital_reserve(
            slots_to_fill=slots_to_fill,
            in_season_min_moves=int(self.settings.pacing_in_season_min_moves),
            median_move=median_move,
            budget=int(current_budget),
            max_reserve_fraction=max_reserve_fraction,
            min_spendable_moves=min_spendable_moves,
        )
        logger.info(
            "pacing session median_move=%d slots_to_fill=%d reserve=%d open_offers=%d "
            "n_prices=%d budget=%d max_fraction=%.2f min_spendable_moves=%.2f",
            median_move,
            slots_to_fill,
            reserve,
            open_offers,
            len(prices),
            int(current_budget),
            max_reserve_fraction,
            min_spendable_moves,
        )
        return PacingContext(reserve=reserve, open_offers=open_offers)

    def _buying_power(
        self, team_info: dict, my_bids: list | None, days_to_match: int | None
    ) -> BuyingPower:
        """The allowance this run plans with -- see `services/budget`.

        Reads the same inputs as the session's gate (`_max_debt` on the raw
        `team_value`), so the recommender and `BuyGate.spendable_budget`
        agree on the same day -- a blank team value permits no debt on
        either side. An unreadable open-offer total counts as zero, which
        the gate corrects at execution.
        """
        wallet = int(team_info.get("budget", 0) or 0)
        team_value = int(team_info.get("team_value", 0) or 0)
        try:
            pending = int(sum(int(p.user_offer_price) for p in (my_bids or [])))
        except Exception:
            logger.exception("buying power: open offers unreadable — counted as 0")
            pending = 0
        return buying_power(
            wallet=wallet,
            team_value=team_value,
            pending_bid_total=pending,
            days_until_match=days_to_match,
            max_debt_pct=float(self.settings.max_debt_pct_of_team_value),
            worth_pct=float(self.settings.max_single_buy_pct_of_worth),
        )

    def get_ep_recommendations(
        self, league: League, *, days_until_match: int | None | object = _UNSET
    ) -> dict:
        """Run the EP scoring pipeline and return structured recommendations.

        Returns a dict with keys:
            buy_recs, trade_pairs, sell_recs, squad_scores, lineup_map,
            budget, squad_size, squad_players, market_players,
            competitor_player_ids
        """
        from .scoring.collector import DataCollector
        from .scoring.decision import DecisionEngine, alternative_gains
        from .scoring.v2.adapter import score_player_v2
        from .scoring.v2.lineup_prob import scorer_inputs

        # --- 1. Fetch squad and market ---
        squad = self.api.get_squad(league)
        squad_size = len(squad)

        # Emergency mode — see _determine_emergency for why this is a
        # position-aware fieldability check, not a headcount comparison.
        #
        # And a day-count check on top (2026-09-22): the emergency relaxes
        # every buy filter below (EP floor 10, no target bar, no upgrade
        # threshold, no pacing, top 8), which is the price of the LAST day
        # before kickoff, not of a short squad seventeen days out. The session
        # normally hands the day count in, so the phase decision and this one
        # read the same kickoff; a caller without one asks the schedule.
        days_to_match: int | None = (
            self.get_days_until_match(league)
            if days_until_match is _UNSET
            else cast("int | None", days_until_match)
        )
        squad_short, shortfall_reason = _determine_emergency(squad)
        is_emergency = squad_short and emergency_fill_due(
            days_to_match, window_days=self.settings.emergency_fill_days
        )
        # Urgent: cannot field eleven and kickoff is close — every tier reads
        # the win curve higher (an empty slot is -100; see SmartBidding).
        urgent = bool(
            squad_short
            and days_to_match is not None
            and days_to_match <= int(getattr(self.settings, "bid_curve_urgency_days", 3))
        )
        if is_emergency:
            console.print(f"[bold red]⚠ FORMATION EMERGENCY — {shortfall_reason}[/bold red]")
        elif squad_short:
            console.print(
                f"[yellow]Squad short — {shortfall_reason}; kickoff in "
                f"{days_to_match}d, so the ordinary buy filters apply and the "
                f"emergency fill waits for the last "
                f"{self.settings.emergency_fill_days}d[/yellow]"
            )

        market_players_list = self.api.get_market(league)
        market_payload = getattr(self.api, "last_market_payload", None)
        kickbase_market = [p for p in market_players_list if p.is_kickbase_seller()]

        team_info = self.api.get_team_info(league)
        current_budget = team_info.get("budget", 0)

        # Open bids are needed twice over for REH-85: they are euros already
        # committed, and Kickbase counts them toward the 15-player cap.
        #
        # The whole block — the API call AND _build_pacing_context — shares
        # one try/except. _build_pacing_context's docstring promises it fails
        # open (returns None instead of raising), but that promise only
        # covers its own body; the call to it was outside any try, so a
        # malformed bid payload (e.g. a non-numeric user_offer_price) could
        # abort the whole EP pipeline instead of merely disabling pacing.
        # Best-effort learning: a learning-side failure must never block it.
        try:
            my_bids = self.api.get_my_bids(league)
            # An empty lineup slot is -100 pts at kickoff, which outranks
            # the pacing reserve — never cap spending during a formation
            # emergency (see _determine_emergency above).
            pacing = (
                None
                if is_emergency
                else self._build_pacing_context(squad_size, my_bids, int(current_budget))
            )
        except Exception:
            logger.exception("pacing: could not read open bids — pacing disabled this run")
            my_bids = None
            pacing = None

        # What this run may plan with (2026-10-13): the wallet plus the debt
        # allowance the day count permits, net of open offers -- the same
        # number the session's `BuyGate` reads as `spendable_budget`. Until
        # now the recommender judged every buy against the raw wallet, so a
        # negative wallet demanded a sell plan covering the price PLUS the
        # whole debt, and a ten-man squad at -10m placed nothing twice.
        # A sell plan is now only needed ABOVE the allowance.
        power = self._buying_power(team_info, my_bids, days_to_match)
        # The bidder's ceiling: pacing nets the open offers off it itself
        # (`PacingContext.max_bid`), so it starts from the gross allowance;
        # without pacing nobody else would, so it starts from the net one.
        bid_budget = power.gross if pacing is not None else power.spendable
        logger.info(
            "buying power: wallet=%d max_debt=%d pending=%d gross=%d spendable=%d days=%s",
            power.wallet,
            power.max_debt,
            power.pending,
            power.gross,
            power.spendable,
            days_to_match,
        )

        # --- 2. Collect performance + details + team profiles ---
        team_profiles: dict[str, dict] = {}

        def _get_team_profile_cached(team_id: str) -> dict | None:
            if not team_id:
                return None
            if team_id not in team_profiles:
                try:
                    profile = self.api.client.get_team_profile(league.id, team_id)
                    team_profiles[team_id] = profile
                except Exception:
                    team_profiles[team_id] = {}
            return team_profiles[team_id] or None

        def _fetch_player_data(player) -> tuple[dict | None, dict | None]:
            perf_data = None
            try:
                perf_data = self.history_cache.get_cached_performance(
                    player_id=player.id, league_id=league.id, max_age_hours=6
                )
                if not perf_data:
                    perf_data = self.api.client.get_player_performance(league.id, player.id)
                    if perf_data:
                        self.history_cache.cache_performance(player.id, league.id, perf_data)
            except Exception:
                perf_data = None

            player_details = None
            try:
                player_details = self.api.client.get_player_details(league.id, player.id)
            except Exception:
                pass

            if player_details:
                tid = player_details.get("tid", "")
                _get_team_profile_cached(tid)
                next_matchups = self.matchup_analyzer.get_next_matchups(player_details, n=3)
                for m in next_matchups:
                    if m.opponent_id:
                        _get_team_profile_cached(m.opponent_id)
            else:
                _get_team_profile_cached(getattr(player, "team_id", ""))

            return perf_data, player_details

        # --- 2b. Competitor scouting + rank snapshot (best-effort) ---
        # /ranking returns the full league standings — rank, points, team
        # value per manager. Historically this loop only extracted manager
        # IDs to drive squad scouting; REH-24 also persists the rank/points/
        # team_value fields so we can measure goals 3, 4, 5 over time.
        competitor_player_ids: set[str] = set()
        ranking_payload: dict | None = None
        competitor_squads: dict[str, list] = {}
        try:
            ranking = self.api.get_league_ranking(league)
            ranking_payload = ranking
            managers = ranking.get("it", ranking.get("us", []))
            # `day` may legitimately be None (pre-season) or absent. int(None)
            # would raise inside the outer try/except and lose the
            # competitor_player_ids set that was already built — None-guard
            # explicitly so the surrounding scouting always succeeds.
            _day_raw = ranking.get("day")
            day_number = int(_day_raw) if _day_raw is not None else 0
            my_id = self.api.user.id

            rank_rows: list[dict] = []
            # REH-38: per-manager dashboard (`prft`, `mdw`) + transfer
            # history. Only collected when a learner is attached — skipping
            # the extra HTTP calls when nothing would be persisted.
            profile_rows: list[dict] = []
            transfer_rows: list[dict] = []
            snapshot_at = datetime.now(tz=timezone.utc).timestamp()
            for mgr in managers:
                mgr_id = mgr.get("i", mgr.get("id", ""))
                if not mgr_id:
                    continue
                rank_rows.append(
                    {
                        "snapshot_at": snapshot_at,
                        "league_id": league.id,
                        "manager_id": str(mgr_id),
                        "day_number": day_number,
                        "rank_overall": mgr.get("spl"),
                        "rank_matchday": mgr.get("mdpl"),
                        "total_points": mgr.get("sp"),
                        "matchday_points": mgr.get("mdp"),
                        "team_value": mgr.get("tv"),
                        "is_self": mgr_id == my_id,
                    }
                )
                if mgr_id != my_id:
                    try:
                        mgr_squad = self.api.get_manager_squad(league, mgr_id)
                        competitor_squads[str(mgr_id)] = list(mgr_squad.get("it", []) or [])
                        for p in mgr_squad.get("it", []):
                            pid = p.get("i", p.get("id", ""))
                            if pid:
                                competitor_player_ids.add(pid)
                    except Exception:
                        pass

                # REH-38: dashboard pull for prft + mdw. Done for every
                # manager (including self — `prft` is not exposed in
                # /ranking, so we cannot get our own P&L from the loop's
                # ranking response). Best-effort per-manager.
                if self.bid_learner is not None:
                    try:
                        dash = self.api.get_manager_dashboard(league, str(mgr_id))
                        prft = dash.get("prft")
                        if prft is not None:
                            profile_rows.append(
                                {
                                    "snapshot_at": snapshot_at,
                                    "league_id": league.id,
                                    "manager_id": str(mgr_id),
                                    "transfer_pnl": int(prft),
                                    "matchday_wins": dash.get("mdw"),
                                    "is_self": mgr_id == my_id,
                                }
                            )
                    except Exception:
                        pass

                    # REH-38: transfer history page 0 (latest 25 trades).
                    # We run 2x/day; 25 trades in a 12h window is highly
                    # improbable for a single manager, so page 0 catches
                    # every new transfer in steady state. Older history
                    # (start=25, 50, ...) is a backfill concern handled
                    # outside the session loop.
                    try:
                        th = self.api.get_manager_transfer_history(league, str(mgr_id))
                        for t in th.get("it", []):
                            pid = t.get("pi", "")
                            tdt = t.get("dt", "")
                            if not pid or not tdt:
                                continue
                            transfer_rows.append(
                                {
                                    "league_id": league.id,
                                    "manager_id": str(mgr_id),
                                    "transfer_dt": tdt,
                                    "player_id": str(pid),
                                    "player_name": t.get("pn", ""),
                                    "transfer_type": t.get("tty"),
                                    "transfer_price": t.get("trp"),
                                }
                            )
                    except Exception:
                        pass

            if self.bid_learner is not None and rank_rows:
                try:
                    self.bid_learner.record_league_rank_snapshot(rank_rows)
                except Exception:
                    # Learning side effects must never block the EP pipeline.
                    pass
            if self.bid_learner is not None and profile_rows:
                try:
                    self.bid_learner.record_manager_profile_snapshot(profile_rows)
                except Exception:
                    pass
            if self.bid_learner is not None and transfer_rows:
                try:
                    self.bid_learner.record_manager_transfers(transfer_rows)
                except Exception:
                    pass

            # REH-25: capture the actual fielded lineup + total points for
            # the most recently completed matchday, once. Skipped if the row
            # already exists or if the matchday isn't fully finished yet.
            season = season_label(datetime.now(timezone.utc))
            if (
                self.bid_learner is not None
                and day_number > 0
                and not self.bid_learner.has_matchday_lineup_result(
                    league.id, day_number, season=season
                )
            ):
                try:
                    tc = self.api.get_user_teamcenter(league, day_number=day_number)
                    lp = tc.get("lp") or []
                    if lp and all(item.get("mst") == 2 for item in lp):
                        total_points = sum(int(item.get("p", 0)) for item in lp)
                        first_md = lp[0].get("md", "")
                        player_ids = [str(item.get("i", "")) for item in lp]
                        lineup_count = int(tc.get("clpc", len(lp)))
                        self.bid_learner.record_matchday_lineup_result(
                            league_id=league.id,
                            day_number=day_number,
                            matchday_date=first_md,
                            total_points=total_points,
                            lineup_player_ids=player_ids,
                            lineup_count=lineup_count,
                            season=season,
                        )
                except Exception:
                    # Best-effort — never block the EP pipeline.
                    pass
        except Exception:
            pass

        # --- 2c. Load competition matchday schedule for DGW detection ---
        try:
            matchdays = self.api.get_competition_matchdays()
            self.matchup_analyzer.load_dgw_from_matchdays(matchdays)
        except Exception:
            pass  # DGW detection is best-effort

        # --- 3. Score all players ---
        collector = DataCollector(matchup_analyzer=self.matchup_analyzer)
        predicted_xi = self._load_predicted_xi(self.bid_learner, self.settings)

        def _outside_inputs(code: int | None) -> dict:
            xi, outside = scorer_inputs(
                code,
                xi_enabled=bool(getattr(self.settings, "predicted_xi_enabled", False)),
                fallback_enabled=bool(getattr(self.settings, "outside_lineup_fallback", False)),
            )
            return {"predicted_xi": xi, "outside_code": outside}

        # REH-55: scoring runs through the fitted v2 models, which return real
        # Kickbase matchday points rather than the old 0-100 index. REH-20's
        # per-position calibration multiplier is deliberately NOT applied — it
        # was fitted against that index, so on real points it would correct a
        # bias that no longer exists.

        # REH-26 + REH-40: collect daily MV rows for both squad AND market
        # players in a single mv_rows list, persisted after both loops via
        # one bulk INSERT. trend_service.get_history uses the 24h-cached
        # data already fetched for trend analysis — no extra HTTP traffic.
        # Market coverage (REH-40) gives REH-32 / REH-33 calibrations a
        # populated trajectory for any future flip without further backfill.
        mv_rows: list[dict] = []
        snapshot_at = datetime.now(tz=timezone.utc).timestamp()

        market_scores: list = []
        market_player_map: dict = {}
        for player in kickbase_market:
            try:
                perf, details = _fetch_player_data(player)
                data = collector.collect(
                    player=player,
                    performance=perf,
                    player_details=details,
                    team_profiles=team_profiles,
                    **_outside_inputs(predicted_xi.get(player.id)),
                )
                market_scores.append(
                    score_player_v2(
                        data,
                        max_status_age_days=self.settings.max_status_age_days,
                        uncertain_start_multiplier=getattr(
                            self.settings, "uncertain_start_multiplier", 0.5
                        ),
                        stale_shrinkage_k=getattr(
                            self.settings, "stale_availability_shrinkage_k", 20.0
                        ),
                    )
                )
                market_player_map[player.id] = player

                try:
                    mvh = self.trend_service.get_history(player.id, league.id)
                    recent = mvh.points[-30:] if mvh.points else []
                    peak_30d = max((p.value for p in recent), default=None)
                    trough_30d = min((p.value for p in recent), default=None)
                    mv_rows.append(
                        {
                            "player_id": player.id,
                            "snapshot_at": snapshot_at,
                            "market_value": player.market_value,
                            "peak_mv_30d": peak_30d,
                            "trough_mv_30d": trough_30d,
                        }
                    )
                except Exception:
                    pass
            except Exception as e:
                if self.verbose:
                    console.print(f"[dim]EP: scoring failed for {player.last_name}: {e}[/dim]")

        squad_scores: list = []
        squad_player_map: dict = {}
        squad_performance: dict[str, dict] = {}
        for player in squad:
            try:
                perf, details = _fetch_player_data(player)
                if perf is not None:
                    squad_performance[player.id] = perf
                data = collector.collect(
                    player=player,
                    performance=perf,
                    player_details=details,
                    team_profiles=team_profiles,
                    **_outside_inputs(predicted_xi.get(player.id)),
                )
                squad_scores.append(
                    score_player_v2(
                        data,
                        max_status_age_days=self.settings.max_status_age_days,
                        uncertain_start_multiplier=getattr(
                            self.settings, "uncertain_start_multiplier", 0.5
                        ),
                        stale_shrinkage_k=getattr(
                            self.settings, "stale_availability_shrinkage_k", 20.0
                        ),
                    )
                )
                squad_player_map[player.id] = player

                try:
                    mvh = self.trend_service.get_history(player.id, league.id)
                    recent = mvh.points[-30:] if mvh.points else []
                    peak_30d = max((p.value for p in recent), default=None)
                    trough_30d = min((p.value for p in recent), default=None)
                    mv_rows.append(
                        {
                            "player_id": player.id,
                            "snapshot_at": snapshot_at,
                            "market_value": player.market_value,
                            "peak_mv_30d": peak_30d,
                            "trough_mv_30d": trough_30d,
                        }
                    )
                except Exception:
                    # MV-history fetch is best-effort; keep scoring this
                    # player even if persistence fails.
                    pass
            except Exception as e:
                if self.verbose:
                    console.print(f"[dim]EP: scoring failed for {player.last_name}: {e}[/dim]")

        if self.bid_learner is not None and mv_rows:
            try:
                self.bid_learner.record_player_mv_snapshot(mv_rows)
            except Exception:
                # Learning side effects must never block the EP pipeline.
                pass

        # --- 4. Make decisions ---
        # roster_context is legacy — DecisionEngine accepts it but doesn't
        # use it; position counting happens directly on squad_scores.
        roster_context: dict = {}

        # An empty slot is measured against an unknown starter at the position,
        # not against 0.0 — see `best_eleven_gain`. A failure here would quietly
        # restore the full-EP gain (every cold-start body a must-have), so it
        # is logged loudly rather than swallowed.
        try:
            from .scoring.v2.adapter import cold_start_starter_ep

            replacement_ep = cold_start_starter_ep()
        except Exception:
            logger.exception("replacement level unavailable — gap fills measured against 0.0")
            replacement_ep = None

        # The players a sell plan may not touch: the rank rule's holds
        # (2026-10-07). A failing read protects nobody, as before.
        sell_protected_ids = self._sell_plan_protected_ids([p.id for p in squad])

        engine = DecisionEngine(
            # Fallbacks are real-points values (REH-55). The old 30.0 / 5.0 were
            # 0-100 index thresholds — leaving them here would silently disable
            # both gates for any caller whose Settings lacks the fields.
            min_ep_to_buy=getattr(self.settings, "min_expected_points_to_buy", 35.0),
            min_ep_upgrade=getattr(self.settings, "min_ep_upgrade_threshold", 40.0),
            target_ep_bar=getattr(self.settings, "target_ep_bar", 0.0),
            replacement_ep=replacement_ep,
        )

        # The buy side refuses who the rank rule would sell (2026-10-25), so a
        # buy is never undone by the next session's rank sale. Only the
        # candidates are filtered; `market_scores` stays whole for the result.
        rank_refused = self._rank_refusals(market_player_map, exempt=urgent or is_emergency)
        if rank_refused:
            console.print(
                f"[dim]Buy rank guard: {len(rank_refused)} candidate(s) the rank rule "
                f"would sell — not bought[/dim]"
            )
        buy_scores = [s for s in market_scores if str(s.player_id) not in rank_refused]

        # Always compute both buy recs and trade pairs so the unified trade
        # phase can rank them against each other regardless of squad size.
        buy_recs = engine.recommend_buys(
            market_scores=buy_scores,
            squad_scores=squad_scores,
            roster_context=roster_context,
            budget=power.spendable,
            market_players=market_player_map,
            is_emergency=is_emergency,
            top_n=8 if is_emergency else 10,
            squad_players=squad_player_map,
            sell_protected_ids=sell_protected_ids,
        )
        trade_pairs = engine.build_trade_pairs(
            market_scores=buy_scores,
            squad_scores=squad_scores,
            roster_context=roster_context,
            budget=power.spendable,
            market_players=market_player_map,
            squad_players=squad_player_map,
            top_n=10,
        )
        sell_recs = engine.recommend_sells(
            squad_scores=squad_scores,
            roster_context=roster_context,
            squad_players=squad_player_map,
        )

        # --- 5. Compute EP-based bid amounts ---
        # What the bot gets if it loses each listing: the best other viable
        # candidate at the position (`alternative_gains`), and for a swap the
        # best other swap buying that position. The value bid pays for the
        # gain over that, not the whole gain.
        alternatives = alternative_gains(buy_recs)
        alternatives.update(_pair_alternatives(trade_pairs))
        # Which buys would enter the core book (2026-11-03): bid to win.
        core_buy_ids = self._core_buy_ids(
            squad,
            squad_scores,
            [(rec.player, None) for rec in buy_recs]
            + [(pair.buy_player, str(pair.sell_player.id)) for pair in trade_pairs],
        )
        for rec in buy_recs:
            try:
                bid_rec = self.bidding.calculate_ep_bid(
                    asking_price=rec.player.price,
                    market_value=rec.player.market_value,
                    expected_points=rec.score.expected_points,
                    marginal_ep_gain=rec.marginal_ep_gain,
                    confidence=0.7,
                    current_budget=bid_budget,
                    sell_plan=rec.sell_plan,
                    player_id=rec.player.id,
                    is_dgw=rec.score.is_dgw,
                    pacing=pacing,
                    forecast_change_pct=self.mv_forecasts.get(rec.player.id),
                    urgent=urgent,
                    alternative_gain=alternatives.get(rec.player.id),
                    data_grade=_grade_of(rec.score),
                    core_buy=str(rec.player.id) in core_buy_ids,
                )
                rec.recommended_bid = bid_rec.recommended_bid
            except Exception:
                rec.recommended_bid = rec.player.price

        for pair in trade_pairs:
            try:
                # Trade pairs get a synthetic sell plan so calculate_ep_bid
                # factors in the sell recovery when computing budget_ceiling.
                # Without this, budget_ceiling = current_budget + 0 which
                # caps the bid below asking price → recommended_bid=0 and
                # perfectly affordable trade pairs get silently dropped.
                from .scoring.models import SellPlan

                sell_recovery = int(pair.sell_player.market_value * INSTANT_SELL_PCT)
                synthetic_sell_plan = SellPlan(
                    players_to_sell=[],
                    total_recovery=sell_recovery,
                    net_budget_after=bid_budget + sell_recovery - pair.buy_player.price,
                    is_viable=True,
                    ep_impact=0.0,
                    reasoning="Trade pair sell recovery",
                )
                bid_rec = self.bidding.calculate_ep_bid(
                    asking_price=pair.buy_player.price,
                    market_value=pair.buy_player.market_value,
                    expected_points=pair.buy_score.expected_points,
                    marginal_ep_gain=pair.ep_gain,
                    confidence=0.7,
                    current_budget=bid_budget,
                    sell_plan=synthetic_sell_plan,
                    player_id=pair.buy_player.id,
                    is_dgw=pair.buy_score.is_dgw,
                    pacing=pacing,
                    forecast_change_pct=self.mv_forecasts.get(pair.buy_player.id),
                    urgent=urgent,
                    alternative_gain=alternatives.get(pair.buy_player.id),
                    data_grade=_grade_of(pair.buy_score),
                    core_buy=str(pair.buy_player.id) in core_buy_ids,
                )
                pair.recommended_bid = bid_rec.recommended_bid
            except Exception:
                pair.recommended_bid = pair.buy_player.price

        lineup_map = engine.select_lineup(squad_scores)

        # Mark uncontested buy recommendations (no competitor owns them)
        for rec in buy_recs:
            rec.metadata = getattr(rec, "metadata", {}) or {}
            rec.metadata["uncontested"] = rec.player.id not in competitor_player_ids
        for pair in trade_pairs:
            pair.metadata = getattr(pair, "metadata", {}) or {}
            pair.metadata["uncontested"] = pair.buy_player.id not in competitor_player_ids

        return {
            "buy_recs": buy_recs,
            "trade_pairs": trade_pairs,
            "sell_recs": sell_recs,
            "squad_scores": squad_scores,
            "lineup_map": lineup_map,
            "budget": current_budget,
            # The allowance the recs above were built with (services/budget):
            # the wallet plus the permitted debt, and that net of open offers.
            "buying_power": bid_budget,
            "spendable_budget": power.spendable,
            "squad_size": squad_size,
            # Whether the buy recs above were built with the relaxed emergency
            # filters -- true only for a short squad inside the emergency
            # window (services/emergency_window.py).
            "emergency": is_emergency,
            "squad_players": squad_player_map,
            "market_players": market_player_map,
            "market_scores": {s.player_id: s for s in market_scores},
            "competitor_player_ids": competitor_player_ids,
            "urgent": urgent,
            "alternative_gains": alternatives,
            # The buys that would enter the core book: bid to win, and the
            # gate (`_build_buy_gate`) reads the same set for the ceiling.
            "core_buy_ids": core_buy_ids,
            # REH-85: surfaced so get_ep_recommendations_with_trends can reuse
            # this session's context instead of rebuilding it — a rebuild
            # would mean a second get_my_bids call and could yield a
            # different reserve within one session.
            "pacing": pacing,
            # Surfaced for matchday reconciliation (REH-20). Reconciliation
            # needs raw performance dicts to read past actual points (`p`,
            # `mdst`, `md`); piggybacking on the EP pipeline's existing
            # fetch avoids a second round-trip.
            "squad_performance": squad_performance,
            # G1 Task 4: raw payloads the session already fetched, so the
            # store can persist them without a second API call.
            "market_payload": market_payload,
            "ranking_payload": ranking_payload,
            "competitor_squads": competitor_squads,
        }

    def get_ep_recommendations_with_trends(
        self, league, *, days_until_match: int | None | object = _UNSET
    ) -> dict:
        """get_ep_recommendations + trend-aware bid calculation.

        Fetches market-value trend for each buy rec / trade pair and recomputes
        the EP bid with trend_change_pct populated. Without this, every EP bid
        gets the `*= 0.6` conservative penalty from `calculate_ep_bid`.

        ``days_until_match`` is passed through to `get_ep_recommendations`,
        which decides from it whether a short squad is an emergency today.
        """
        result = self.get_ep_recommendations(league, days_until_match=days_until_match)
        # The same allowance the first pass bid with, not the raw wallet --
        # otherwise this recompute would cap every bid at the wallet again.
        current_budget = int(result.get("buying_power", result.get("budget", 0)))
        # REH-85: reuse the context built inside get_ep_recommendations rather
        # than rebuilding it here — a rebuild would be a second get_my_bids
        # call and could produce a different reserve within one session.
        pacing = result.get("pacing")

        # League-level competitor context: checked once per session so all bids
        # in this run share the same "is the league aggressive today?" signal.
        has_whales = False
        if self.activity_feed_learner is not None:
            try:
                has_whales = self.activity_feed_learner.has_aggressive_competitors()
            except Exception:
                has_whales = False

        for rec in result.get("buy_recs", []):
            try:
                trend = self.trend_service.get_trend(
                    rec.player.id, rec.player.market_value, league.id
                )
                rec.metadata = rec.metadata or {}
                rec.metadata["trend_7d_pct"] = trend.trend_7d_pct
                rec.metadata["trend_14d_pct"] = trend.trend_14d_pct
                rec.metadata["momentum"] = trend.momentum
                rec.metadata["offer_count"] = rec.player.offer_count

                # Floor confidence at 0.7 to match the non-trend path so a
                # player with few recorded games doesn't produce a *lower*
                # bid here than in the plain EP pipeline. Data-quality gaps
                # already penalize the EP score upstream (grade F halving).
                bid_rec = self.bidding.calculate_ep_bid(
                    asking_price=rec.player.price,
                    market_value=rec.player.market_value,
                    expected_points=rec.score.expected_points,
                    marginal_ep_gain=rec.marginal_ep_gain,
                    confidence=max(0.7, min(1.0, rec.score.data_quality.games_played / 10.0)),
                    current_budget=current_budget,
                    sell_plan=rec.sell_plan,
                    player_id=rec.player.id,
                    trend_change_pct=trend.trend_7d_pct,
                    offer_count=rec.player.offer_count,
                    has_aggressive_competitors=has_whales,
                    is_dgw=rec.score.is_dgw,
                    pacing=pacing,
                    forecast_change_pct=self.mv_forecasts.get(rec.player.id),
                    urgent=bool(result.get("urgent", False)),
                    alternative_gain=result.get("alternative_gains", {}).get(rec.player.id),
                    data_grade=_grade_of(rec.score),
                    last_move_pct=_last_move(trend, emergency=bool(result.get("emergency"))),
                    core_buy=str(rec.player.id) in (result.get("core_buy_ids") or ()),
                )
                rec.recommended_bid = bid_rec.recommended_bid
            except Exception:
                pass  # Keep original bid if trend fetch fails

        for pair in result.get("trade_pairs", []):
            try:
                trend = self.trend_service.get_trend(
                    pair.buy_player.id, pair.buy_player.market_value, league.id
                )
                pair.metadata = pair.metadata or {}
                pair.metadata["trend_7d_pct"] = trend.trend_7d_pct
                pair.metadata["offer_count"] = pair.buy_player.offer_count

                from .scoring.models import SellPlan

                sell_recovery = int(pair.sell_player.market_value * INSTANT_SELL_PCT)
                synthetic_sell_plan = SellPlan(
                    players_to_sell=[],
                    total_recovery=sell_recovery,
                    net_budget_after=current_budget + sell_recovery - pair.buy_player.price,
                    is_viable=True,
                    ep_impact=0.0,
                    reasoning="Trade pair sell recovery",
                )
                bid_rec = self.bidding.calculate_ep_bid(
                    asking_price=pair.buy_player.price,
                    market_value=pair.buy_player.market_value,
                    expected_points=pair.buy_score.expected_points,
                    marginal_ep_gain=pair.ep_gain,
                    confidence=0.7,
                    current_budget=current_budget,
                    sell_plan=synthetic_sell_plan,
                    player_id=pair.buy_player.id,
                    trend_change_pct=trend.trend_7d_pct,
                    offer_count=pair.buy_player.offer_count,
                    has_aggressive_competitors=has_whales,
                    is_dgw=pair.buy_score.is_dgw,
                    pacing=pacing,
                    forecast_change_pct=self.mv_forecasts.get(pair.buy_player.id),
                    urgent=bool(result.get("urgent", False)),
                    alternative_gain=result.get("alternative_gains", {}).get(pair.buy_player.id),
                    data_grade=_grade_of(pair.buy_score),
                    last_move_pct=_last_move(trend, emergency=bool(result.get("emergency"))),
                    core_buy=str(pair.buy_player.id) in (result.get("core_buy_ids") or ()),
                )
                pair.recommended_bid = bid_rec.recommended_bid
            except Exception:
                pass

        return result

    # ------------------------------------------------------------------
    # Profit flip discovery (buy low, sell high short-hold)
    # ------------------------------------------------------------------

    def _core_buy_ids(
        self, squad: list, squad_scores: list, candidates: list[tuple]
    ) -> frozenset[str]:
        """The candidates that would enter the core book (`services/books.core_buy`).

        ``candidates`` are ``(player, released_player_id)``: a trade pair's
        sale leaves the squad before the buy is judged. Appearances come from
        one `player_ranks` read; a failing read, or the rule off, marks nobody
        — every buy is then bid as before, never more aggressively.
        """
        settings = self.settings
        if not candidates or not bool(getattr(settings, "core_bid_enabled", False)):
            return frozenset()
        try:
            from .services.books import Holding, core_buy
            from .store.league_store import LeagueStore

            ep_by_id = {str(s.player_id): float(s.expected_points) for s in squad_scores or []}

            def holding(p) -> Holding:
                avg = getattr(p, "average_points", None)
                return Holding(
                    player_id=str(p.id),
                    market_value=int(getattr(p, "market_value", 0) or 0),
                    expected_points=ep_by_id.get(str(p.id), 0.0),
                    avg_points=float(avg) if avg else None,
                )

            ids = [str(p.id) for p, _ in candidates]
            ranks = LeagueStore().position_ranks(ids)
            held = [holding(p) for p in squad]
            marked = set()
            for player, released in candidates:
                pid = str(player.id)
                if core_buy(
                    holding(player),
                    [h for h in held if h.player_id != released],
                    size=int(getattr(settings, "core_book_size", 6)),
                    appearances=(ranks.get(pid) or {}).get("appearances"),
                    min_appearances=int(getattr(settings, "core_bid_min_appearances", 5)),
                ):
                    marked.add(pid)
        except Exception:
            logger.warning("core buys unavailable — every buy bid as trading", exc_info=True)
            return frozenset()
        if marked:
            logger.info("core buys: %s", sorted(marked))
        return frozenset(marked)

    def _rank_refusals(self, players: dict, *, exempt: bool) -> dict[str, str]:
        """Market players the rank-sell rule would sell, refused as buys.

        The same floor and minimum appearances as the sell loop, so the two
        sides cannot disagree about who is worth holding. Exempt when the squad
        needs a body before kickoff (urgent or emergency); a failing store read
        refuses nobody.
        """
        settings = self.settings
        if (
            exempt
            or not players
            or not getattr(settings, "buy_rank_guard_enabled", False)
            or not getattr(settings, "sell_rank_enabled", False)
        ):
            return {}
        try:
            from .services.rank_sell import buy_rank_refusals
            from .store.league_store import LeagueStore

            ranks = LeagueStore().position_ranks([str(pid) for pid in players])
            refused = buy_rank_refusals(
                players,
                ranks,
                floor=int(settings.sell_rank_floor),
                min_appearances=int(settings.sell_rank_min_appearances),
            )
        except Exception:
            logger.warning(
                "position ranks unavailable — the buy rank guard refuses nobody", exc_info=True
            )
            return {}
        for player_id, why in refused.items():
            logger.info("buy rank guard: refused player=%s | %s", player_id, why)
        return refused

    def _sell_plan_protected_ids(self, squad_ids: list[str]) -> frozenset[str]:
        """The squad players a sell plan may not sell: the rank rule's holds.

        Read from `player_ranks` through the league store, best-effort — a
        failing read protects nobody, which is the pre-2026-10-07 behaviour.
        """
        if not squad_ids or not getattr(self.settings, "sell_rank_enabled", False):
            return frozenset()
        try:
            from .services.rank_sell import rank_hold_ids
            from .store.league_store import LeagueStore

            ranks = LeagueStore().position_ranks([str(pid) for pid in squad_ids])
            held = rank_hold_ids(
                ranks,
                floor=int(self.settings.sell_rank_floor),
                min_appearances=int(self.settings.sell_rank_min_appearances),
            )
            if held:
                logger.info(
                    "sell plans: %d rank-held player(s) protected: %s", len(held), sorted(held)
                )
            return frozenset(held)
        except Exception:
            logger.warning("position ranks unavailable — sell plans protect nobody", exc_info=True)
            return frozenset()

    def _flip_gate_reason(self, days_until_match: int | None) -> str | None:
        """Why no flip should be opened now (calendar or market drift), or None."""
        from .services.flip_window import flip_gate_reason

        drift = None
        if getattr(self.settings, "flip_market_drift_gate", True):
            try:
                from .store.league_store import LeagueStore

                drift = LeagueStore().market_drift(
                    nights=int(getattr(self.settings, "flip_market_drift_nights", 3))
                )
                if drift is not None:
                    logger.info("market drift: median %+.2f%% a night", drift)
            except Exception:
                logger.warning(
                    "market drift unavailable — the flip window stays open", exc_info=True
                )
                drift = None
        gate = flip_gate_reason(
            days_until_match=days_until_match,
            market_drift_pct=drift,
            max_days_to_kickoff=int(getattr(self.settings, "flip_max_days_to_kickoff", 10)),
            drift_min_pct=0.0,
        )
        if gate is not None:
            return gate
        # The drawdown breaker: realised flip losses over the last days.
        if self.bid_learner is not None:
            from .services.flip_breaker import breaker_reason

            days = int(getattr(self.settings, "flip_breaker_days", 14))
            try:
                realised = self.bid_learner.flip_realised_since(time.time() - days * 86_400)
            except Exception:
                logger.warning("flip breaker: realised P&L unreadable — not tripped", exc_info=True)
                realised = None
            return breaker_reason(
                realised,
                loss_limit_eur=int(getattr(self.settings, "flip_breaker_loss_eur", 10_000_000)),
                days=days,
            )
        return None

    def find_profit_opportunities(self, league: League) -> list:
        """Find short-hold profit flip candidates (buy low, sell high).

        Uses matchday timing to scale down debt capacity when the match is near
        (need liquid budget at kickoff to avoid the zero-points penalty).
        """
        from .profit_trader import ProfitTrader

        market = self.api.get_market(league)
        kickbase_market = [p for p in market if p.is_kickbase_seller()]

        team_info = self.api.get_team_info(league)
        current_budget = team_info.get("budget", 0)
        team_value = team_info.get("team_value", 0)

        if team_value == 0:
            squad = self.api.get_squad(league)
            team_value = sum(player.market_value for player in squad)

        max_debt = int(team_value * (self.settings.max_debt_pct_of_team_value / 100))
        total_buying_power = current_budget + max_debt

        days_until_match = self.get_days_until_match(league)

        # The window (2026-10-07): no new flip into a break or a falling
        # market. `services/flip_window` holds the rule; an unreadable drift
        # closes nothing.
        gate = self._flip_gate_reason(days_until_match)
        if gate is not None:
            console.print(f"[dim]No new flips — {gate}[/dim]")
            logger.info("flip window closed: %s", gate)
            return []

        # Scale flip budget by matchday proximity — we need to be liquid at kickoff
        if days_until_match is None:
            flip_budget = current_budget + int(max_debt * 0.75)
        elif days_until_match <= 2:
            flip_budget = max(0, current_budget)  # No debt close to match
        elif days_until_match <= 4:
            flip_budget = current_budget + int(max_debt * 0.5)
        else:
            flip_budget = total_buying_power  # Full capacity when match is far

        player_trends = {
            p.id: self.trend_service.get_trend(p.id, p.market_value, league.id).to_dict()
            for p in kickbase_market[:50]
        }

        profit_trader = ProfitTrader(
            min_profit_pct=8.0,
            max_hold_days=7,
            max_risk_score=60.0,
            max_overpay_pct=self.settings.max_flip_overpay_pct,
            require_rising_trend=self.settings.flip_buys_require_rising_trend,
            min_last_move_pct=float(getattr(self.settings, "flip_min_last_move_pct", 0.0)),
            max_decel_ratio=float(getattr(self.settings, "flip_max_decel_ratio", 0.0)),
            entry_rules=flip_entry_rules(self.settings),
        )

        max_opps = 5 if flip_budget < current_budget else 10
        return profit_trader.find_profit_opportunities(
            market_players=kickbase_market,
            current_budget=flip_budget,
            player_trends=player_trends,
            max_opportunities=max_opps,
            team_value=team_value,
            max_debt_pct=self.settings.max_debt_pct_of_team_value,
            player_forecasts=self.mv_forecasts,
        )

    # ------------------------------------------------------------------
    # Squad optimization (budget + size safety before gameday)
    # ------------------------------------------------------------------

    def optimize_squad_for_gameday(self, league: League):
        """Squad-size + negative-budget safety check before gameday.

        Uses EP scores (avg points) directly as the value signal — this is
        simpler and tighter than the legacy PlayerValue+matchup pipeline and
        avoids a second round of per-player API calls.
        """
        from .squad_optimizer import SquadOptimizer

        squad = self.api.get_squad(league)
        team_info = self.api.get_team_info(league)
        current_budget = team_info.get("budget", 0)
        days_until_gameday = self.get_days_until_match(league)

        # Use avg_points as the ranking signal. This is good enough for
        # size/budget safety — we're picking who to drop from a bench, not
        # computing a precise best-11.
        player_values = {p.id: float(p.average_points or 0) for p in squad}

        optimizer = SquadOptimizer(
            min_squad_size=self.settings.min_squad_size,
            max_squad_size=15,
        )
        return optimizer.optimize_squad(
            squad=squad,
            player_values=player_values,
            current_budget=current_budget,
            days_until_gameday=days_until_gameday,
        )
