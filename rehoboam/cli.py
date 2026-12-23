"""CLI interface for Rehoboam — minimal surface for auto + diagnostics."""

import logging
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from .api import KickbaseAPI
from .config import get_settings
from .logging_setup import setup_logging

logger = logging.getLogger(__name__)

app = typer.Typer(
    name="rehoboam",
    help="KICKBASE Trading Bot — automated EP-driven trading",
    add_completion=False,
)
console = Console()


def _get_api() -> KickbaseAPI:
    settings = get_settings()
    return KickbaseAPI(settings.kickbase_email, settings.kickbase_password)


def _ensure_store() -> None:
    """Refuse to start a session the store cannot serve; say why in one line."""
    import psycopg

    from .store import StoreUnconfigured, ensure_ready

    try:
        ensure_ready()
    except StoreUnconfigured as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e
    except PermissionError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e
    except psycopg.OperationalError as e:
        console.print(f"[red]store unreachable: {e}[/red]")
        raise typer.Exit(code=1) from e
    except psycopg.Error as e:
        # Catch-all for the rest of psycopg's tree, e.g. InsufficientPrivilege
        # from a role with no USAGE on the rehoboam schema -- a config error,
        # not a crash, so it gets the same one red line as the cases above.
        console.print(f"[red]store error: {e}[/red]")
        raise typer.Exit(code=1) from e


def _admin_dsn(explicit: str | None) -> str | None:
    """DATABASE_ADMIN_URL when set; None lets connect() fall back to DATABASE_URL."""
    if explicit:
        return explicit
    return get_settings().database_admin_url or None


def _login_and_get_league(league_index: int):
    """Log in and return (api, settings, league) — shared bootstrap."""
    api = _get_api()
    settings = get_settings()

    console.print("[cyan]Logging in…[/cyan]")
    api.login()
    console.print(f"[green]✓ Logged in as {api.user.name}[/green]")

    leagues = api.get_leagues()
    if league_index >= len(leagues):
        console.print(f"[red]League index {league_index} not found[/red]")
        raise typer.Exit(code=1)

    league = leagues[league_index]
    console.print(f"[cyan]League: {league.name}[/cyan]\n")
    return api, settings, league


@app.command()
def login():
    """Test KICKBASE login credentials and list your leagues."""
    api = _get_api()
    try:
        api.login()
        console.print("[green]✓ Login successful[/green]")
        console.print(f"[green]  User: {api.user.name}[/green]")

        leagues = api.get_leagues()
        console.print(f"\n[cyan]Your leagues ({len(leagues)}):[/cyan]")
        for i, league in enumerate(leagues, 1):
            console.print(f"  {i}. {league.name}")
    except Exception as e:
        console.print(f"[red]✗ Login failed: {e}[/red]")
        raise typer.Exit(code=1) from e


@app.command()
def auto(
    league_index: int = typer.Option(0, "--league", "-l", help="League index (0 for first league)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Simulate trades without executing"),
    max_trades: int = typer.Option(10, "--max-trades", help="Max trades per session"),
    max_spend: int = typer.Option(50_000_000, "--max-spend", help="Max daily spend"),
    aggressive: bool = typer.Option(
        False,
        "--aggressive",
        help="Up to 15 trades, lower EP threshold, +50% spend limit",
    ),
):
    """Run one automated trading session (unified EP pipeline + profit flips)."""
    from .auto_trader import AutoTrader

    _ensure_store()

    console.print("[bold cyan]🤖 Automated Trading Session[/bold cyan]")
    if dry_run:
        console.print("[yellow]DRY RUN MODE — No trades will be executed[/yellow]")

    api, settings, league = _login_and_get_league(league_index)

    if aggressive:
        settings.min_ep_upgrade_threshold = max(settings.min_ep_upgrade_threshold - 2, 3.0)
        max_trades = settings.auto_max_trades_aggressive
        max_spend = int(max_spend * 1.5)
        console.print(
            f"[yellow]AGGRESSIVE MODE: EP threshold "
            f"{settings.min_ep_upgrade_threshold:.0f}, max {max_trades} trades, "
            f"€{max_spend:,} spend limit[/yellow]\n"
        )

    auto_trader = AutoTrader(
        api=api,
        settings=settings,
        max_trades_per_session=max_trades,
        max_daily_spend=max_spend,
        dry_run=dry_run,
        app_name="cli",
    )

    session = auto_trader.run_full_session(league)

    console.print("\n[bold]Session Complete[/bold]")
    console.print(f"Duration: {session.end_time - session.start_time:.1f}s")
    successful = len([r for r in session.profit_trades + session.lineup_trades if r.success])
    console.print(f"Trades executed: {successful}")

    if session.net_change != 0:
        color = "green" if session.net_change > 0 else "red"
        console.print(f"Net budget change: [{color}]€{session.net_change:,}[/{color}]")


@app.command()
def status(
    league_index: int = typer.Option(0, "--league", "-l", help="League index (0 for first league)"),
):
    """Read-only diagnostic: show current squad, budget, and what `auto` would do.

    Runs the full EP pipeline in dry-run mode so you can see the bot's intended
    actions without executing anything.
    """
    from .auto_trader import AutoTrader

    _ensure_store()

    api, settings, league = _login_and_get_league(league_index)

    # Fetch squad + budget for summary
    squad = api.get_squad(league)
    team_info = api.get_team_info(league)
    budget = team_info.get("budget", 0)
    team_value = team_info.get("team_value", 0)

    console.print("[bold cyan]📊 Squad Status[/bold cyan]")
    console.print(
        f"Squad: {len(squad)}/15  |  Budget: €{int(budget):,}  |  Team value: €{int(team_value):,}\n"
    )

    positions: dict[str, list] = {}
    for p in squad:
        positions.setdefault(p.position, []).append(p)
    for pos in ["Goalkeeper", "Defender", "Midfielder", "Forward"]:
        players = positions.get(pos, [])
        console.print(f"[bold]{pos} ({len(players)})[/bold]")
        for p in sorted(players, key=lambda x: x.market_value, reverse=True):
            console.print(
                f"  • {p.last_name}  €{int(p.market_value):,}  avg={int(p.average_points or 0)}"
            )
    console.print()

    # Run the auto session in dry-run mode to see recommendations
    console.print("[bold cyan]🤖 Dry-run session (what auto would do)[/bold cyan]\n")
    auto_trader = AutoTrader(
        api=api,
        settings=settings,
        max_trades_per_session=settings.auto_max_trades_normal,
        max_daily_spend=50_000_000,
        dry_run=True,
        app_name="cli",
    )
    auto_trader.run_full_session(league)


@app.command("backfill-mv-history")
def backfill_mv_history(
    league_index: int = typer.Option(0, "--league", "-l", help="League index (0 for first league)"),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Run all HTTP calls but skip DB writes; reports row-count estimates.",
    ),
    timeframe_days: int = typer.Option(
        365,
        "--timeframe",
        help="Days of MV history to fetch per player (default: 365 = full season).",
    ),
):
    """One-shot backfill of player_mv_history for all flipped players (REH-40).

    Walks every distinct player_id in flip_outcomes and fetches the v2 MV
    history endpoint, writing daily snapshots into player_mv_history. This
    populates the trajectory data REH-32 / REH-33 calibrations need.

    Idempotent: rerunning silently skips duplicates via the existing
    UNIQUE(player_id, snapshot_at) constraint.

    Writes straight to the store; run during a quiet window between Function
    sessions.
    """
    from .bid_learner import BidLearner
    from .mv_backfill import run_mv_backfill

    api, _settings, _league = _login_and_get_league(league_index)
    learner = BidLearner()

    console.print("\n[bold cyan]🔁 Backfilling player_mv_history…[/bold cyan]")
    if dry_run:
        console.print("[yellow]DRY RUN — no DB writes; counts are upper-bound estimates[/yellow]")

    stats = run_mv_backfill(
        client=api.client, learner=learner, dry_run=dry_run, timeframe_days=timeframe_days
    )

    table = Table(title="MV backfill summary")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Players processed", f"[green]{stats.players_processed}[/green]")
    table.add_row("Players with no MV data", f"{stats.players_skipped_no_data}")
    table.add_row(
        "Players failed (HTTP errors)",
        f"[red]{stats.players_failed}[/red]" if stats.players_failed else "0",
    )
    table.add_row("Rows attempted", f"{stats.rows_attempted}")
    console.print(table)

    if not dry_run:
        console.print("\n[dim]Written to the store.[/dim]")


@app.command("enrich-corpus")
def enrich_corpus(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Fetch the universe only; write no per-player history"
    ),
    limit: int = typer.Option(
        0,
        "--limit",
        help="Cap players processed this run (0 = no cap). Useful for a smoke run.",
    ),
    throttle: float = typer.Option(0.25, "--throttle", help="Seconds to sleep between API calls"),
    include_historical: bool = typer.Option(
        False,
        "--include-historical",
        help=(
            "Also recover players who left the league since last season "
            "(recovered from the store) — needed for backtesting past "
            "matchdays, since /lineup/selection only sees current players."
        ),
    ),
    refetch_performance: bool = typer.Option(
        False,
        "--refetch-performance",
        help=(
            "Force re-fetch of performance history for every player already "
            "marked complete (clears performance_fetched_at only — MV-series "
            "resumability is untouched). Needed once after a bug fix in how "
            "performance rows are parsed; a plain rerun would otherwise skip "
            "everyone via sweep_progress. Not the default — opt in per run."
        ),
    ),
    transfers: bool = typer.Option(
        False,
        "--transfers",
        help=(
            "Also sweep each player's real transfer history (REH-55) into "
            "player_transfers — the only local source of real, whole-season "
            "market prices for the full-bot replay. One extra request per "
            "player (~527 in the live universe); off by default and "
            "independently resumable from performance/MV."
        ),
    ),
):
    """Sweep the full competition into the store (v2 scorer training data).

    The sweep now writes to the store (``CorpusStore``), not
    ``logs/training_corpus.db``; ``corpus-pull`` materialises a local SQLite
    copy for the offline backtest/training tools that still read
    ``TrainingCorpus`` directly.

    Long-running and API-bound — thousands of requests. Safe to interrupt and
    rerun: progress is tracked per player, so a rerun resumes rather than
    restarting.

    Typical first run:
      1. rehoboam enrich-corpus --dry-run          # how many players?
      2. rehoboam enrich-corpus --limit 20         # smoke-test the shapes
      3. rehoboam enrich-corpus                    # the full sweep

    ``--include-historical`` additionally recovers departed players so a
    backtest replaying a past season has a full squad to reconstruct, and
    resolves their position/name/team via a competition-scoped endpoint that
    works for any player id — see ``rehoboam.enrichment.historical_ids`` for
    where those ids come from and ``sweep.run_sweep`` for how position gets
    resolved (an id only keeps ``position IS NULL`` if that lookup itself
    genuinely fails).

    ``--refetch-performance`` is a one-off escape hatch: normally
    ``sweep_progress`` makes reruns skip players already fetched, which is
    exactly what you don't want after a parsing bug is fixed and the stored
    rows need to be regenerated from scratch.

    ``--transfers`` additionally sweeps ``/leagues/{lid}/players/{pid}/transferHistory``
    for every player into the new ``player_transfers`` table — real
    transaction prices across the whole season, needed by the full-bot
    replay (REH-51) to know what was actually buyable and at what price on
    a given matchday.
    """
    from .bid_learner import BidLearner
    from .enrichment.historical_ids import gather_historical_player_ids
    from .enrichment.sweep import run_sweep
    from .store.corpus_store import CorpusStore

    _ensure_store()

    # The universe endpoint is league-scoped, so we need a league. Reuse the
    # existing helper rather than re-deriving it — it already handles login,
    # league listing and the not-found error path. It returns a 3-tuple
    # (api, settings, league); `settings` is unused here.
    api, _settings, league = _login_and_get_league(0)

    extra_player_ids = None
    if include_historical:
        extra_player_ids = gather_historical_player_ids(BidLearner())
        console.print(
            f"[dim]Recovered {len(extra_player_ids)} historical player ids from the store[/dim]"
        )

    corpus = CorpusStore()
    stats = run_sweep(
        api.client,
        corpus,
        league_id=league.id,
        dry_run=dry_run,
        throttle_seconds=throttle,
        limit=limit or None,
        extra_player_ids=extra_player_ids,
        force_refetch_performance=refetch_performance,
        sweep_transfers=transfers,
    )

    table = Table(title="Corpus enrichment summary")
    table.add_column("Metric")
    table.add_column("Count", justify="right")
    table.add_row("Universe size", str(stats.universe_size))
    table.add_row("Performance fetched", str(stats.performance_fetched))
    table.add_row("MV series fetched", str(stats.mv_fetched))
    if transfers:
        table.add_row("Transfers fetched", str(stats.transfers_fetched))
    table.add_row("Skipped (already done)", str(stats.skipped))
    table.add_row("Failed", str(stats.failed))
    if include_historical:
        table.add_row("Historical positions resolved", str(stats.positions_resolved))
        table.add_row("Historical positions unresolved", str(stats.positions_unresolved))
    console.print(table)
    console.print("[dim]Corpus: the store[/dim]")


