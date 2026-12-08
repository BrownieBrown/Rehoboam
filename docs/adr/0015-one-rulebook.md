# ADR-0015 — One rulebook: every buy a riser, every player out at the turn but the backbone

**Status:** Rejected by measurement, 2026-12-08 (spec §12, M4-11) · **Would have amended:** ADR-0008, ADR-0010

## Context

Two weeks live (2026-11-23 → 12-08), ledger from `transfer_outcomes`:

- The flip book bought 8 players, all after a rising night, and made **+€5.59m** (7 of 8 won).
- The core bought 5 and lost **−€5.29m** (Lemperle −3.07m, El-Faouzi −2.54m, Machino −0.31m so
  far), entered on flat or falling nights (+0.5%, +0.7%, −5.9%), and they scored about 36
  points a matchday each against 63–108 expected. A hand bid on the core's target (Ljubičić)
  lost −0.61m.
- Our buys since go-live are second best in the league (−€0.31m; Bebè −€27.9m), but our points
  are last: 586 a matchday against 1,000–1,145 for the top six. Bonnie scores 1,074 from a
  smaller squad than ours (€136m vs €148m).
- The holdout of `v3-frozen-7` (MD10–MD11) beats our real record by +141.5 points a matchday and
  still sits 252.5 below the rivals' median.
- Every incident needed a hand fix: a full squad where nothing can happen (M4-8), an injured
  only keeper nobody covers, core players falling with no exit (M4-9, M4-10), hole fills that
  buy expected fallers.

ADR-0008 gave only the flip book the leaders' price discipline. The core, which spends most of
the capital, buys on expected points per euro alone and has no exit. ADR-0001 measured the
leaders: they buy after rising nights, sell when the run stops, hold 13–14 players. ADR-0010
noted the cost of a capital-neutral core: it never turns profit into squad value.

Marco, 2026-12-08: no Telegram (noise), and "reset day changes nothing except giving us a fresh
start, the logic is the same": the design must handle these states on its own, from now on.

## Decision

One rulebook for every player we hold or buy, on top of `v3-frozen-8`:

1. **Every points buy is a riser.** A core buy must clear its premium with its expected drift,
   the flip book's own entry test (`core.upgrade(holds_value=True)`, M2-20). A faller may fill
   a hole only inside `URGENT_DAYS` of the kickoff, when the hole would otherwise cost −100.
1. **Everyone but the backbone leaves at the turn, make before break.** The backbone is the
   core's `CORE_TURN_KEEP` best scorers by points per appearance (`core.backbone`). Any other
   core player whose value fell, held a week, is swapped for a listing that keeps the eleven's
   points and does not fall (`core.swaps`, M4-10 B).
1. **One slot stays free.** The flip book fills at most `MAX_SQUAD − 1`, so the core can always
   buy before it sells, and an injured starter's cover is one bid away.
1. **The backbone stays on the bench.** A backbone player the eleven no longer uses (injured) is
   kept, not sold; only the repayment before a kickoff may sell him, last.

The repayment and the flip book's trading are unchanged.

## Consequences

- To be measured before it is adopted: the leader scorecard (ADR-0012) against `v3-frozen-8` on
  W1, W2 and both day-0 runs, then a read-only run on the real squad. Live switches only on
  Marco's word, as a new frozen tag.
- Fewer rules than the incidents asked for: the four replace the rotation (M4-8), the core turn
  exit (M4-9) and the hand sales of 2026-12-07.

## Result (M4-11)

Scorecard against `v3-frozen-8` (pts/MD, money; W1, W2, day 0 W1, day 0 W2):

|                                 | W1           | W2                      | day 0 W1     | day 0 W2              |
| ------------------------------- | ------------ | ----------------------- | ------------ | --------------------- |
| `v3-frozen-8`                   | 950, +€29.4m | 923, +€32.0m            | 947, +€12.8m | 560, +€1.6m           |
| the four rules together         | 848, +€24.1m | 929, +€34.9m            | 719, +€9.2m  | 480, +€7.8m, 9 empty  |
| 1 alone: points buys hold value | 823, +€26.7m | **957, +€38.9m (KEEP)** | 594, +€10.0m | 443, +€15.5m, 8 empty |
| 2 alone: swaps (M4-10 B)        | 939, +€28.9m | **938, +€38.5m (KEEP)** | 920, +€11.3m | 567, +€2.3m           |
| 3 alone: one slot free          | 948, +€24.0m | 936, +€24.1m            | 922, +€5.7m  | 613, −€1.4m           |
| 4 alone: backbone on the bench  | 927, +€26.0m | 910, +€32.9m            | 928, +€7.9m  | 550, +€1.6m           |

Every rule fails ADR-0012 alone and together. Rule 1 is the cost: a core that buys only
listings expected to hold value cannot build an eleven from zero (day 0 W1 947 → 594) and
fields weaker elevens on W1; the best scorer on the market when a slot needs him is often not
rising. Rule 3 costs the flip book €3–8m. Rules 1 and 2 win on W2 (the recent window) and lose
on W1: regime-dependent, so the next evidence is the holdout of weeks they have not seen. The
holdout of `v3-frozen-7` also puts the replay +141.5 pts/MD above our real record (MD10–MD11):
the points axis of the simulator is optimistic, and reconciling it with live comes before
another redesign.
