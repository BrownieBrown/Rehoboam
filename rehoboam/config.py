"""Configuration management for Rehoboam"""

from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Minimum required players per position for a valid starting 11
# Beyond these minimums, any position can be used to fill remaining spots
POSITION_MINIMUMS = {
    "Goalkeeper": 1,
    "Defender": 3,
    "Midfielder": 2,
    "Forward": 1,
}

# Minimum value score improvement to consider a market player a significant upgrade
# over an existing squad player
MIN_UPGRADE_THRESHOLD = 10.0

# Maximum lineup probability (1-5) to consider buying a player.
# 1 = starter, 2 = rotation, 3 = bench; 4+ = unlikely to play
MAX_LINEUP_PROB_FOR_BUY = 3

# League rule for 26/27: at most three players from any one Bundesliga club.
# This is a HARD rule set by the league, not a tuning knob — a squad that
# breaks it is illegal, so it is a module constant rather than a Settings
# field that could be relaxed from .env by accident.
MAX_PLAYERS_PER_CLUB = 3

# Kickbase `st` values under which a player cannot be fielded: injured/out for
# weeks (1), injured (4), long-term injured (256) — the set
# `scoring/v2/availability.py` measured against live `stxt` on 2026-08-28
# (REH-105 found status 1 missing and a status-1 player at rank 1 on the buy
# board). One definition, read by the v2 availability model, the h2h
# projection (`h2h.py`) and the open-bid evaluator (`bid_evaluator.py`) — a
# bid is never held on a player the lineup would refuse, nor cancelled on a
# status the lineup would still field.
UNAVAILABLE_STATUSES: frozenset[int] = frozenset({1, 4, 256})

# Selling instantly to Kickbase returns the FULL market value.
#
# REH-51 asserted 0.95 in its plan and nothing ever checked it. Measured in
# REH-67 across all 151 real flips in `flip_outcomes`, joined to
# `player_mv_history` within a day of the sale: the sell/MV ratio has a hard
# mode of 41 rows at exactly 1.00 and ZERO rows at 0.95 (2 anywhere in
# 0.94-0.96). A 5% haircut would leave a cluster at 0.95; there is none. Ratios
# above 1.00 are sales to other managers at a premium, a different channel.
# `api.sell_player_instant` documents the same: "sell instantly to Kickbase at
# market value".
#
# It lives here, not in `replay/`, so the replay and the live path cannot drift
# apart: REH-67 corrected the replay and left seven live sites on 0.95 for a
# season (REH-79). Understating recovery is NOT harmlessly conservative --
# trade pairs compute `net_cost = bid - sell_recovery`, so it inflates every
# pair's net cost and rejects upgrades the bot can afford, and
# `bidding_strategy.calculate_ep_bid` derives `budget_ceiling` from it.
#
# It does not weaken the kickoff guard. `services/execution.py`'s REH-11 block
# tests `(current_budget - price) < 0` against ACTUAL budget and ignores sell
# recovery entirely, because buy-first-sell-after means the sale has not
# happened when the bid is placed. That protection is independent of this
# number.
INSTANT_SELL_PCT = 1.0


# Find .env file - look in current directory first, then in home directory
def find_env_file() -> Path:
    """Find the .env file in current directory or user's home directory"""
    # Check current directory
    current_dir_env = Path.cwd() / ".env"
    if current_dir_env.exists():
        return current_dir_env

    # Check home directory for .rehoboam.env
    home_env = Path.home() / ".rehoboam.env"
    if home_env.exists():
        return home_env

    # Default to current directory (will use environment variables only if not found)
    return current_dir_env