@app.command("ingest")
def ingest_cmd(
    deadline_seconds: float | None = typer.Option(None, "--deadline-seconds"),
    max_requests: int | None = typer.Option(None, "--max-requests"),
    throttle: float = typer.Option(0.25, "--throttle", help="Seconds between requests."),
    league_index: int = typer.Option(0, "--league", "-l", help="League index (0 for first league)"),
):
    """One budgeted ingestion pass — what func-rehoboam-external runs twice a day."""
    import time
    import uuid
    from dataclasses import asdict

    from .bid_learner import BidLearner
    from .enrichment.ingest import IngestBudget, facts_for_ingest, run_ingestion
    from .enrichment.mv_forecast import run_mv_forecast
    from .services.session_facts import SessionFacts
    from .store.calibration_store import CalibrationStore
    from .store.corpus_store import CorpusStore
    from .store.league_store import LeagueStore
    from .store.mv_forecast_store import MvForecastStore
    from .store.session_store import SessionStore

    _ensure_store()
    session_id = uuid.uuid4().hex[:12]
    started_at = time.time()
    try:
        api, settings, league = _login_and_get_league(league_index)
        budget = IngestBudget(
            deadline=time.time() + (deadline_seconds or settings.ingest_deadline_seconds),
            max_requests=max_requests or settings.ingest_max_requests,
        )
        stats = run_ingestion(
            api.client,
            CorpusStore(),
            league_id=league.id,
            budget=budget,
            stale_after_seconds=settings.ingest_stale_after_hours * 3600.0,
            mv_stale_after_seconds=settings.ingest_mv_stale_after_hours * 3600.0,
            status_stale_after_seconds=settings.ingest_status_stale_after_hours * 3600.0,
            transfers_stale_after_seconds=settings.ingest_transfers_stale_after_hours * 3600.0,
            throttle_seconds=throttle,
            league_store=LeagueStore(),
            learner=BidLearner(),
            our_user_id=str(api.user.id),
            season=CalibrationStore().current_season(),
        )
    except Exception as e:
        try:
            SessionStore().record(
                SessionFacts(
                    session_id=session_id,
                    app="cli",
                    mode="ingest",
                    started_at=started_at,
                    duration_s=time.time() - started_at,
                    errors=1,
                    error_text=str(e)[:2000],
                )
            )
        except Exception:
            logger.error("session_facts write failed", exc_info=True)
        raise
    mv_outcome = run_mv_forecast(
        MvForecastStore(),
        now=time.time(),
        momentum=settings.mv_forecast_momentum,
        cap=settings.mv_forecast_cap,
    )
    from .enrichment.outside_sources import run_outside_sources

    outside = run_outside_sources(
        settings, season=CalibrationStore().current_season(), now=time.time()
    )
    console.print(f"[dim]outside sources: {outside}[/dim]")
    try:
        SessionStore().record(
            facts_for_ingest(
                stats,
                app="cli",
                session_id=session_id,
                mv_forecast=asdict(mv_outcome),
                outside_sources=outside,
            )
        )
    except Exception:
        logger.error("session_facts write failed", exc_info=True)

    table = Table(title="Ingestion")
    table.add_column("Metric")
    table.add_column("Value", justify="right")
    for name in (
        "universe_size",
        "status_written",
        "performance_fetched",
        "mv_fetched",
        "transfers_fetched",
        "failed",
        "requests",
    ):
        table.add_row(name, str(getattr(stats, name)))
    table.add_row("stopped_by", stats.stopped_by or "—")
    table.add_row("duration_s", f"{stats.duration_s:.0f}")
    table.add_row(
        "mv_forecast",
        f"written {mv_outcome.written} · scored {mv_outcome.scored} · "
        f"unscorable {mv_outcome.unscorable}"
        + (f" · error {mv_outcome.error}" if mv_outcome.error else ""),
    )
    console.print(table)


@app.command("mv-nightly")
def mv_nightly_cmd(
    deadline_seconds: float | None = typer.Option(None, "--deadline-seconds"),
    max_requests: int | None = typer.Option(None, "--max-requests"),
    throttle: float = typer.Option(0.25, "--throttle", help="Seconds between requests."),
    league_index: int = typer.Option(0, "--league", "-l", help="League index (0 for first league)"),
):
    """Status for every player; nothing else refreshes -- right after
    Kickbase's ~22:00 market-value update, what func-rehoboam-external runs
    at 21:45 UTC. Scores tonight's result and writes tomorrow's forecast;
    no league refresh."""
    import time
    import uuid
    from dataclasses import asdict

    from .enrichment.ingest import IngestBudget, facts_for_ingest, run_ingestion
    from .enrichment.mv_forecast import run_mv_forecast
    from .services.session_facts import SessionFacts
    from .store.corpus_store import CorpusStore
    from .store.mv_forecast_store import MvForecastStore
    from .store.session_store import SessionStore

    _ensure_store()
    session_id = uuid.uuid4().hex[:12]
    started_at = time.time()
    try:
        api, settings, league = _login_and_get_league(league_index)
        budget = IngestBudget(
            # 21:45 UTC + up to 9 min must not cross Berlin midnight (22:00
            # UTC), or a slow run's readings would key to the wrong day --
            # clamp the default, but an explicit --deadline-seconds is still
            # honoured as-is.
            deadline=time.time()
            + (deadline_seconds or min(settings.ingest_deadline_seconds, 540.0)),
            max_requests=max_requests or settings.ingest_max_requests,
        )
        stats = run_ingestion(
            api.client,
            CorpusStore(),
            league_id=league.id,
            budget=budget,
            stale_after_seconds=10 * 86400,
            mv_stale_after_seconds=10 * 86400,
            status_stale_after_seconds=0.0,
            transfers_stale_after_seconds=10 * 86400,
            throttle_seconds=throttle,
            league_store=None,
            learner=None,
        )
    except Exception as e:
        try:
            SessionStore().record(
                SessionFacts(
                    session_id=session_id,
                    app="cli",
                    mode="mv_nightly",
                    started_at=started_at,
                    duration_s=time.time() - started_at,
                    errors=1,
                    error_text=str(e)[:2000],
                )
            )
        except Exception:
            logger.error("session_facts write failed", exc_info=True)
        raise
    mv_outcome = run_mv_forecast(
        MvForecastStore(),
        now=time.time(),
        momentum=settings.mv_forecast_momentum,
        cap=settings.mv_forecast_cap,
    )
    try:
        SessionStore().record(
            facts_for_ingest(
                stats,
                app="cli",
                session_id=session_id,
                mv_forecast=asdict(mv_outcome),
                mode="mv_nightly",
            )
        )
    except Exception:
        logger.error("session_facts write failed", exc_info=True)

    table = Table(title="MV Nightly")
    table.add_column("Metric")
    table.add_column("Value", justify="right")
    for name in (
        "universe_size",
        "status_written",
        "performance_fetched",
        "mv_fetched",
        "transfers_fetched",
        "failed",
        "requests",
    ):
        table.add_row(name, str(getattr(stats, name)))
    table.add_row("stopped_by", stats.stopped_by or "—")
    table.add_row("duration_s", f"{stats.duration_s:.0f}")
    table.add_row(
        "mv_forecast",
        f"written {mv_outcome.written} · scored {mv_outcome.scored} · "
        f"unscorable {mv_outcome.unscorable}"
        + (f" · error {mv_outcome.error}" if mv_outcome.error else ""),
    )
    console.print(table)


@app.command("export")
def export_cmd():
    """One-off weekly export — every store table as gzip CSV in the Blob container."""
    import os
    import time
    import uuid
    from datetime import date

    from .services.session_facts import SessionFacts
    from .store import connect
    from .store.export import blob_uploader, export_tables, facts_for_export
    from .store.session_store import SessionStore

    _ensure_store()
    conn_str = os.getenv("AZURE_STORAGE_CONNECTION_STRING")
    if not conn_str:
        console.print("[red]AZURE_STORAGE_CONNECTION_STRING is not set[/red]")
        raise typer.Exit(code=1)
    container = os.getenv("BLOB_CONTAINER", "rehoboam-data")
    session_id = uuid.uuid4().hex[:12]
    started_at = time.time()
    try:
        with connect() as conn:
            sizes = export_tables(conn, blob_uploader(conn_str, container), day=date.today())
    except Exception as e:
        try:
            SessionStore().record(
                SessionFacts(
                    session_id=session_id,
                    app="cli",
                    mode="export",
                    started_at=started_at,
                    duration_s=time.time() - started_at,
                    errors=1,
                    error_text=str(e)[:2000],
                )
            )
        except Exception:
            logger.error("session_facts write failed", exc_info=True)
        raise
    try:
        SessionStore().record(
            facts_for_export(
                sizes,
                app="cli",
                session_id=session_id,
                started_at=started_at,
                duration_s=time.time() - started_at,
            )
        )
    except Exception:
        logger.error("session_facts write failed", exc_info=True)

    table = Table(title="Export")
    table.add_column("Table")
    table.add_column("Bytes", justify="right")
    for name, size in sizes.items():
        table.add_row(name, str(size))
    console.print(table)


