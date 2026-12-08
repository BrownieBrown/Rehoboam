# rehoboam/sim — the v3 verdict

Backtest and paper trading for `rehoboam/desk` (spec v3 §8, ADR-0005). Read-only against the
store. Every number a decision rests on goes in the spec's run log (§12).

- `history.py` loads the history. `value_day` is the 22:00 Berlin rule: keep it identical to
  migration 024. Value paths are `mv_series` with gaps filled from `player_status_daily`
  (`mv_series` is refreshed weekly).
- `auction.py`: would a bid have won? Against the league's real buyer, or at the value at
  expiry when nobody bought it.
- `validate.py` (`rehoboam desk-validate-sim`): the simulator reproduces every squad, every
  value and our wallet. Run it before trusting any counterfactual.
- `drift_report.py` (`rehoboam desk-drift-report`): M1, out-of-sample drift.
- `engine.py` + `backtest.py` (`rehoboam desk-backtest`): v3 replayed twice a day against real
  auctions and real points, beside every rival. `engine.decide()` is one two-book session as a
  pure `Decision`: the replay applies it, the live session executes the same one, so the
  backtest keeps describing what the bot does. Bids and wins carry their book (`core`/`flip`).
  `decide` honours the league's 3-a-club rule (`World.clubs`, `config.MAX_PLAYERS_PER_CLUB`,
  the gate's own constant): a league rule the replay must model, or it scores illegal squads.
- `reconcile.py` (`rehoboam desk-reconcile`, M4-12): the replay beside live, round by round, from our real
  squad, wallet and books at go-live. Run it after every round: where live and the replay part, the
  simulator differs from the league and every scorecard verdict reads it. Two such defects made the
  replay +141.5 pts/MD optimistic until 2026-12-08: `start_state` dropped the books (inherited flips
  started as core), and a session could not see the listings its own market fetch recorded
  (`engine.SESSION_FETCH`).
- Scorecard windows (`desk-scorecard --window`): W1 (09-22 → 11-11) is the dev set, tuned on
  since M2-1; W2 (10-20 → 11-30, M4-6) asks whether a choice made on W1 still holds.
- Ensembles start every day, 15 paths (ADR-0009); the leader-level bar compares total and
  trading profit with the league's top three over the same windows.
- Paper trading is this backtest on a window that didn't exist when the configuration was
  committed. The commit's timestamp is the pre-registration.
- The rolling freeze (ADR-0007): each frozen configuration is a tag `v3-frozen-N`. Score it
  from a worktree of the tag, never from main, so the code is the code that was frozen:
  `git worktree add ../v3-frozen-N v3-frozen-N && cd ../v3-frozen-N && uv run rehoboam desk-holdout --frozen-at <tag time> …`. The frozen configurations and their flags are listed
  in the spec's run log. Tags `v3-frozen-1`..`3` predate the tie-break fix: score them with
  `PYTHONHASHSEED=0` for repeatable points.