class Settings(BaseSettings):
    """Application settings loaded from environment variables"""

    model_config = SettingsConfigDict(
        env_file=find_env_file(),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # KICKBASE Credentials
    kickbase_email: str = Field(..., repr=False, description="KICKBASE account email")
    kickbase_password: str = Field(..., repr=False, description="KICKBASE account password")

    # Trading Configuration
    min_sell_profit_pct: float = Field(
        default=15.0,
        description="Minimum profit percentage to trigger a sell (raised to keep winners longer)",
    )
    max_loss_pct: float = Field(
        default=-15.0,
        description="Maximum loss percentage before triggering sell (relaxed — daily fluctuations of 3-10% are normal)",
    )
    # REH-71. Both default True, which is the behaviour that shipped before
    # these switches existed — they are a control surface, not a decision.
    #
    # REH-71 originally set both False, arguing that flipping is structurally
    # unprofitable because every round trip pays an 11.7% toll. That argument
    # was withdrawn: the 1.117x mean transaction price was measured on
    # manager-to-manager transfers, but the bot only flips is_kickbase_seller()
    # listings (trader.py), where price IS market value and instant sell
    # returns 1.00x (REH-67). A Kickbase-sourced round trip has no structural
    # toll. The league's top two managers finished 1st and 2nd on points AND on
    # transfer profit (+EUR 130.8M and +EUR 164.7M) against our -EUR 55.3M, so
    # our loss is a selection failure, not proof the channel cannot pay.
    #
    # Diagnosing that failure is REH-75; reconstructing what the winners did is
    # REH-72. Turn either switch off from .env if the bleeding needs stopping
    # before those land.
    enable_flip_buys: bool = Field(
        default=True,
        description="Buy players for expected appreciation rather than expected points",
    )
    # Scope note: this switches off profit-taking and loss-cutting only. The
    # dead-weight release inside the same phase (dumping a position-saturated
    # bench player to free a squad slot for a points upgrade) keeps running —
    # it serves points, not profit, and was never part of what REH-71 measured.
    enable_profit_sells: bool = Field(
        default=True,
        description="Take profit / cut losses on squad players against their cost basis",
    )
    min_buy_value_increase_pct: float = Field(
        default=10.0,
        description="Minimum market value increase to consider buying",
    )
    min_value_score_to_buy: float = Field(
        default=55.0,
        description="Minimum value score (0-100) to consider buying a player (raised for quality-first strategy)",
    )

    # Budget Management
    max_player_cost: int = Field(
        default=5_000_000,
        description="Maximum amount to spend on a single player",
    )
    reserve_budget: int = Field(
        default=1_000_000,
        description="Always keep this much in reserve",
    )
    max_debt_pct_of_team_value: float = Field(
        default=60.0,
        description="Maximum debt allowed as % of team value (can go negative up to this)",
    )
    core_book_enabled: bool = Field(
        default=True,
        description=(
            "Debt may only be taken where the non-core holdings could repay it, and the "
            "locked-window recovery sells the core last (services/books.py; Raum, 2026-10-28)."
        ),
    )
    core_book_size: int = Field(
        default=6,
        ge=0,
        le=15,
        description=(
            "How many players form the core the debt is never repaid with. 6 is the "
            "leaders' median count of 28-day+ holds (2026-11-01: 4-7)."
        ),
    )
    core_bid_enabled: bool = Field(
        default=True,
        description=(
            "A buy that would enter the core book is bid to win (2026-11-03): at least "
            "CORE_BID_QUANTILE of the band's winning premiums, no break-even cap, the "
            "must-have ceiling without the price band. Env: CORE_BID_ENABLED."
        ),
    )
    core_bid_quantile: float = Field(
        default=0.75,
        ge=0.0,
        le=0.95,
        description=(
            "The win-curve point a core buy bids at least. p75 wins about three in four "
            "listings in its band (+17.5% at 15m+ on 2026-11-03). Env: CORE_BID_QUANTILE."
        ),
    )
    core_bid_max_quantile: float = Field(
        default=0.90,
        ge=0.0,
        le=0.99,
        description=(
            "A core buy bids at most this point of the band's winning premiums — the "
            "one cap above its value bid, since it skips the band and break-even caps "
            "(Rohr, 2026-11-03: +33.5%). Env: CORE_BID_MAX_QUANTILE."
        ),
    )
    core_bid_min_appearances: int = Field(
        default=5,
        ge=1,
        description=(
            "Matches a candidate's points per appearance must rest on before it can "
            "make him a core buy. Env: CORE_BID_MIN_APPEARANCES."
        ),
    )

    # Squad Management Safeguards
    min_squad_size: int = Field(
        default=13,
        description=(
            "NOT YET ENFORCED — sell floor only, and nothing currently reads "
            "this to stop a sell (SquadOptimizer assigns it and never checks "
            "it; wiring an actual sell-side guard is week-4 work). Set to 11 "
            "(a full lineup) + 2 injury cover, which also leaves exactly 2 "
            "open bid slots under Kickbase's 15-player cap. Does NOT drive "
            "emergency-buy triggering: comparing raw headcount to a floor above "
            "11 flags perfectly fieldable 11-12 player squads as emergencies "
            "(fired on 93% of last season's sessions once tried). The emergency "
            "trigger is a separate, position-aware fieldability check — see "
            "formation.can_fill_starting_eleven — decoupled from this value."
        ),
    )
    emergency_fill_days: int = Field(
        default=1,
        ge=0,
        description=(
            "The emergency fill -- the 'buy almost anything' path for a squad "
            "that cannot field a legal eleven -- may only spend this many days "
            "before kickoff or closer (an unknown schedule always counts). "
            "Earlier than that the ordinary trading phases close the slot with "
            "players that pass the ordinary bars at ordinary bids. 2026-09-22: "
            "ten players, seventeen days to kickoff, and the fill bought a "
            "falling non-starter at +overbid. See services/emergency_window.py."
        ),
    )
    min_upgrade_value_score_diff: float = Field(
        default=15.0,
        description="Minimum value score difference to consider a replacement an upgrade",
    )

    # EP-First Settings
    #
    # These are on the v2 scale: REAL Kickbase matchday points, not the old
    # 0-100 index. Every value below is a PRE-SEASON ESTIMATE awaiting
    # live-market validation. `derive-thresholds` measured n=0 on 2026-07-31
    # because no purchasable listings exist before the season opens
    # (2026-08-28), so the numbers come instead from a controller measurement
    # over the full 473-player universe scored against a synthetic mid-table
    # 15-man squad: marginal-gain p50 43.1, p70 52.6, p85 69.3, with 309 of
    # 473 candidates showing a positive gain.
    #
    # Re-run `rehoboam derive-thresholds` once the market repopulates and tune
    # these in `.env` — they are Settings fields precisely so the first real
    # evidence, which arrives mid-season, does not require a new build.
    min_expected_points_to_buy: float = Field(
        default=35.0,
        description=(
            "Minimum ABSOLUTE expected points (real points) to consider buying a "
            "player. Set from the v2 EP median of 34.8 measured 2026-07-31, "
            "preserving the original intent of 'do not buy a player who is not at "
            "least mid-table'. Pre-season estimate awaiting live-market validation."
        ),
    )
    max_flip_overpay_pct: float = Field(
        default=1.0,
        ge=0.0,
        description=(
            "Most a flip buy may pay above the player's market value, as a "
            "percentage. A flip is bought to be sold, so anything paid over "
            "market value has to be earned back before the trade breaks even. "
            "Measured over 151 real flips the strategy lost EUR 55.3M at a 28% "
            "win rate, and the losses concentrated in the larger trades "
            "(EUR -67.1M over the 84 flips of EUR 5M or more). Buying at or "
            "near market value removes the part of that loss which was simply "
            "overpaying at entry."
        ),
    )
    flip_hold_respects_matchday: bool = Field(
        default=False,
        description=(
            "REH-109: cap a flip's hold at the next kickoff. Off, because the "
            "premise was false — Kickbase locks the eleven at kickoff and squad "
            "changes land on the next matchday, so holding through a match "
            "costs no points. It was also expensive: within rising-trend "
            "entries the 1-3 day holds it forced won 13% and lost EUR 9.67m, "
            "while 22d+ holds won 67% and made EUR 26.85m. True restores the "
            "old behaviour without a deploy."
        ),
    )
    flip_exit_on_turn: bool = Field(
        default=True,
        description=(
            "Sell a marked flip the morning after the first night its value "
            "does not rise, and hold for the run while it does — instead of "
            "a fixed target. Measured 2026-10-07: the turn exit captured 82% "
            "of the peak gain on 48 runs; the three nights after a run cost "
            "a median -13.7%. The stop-loss stays as the floor. Env: FLIP_EXIT_ON_TURN."
        ),
    )
    flip_max_days_to_kickoff: int = Field(
        default=10,
        description=(
            "No new flip when the next kickoff is further away than this: a "
            "long gap is an international break, and the market drifts down "
            "through it (October 2026: about -7% cap-weighted over twelve "
            "nights). Env: FLIP_MAX_DAYS_TO_KICKOFF."
        ),
    )
    flip_market_drift_gate: bool = Field(
        default=True,
        description=(
            "No new flip while the market's median nightly move over the last "
            "FLIP_MARKET_DRIFT_NIGHTS readings is negative. Env: FLIP_MARKET_DRIFT_GATE."
        ),
    )
    flip_market_drift_nights: int = Field(
        default=3,
        description="How many nightly readings the market-drift gate reads. Env: FLIP_MARKET_DRIFT_NIGHTS.",
    )
    flip_max_fraction_of_float: float = Field(
        default=0.34,
        description=(
            "A flip may be at most this share of the float (free cash plus what "
            "is parked in marked flips; a negative wallet is no float). Measured "
            "68% wins, median +10.9%, p25 -5.5%: a fractional-Kelly stake. "
            "Env: FLIP_MAX_FRACTION_OF_FLOAT."
        ),
    )
    flip_first_fraction_of_float: float = Field(
        default=0.60,
        description=(
            "With no flip open, the first one may take this share of the float "
            "instead of FLIP_MAX_FRACTION_OF_FLOAT (only ever widens it). With "
            "nothing open the float is the bare wallet, and 34% of it sat below "
            "every 5m+ starter the momentum entry passes (2026-11-01..03: eight "
            "rising candidates, all refused). Env: FLIP_FIRST_FRACTION_OF_FLOAT."
        ),
    )
    flip_max_open: int = Field(
        default=3,
        description="At most this many flips open at once (held plus pending bids). Env: FLIP_MAX_OPEN.",
    )
    flip_breaker_loss_eur: int = Field(
        default=10_000_000,
        description=(
            "No new flips once realised flip losses over FLIP_BREAKER_DAYS reach "
            "this. Env: FLIP_BREAKER_LOSS_EUR."
        ),
    )
    flip_breaker_days: int = Field(
        default=14, description="The breaker's window in days. Env: FLIP_BREAKER_DAYS."
    )
    flip_min_last_move_pct: float = Field(
        default=0.5,
        description=(
            "A flip's last nightly move must be at least this (percent): a rise "
            "that slowed to nothing is a run at its end. Env: FLIP_MIN_LAST_MOVE_PCT."
        ),
    )
    flip_max_decel_ratio: float = Field(
        default=0.5,
        description=(
            "No flip when the last nightly move is below this share of the move "
            "before it (a rise that halved overnight). 0 turns it off. "
            "Env: FLIP_MAX_DECEL_RATIO."
        ),
    )
    flip_entry_momentum_enabled: bool = Field(
        default=True,
        description=(
            "Judge flip entries on the three-night move (services/flip_entry) instead of "
            "the 14-day trend and the 20-point average floor, which pass a run only once "
            "it is over (2026-11-01: they dropped 70 of 115 good listings)."
        ),
    )
    flip_min_3d_move_pct: float = Field(
        default=5.0,
        description="Momentum entry: the three-night move a flip needs, in percent.",
    )
    flip_expected_gain_pct: float = Field(
        default=15.0,
        description=(
            "Momentum entry: the appreciation a flip is priced on (October 2026 median "
            "of the signal, +16.9%). The turn exit decides the sale, not this."
        ),
    )
    flip_starter_band_from: int = Field(
        default=5_000_000,
        description="Momentum entry: from this market value a flip needs lineup code 1-2.",
    )
    flip_max_market_value: int = Field(
        default=15_000_000,
        description="Momentum entry: no flip at or above this market value.",
    )
    flip_buys_require_rising_trend: bool = Field(
        default=True,
        description=(
            "Only flip-buy a player whose market value is already rising. The "
            "alternative branches were all bets on mean reversion — a stable "
            "performer, a dip inside an uptrend, a recovery signal, or a "
            "high-quality player more than 25% below peak. Each is a "
            "prediction that the market is wrong, and across 151 flips those "
            "predictions lost money. A rising trend is the one case where the "
            "market is already moving our way and the trade needs no "
            "contrarian call to work."
        ),
    )
    min_ep_upgrade_threshold: float = Field(
        default=25.0,
        description=(
            "Minimum MARGINAL EP gain (real points) for a market player to count as "
            "an upgrade at all. Re-derived 2026-08-24 against the live market with "
            "the refitted scorer: p50 21.5, p70 23.9, p85 26.1, p95 88.2 over 16 "
            "positive candidates. 25.0 sits just under p85, so roughly the top "
            "fifth of what the market actually offers can qualify. The previous "
            "40.0 was a pre-season estimate taken against a synthetic squad when "
            "no purchasable listings existed; it sat ABOVE p85, so it rejected 14 "
            "of 19 real candidates and left the squad at 11/15 with EUR 62M idle. "
            "Note marginal gain is "
            "relative to YOUR squad: a strong squad finds fewer improvements, so "
            "this gets harder to clear as the season goes well."
        ),
    )
    target_ep_bar: float = Field(
        default=0.0,
        description=(
            "Absolute expected points a market player must reach to count as a "
            "target worth a squad slot, independent of marginal gain against the "
            "current squad. 0.0 disables the bar and preserves pre-2026-08-22 "
            "behaviour. Derive this from the measured marginal-gain and EP "
            "distributions via `rehoboam derive-thresholds` once the market has "
            "repopulated — it reported n=0 on 2026-07-31 and n=9 on 2026-08-22, "
            "neither of which is enough to set it from."
        ),
    )

    uncertain_start_multiplier: float = Field(
        default=0.5,
        description=(
            "How much of a player's start probability survives a Kickbase "
            "'uncertain' flag (status 2). 1.0 ignores the flag, 0.0 treats it as "
            "a hard block. Deliberately a haircut rather than a verdict: status 2 "
            "covers both a player returning to fitness and one falling out of "
            "favour. On 2026-08-22 it covered Fuehrich (market value +15.7% over "
            "30d, returning) and Stark (-36.0%, fading) simultaneously — the code "
            "alone cannot tell them apart. Injuries (status 4/256) are handled "
            "separately and are not affected by this knob."
        ),
    )

    max_status_age_days: float = Field(
        default=60.0,
        description=(
            "Discard a player's last-played availability status when it is older "
            "than this many days, falling back to the availability model's "
            "marginal prior. Must exceed the longest in-season gap (the winter "
            "break, roughly 30 days) and fall below the off-season gap (roughly "
            "90). Without it, the final matchday of the previous season drives "
            "availability for the whole of the next: on 2026-08-22 Pavlovic was "
            "scored P(start)=17% off an unused-sub appearance played 2026-05-16."
        ),
    )

    stale_availability_shrinkage_k: float = Field(
        default=20.0,
        description=(
            "Pseudo-count pulling a player's own played share toward the league "
            "prior when his last-played status is too old to use (REH-98). Once "
            "`max_status_age_days` discards the status, the fitted model returns "
            "the marginal prior — pre-season that is P(start)=56% for every "
            "player in the game, so EP carries no availability signal at all. "
            "This reweights it by the player's own share of matchdays on the "
            "pitch, downward only. Mirrors the fitted `availability_k`; raise it "
            "to weaken the correction, set it very high to disable."
        ),
    )

    # Sell more often when he is not a top player at his position (2026-09-24,
    # `services/rank_sell`). Rank = points per appearance among players who
    # have played this season, league-wide, per position (`player_ranks`).
    sell_rank_enabled: bool = Field(
        default=True,
        description="Sell a held player outside the top N at his position by points per appearance",
    )
    buy_rank_guard_enabled: bool = Field(
        default=True,
        description=(
            "Refuse a points buy the rank-sell rule would sell (same floor, "
            "same minimum appearances); off with SELL_RANK_ENABLED too. Exempt "
            "when the squad needs a player before kickoff."
        ),
    )
    sell_rank_floor: int = Field(
        default=30,
        description="The N: a held player ranked below this at his position is sold",
    )
    sell_rank_min_appearances: int = Field(
        default=2,
        description="Appearances a held player needs before his rank is trusted",
    )

    min_days_to_match_for_starter_swap: int = Field(
        default=3,
        description=(
            "Days before kickoff below which a trade pair may not sell a member "
            "of the best eleven. A pair sells before it bids -- Kickbase counts "
            "open bids toward the 15-player cap, so the sell is what frees the "
            "slot -- which makes the sell certain and the buy only a bid. Losing "
            "that auction leaves the starting eleven short until a later session "
            "refills it, so the swap is only worth risking while sessions remain "
            "before kickoff. Bench sells are unaffected: they cost nothing on the "
            "pitch. An unknown match date counts as no time. See REH-87."
        ),
    )

    # Bid tiers — the marginal-gain bands SmartBidding uses to size an overbid.
    # Fields rather than module constants so they can be re-tuned from `.env`
    # mid-season without shipping a build.
    bid_tier_must_have: float = Field(
        default=62.5,
        description=(
            "Marginal EP gain (real points) at or above which a candidate is a "
            "'must have'. Rounded from p85 = 69.3 measured 2026-07-31. Because "
            "marginal gain is measured against your own squad, this may rarely "
            "fire late in a successful season — the bot going quiet there is the "
            "design working, not a fault. Pre-season estimate."
        ),
    )
    bid_tier_strong_upgrade: float = Field(
        default=37.5,
        description=(
            "Marginal EP gain (real points) at or above which a candidate is a "
            "'strong upgrade'. Rounded from p70 = 52.6 measured 2026-07-31. "
            "Pre-season estimate awaiting live-market validation."
        ),
    )
    bid_full_commit_gain: float = Field(
        default=82.0,
        description=(
            "Marginal EP gain (real points) at which the bot will commit its "
            "maximum share of budget to a single signing. Set to p95 = 82.0 of "
            "the distribution measured 2026-07-31; anchoring here rather than at "
            "the observed maximum (176.2) keeps bid sizing discriminating across "
            "the bulk of real candidates instead of being stretched flat by one "
            "outlier. Pre-season estimate awaiting live-market validation."
        ),
    )
    bid_tier_solid_upgrade: float = Field(
        default=25.0,
        description=(
            "Marginal EP gain (real points) at or above which a candidate is a "
            "'solid upgrade'. Rounded from p50 = 43.1 measured 2026-07-31. "
            "Pre-season estimate awaiting live-market validation."
        ),
    )
    # Bid ceiling (REH-99). Replaces the flat `max_overbid_pct = 8.0`, which was
    # enforced only in safety_gate while SmartBidding sized bids against its own
    # 20%/30% caps — so Telegram offered buys the gate then refused.
    #
    # 8.0 came from REH-64's read that margin beyond ~8% bought no win rate. Two
    # things undermine it. The band table behind it is confounded: the bot bids
    # higher precisely when a player is contested, and contested players are
    # harder to win by construction. And the 12.2% round-trip toll it rests on is
    # flip economics — it only bites if you sell, while a held player amortises
    # the premium over 30+ matchdays. Measured against the 12 lost auctions
    # carrying `winning_overbid_pct`, a flat 8% would have won none of them.
    overbid_floor_eur: int = Field(
        default=250_000,
        description=(
            "Absolute euro headroom allowed above market value regardless of "
            "percentage, because a percentage is the wrong unit at the cheap end. "
            "Chiarodia (market value EUR 591,389) was lost to a winner paying "
            "EUR 156,085 over while an 8% cap held the bot to EUR 47,311 — a "
            "EUR 109k gap against a EUR 62M budget."
        ),
    )
    pacing_enabled: bool = Field(
        default=True,
        description=(
            "REH-85: reserve enough budget after each buy to make the moves still "
            "needed. One switch, so the whole behaviour can be reverted from .env "
            "without a deploy."
        ),
    )
    pacing_in_season_min_moves: int = Field(
        default=2,
        ge=0,
        description=(
            "Moves the reserve protects once the squad is full at 15/15, where "
            "there are no slots left to fill. A guess until the replay sweep "
            "settles it — see the REH-85 design doc."
        ),
    )
    pacing_window_days: int = Field(
        default=90,
        ge=0,
        description=(
            "Trailing window over manager_transfers used to measure what one "
            "further move costs. A move cost EUR 6.03m league-wide but EUR 10.8m "
            "in the 2026/27 pre-season, so this is measured, not hardcoded."
        ),
    )
    pacing_max_reserve_fraction: float = Field(
        default=0.5,
        ge=0.0,
        description=(
            "REH-101: hard ceiling on the reserve, as a fraction of current "
            "budget. REH-85 sized the reserve purely as moves x median move "
            "with nothing bounding it by money that exists, so it could demand "
            "more than the bot owns — and a constraint nothing can satisfy "
            "refuses every buy instead of degrading. 1.0 reproduces the "
            "unbounded REH-85 behaviour; 0.0 disables the reserve entirely."
        ),
    )
    pacing_min_spendable_moves: float = Field(
        default=1.0,
        ge=0.0,
        description=(
            "REH-107: moves of typical size the reserve must always leave "
            "affordable. Bounding the reserve by a fraction of budget (REH-101) "
            "keeps it affordable but stops it meaning a whole number of moves: "
            "live on 2026-08-28 it held EUR 10.86m for '2 further moves' at a "
            "EUR 12.5m median — 0.87 of one — and refused every upgrade above "
            "it while buying nothing later. 0.0 reproduces REH-101 exactly."
        ),
    )
    pacing_median_floor_eur: int = Field(
        default=3_000_000,
        ge=0,
        description=(
            "Floor under the measured median move price. A thin window would "
            "otherwise yield a near-zero reserve, silently disabling pacing "
            "exactly when there is least evidence."
        ),
    )
    watch_player_ids: str = Field(
        default="",
        description=(
            "Comma-separated Kickbase player ids to track toward affordability, "
            "reported in the daily summary's WATCH section (REH-119). For a "
            "season-long target the useful moment is not the bid refusal — it is "
            "seeing the gap close. Olise is 8329."
        ),
    )
    max_single_buy_pct_of_worth: float = Field(
        default=33.0,
        description=(
            "Kickbase's cap on one purchase, as a percentage of total worth "
            "(team value + budget). Discovered on 2026-09-02 when a EUR "
            "70,564,078 bid on Olise was refused with "
            "err 5050 ThirtyThreePercentRuleExceeded. It is Kickbase's number, "
            "not ours, and one rejection is not the same as knowing it — so it "
            "is a setting, not a constant. Note the trap: selling moves money "
            "from team value to budget, leaving worth and therefore the cap "
            "unchanged, so you cannot sell your way into an expensive player."
        ),
    )
    max_falling_trend_pct_to_buy: float = Field(
        default=-20.0,
        description=(
            "Steepest 7-day market-value fall a squad buy may still be proposed "
            "at. Measured over 21 proposals, four went out badly falling — Itten "
            "-27.0%, Stalmach -32.1%, Trimmel -20.1%, Ndiaye -19.5% — with the "
            "number printed and no warning. Deliberately looser than the "
            "overview's FALLING flag (-10%): a mild slide on a good player is a "
            "judgement call Marco should get to make, while a value in free-fall "
            "is usually the league pricing in an availability problem before we "
            "have seen it. Profit flips keep their own rules."
        ),
    )
    overbid_pct_marginal: float = Field(
        default=8.0,
        description=(
            "Overbid ceiling for a marginal candidate. Stays at REH-64's figure: "
            "these are churn candidates that genuinely pay the 12.2% round-trip toll."
        ),
    )
    overbid_pct_solid: float = Field(
        default=15.0,
        description="Overbid ceiling for a solid upgrade. Covers the observed Suzuki loss (+10.2%).",
    )
    overbid_pct_strong: float = Field(
        default=25.0,
        description="Overbid ceiling for a strong upgrade.",
    )
    # The win curve (2026-09-23): bid the premium the league's winners actually
    # paid in the player's price band, by tier, instead of a stack of typed
    # constants. Evidence: `rehoboam.transfer_premiums` (migration 024).
    bid_curve_enabled: bool = Field(
        default=True,
        description=(
            "Size the overbid from the league's winning premiums per price band "
            "(`services/win_curve.py`). Off, or when the store has too little "
            "evidence, the bidder falls back to its static stack."
        ),
    )
    bid_curve_lookback_days: int = Field(
        default=365,
        description="How far back the winning premiums are read; Kickbase keeps 365 days of MV.",
    )
    bid_curve_min_sample: int = Field(
        default=30,
        description=(
            "Priced buys a band needs before its own curve is trusted; a thinner "
            "band borrows the pooled curve, and a pooled curve thinner than this "
            "yields no curve at all."
        ),
    )
    bid_curve_bands: str = Field(
        default="0,5000000,15000000",
        description="Band lower bounds in euros the curve is read in.",
    )
    bid_curve_q_must_have: float = Field(
        default=0.75,
        description="Quantile of winning premiums a must-have bids at (beats 3 of 4 winners).",
    )
    bid_curve_q_strong: float = Field(
        default=0.50, description="Quantile a strong upgrade bids at (the median winner)."
    )
    bid_curve_q_solid: float = Field(default=0.25, description="Quantile a solid upgrade bids at.")
    bid_curve_urgency_days: int = Field(
        default=3,
        description=(
            "With the squad unable to field eleven and kickoff within this many "
            "days, every tier reads the win curve `bid_curve_urgency_bump` higher."
        ),
    )
    bid_curve_urgency_bump: float = Field(
        default=0.15, description="Quantile added to each tier's read when urgent (cap 0.95)."
    )
    bid_value_enabled: bool = Field(
        default=True,
        description=(
            "Choose the premium that maximises expected value: the win share at "
            "that premium times the gain over the next-best candidate, priced at "
            "what the league pays per expected point (`services/value_bid.py`). "
            "Off, or without a usable price per point, the curve is read at the "
            "tier's quantile."
        ),
    )
    bid_value_min_r2: float = Field(
        default=0.3,
        description="Minimum r^2 of the price-on-points fit before its slope prices a bid.",
    )
    bid_forecast_enabled: bool = Field(
        default=True,
        description=(
            "Judge the premium against the market value after the next nightly "
            "update, using `mv_forecasts`; a falling forecast lowers the bid, a "
            "rising one changes nothing."
        ),
    )
    bid_curve_q_marginal: float = Field(
        default=0.0,
        description="Quantile a marginal candidate bids at: the cheapest winning bid, i.e. the floor.",
    )
    # The cost of winning (2026-09-23): the premium past which the median resale
    # in the band loses money (`services/profit_curve.py`, from
    # `rehoboam.transfer_outcomes`). Caps every tier below must-have; only ever
    # lowers a bid.
    bid_profit_cap_enabled: bool = Field(
        default=True,
        description="Cap non-must-have bids at the band's break-even premium.",
    )
    bid_profit_step_pct: float = Field(
        default=3.0, description="Width of the premium buckets the break-even is read in."
    )
    bid_profit_min_sample: int = Field(
        default=10,
        description="Resold buys a bucket needs before it can declare the crossing.",
    )
    overbid_price_bands: str = Field(
        default="",
        description=(
            "Price-band caps on the overbid ceiling, '<market value>:<max pct>' "
            "entries separated by commas, e.g. '5000000:35,15000000:20'. The "
            "band a market value falls in caps the tier percentage from above; "
            "it never raises one. Empty means off. `rehoboam derive-ceilings` "
            "proposes values from the auction ledger and refuses below 30 "
            "winners — paste its line here by hand after reading n. Why: the "
            "tiers size a bid by how much a player improves OUR eleven, but what "
            "wins depends on his price (2026-09-21: at 15m+ we bid +24–26%, "
            "winners paid a median of +9%)."
        ),
    )
    direction_check_enabled: bool = Field(
        default=True,
        description=(
            "Read the last nightly market-value move before a points buy "
            "(services/entry_direction): under DIRECTION_VETO_BELOW_MV a player "
            "who did not rise is not bid on unless the squad needs him before "
            "kickoff; up to DIRECTION_COST_BELOW_MV his expected resale "
            "shortfall is charged against the value bid."
        ),
    )
    direction_veto_below_mv: int = Field(
        default=5_000_000,
        description="Market value below which a buy after a non-rising night is refused.",
    )
    direction_cost_below_mv: int = Field(
        default=15_000_000,
        description="Market value below which a non-riser's resale shortfall is charged.",
    )
    direction_falling_drift_gap_pct: float = Field(
        default=9.0,
        description=(
            "Value-while-held gap between a 5-15m riser and faller (+10% vs "
            "+0.5-1%, both seasons, measured 2026-10-25), charged as a percent "
            "of market value."
        ),
    )
    overbid_pct_must_have: float = Field(
        default=35.0,
        description=(
            "Overbid ceiling for a must-have. Covers the contested band actually "
            "observed on lost auctions (Bitshiabu +32.1%, Vandevoordt +27.5%, "
            "Honorat +33.9%, Lemperle +33.2%). Deliberately below the runaway "
            "cheap-end winners (+102% to +385%) — that is the league overpaying, "
            "not the bot being outbid. Rests on 12 rows: re-tune as "
            "`auction_outcomes` fills."
        ),
    )

    # Auto Trading Limits
    auto_max_trades_normal: int = Field(
        default=10,
        description="Max trades per auto session in normal mode",
    )
    auto_max_trades_aggressive: int = Field(
        default=15,
        description="Max trades per auto session in aggressive mode",
    )

    # Wash-trade + churn guards
    wash_trade_block_hours: float = Field(
        default=168.0,  # 7 days
        description="Refuse to re-bid on a player we sold within this window",
    )
    min_hold_hours_before_sell: float = Field(
        default=48.0,
        description="Refuse to instant-sell a player held less than this (overridden when budget is critically negative)",
    )

    # Safety Settings
    dry_run: bool = Field(
        default=True,
        description="If True, simulate trades without executing them",
    )
    trading_mode: Literal["full", "lineup_only", "v3"] = Field(
        default="full",
        description=(
            "What a session may do. 'full' trades. 'lineup_only' sets the lineup, "
            "runs the emergency fill and the league's Top-5 forced sale, records "
            "learning, and skips every other sell and buy phase — the mode prod "
            "runs while the data foundation is rebuilt (spec 2026-09-11 §5). "
            "'v3' lets the frozen v3 configuration decide and trade "
            "(rehoboam/live/v3.py, ADR-0008..0013) in place of every legacy "
            "sell and buy phase, the debt recovery and the emergency fill. "
            "Env: TRADING_MODE."
        ),
    )

    database_url: str = Field(
        default="",
        repr=False,
        description=(
            "Supabase Postgres connection string through the TRANSACTION pooler "
            "(port 6543). Empty means the store is unconfigured; the store "
            "commands refuse to run. Never logged. Env: DATABASE_URL."
        ),
    )

    database_admin_url: str = Field(
        default="",
        repr=False,
        description=(
            "Connection string of the postgres admin role, used only by `rehoboam migrate` "
            "and `rehoboam db-bootstrap` (DDL and grants). Empty falls back to DATABASE_URL. "
            "Never logged. Env: DATABASE_ADMIN_URL."
        ),
    )

    supabase_url: str = Field(
        default="https://qznixprbyldatdjzorbq.supabase.co",
        description=(
            "The Supabase project's public API URL -- not a secret, the same value "
            "web/.env.example's NEXT_PUBLIC_SUPABASE_URL uses. `enrichment/images.py` builds "
            "the Storage endpoint from this instead of hardcoding it, so pointing at a "
            "different project (or a local Supabase) needs no code change. Env: SUPABASE_URL."
        ),
    )

    supabase_storage_key: str = Field(
        default="",
        repr=False,
        description=(
            "Write key for the public Supabase Storage bucket `kickbase`, in the project "
            "SUPABASE_URL names (spec 2026-09-18 player panel, task 10). Empty means the "
            "credential doesn't exist yet: `enrichment/images.sync_images` no-ops cleanly "
            "(zero network calls, nothing written) so this PR can merge and deploy before "
            "the owner creates the bucket and adds the key. Never logged. "
            "Env: SUPABASE_STORAGE_KEY."
        ),
    )

    ingest_stale_after_hours: float = Field(
        default=20.0,
        description=(
            "A player's status/performance/MV is refreshed by the ingestion when its last "
            "fetch is older than this. 20 h means twice-daily runs refresh everyone once a "
            "day and the second run only catches what the first could not. "
            "Env: INGEST_STALE_AFTER_HOURS."
        ),
    )
    ingest_status_stale_after_hours: float = Field(
        default=10.0,
        description=(
            "Status (injury + lineup probability) refreshes when older than this. 10 h "
            "means both daily runs (05:00 and 17:00 UTC) re-read every player, so each "
            "trading session sees a reading at most three hours old. "
            "Env: INGEST_STATUS_STALE_AFTER_HOURS."
        ),
    )
    ingest_deadline_seconds: float = Field(
        default=540.0,
        description="Ingestion stops cleanly after this many seconds (the Function has 600). "
        "Env: INGEST_DEADLINE_SECONDS.",
    )
    ingest_max_requests: int = Field(
        default=1500,
        description=(
            "Ingestion stops cleanly after this many Kickbase requests. "
            "Env: INGEST_MAX_REQUESTS."
        ),
    )
    ingest_mv_stale_after_hours: float = Field(
        default=144.0,
        description=(
            "MV series refresh when older than this (six days: they change slowly and "
            "cost one request per player). Env: INGEST_MV_STALE_AFTER_HOURS."
        ),
    )
    ingest_transfers_stale_after_hours: float = Field(
        default=168.0,
        description=(
            "Per-player transfer history refresh window (weekly). "
            "Env: INGEST_TRANSFERS_STALE_AFTER_HOURS."
        ),
    )
    understat_enabled: bool = Field(
        default=True,
        description=(
            "Fetch Understat's per-player Bundesliga xG/xA table into "
            "`understat_player_stats` once per `understat_stale_after_hours` (2026-10-08). "
            "Fitting data; nothing in trading reads it yet. Env: UNDERSTAT_ENABLED."
        ),
    )
    understat_stale_after_hours: float = Field(
        default=144.0,
        description=(
            "Understat refresh window (six days: season totals move once a matchday). "
            "Env: UNDERSTAT_STALE_AFTER_HOURS."
        ),
    )
    predicted_xi_days_before: float = Field(
        default=7.0,
        description=(
            "Fetch ligainsider's predicted elevens when the next matchday's first kickoff "
            "is within this many days — every ingestion run between two rounds, so the "
            "Monday–Wednesday trading sessions have a verdict too (Kickbase's own code "
            "went behind Premium on 2026-10-21). A club that has already kicked off is "
            "never refetched. 0 turns the fetch off. Env: PREDICTED_XI_DAYS_BEFORE."
        ),
    )
    outside_lineup_fallback: bool = Field(
        default=True,
        description=(
            "Score a player Kickbase sent no lineup code for on ligainsider's verdict "
            "(named sure / in doubt / alternative / left out / missing), fitted by "
            "`fit-lineup-prob` (`lineup_prob.predict_outside`); also feeds the buy "
            "filter's 'unlikely starter' skip. No fitted outside model scores as "
            "before. Env: OUTSIDE_LINEUP_FALLBACK."
        ),
    )
    predicted_xi_enabled: bool = Field(
        default=False,
        description=(
            "Let the outside predicted eleven move a Kickbase lineup code 2-4 "
            "(`lineup_prob.effective_lineup_code`). Off until its accuracy has been read "
            "off `fit-lineup-prob` for a few matchdays; the fetch itself is governed by "
            "`predicted_xi_days_before`. Env: PREDICTED_XI_ENABLED."
        ),
    )
    outside_source_throttle_seconds: float = Field(
        default=1.5,
        description=(
            "Pause between requests to ligainsider / Understat. Env: "
            "OUTSIDE_SOURCE_THROTTLE_SECONDS."
        ),
    )
    mv_forecast_momentum: float = Field(
        default=0.95,
        description=(
            "The next market-value update is forecast as this multiple of the last "
            "one (spec 2026-09-17). Re-derive with `rehoboam backtest-mv`. "
            "Env: MV_FORECAST_MOMENTUM."
        ),
    )
    mv_forecast_cap: float = Field(
        default=0.30,
        description=(
            "The last update's move is capped at ± this fraction before the multiple "
            "is applied. Env: MV_FORECAST_CAP."
        ),
    )

    # Telegram approval gate
    telegram_bot_token: str = Field(
        default="",
        repr=False,
        description="Telegram bot token. Empty disables Telegram entirely.",
    )
    telegram_chat_id: str = Field(
        default="",
        description="Telegram chat to send trade proposals to.",
    )
    telegram_webhook_secret: str = Field(
        default="",
        repr=False,
        description=(
            "Shared secret Telegram echoes in X-Telegram-Bot-Api-Secret-Token. The "
            "approval webhook is a public endpoint that spends money, so a callback "
            "without this header is rejected before anything is read from it."
        ),
    )

    # Daily summary email
    smtp_host: str = Field(default="", description="SMTP host. Empty disables email.")
    smtp_port: int = Field(default=587, description="SMTP port; 587 for STARTTLS.")
    smtp_user: str = Field(default="", repr=False, description="SMTP username.")
    smtp_password: str = Field(default="", repr=False, description="SMTP password or app password.")
    alert_email_to: str = Field(default="", description="Recipient of the daily summary.")

    def curve_bands(self) -> list[int]:
        """The price bands the win curve is read in (`bid_curve_bands`)."""
        return sorted({int(x) for x in self.bid_curve_bands.split(",") if x.strip()})

    def curve_quantiles(self) -> dict[str, float]:
        """Tier → the quantile of winning premiums it bids at."""
        return {
            "must_have": self.bid_curve_q_must_have,
            "strong_upgrade": self.bid_curve_q_strong,
            "solid_upgrade": self.bid_curve_q_solid,
            "marginal": self.bid_curve_q_marginal,
        }

    def bid_ceiling_policy(self):
        """The configured bid ceiling, as one value (REH-99).

        Built here so `SmartBidding` and `safety_gate.check_buy` receive the
        same policy object rather than each assembling their own from loose
        fields — which is how the 8%/20% split arose in the first place.
        """
        from rehoboam.services.bid_ceiling import BidCeilingPolicy, Tier, parse_price_bands

        return BidCeilingPolicy(
            floor_eur=self.overbid_floor_eur,
            tier_pcts={
                Tier.MARGINAL: self.overbid_pct_marginal,
                Tier.SOLID: self.overbid_pct_solid,
                Tier.STRONG: self.overbid_pct_strong,
                Tier.MUST_HAVE: self.overbid_pct_must_have,
            },
            price_bands=parse_price_bands(self.overbid_price_bands),
        )

    def entry_direction_rule(self):
        """The last-night direction rule for points buys, or None when off."""
        if not self.direction_check_enabled:
            return None
        from rehoboam.services.entry_direction import EntryDirectionRule

        return EntryDirectionRule(
            veto_below_mv=self.direction_veto_below_mv,
            cost_below_mv=self.direction_cost_below_mv,
            falling_drift_gap_pct=self.direction_falling_drift_gap_pct,
        )


def get_settings() -> Settings:
    """Get application settings"""
    return Settings()