@app.command("calibrate")
def calibrate_cmd(
    day: int | None = typer.Option(None, "--day", help="Only this matchday."),
    backfill_day: int | None = typer.Option(
        None,
        "--backfill-day",
        help="Write leak-free predictions for a finished matchday, then report it apart.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Compute, write nothing, send nothing."),
    league_index: int = typer.Option(0, "--league", "-l", help="League index (0 for first league)"),
):
    """Turn finished matchdays into calibration rows and a report (what the ingestion app does)."""
    import time

    from .enrichment.calibrate import backfill_predictions, run_calibration
    from .store.calibration_store import CalibrationStore

    _ensure_store()
    api, settings, _league = _login_and_get_league(league_index)
    schedule = api.get_competition_matchdays()
    store = CalibrationStore()
    season = store.current_season()
    if not season:
        console.print("[yellow]no season in the corpus yet — nothing to calibrate[/yellow]")
        return
    now = time.time()
    if dry_run:
        from .kickoff import finished_matchdays

        for md in finished_matchdays(schedule):
            whistle = md.last_kickoff.timestamp() + 3 * 3600
            stale = store.players_needing_final_rows(
                season=season, day_number=md.day_number, whistle=whistle
            )
            blocking = store.players_needing_final_rows(
                season=season,
                day_number=md.day_number,
                whistle=whistle,
                live_since=now - 48 * 3600,
            )
            existing = store.report_for(season, md.day_number)
            console.print(
                f"MD{md.day_number}: finished, stale rows {len(stale)}, blocking {len(blocking)}, "
                f"report {'exists' if existing else 'missing'} (dry run, nothing written)"
            )
        return
    if backfill_day is not None:
        n = backfill_predictions(
            store,
            schedule,
            season=season,
            day_number=backfill_day,
            now=now,
            max_status_age_days=get_settings().max_status_age_days,
        )
        console.print(f"backfill MD{backfill_day}: {n} predictions written")
        store.delete_report(season, backfill_day, backfill=True)
        outcome = run_calibration(
            store,
            schedule,
            season=season,
            now=now,
            backfill=True,
            only_day=backfill_day,
        )
        _print_report(store.report_for(season, backfill_day, backfill=True), outcome)
        return
    telegram = (
        (settings.telegram_bot_token, settings.telegram_chat_id)
        if settings and settings.telegram_bot_token and settings.telegram_chat_id
        else None
    )
    outcome = run_calibration(
        store, schedule, season=season, now=now, only_day=day, telegram=telegram
    )
    for d in outcome.reported:
        _print_report(store.report_for(season, d), outcome)
    if outcome.waiting:
        console.print(f"waiting for final rows: {outcome.waiting}")
    if outcome.error:
        console.print(f"[red]{outcome.error}[/red]")
        raise typer.Exit(code=1)


def _print_report(report, outcome) -> None:
    if not report:
        console.print(f"no report written ({outcome})")
        return
    table = Table(title=f"calibration MD{report['day_number']} {report['season']}")
    table.add_column("metric")
    table.add_column("value", justify="right")
    for key in (
        "n",
        "n_unpredicted",
        "n_stale_rows",
        "mae",
        "bias",
        "spearman",
        "baseline_spearman",
        "spearman_played",
        "top11_regret",
        "baseline_top11_regret",
        "squad_regret",
        "live_spearman",
        "live_n",
    ):
        v = report[key]
        table.add_row(
            key,
            "n/a" if v is None else (f"{v:.3f}" if isinstance(v, float) else str(v)),
        )
    console.print(table)
    console.print(f"worst: {report['worst']}")
    console.print(f"gate: {report['gate']}")


@app.command("players")
def players_cmd(
    position: str | None = typer.Option(
        None, "--position", help="Goalkeeper|Defender|Midfielder|Forward"
    ),
    owner: str | None = typer.Option(None, "--owner", help="Manager name, 'market' or 'Kickbase'."),
    sort: str = typer.Option("predicted_ep", "--sort", help="Column to sort by (descending)."),
    limit: int = typer.Option(60, "--limit"),
):
    """Base XI's player table from the store, with our predicted points beside it."""
    from .store.league_store import LeagueStore

    _ensure_store()
    try:
        rows = LeagueStore().player_table(position=position, owner=owner, order_by=sort)[:limit]
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e
    table = Table(title=f"players ({len(rows)})")
    cols = [
        ("name", "Name"),
        ("team", "Team"),
        ("position", "Pos"),
        ("market_value", "MW"),
        ("trend_24h_pct", "24h%"),
        ("trend_7d_pct", "7d%"),
        ("points", "Pts"),
        ("avg_points", "Ø"),
        ("median_points", "Med"),
        ("points_per_million", "Pts/M"),
        ("points_prev", "Pts-1"),
        ("avg_points_prev", "Ø-1"),
        ("appearances", "Eins"),
        ("appearances_prev", "Eins-1"),
        ("starts", "S11"),
        ("starts_prev", "S11-1"),
        ("owner", "Besitzer"),
        ("predicted_ep", "EP"),
        ("p_start", "P(start)"),
        ("fair_value_gap", "Fair"),
    ]
    for _key, label in cols:
        table.add_column(
            label,
            justify="right" if label not in ("Name", "Team", "Pos", "Besitzer") else "left",
        )
    for r in rows:
        table.add_row(*[_cell(r[key]) for key, _label in cols])
    _print_wide(table)


def _cell(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.2f}" if abs(value) < 100 else f"{value:,.0f}"
    if isinstance(value, int) and abs(value) >= 10_000:
        return f"{value:,}"
    return str(value)


def _print_wide(table: Table) -> None:
    """Print a many-column table without Rich's 80-column default.

    `Console()` reports width=80 whenever stdout isn't a real terminal —
    piped, redirected to a file, or `CliRunner` in tests — and a `Table`
    with this many columns shrinks every one of them to fit, silently
    ellipsizing cell content rather than erroring. `Console.print(width=…)`
    can't override that: it's clamped to `min(width, self.width)`, so a
    fresh, wider `Console` on the same file is the only way out. A real
    terminal keeps its own detected width.
    """
    out = console if console.is_terminal else Console(file=console.file, width=200)
    out.print(table)


@app.command("market")
def market_cmd():
    """The newest market snapshot with our prediction per listing and the time to expiry."""
    import time

    from .store.league_store import LeagueStore

    _ensure_store()
    league = LeagueStore()
    listings = league.latest_market()
    if not listings:
        console.print("[yellow]no market snapshot in the store yet[/yellow]")
        return
    owners = league.owner_of([r["player_id"] for r in listings])
    names = {
        r["player_id"]: (r["name"], r["team"], r["position"], r["predicted_ep"])
        for r in league.player_table()
    }
    now = time.time()
    snapshot_time = time.strftime("%Y-%m-%d %H:%M", time.gmtime(listings[0]["snapshot_at"]))
    table = Table(title=f"market snapshot {snapshot_time} UTC")
    for label in ("Name", "Team", "Pos", "Ask", "MW", "Seller", "Offers", "Expires in", "EP"):
        table.add_column(
            label,
            justify="left" if label in ("Name", "Team", "Pos", "Seller") else "right",
        )
    for r in listings:
        name, team, pos, ep = names.get(r["player_id"], (r["player_id"], None, None, None))
        seller = owners.get(r["player_id"]) if r["seller_id"] else "Kickbase"
        expires = f"{(r['expires_at'] - now) / 3600:.1f} h" if r["expires_at"] else "—"
        table.add_row(
            str(name),
            _cell(team),
            _cell(pos),
            f"{r['ask']:,}",
            _cell(r["market_value"]),
            str(seller or r["seller_id"]),
            _cell(r["offer_count"]),
            expires,
            _cell(ep),
        )
    _print_wide(table)


@app.command("backfill-league")
def backfill_league_cmd(
    league_index: int = typer.Option(0, "--league", "-l"),
    max_pages: int = typer.Option(
        40, "--max-pages", help="Safety cap per manager (25 transfers each)."
    ),
):
    """Every manager's transfer history into manager_transfers (once; safe to re-run)."""
    import time

    from .bid_learner import BidLearner
    from .enrichment.rows import manager_rows
    from .store.league_store import LeagueStore

    _ensure_store()
    api, _settings, league = _login_and_get_league(league_index)
    ranking = api.get_league_ranking(league)
    managers = manager_rows(
        ranking,
        league_id=str(league.id),
        our_user_id=str(api.user.id),
        updated_at=time.time(),
    )
    LeagueStore().upsert_managers(managers)
    learner = BidLearner()
    total = 0
    for m in managers:
        start = 0
        for _ in range(max_pages):
            page = api.get_manager_transfer_history(league, m["manager_id"], start=start)
            items = (page or {}).get("it") or []
            rows = [
                {
                    "league_id": str(league.id),
                    "manager_id": m["manager_id"],
                    "transfer_dt": t["dt"],
                    "player_id": str(t["pi"]),
                    "player_name": t.get("pn", ""),
                    "transfer_type": t.get("tty"),
                    "transfer_price": t.get("trp"),
                }
                for t in items
                if t.get("pi") and t.get("dt")
            ]
            if rows:
                learner.record_manager_transfers(rows)
                total += len(rows)
            if len(items) < 25:
                break
            start += 25
        console.print(f"{m['name']}: history read")
    console.print(f"manager_transfers: {total} rows written")


@app.command("backfill-flip-entry-context")
def backfill_flip_entry_context():
    """Reconstruct what the market looked like when each closed flip was bought (REH-104).

    `flip_outcomes.trend_at_buy` has existed since the table was created and was
    NULL in every row: `record_flip_outcome` runs at sell time and the entry
    context was never stored. This derives it from `player_mv_history`, which
    already holds the snapshots, so historical flips become measurable without
    waiting for a season of new ones.

    Purely local — no API calls. Idempotent: rows that already have context are
    left alone, and a flip with no usable MV history stays NULL rather than
    being filled with a fabricated zero.
    """
    from rehoboam.bid_learner import BidLearner

    learner = BidLearner()
    written = learner.backfill_flip_entry_context()
    console.print(f"[green]Annotated {written} flip(s) with entry context[/green]")

    annotated, total = learner.flip_entry_context_coverage()
    console.print(f"[dim]{annotated} of {total} flips now carry entry context[/dim]")


@app.command("backfill-history")
def backfill_history(
    league_index: int = typer.Option(0, "--league", "-l", help="League index (0 for first league)"),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Run all HTTP calls but skip DB writes; reports row-count estimates.",
    ),
):
    """Backfill foundation tables from KICKBASE history (REH-39).

    One-shot command that derives historical rows from the KICKBASE API:
      • flip_outcomes           ← per-manager transfer history (FIFO pairing)
      • matchday_lineup_results ← per-matchday teamcenter (lineup + actual points)
      • league_rank_history     ← per-matchday ranking (one row per manager)

    Idempotent: rerunning silently skips duplicates.

    Writes straight to the store; run during a quiet window between Function
    sessions.
    """
    from .backfill import run_backfill
    from .bid_learner import BidLearner

    api, _settings, league = _login_and_get_league(league_index)
    user_id = api.user.id
    learner = BidLearner()

    console.print("\n[bold cyan]🔁 Backfilling foundation tables…[/bold cyan]")
    if dry_run:
        console.print("[yellow]DRY RUN — no DB writes; counts are upper-bound estimates[/yellow]")

    stats = run_backfill(
        client=api.client,
        league=league,
        user_id=user_id,
        manager_id=user_id,
        learner=learner,
        dry_run=dry_run,
    )

    table = Table(title="Backfill summary")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Transfer pages walked", f"{stats.transfers_paginated}")
    table.add_row(
        "flip_outcomes inserted",
        f"[green]{stats.flip_outcomes_inserted}[/green]",
    )
    table.add_row(
        "flip_outcomes skipped (duplicate)",
        f"[cyan]{stats.flip_outcomes_skipped_duplicate}[/cyan]",
    )
    table.add_row(
        "Unpaired buys (still in squad)",
        f"{stats.flip_outcomes_unpaired_buys}",
    )
    table.add_row(
        "Orphaned sells (data gap)",
        (
            f"[yellow]{stats.flip_outcomes_orphaned_sells}[/yellow]"
            if stats.flip_outcomes_orphaned_sells
            else "0"
        ),
    )
    table.add_row(
        "Matchdays processed",
        f"{stats.matchdays_processed} (skipped {stats.matchdays_skipped_no_lineup})",
    )
    table.add_row(
        "matchday_lineup_results inserted",
        f"[green]{stats.matchday_lineup_results_inserted}[/green]",
    )
    table.add_row(
        "league_rank_history inserted",
        f"[green]{stats.league_rank_history_inserted}[/green]",
    )
    console.print(table)

    if not dry_run:
        console.print("\n[dim]Written to the store.[/dim]")


@app.command("backtest-baseline")
def backtest_baseline(
    season: str = typer.Option("2025/2026", "--season", help="Season to replay, e.g. 2025/2026."),
    max_squad_size: int = typer.Option(
        15,
        "--max-squad-size",
        help=(
            "Cap each reconstructed squad at this size — fielded eleven kept "
            "first, then the most-recently-bought remainder. Pass 0 for "
            "uncapped (the original, upward-biased headline figure)."
        ),
    ),
    learner_db: Path = typer.Option(
        Path("logs") / "bid_learning.db",
        "--learner-db",
        help="Path to bid_learning.db (matchday_lineup_results + flip_outcomes).",
    ),
    corpus_db: Path = typer.Option(
        Path("logs") / "training_corpus.db",
        "--corpus-db",
        help="Path to training_corpus.db (player_match_history + player_universe).",
    ),
):
    """Reproduce the season-average baseline regret measurement (week 1 headline number).

    Read-only, no API calls and no login: replays ``matchday_lineup_results``
    and ``flip_outcomes`` from the learning DB against ``player_match_history``
    and ``player_universe`` in the training corpus, and reports how a naive
    season-average lineup picker performs against the hindsight-optimal
    eleven. This is the bar weeks 2-3 must beat with the real scorer, on an
    identical fixture set — see
    docs/superpowers/specs/2026-07-29-rehoboam-v2-design.md §6 for why the
    uncapped figure is reported as an upper bound rather than a point
    estimate.
    """
    from .backtest.baseline_driver import run_baseline

    cap = None if max_squad_size <= 0 else max_squad_size
    report, stats = run_baseline(
        learner_db_path=learner_db,
        corpus_db_path=corpus_db,
        season=season,
        max_squad_size=cap,
    )

    console.print(f"[bold cyan]Backtest baseline — {season}[/bold cyan]")
    console.print(
        f"Matchdays: {stats.matchdays_total} total, {stats.matchdays_usable} usable "
        f"({stats.matchdays_skipped_small_squad} skipped — reconstructed squad "
        f"below {12} players)\n"
    )

    table = Table(title=f"season_average_baseline (max_squad_size={max_squad_size or 'uncapped'})")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Mean regret", f"{report.mean_regret:.1f} pts/matchday")
    table.add_row("Mean rank correlation", f"{report.mean_rank_correlation:+.3f}")
    if report.total_best_points:
        captured = 100 * report.total_chosen_points / report.total_best_points
        table.add_row("Points captured", f"{captured:.1f}%")
    table.add_row("Total chosen points", f"{report.total_chosen_points:,.0f}")
    table.add_row("Total best-possible points", f"{report.total_best_points:,.0f}")
    console.print(table)


def _float_list(raw: str, flag: str) -> list[float]:
    try:
        values = [float(part) for part in raw.split(",") if part.strip()]
    except ValueError:
        values = []
    if not values:
        console.print(f"[red]{flag} takes a comma-separated list of numbers, e.g. 0.8,0.9[/red]")
        raise typer.Exit(code=1)
    return values


@app.command("backtest-mv")
def backtest_mv(
    momentum: str = typer.Option("0.8,0.85,0.9,0.95,1.0", "--momentum"),
    cap: str = typer.Option("0.1,0.15,0.2,0.3", "--cap"),
):
    """Replay the market-value forecast over every stored daily series (read-only)."""
    from .services.mv_forecast import backtest
    from .store.mv_forecast_store import MvForecastStore

    momenta = _float_list(momentum, "--momentum")
    caps = _float_list(cap, "--cap")
    _ensure_store()
    series = MvForecastStore().daily_series()
    results = [backtest(series, momentum=m, cap=c) for m in momenta for c in caps]
    if not results or results[0].forecasts == 0:
        console.print("No daily market values in the store to replay.")
        return

    table = Table(title="Market-value forecast backtest")
    columns = (
        "Momentum",
        "Cap",
        "Forecasts",
        "Direction right",
        "Miss (pp)",
        "No change (pp)",
    )
    for column in columns:
        table.add_column(column, justify="right")
    for r in results:
        rate = "—" if r.direction_rate is None else f"{100 * r.direction_rate:.1f}%"
        table.add_row(
            f"{r.momentum:.2f}",
            f"{r.cap:.2f}",
            f"{r.forecasts:,}",
            rate,
            f"{r.mae_pp:.3f}",
            f"{r.baseline_mae_pp:.3f}",
        )
    console.print(table)
    best = min(results, key=lambda r: r.mae_pp)
    console.print(
        f"Lowest miss: momentum {best.momentum:.2f}, cap {best.cap:.2f} "
        f"({best.mae_pp:.3f} pp against {best.baseline_mae_pp:.3f} pp for no change)."
    )


@app.command("derive-ceilings")
def derive_ceilings(
    since: str = typer.Option(
        "2025-07-29", "--since", help="Count transfers from this date (YYYY-MM-DD)"
    ),
    bands: str = typer.Option("0,5000000,15000000", "--bands", help="Band lower bounds in euros"),
    min_winners: int = typer.Option(
        30, "--min-winners", help="Refuse to propose below this many priced buys"
    ),
):
    """Propose price-band overbid caps from what the league's buyers paid (read-only).

    Rival offers are never visible; completed transfers are. Every buy in the
    league, priced against the market value in force that day
    (`transfer_premiums`, migration 024), says what it took to win that
    listing. This prints, per market-value band, the premium the winners paid
    (p25/p50/p75) beside our own bids from the auction ledger, and proposes
    each band's p75 as its cap. Below --min-winners it prints the table and
    proposes nothing: a thin sample must not move real-money caps.

    Changes nothing. Paste the proposed line into .env / the Function's app
    settings as OVERBID_PRICE_BANDS by hand, after reading n.
    """
    from .services.ceiling_derivation import derive_price_bands
    from .services.profit_curve import ProfitCurve
    from .store import connect
    from .store.transfer_study import our_bids_since, outcomes_since, winners_since

    since_ts = _parse_day(since)
    lowers = [int(x) for x in bands.split(",") if x.strip()]

    _ensure_store()
    with connect() as conn:
        winners = winners_since(conn, since_ts)
        ours = our_bids_since(conn, since_ts)
        outcomes = outcomes_since(conn, since_ts)
    report = derive_price_bands(winners, bands=lowers, min_winners=min_winners, our_bids=ours)
    profit = ProfitCurve.from_rows(outcomes, bands=lowers)

    table = Table(
        title=f"Buys since {since} by market-value band (league {len(winners)}, ours {len(ours)})"
    )
    for column in (
        "Band from",
        "League buys",
        "Paid p25",
        "p50",
        "p75",
        "Break-even",
        "Our bids",
        "Won",
        "We bid (median)",
    ):
        table.add_column(column, justify="right")
    for b in report.bands:
        crossing = profit.break_even(b.lower)
        table.add_row(
            f"EUR {b.lower:,}",
            str(b.n_winners),
            _pct(b.winner_p25),
            _pct(b.winner_p50),
            _pct(b.winner_p75),
            "none" if crossing is None else f"+{crossing.premium_pct:.0f}%",
            str(b.n_our_bids),
            str(b.n_our_wins),
            _pct(b.our_median),
        )
    console.print(table)
    console.print(
        "[dim]Break-even: the premium past which the band's median resale loses money "
        "(transfer_outcomes). Bids below must-have are capped there.[/dim]"
    )

    if report.env_line is None:
        console.print(
            f"[yellow]{report.n_winners} priced buys; {report.min_winners} are needed "
            f"before a proposal. Nothing proposed.[/yellow]"
        )
        return
    console.print(f"[cyan]{report.n_winners} priced buys. Proposed caps (each band's p75):[/cyan]")
    console.print(f"  {report.env_line}")
    console.print(
        "[dim]Read-only. Apply by setting OVERBID_PRICE_BANDS in .env / the app settings.[/dim]"
    )


@app.command("transfer-study")
def transfer_study(
    season: str = typer.Option("", "--season", help="One season, e.g. 2026/2027 (default: all)"),
    bands: str = typer.Option("0,5000000,15000000", "--bands", help="Band lower bounds in euros"),
):
    """What the league paid, and what it got: every buy since 2021, read-only.

    Two tables from `transfer_outcomes` (migration 024). Per season and
    market-value band: how many buys, the premium paid over the market value
    in force (median, p75), the player's points per match over the five
    matches that followed, how many were resold and at a profit, the median
    realised profit and days held. Then per manager: the same, ranked by
    realised profit. Premiums exist from 2025-07-29 (Kickbase keeps one year
    of market values); points and resales reach back to 2021.
    """
    from .store import connect
    from .store.transfer_study import study_by_band, study_by_manager

    lowers = [int(x) for x in bands.split(",") if x.strip()]
    chosen = season.strip() or None

    _ensure_store()
    with connect() as conn:
        by_band = study_by_band(conn, bands=lowers, season=chosen)
        by_manager = study_by_manager(conn, season=chosen)

    def _band(value) -> str:
        return "unpriced" if int(value) < 0 else f"EUR {int(value):,}+"

    def _num(value, fmt="{:,.0f}") -> str:
        return "—" if value is None else fmt.format(float(value))

    table = Table(title="What the league paid, and what it got — by season and band")
    for column in (
        "Season",
        "Band",
        "Buys",
        "Priced",
        "Paid p50",
        "p75",
        "Pts/match p50",
        "Resold",
        "At profit",
        "Profit p50",
        "Held d p50",
    ):
        table.add_column(column, justify="right")
    for r in by_band:
        table.add_row(
            r["season"],
            _band(r["band"]),
            str(r["buys"]),
            str(r["priced"]),
            _pct(r["premium_p50"]),
            _pct(r["premium_p75"]),
            _num(r["points_p50"], "{:.1f}"),
            str(r["resold"]),
            str(r["resold_at_profit"]),
            _num(r["profit_p50"]),
            _num(r["held_p50"], "{:.0f}"),
        )
    console.print(table)

    managers = Table(title=f"Managers — {chosen or 'all seasons'}, ranked by realised profit")
    for column in (
        "Manager",
        "Buys",
        "Paid p50",
        "Pts/match p50",
        "Spent",
        "Resold",
        "At profit",
        "Realised profit",
    ):
        managers.add_column(column, justify="right")
    for r in by_manager:
        name = f"{r['manager']}{' (us)' if r['is_self'] else ''}"
        managers.add_row(
            name,
            str(r["buys"]),
            _pct(r["premium_p50"]),
            _num(r["points_p50"], "{:.1f}"),
            _num(r["spent"]),
            str(r["resold"]),
            str(r["resold_at_profit"]),
            _num(r["realised_profit"]),
        )
    console.print(managers)
    console.print("[dim]Read-only. Premiums from 2025-07-29; points and resales from 2021.[/dim]")


@app.command("desk-drift-report")
def desk_drift_report(
    fit_cutoff: str = typer.Option(
        "2026-07-01", "--fit-cutoff", help="Fit on value paths before this day"
    ),
    season: str = typer.Option(
        "2026/2027", "--season", help="Season whose league premiums set the hurdle"
    ),
):
    """M1 of the v3 spec: is 7-day drift predictable out of sample? Read-only.

    Fits the drift table (`desk/drift.py`) on every value path before the
    cutoff, predicts every Kickbase listing after it, and judges the
    pre-registered hurdle: the top decile's median 7-day drift after settling
    must beat the league's median premium for its band.
    """
    from datetime import date, datetime, timezone

    from .sim.drift_report import format_report, run
    from .store import connect

    _ensure_store()
    with connect() as conn:
        conn.execute("set transaction read only")
        report = run(
            conn,
            fit_cutoff=date.fromisoformat(fit_cutoff),
            season=season,
            now=datetime.now(timezone.utc),
        )
    for line in format_report(report):
        console.print(line, highlight=False)


@app.command("desk-validate-sim")
def desk_validate_sim():
    """M0 of the v3 spec: does the simulator reproduce history? Read-only.

    Replays every manager's transfers from his first stored squad against every
    later squad snapshot, prices each snapshot from the value paths under the
    22:00 Berlin rule, and explains our budget readings by our transfers.
    """
    from datetime import datetime, timezone

    from .sim import history
    from .sim.validate import format_validation, validate
    from .store import connect

    _ensure_store()
    with connect() as conn:
        conn.execute("set transaction read only")
        snapshots = history.load_squad_snapshots(conn)
        since = min((s.at for s in snapshots), default=datetime.now(timezone.utc))
        result = validate(
            snapshots,
            history.load_transfers(conn, since=since),
            history.load_value_paths(conn),
            history.load_wallet(conn),
            history.load_self_ids(conn),
        )
        names = {
            r["manager_id"]: r["name"]
            for r in conn.execute("select manager_id, name from rehoboam.managers")
        }
    for line in format_validation(result, names):
        console.print(line, highlight=False)


@app.command("desk-holdout")
def desk_holdout(
    frozen_at: str = typer.Option(
        ..., "--frozen-at", help="When the configuration was frozen (its tag's commit time, ISO)"
    ),
    mu_scale: float = typer.Option(1.0, "--mu-scale"),
    blend: bool = typer.Option(True, "--blend/--no-blend"),
    fit_cutoff: str = typer.Option("2026-07-01", "--fit-cutoff"),
    flip_book: bool = typer.Option(False, "--flipbook/--planner", help="M2-17's flip book"),
    debt: bool = typer.Option(False, "--debt/--no-debt", help="planned debt between rounds"),
    core_upgrades: bool = typer.Option(False, "--core/--no-core", help="ADR-0008's core book"),
    capital_neutral: bool = typer.Option(
        False, "--capital-neutral/--core-first-claim", help="ADR-0010's capital-neutral core"
    ),
    spend_surplus: bool = typer.Option(
        False, "--spend-surplus", help="ADR-0013: the core spends spare cash on upgrades"
    ),
    season_horizon: bool = typer.Option(
        False, "--season-horizon", help="ADR-0013: money counts to the season's end"
    ),
    fill_holes: str = typer.Option(
        "", "--fill-holes", help='ADR-0011: "squad" fills every empty slot; "core" also stand-ins'
    ),
    repay_check: str = typer.Option(
        "",
        "--repay-check",
        help='M4-14: a core buy must survive the repayment ("self", "upgrades" or "core")',
    ),
):
    """The rolling freeze (ADR-0007): a frozen configuration on rounds after its freeze.

    Run it from a worktree of the configuration's tag, so the code is the code
    that was frozen: `git worktree add ../v3-frozen-N v3-frozen-N`. Paths start
    from our real squad every two days, from the freeze to the first round after
    it. Only rounds that have finished count. Read-only.
    """
    from dataclasses import replace
    from datetime import date, datetime, timezone

    from .sim import backtest
    from .sim.engine import Policy
    from .store import connect

    frozen = datetime.fromisoformat(frozen_at)
    if frozen.tzinfo is None:
        raise typer.BadParameter("--frozen-at needs a timezone, e.g. 2026-11-11T18:00:00+00:00")
    now = datetime.now(timezone.utc)
    _ensure_store()
    with connect() as conn:
        conn.execute("set transaction read only")
        world, league = backtest.load(conn, fit_cutoff=date.fromisoformat(fit_cutoff), until=now)
    policy = Policy(
        mu_scale=mu_scale,
        price_blend=blend,
        flipbook=flip_book,
        planned_debt=debt,
        core_upgrades=core_upgrades,
        core_capital_neutral=capital_neutral,
        core_fills_holes=fill_holes,
        core_spends_surplus=spend_surplus,
        core_buys_survive_repay=repay_check,
    )
    if season_horizon:
        world = replace(world, reset_at=backtest.SEASON_END)
    report = backtest.holdout(world, league, policy, frozen_at=frozen, now=now)
    if report is None:
        console.print(
            f"No round that kicked off after {frozen:%Y-%m-%d %H:%M} UTC has finished yet."
        )
        return
    console.print(backtest.format_ensemble(report), highlight=False)


@app.command("desk-reconcile")
def desk_reconcile(
    since: str = typer.Option(
        "2026-11-23T15:36:00+00:00", "--since", help="our real state to start from (go-live)"
    ),
    policy_name: str = typer.Option(
        "", "--policy", "-p", help="a named configuration; default: the live one (live/v3)"
    ),
    fit_cutoff: str = typer.Option("2026-07-01", "--fit-cutoff"),
):
    """M4-12: the replay beside live, round by round, from our real squad, wallet and books.

    Run after every round. Where live and the replay part, the simulator differs from the
    league, and every scorecard verdict reads that difference. Read-only.
    """
    from dataclasses import replace
    from datetime import date, datetime, timezone

    from .live import v3
    from .sim import backtest, history, reconcile
    from .store import connect

    policy = backtest.NAMED_POLICIES[policy_name] if policy_name else v3.POLICY
    start = datetime.fromisoformat(since)
    end = datetime.now(timezone.utc)
    with connect() as conn:
        conn.execute("set transaction read only")
        world, league = backtest.load(conn, fit_cutoff=date.fromisoformat(fit_cutoff), until=end)
        lineups = history.load_lineups(conn)
        names = {
            str(r["player_id"]): r["name"]
            for r in conn.execute("select player_id, name from rehoboam.player_table").fetchall()
        }
    world = replace(backtest._with_blends(world, policy), reset_at=backtest.SEASON_END)
    checks = reconcile.reconcile(world, league, policy, start, end, lineups)
    if not checks:
        console.print("No round has kicked off since the start.")
        return

    def who(ids):
        return ", ".join(names.get(p, p) for p in ids) or "-"

    for c in checks:
        official = f"{c.live_official:.0f}" if c.live_official is not None else "?"
        console.print(
            f"MD{c.day_number}: live {c.live:.0f} (Kickbase {official})  "
            f"replay scoring our squad {c.scored_real_squad:.0f}  replay {c.replay:.0f}",
            highlight=False,
        )
        if c.only_replay or c.only_live:
            console.print(f"  only in the replay: {who(c.only_replay)}", highlight=False)
            console.print(f"  only in live:       {who(c.only_live)}", highlight=False)


@app.command("desk-scorecard")
def desk_scorecard(
    policies: list[str] = typer.Option(
        ["no empty slot"], "--policy", "-p", help="named configurations (backtest.NAMED_POLICIES)"
    ),
    baseline: str = typer.Option("", "--baseline", "-b", help="the configuration to beat"),
    fit_cutoff: str = typer.Option("2026-07-01", "--fit-cutoff"),
    day0: int = typer.Option(
        0,
        "--day0",
        help="start every path like the reset: no squad, this much cash (e.g. 200000000)",
    ),
    day0_squad: int = typer.Option(
        0,
        "--day0-squad",
        help="start every path like a random-team reset: a dealt squad and this much cash "
        "(e.g. 80000000)",
    ),
    season_horizon: bool = typer.Option(
        False, "--season-horizon", help="money counts to the season's end, as after the reset"
    ),
    window_name: str = typer.Option(
        "w1",
        "--window",
        help="w1 (09-22 → 11-11, the dev set), w2 (10-20 → 11-30) or w3 (11-24 → 12-15)",
    ),
):
    """ADR-0012: money, missing players and points, against the league's top three.

    Each configuration over the 15 daily windows of W1 (or W2), beside the three managers
    with the most profit over the same windows. With --baseline, says whether the
    change is kept: no axis worse beyond noise, at least one better. Read-only.
    """
    from datetime import date

    from .sim import backtest
    from .store import connect

    unknown = [p for p in [*policies, baseline] if p and p not in backtest.NAMED_POLICIES]
    if unknown:
        raise typer.BadParameter(f"unknown: {unknown}; known: {list(backtest.NAMED_POLICIES)}")
    window = backtest.WINDOWS.get(window_name)
    if window is None:
        raise typer.BadParameter(f"unknown window {window_name!r}; known: {list(backtest.WINDOWS)}")
    _ensure_store()
    with connect() as conn:
        conn.execute("set transaction read only")
        world, league = backtest.load(
            conn, fit_cutoff=date.fromisoformat(fit_cutoff), until=window.end
        )
    if day0 and day0_squad:
        raise typer.BadParameter("--day0 and --day0-squad are two different resets; pick one")
    budget = day0 or None
    squad_budget = day0_squad or None
    horizon = backtest.SEASON_END if season_horizon else None
    span = {"starts": backtest.daily_starts(window), "end": window.end}
    base = (
        backtest.scorecard(
            world,
            league,
            backtest.NAMED_POLICIES[baseline],
            day0_budget=budget,
            day0_squad_budget=squad_budget,
            horizon=horizon,
            **span,
        )
        if baseline
        else None
    )
    for name in policies:
        card = backtest.scorecard(
            world,
            league,
            backtest.NAMED_POLICIES[name],
            day0_budget=budget,
            day0_squad_budget=squad_budget,
            horizon=horizon,
            **span,
        )
        console.print(f"[bold]{name}[/bold]", highlight=False)
        console.print(backtest.format_scorecard(card, base), highlight=False)


@app.command("reset-books")
def reset_books(
    reset_at: str = typer.Option(
        ...,
        "--reset-at",
        help="when Kickbase reset the league (ISO with timezone, e.g. 2026-12-28T10:00:00+00:00); "
        "any time between the reset and the bot's first purchase after it",
    ),
    apply: bool = typer.Option(False, "--apply", help="write the plan; without it, a dry run"),
    league_index: int = typer.Option(0, "--league", "-l", help="League index (0 for first league)"),
):
    """After the winter soft reset: forget the squad Kickbase took, book the one it dealt.

    Drops every purchase and open bid recorded before the reset (a dealt player we held as
    a flip would stay a flip; an old bid on a dealt player would read as an auction won)
    and books each dealt player at his market value as core, so rule I4 has a basis. Reads
    the squad from Kickbase (GET only); writes the store only with --apply, in one
    transaction. Run it after the reset and before the next session.
    """
    from datetime import datetime, timezone

    from .bid_learner import BidLearner
    from .services.reset_books import plan_reset

    at = datetime.fromisoformat(reset_at)
    if at.tzinfo is None:
        raise typer.BadParameter("--reset-at needs a timezone, e.g. 2026-12-28T10:00:00+00:00")
    _ensure_store()
    api, _settings, league = _login_and_get_league(league_index)
    squad = api.get_squad(league)
    learner = BidLearner()
    try:
        plan = plan_reset(
            squad=squad,
            tracked=learner.tracked_purchase_dates(),
            pending={
                str(b["player_id"]): float(b["timestamp"]) for b in learner.get_pending_bids()
            },
            reset_at=at.timestamp(),
            now=datetime.now(timezone.utc).timestamp(),
        )
    except ValueError as e:
        console.print(f"[red]refused: {e}[/red]")
        raise typer.Exit(code=1) from e

    console.print(f"Reset at {at:%Y-%m-%d %H:%M %Z}; squad of {len(squad)}")
    console.print(
        f"Drop {len(plan.drop_tracked)} pre-reset purchase(s): {', '.join(plan.drop_tracked) or '-'}"
    )
    console.print(
        f"Drop {len(plan.drop_pending)} pre-reset bid(s): {', '.join(plan.drop_pending) or '-'}"
    )
    console.print(f"Book {len(plan.rebook)} dealt player(s) as core at market value:")
    for r in plan.rebook:
        console.print(f"  {r.player_name:28} {r.market_value:>12,}")
    if plan.unpriced:
        console.print(f"[yellow]No market value, not booked: {', '.join(plan.unpriced)}[/yellow]")
    if not apply:
        console.print("[yellow]DRY RUN - nothing written (add --apply)[/yellow]")
        return
    learner.apply_reset_books(plan)
    console.print("[green]✓ books reset[/green]")


@app.command("v3-status")
def v3_status(
    league_index: int = typer.Option(0, "--league", "-l", help="League index (0 for first league)"),
):
    """Read-only: what v3 (the frozen configuration) would do with the real squad now.

    GET calls to Kickbase and a read-only store transaction only. Never places,
    cancels or sells, never writes a row, and never runs the legacy session (so it
    cannot touch a Top-5 forced sale). The dry run of every new sell path.
    """
    from datetime import datetime, timezone

    from .desk.eleven import ELEVEN, best_eleven
    from .live import v3
    from .sim import engine
    from .sim.history import value_day
    from .store import connect

    api, _settings, league = _login_and_get_league(league_index)
    now = datetime.now(timezone.utc)
    squad = api.get_squad(league)
    cash = int(api.get_team_info(league).get("budget", 0))
    market = api.get_market(league)
    items = (getattr(api, "last_market_payload", None) or {}).get("it", [])
    listings = v3.listings_from_payload(items, now)
    names = {p.id: f"{p.first_name} {p.last_name}".strip() for p in [*squad, *market]}
    # No _ensure_store(): it applies pending migrations (DDL); this command never writes.
    with connect() as conn:
        conn.execute("set transaction read only")
        ids = [p.id for p in squad] + [lst.player_id for lst in listings if lst.our_bid]
        books = v3.books_from_store(conn, ids)
        snap = v3.Snapshot(
            now=now,
            cash=cash,
            squad={p.id: p.market_value for p in squad},
            listings=listings,
            books=books,
            names=names,
        )
        decision, world, at = v3.plan(conn, snap)
    unseen = [names.get(p.id, p.id) for p in squad if p.id not in world.positions]
    held = [
        pl
        for pid in snap.squad
        if (pl := engine._player(world, pid, at, snap.squad[pid], 0.0)) is not None
    ]
    kickoff = engine.next_kickoff(world, at)
    ep, eleven = best_eleven(held)
    console.print(
        (
            f"[bold]v3 ({v3.FROZEN}) at {at:%Y-%m-%d %H:%M} UTC[/bold] (value day {value_day(at)}), "
            f"next kickoff {kickoff:%a %Y-%m-%d %H:%M} UTC"
            if kickoff
            else "no kickoff ahead"
        ),
        highlight=False,
    )
    console.print(
        f"wallet {cash:,}  squad {len(squad)}  eleven {len(eleven)}/{ELEVEN} (EP {ep:.0f})  "
        f"open Kickbase listings {len(listings)}  our bids {sum(1 for x in listings if x.our_bid)}  "
        f"flips held {sum(1 for b in books.values() if b == v3.FLIP)}",
        highlight=False,
    )
    if unseen:
        console.print(
            f"[yellow]No stored prediction, invisible to v3: {', '.join(unseen)}[/yellow]",
            highlight=False,
        )
    if decision.repaying:
        console.print("[yellow]Last session before the kickoff: repay only, no bids[/yellow]")
    for line in v3.describe(decision, snap, world):
        console.print(f"  {line}", highlight=False)
    after = cash + sum(p.market_value for p in decision.sells) - sum(o.bid for o in decision.bids)
    committed = sum(x.our_bid or 0 for x in listings)
    console.print(
        f"wallet after, all bids won: {after - committed:,}. Nothing was placed or sold.",
        highlight=False,
    )


@app.command("desk-backtest")
def desk_backtest(
    mu_scale: list[float] = typer.Option(
        [1.0], "--mu-scale", help="Sweep of MU_SCALE; repeat the flag"
    ),
    fit_cutoff: str = typer.Option(
        "2026-07-01", "--fit-cutoff", help="Fit drift tables before this day"
    ),
):
    """M2 of the v3 spec: the planner over window W1 against the league. Read-only.

    Replays the `desk` planner twice a day from our real go-live squad. Auctions
    settle against the league's real buyers and kickoffs score real points. It
    reports net worth and points per matchday beside holding still, our real
    record and every rival, and the bar B1-B3.
    """
    from datetime import date

    from .sim import backtest
    from .sim.engine import Policy
    from .store import connect

    _ensure_store()
    with connect() as conn:
        conn.execute("set transaction read only")
        world, league = backtest.load(conn, fit_cutoff=date.fromisoformat(fit_cutoff))
    for scale in mu_scale:
        for line in backtest.format_report(backtest.run(world, league, Policy(mu_scale=scale))):
            console.print(line, highlight=False)
        console.print()


def _parse_day(text: str) -> float:
    from datetime import datetime

    try:
        return datetime.strptime(text, "%Y-%m-%d").timestamp()
    except ValueError as e:
        console.print(f"[red]--since must be YYYY-MM-DD: {e}[/red]")
        raise typer.Exit(code=1) from e


def _pct(value) -> str:
    return "—" if value is None else f"{float(value):+.1f}%"


@app.command("diagnose-flips")
def diagnose_flips(
    learner_db: Path = typer.Option(
        Path("logs") / "bid_learning.db",
        "--learner-db",
        help="Path to bid_learning.db (flip_outcomes).",
    ),
    corpus_db: Path = typer.Option(
        Path("logs") / "training_corpus.db",
        "--corpus-db",
        help="Path to training_corpus.db (mv_series + player_match_history).",
    ),
):
    """Decompose every completed round trip's P&L into selection, exit and entry premium (REH-75).

    Read-only, no API calls and no login. See
    docs/superpowers/specs/2026-08-19-reh-75-flip-diagnosis-design.md for the
    identity, the horizon sweep, and the pre-registered dominance rule.
    """
    from rehoboam.diagnostics.flip_diagnosis import run_diagnosis
    from rehoboam.diagnostics.flip_report import format_report

    # soft_wrap + crop=False: Console() reports width=80 whenever stdout is
    # redirected (is_terminal=False) -- the default TTY-shaped wrapping, and
    # Task 6's determinism gate redirects this straight to a file, so without
    # these the report's own tables would wrap mid-number in the delivered
    # artifact.
    console.print(format_report(run_diagnosis(learner_db, corpus_db)), soft_wrap=True, crop=False)


@app.command("replay-season")
def replay_season(
    corpus: Path = typer.Option(  # noqa: B008
        Path("logs/training_corpus.db"), help="Path to the training corpus DB"
    ),
    learning_db: Path = typer.Option(  # noqa: B008
        Path("logs/bid_learning.db"), help="Path to the learning DB with real standings"
    ),
    min_ep_gain: float | None = typer.Option(
        None,
        help=(
            "Marginal EP gain floor in real points. Defaults to the value the live "
            "bot ships with; override only for a labelled sensitivity check."
        ),
    ),
    with_flips: bool = typer.Option(
        False,
        "--with-flips",
        help=(
            "Model profit flipping (REH-68): take profit at min_sell_profit_pct "
            "and cut losses at max_loss_pct. Real flipping LOST EUR 55.3M over "
            "151 flips, so expect this to lower the result."
        ),
    ),
    with_competition: bool = typer.Option(
        False,
        "--with-competition",
        help=(
            "Model bid competition (REH-68): bid via SmartBidding and win only by "
            "exceeding what the real buyer paid. Incomplete until profit flipping "
            "lands, so treat the output as a diagnostic, not a season result."
        ),
    ),
    with_flip_buys: bool = typer.Option(
        False,
        "--with-flip-buys",
        help=(
            "Model profit-flip BUYING (REH-71): candidates from the real "
            "ProfitTrader, bid at an economic ceiling. The live bot does this; "
            "--with-flips alone only models the selling half."
        ),
    ),
    pacing: bool = typer.Option(
        True,
        "--pacing/--no-pacing",
        help=(
            "Model capital pacing (REH-85): cap each bid so a reserve for the "
            "moves still needed survives it. Only bites with --with-competition, "
            "since an uncapped listing is bought at the real price regardless. "
            "On by default, matching the shipped pacing_enabled default; "
            "--no-pacing gives the unpaced comparison run."
        ),
    ),
    pacing_min_moves: int | None = typer.Option(
        None,
        "--pacing-min-moves",
        help=(
            "Moves the pacing reserve protects once the squad is full at 15/15. "
            "Defaults to the shipped pacing_in_season_min_moves Settings value; "
            "override to sweep the knob."
        ),
    ),
    pacing_max_reserve_fraction: float | None = typer.Option(
        None,
        "--pacing-max-reserve-fraction",
        help=(
            "REH-101: hard ceiling on the pacing reserve as a fraction of "
            "current budget. Defaults to the shipped "
            "pacing_max_reserve_fraction Settings value; 1.0 reproduces "
            "REH-85's unbounded reserve, 0.0 disables the reserve."
        ),
    ),
    pacing_window_days: int | None = typer.Option(
        None,
        "--pacing-window-days",
        help=(
            "Trailing window, in days, used to measure the median buy price "
            "behind the pacing reserve. Defaults to the shipped "
            "pacing_window_days Settings value; override to sweep the knob."
        ),
    ),
    pacing_min_spendable_moves: float | None = typer.Option(
        None,
        "--pacing-min-spendable-moves",
        help=(
            "REH-107: moves of typical size the reserve must always leave "
            "affordable. Defaults to the shipped pacing_min_spendable_moves "
            "Settings value; 0.0 reproduces REH-101's behaviour, higher "
            "values free up more budget per buy."
        ),
    ),
) -> None:
    """Replay the full bot across 2025/26 and report the counterfactual finish."""
    from rehoboam.replay.driver import run_replay
    from rehoboam.scoring.v2.dataset import TRAIN_MAX_SEASON

    # The replay covers 2025/26. Once that season is inside the training set,
    # the scorer has already seen every result being replayed and the number
    # comes back flattering. Say so loudly rather than let it be quoted as a
    # gate for a scorer change.
    if TRAIN_MAX_SEASON >= "2025/2026":
        console.print(
            "[yellow]LEAKY: the scorer is fitted through "
            f"{TRAIN_MAX_SEASON}, which includes the replayed 2025/26 season. "
            "This result is optimistic and is NOT a valid gate for scoring "
            "changes — compare scorers on a held-out season instead.[/yellow]"
        )

    if not corpus.exists():
        console.print(f"[red]Corpus not found: {corpus}[/red]")
        raise typer.Exit(1)
    if not learning_db.exists():
        console.print(f"[red]Learning DB not found: {learning_db}[/red]")
        raise typer.Exit(1)

    _result, report = run_replay(
        corpus_path=corpus,
        learning_db_path=learning_db,
        min_ep_gain=min_ep_gain,
        with_competition=with_competition,
        with_flips=with_flips,
        with_flip_buys=with_flip_buys,
        pacing_enabled=pacing,
        pacing_min_moves=pacing_min_moves,
        pacing_window_days=pacing_window_days,
        pacing_max_reserve_fraction=pacing_max_reserve_fraction,
        pacing_min_spendable_moves=pacing_min_spendable_moves,
    )
    console.print(report)


@app.command("replay-buy-control")
def replay_buy_control(
    corpus: Path = typer.Option(  # noqa: B008
        Path("logs/training_corpus.db"), help="Path to the training corpus DB"
    ),
    learning_db: Path = typer.Option(  # noqa: B008
        Path("logs/bid_learning.db"), help="Path to the learning DB with real standings"
    ),
) -> None:
    """Control run (REH-67): does EP ranking beat ranking by market value?"""
    from rehoboam.replay.driver import run_buy_control

    if not corpus.exists():
        console.print(f"[red]Corpus not found: {corpus}[/red]")
        raise typer.Exit(1)
    if not learning_db.exists():
        console.print(f"[red]Learning DB not found: {learning_db}[/red]")
        raise typer.Exit(1)

    console.print(run_buy_control(corpus_path=corpus, learning_db_path=learning_db))


@app.command("replay-flip-policy")
def replay_flip_policy(
    corpus: Path = typer.Option(  # noqa: B008
        Path("logs/training_corpus.db"), help="Path to the training corpus DB"
    ),
    learning_db: Path = typer.Option(  # noqa: B008
        Path("logs/bid_learning.db"), help="Path to the learning DB with real standings"
    ),
) -> None:
    """REH-71: 2x2 over flip buys x profit sells, with competition on."""
    from rehoboam.replay.driver import run_flip_policy

    if not corpus.exists():
        console.print(f"[red]Corpus not found: {corpus}[/red]")
        raise typer.Exit(1)
    if not learning_db.exists():
        console.print(f"[red]Learning DB not found: {learning_db}[/red]")
        raise typer.Exit(1)

    console.print(run_flip_policy(corpus_path=corpus, learning_db_path=learning_db))


@app.command("fit-scorer")
def fit_scorer(
    availability_k: float = typer.Option(
        20.0, "--availability-k", help="Shrinkage pseudo-count for the transition model"
    ),
    rate_k: float = typer.Option(
        5.0, "--rate-k", help="Shrinkage pseudo-count for per-player quality"
    ),
):
    """Fit the v2 scorer components and write coefficients.json.

    Trains on seasons up to 2024/25 and reports the train/holdout row split
    against the held-out 2025/26 season. Never fits on the holdout — that
    season is what the whole rebuild is judged against. Does not score
    predictions against the holdout; that's REH-56's job.
    """
    from .enrichment.corpus import TrainingCorpus
    from .scoring.v2.availability import fit_availability
    from .scoring.v2.coefficients import COEFFICIENTS_PATH, save_coefficients
    from .scoring.v2.dataset import (
        HOLDOUT_SEASON,
        TRAIN_MAX_SEASON,
        load_match_rows,
        load_positions,
        split_rows,
    )
    from .scoring.v2.features import build_feature_rows
    from .scoring.v2.rate import fit_rate

    corpus = TrainingCorpus()
    by_player = load_match_rows(corpus.db_path)
    positions = load_positions(corpus.db_path)

    all_rows = []
    for matches in by_player.values():
        all_rows.extend(build_feature_rows(matches))

    train, holdout = split_rows(all_rows)
    console.print(
        f"[cyan]train {len(train):,} rows (≤{TRAIN_MAX_SEASON}) · "
        f"holdout {len(holdout):,} rows ({HOLDOUT_SEASON})[/cyan]"
    )
    if not train:
        console.print("[red]No training rows — is the corpus populated?[/red]")
        raise typer.Exit(1)

    availability = fit_availability(train, shrinkage_k=availability_k)
    rate = fit_rate(train, positions, shrinkage_k=rate_k)

    save_coefficients(
        availability,
        rate,
        {
            "train_max_season": TRAIN_MAX_SEASON,
            "holdout_season": HOLDOUT_SEASON,
            "train_rows": len(train),
            "availability_k": availability_k,
            "rate_k": rate_k,
        },
    )

    table = Table(title="Availability transitions (fitted)")
    table.add_column("prev")
    for s in (1, 3, 4, 5):
        table.add_column(f"→{s}", justify="right")
    for prev in (1, 3, 4, 5):
        probs = availability.predict(prev)
        table.add_row(str(prev), *(f"{probs[s]:.1%}" for s in (1, 3, 4, 5)))
    console.print(table)

    rates = Table(title="Base rate by status (real points)")
    rates.add_column("status")
    rates.add_column("points", justify="right")
    for s in (1, 3, 4, 5):
        rates.add_row(str(s), f"{rate.base_rate.get(s, 0.0):.1f}")
    console.print(rates)

    console.print(f"[dim]Coefficients: {COEFFICIENTS_PATH}[/dim]")


@app.command("fit-lineup-prob")
def fit_lineup_prob_cmd(
    shrinkage_k: float = typer.Option(
        20.0, "--k", help="Pseudo-count pulling each code's counts toward the Markov row"
    ),
    max_age_days: int = typer.Option(
        3, "--max-age-days", help="Oldest status reading before kickoff that still counts"
    ),
    season: str | None = typer.Option(None, "--season", help="Defaults to the store's season"),
    write: bool = typer.Option(
        True, "--write/--dry-run", help="Write `lineup_prob` into coefficients.json"
    ),
):
    """Fit P(played status | Kickbase lineup code) from the store and show the
    outside eleven's accuracy beside it.

    Reads every played match this season with the lineup code the ingestion
    stored the day before kickoff (`CalibrationStore.lineup_code_rows`), counts
    status per code, and writes the counts as `lineup_prob` in
    coefficients.json — the scorer blends them onto the Markov row
    (`scoring/v2/lineup_prob.py`). Re-run after each matchday; the training
    set grows one matchday a week from 2026-09-14.
    """
    import time
    from collections import Counter, defaultdict

    from .scoring.v2.coefficients import COEFFICIENTS_PATH, save_lineup_prob
    from .scoring.v2.lineup_prob import LINEUP_CODES, fit_lineup_prob
    from .store.calibration_store import CalibrationStore

    _ensure_store()
    store = CalibrationStore()
    season = season or store.current_season()
    if not season:
        console.print("[red]The store has no season yet[/red]")
        raise typer.Exit(1)
    rows = store.lineup_code_rows(season=season, before=time.time(), max_age_days=max_age_days)
    if not rows:
        console.print(f"[yellow]No played matches with a stored lineup code in {season}[/yellow]")
        raise typer.Exit(1)
    matchdays = sorted({r["day_number"] for r in rows})
    model = fit_lineup_prob(
        ((r["lineup_probability"], r["status"]) for r in rows),
        shrinkage_k=shrinkage_k,
        meta={
            "season": season,
            "matchdays": matchdays,
            "rows": len(rows),
            "max_age_days": max_age_days,
            "fitted_at": time.strftime("%Y-%m-%d"),
        },
    )

    table = Table(title=f"Kickbase lineup code vs played status — {season}, MD {matchdays}")
    table.add_column("code")
    table.add_column("n", justify="right")
    table.add_column("started", justify="right")
    table.add_column("on pitch", justify="right")
    table.add_column("not in squad", justify="right")
    table.add_column("avg pts", justify="right")
    by_code: dict[int, list[dict]] = defaultdict(list)
    for r in rows:
        if r["lineup_probability"] is not None:
            by_code[int(r["lineup_probability"])].append(r)
    for code in LINEUP_CODES:
        group = by_code.get(code, [])
        if not group:
            table.add_row(str(code), "0", "-", "-", "-", "-")
            continue
        n = len(group)
        table.add_row(
            str(code),
            str(n),
            f"{sum(1 for r in group if r['status'] == 5) / n:.0%}",
            f"{sum(1 for r in group if r['status'] in (3, 5)) / n:.0%}",
            f"{sum(1 for r in group if r['status'] == 1) / n:.0%}",
            f"{sum(r['points'] for r in group) / n:.1f}",
        )
    console.print(table)

    judged = [r for r in rows if r.get("predicted_xi") is not None]
    if judged:
        xi = Table(title="Outside eleven (ligainsider) vs started")
        xi.add_column("matchday")
        xi.add_column("named", justify="right")
        xi.add_column("named & started", justify="right")
        xi.add_column("left out", justify="right")
        xi.add_column("left out & started", justify="right")
        per_md: dict[int, Counter] = defaultdict(Counter)
        for r in judged:
            c = per_md[int(r["day_number"])]
            key = "in" if r["predicted_xi"] else "out"
            c[key] += 1
            if r["status"] == 5:
                c[key + "_started"] += 1
        for md, c in sorted(per_md.items()):
            xi.add_row(
                str(md),
                str(c["in"]),
                f"{c['in_started']} ({c['in_started'] / c['in']:.0%})" if c["in"] else "-",
                str(c["out"]),
                f"{c['out_started']} ({c['out_started'] / c['out']:.0%})" if c["out"] else "-",
            )
        console.print(xi)
    else:
        console.print("[dim]No outside eleven stored for a played matchday yet[/dim]")

    if write:
        save_lineup_prob(model)
        console.print(
            f"[green]lineup_prob written to {COEFFICIENTS_PATH} "
            f"({len(rows)} rows, k={shrinkage_k})[/green]"
        )
    else:
        console.print("[dim]--dry-run: coefficients.json not written[/dim]")


@app.command("understat")
def understat_cmd(
    force: bool = typer.Option(False, "--force", help="Fetch even if the last snapshot is fresh"),
):
    """Fetch Understat's per-player xG table for the season into the store —
    what func-rehoboam-external does once per `UNDERSTAT_STALE_AFTER_HOURS`."""
    import time

    from .enrichment.understat import run_understat_refresh
    from .store.calibration_store import CalibrationStore
    from .store.understat_store import UnderstatStore

    _ensure_store()
    settings = get_settings()
    season = CalibrationStore().current_season()
    if not season:
        console.print("[red]The store has no season yet[/red]")
        raise typer.Exit(1)
    outcome = run_understat_refresh(
        UnderstatStore(),
        season=season,
        now=time.time(),
        stale_after_s=0.0 if force else settings.understat_stale_after_hours * 3600.0,
    )
    console.print(outcome)
    if outcome.get("error"):
        raise typer.Exit(1)


@app.command("predicted-xi")
def predicted_xi_cmd(
    force: bool = typer.Option(False, "--force", help="Fetch whatever the days to kickoff"),
):
    """Fetch ligainsider's predicted elevens for the upcoming matchday into the
    store — what func-rehoboam-external does within `PREDICTED_XI_DAYS_BEFORE`."""
    import time

    from .enrichment.ligainsider import run_predicted_xi_refresh
    from .store.lineup_store import PredictedLineupStore

    _ensure_store()
    settings = get_settings()
    outcome = run_predicted_xi_refresh(
        PredictedLineupStore(),
        now=time.time(),
        days_before=1e9 if force else settings.predicted_xi_days_before,
        throttle_seconds=settings.outside_source_throttle_seconds,
    )
    console.print(outcome)
    if outcome.get("error"):
        raise typer.Exit(1)


@app.command("derive-thresholds")
def derive_thresholds(
    league_index: int = typer.Option(0, "--league", help="League index"),
):
    """Measure the v2 marginal-gain distribution and propose decision thresholds.

    The constants in config.py and bidding_strategy.py were calibrated against
    the old 0-100 EP index. On real points they mean something different, and
    the old firing rates cannot be recovered (predicted_eps.marginal_ep_gain is
    NULL on every production row). This measures the real distribution against
    the current squad and market, and proposes thresholds by rarity.

    Read-only: reports numbers, changes nothing.
    """
    from .scoring.decision import DecisionEngine
    from .scoring.v2.thresholds import build_report
    from .trader import Trader

    api, settings, league = _login_and_get_league(league_index)
    trader = Trader(api, settings)
    result = trader.get_ep_recommendations_with_trends(league)

    # NOTE: `get_ep_recommendations_with_trends` returns a **dict**, not a
    # dataclass. Verified keys: buy_recs, trade_pairs, sell_recs, squad_scores,
    # lineup_map, budget, squad_size, squad_players, market_players,
    # market_scores, competitor_player_ids.
    #
    # Do NOT read marginal gains off `buy_recs`: `recommend_buys` returns only
    # the top-N already filtered and ranked, so its gains sample the good tail
    # and would push every derived threshold upward. Thresholds must be measured
    # over ALL market candidates.
    squad_scores = result["squad_scores"]
    squad_players = result["squad_players"]  # {player_id: MarketPlayer}
    market_players = result["market_players"]  # {player_id: MarketPlayer}
    market_scores = result["market_scores"]  # {player_id: PlayerScore}
    squad = list(squad_players.values())

    # calculate_marginal_ep doesn't read min_ep_to_buy/min_ep_upgrade (those
    # only gate recommend_buys/recommend_sells), so defaults are fine here —
    # DecisionEngine has no `settings` kwarg to pass through.
    engine = DecisionEngine()

    gains: list[float] = []
    for pid, player in market_players.items():
        candidate_score = market_scores.get(pid)
        if candidate_score is None:
            continue
        mep = engine.calculate_marginal_ep(
            candidate_score=candidate_score,
            candidate_player=player,
            squad=squad,
            squad_scores=squad_scores,
        )
        gains.append(mep.marginal_ep_gain)

    report = build_report(gains, min_gain=settings.min_ep_upgrade_threshold)

    table = Table(title=f"v2 marginal-gain distribution (n={report.n_candidates} positive)")
    table.add_column("percentile")
    table.add_column("marginal EP gain", justify="right")
    for name, value in report.percentiles.items():
        table.add_row(name, f"{value:.1f}")
    console.print(table)

    console.print(
        f"[cyan]{report.n_qualifying} of {report.n_candidates} candidates clear the "
        f"{settings.min_ep_upgrade_threshold:.1f} buy threshold · tiers by "
        f"{report.method}[/cyan]"
    )
    proposed = Table(title="Proposed tier thresholds")
    proposed.add_column("tier")
    by_rarity = report.method == "rarity"
    proposed.add_column("basis")
    proposed.add_column("threshold", justify="right")
    for name, rarity, multiple in (
        ("must_have", "top 15%", "2.5x"),
        ("strong_upgrade", "top 30%", "1.5x"),
        ("solid_upgrade", "top 50%", "1.0x"),
    ):
        # Labelling a fallback tier "top 15%" would claim a rarity that was
        # never measured.
        basis = rarity if by_rarity else f"{multiple} threshold"
        proposed.add_row(name, basis, f"{report.proposed[name]:.1f}")
    console.print(proposed)
    console.print("[dim]Read-only. Apply these by editing config.py / bidding_strategy.py.[/dim]")


# ---------------------------------------------------------------------------
# The store (spec 2026-09-11 §1): Supabase Postgres via the transaction pooler
# ---------------------------------------------------------------------------


@app.command("migrate")
def migrate_cmd(
    dsn: str | None = typer.Option(
        None, "--dsn", help="Override DATABASE_ADMIN_URL / DATABASE_URL for this run."
    ),
):
    """Apply unapplied store migrations (idempotent)."""
    from .store import StoreUnconfigured, connect
    from .store.migrate import migrate

    try:
        with connect(_admin_dsn(dsn)) as conn:
            applied = migrate(conn)
    except StoreUnconfigured as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e
    console.print(f"applied {len(applied)} migration(s): {', '.join(applied) or 'none'}")


@app.command("db-bootstrap")
def db_bootstrap_cmd(
    admin_dsn: str | None = typer.Option(
        None,
        "--admin-dsn",
        help="Admin connection string (the postgres user). Defaults to DATABASE_ADMIN_URL / DATABASE_URL.",
    ),
    role_password: str | None = typer.Option(
        None,
        "--role-password",
        help="Password for rehoboam_bot; generated when omitted.",
    ),
):
    """Create the rehoboam_bot role and grant it the rehoboam schema (idempotent)."""
    import secrets

    from .store import StoreUnconfigured, connect
    from .store.bootstrap import ROLE, bootstrap

    generated = role_password is None
    password = role_password or secrets.token_urlsafe(24)
    try:
        with connect(_admin_dsn(admin_dsn)) as conn:
            result = bootstrap(conn, password)
    except StoreUnconfigured as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e
    if result["role_created"]:
        console.print(f"[green]created role {ROLE}[/green]")
        if generated:
            console.print(
                "[yellow]Generated password (shown once — put it in Key Vault and .env):[/yellow]"
            )
            console.print(password)
        console.print(
            f"[dim]Pooler username for this role is {ROLE}.<project-ref>; "
            "port 6543; database postgres.[/dim]"
        )
    else:
        console.print(
            f"role {ROLE} already existed; grants refreshed, password unchanged "
            f"— rotate with: alter role {ROLE} password '…'"
        )


@app.command("import-sqlite")
def import_sqlite_cmd(
    learning: Path = typer.Option(  # noqa: B008
        Path("logs/bid_learning.db"), "--learning", help="bid_learning.db to import."
    ),
    corpus: Path = typer.Option(  # noqa: B008
        Path("logs/training_corpus.db"),
        "--corpus",
        help="training_corpus.db to import.",
    ),
    cache: Path = typer.Option(  # noqa: B008
        Path("logs/player_history.db"), "--cache", help="player_history.db to import."
    ),
    dsn: str | None = typer.Option(None, "--dsn", help="Override DATABASE_URL for this run."),
):
    """Copy the SQLite state into the store; safe to re-run (rows never duplicate)."""
    from .store import StoreUnconfigured, connect
    from .store.import_sqlite import import_all
    from .store.migrate import migrate

    try:
        with connect(_admin_dsn(dsn)) as conn:
            migrate(conn)
            reports = import_all(conn, learning=learning, corpus=corpus, cache=cache)
    except StoreUnconfigured as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e
    table = Table(title="import-sqlite")
    table.add_column("table")
    table.add_column("sqlite rows", justify="right")
    table.add_column("postgres rows (total)", justify="right")
    table.add_column("skipped columns")
    any_skipped = False
    for r in reports:
        sqlite_rows = "absent" if r.sqlite_rows < 0 else str(r.sqlite_rows)
        skipped = ", ".join(r.skipped_columns) if r.skipped_columns else "—"
        if r.skipped_columns:
            any_skipped = True
        table.add_row(r.table, sqlite_rows, str(r.postgres_rows), skipped)
    console.print(table)
    if any_skipped:
        console.print(
            "[yellow]Some source columns have no home in the store — "
            "see the skipped columns above.[/yellow]"
        )


@app.command("corpus-pull")
def corpus_pull_cmd(
    out: Path = typer.Option(  # noqa: B008
        Path("logs/training_corpus.db"),
        "--out",
        help="SQLite file for the corpus tables.",
    ),
    learning_out: Path = typer.Option(  # noqa: B008
        Path("logs/bid_learning.db"),
        "--learning-out",
        help="SQLite file for the replay's learning tables (flip_outcomes, "
        "matchday_lineup_results, league_rank_history).",
    ),
    dsn: str | None = typer.Option(None, "--dsn", help="Override DATABASE_URL for this run."),
):
    """Write the corpus and the replay's learning tables from the store into local SQLite files."""
    from .store import StoreUnconfigured, connect
    from .store.corpus_pull import pull_corpus, pull_replay_tables

    try:
        with connect(dsn) as conn:
            written = pull_corpus(conn, out)
            replay_written = pull_replay_tables(conn, learning_out)
    except StoreUnconfigured as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1) from e
    for name, n in written.items():
        console.print(f"{name}: {n} row(s) written")
    console.print(f"[green]corpus written to {out}[/green]")
    for name, n in replay_written.items():
        console.print(f"{name}: {n} row(s) written")
    console.print(f"[green]replay tables written to {learning_out}[/green]")


@app.callback()
def callback(
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="Enable DEBUG logging on the console (file log is always DEBUG).",
    ),
):
    """Rehoboam — KICKBASE trading bot with aggressive auto mode."""
    setup_logging(verbose=verbose)
    logger.debug("CLI invoked (verbose=%s)", verbose)
