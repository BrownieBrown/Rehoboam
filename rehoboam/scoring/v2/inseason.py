"""Per-player quality that keeps learning through the season (spec v3 M4-16).

`rate.fit_rate` fits one quality multiplier per player from every training
season (the corpus reaches back to 2013/14), each season weighted the same,
and the result is frozen before the season starts. Two kinds of player come
out wrong. A role changer's substitute seasons drag his quality as a starter
down: Petkov is 0.92 on his 2022–24 bench seasons and scores 111.8 a match
this season. A decliner's good past hides a bad season: Diks is 1.25 and
scores 43.2 a match.

Here each season is weighted ``decay ** (seasons before the current one)``,
and the current season's results count at full weight from the moment they
are known. Measured out of sample on 2026/27 MD4–13 (4,696 live
predictions), with ``decay`` 0.7: MAE 33.50 → 33.00, Spearman 0.646 → 0.655;
the top 50 by EP were over-predicted by +8.9 instead of +12.9. It won MAE on
8 of 10 matchdays and Spearman on 9 of 10.

The estimator is `fit_rate`'s own, with weights: points per scored appearance
(status 3 or 5) over a reference, shrunk toward the position's mean with
pseudo-count ``shrinkage_k``. With ``decay=1`` and nothing from the current
season it is `fit_rate`'s quality exactly. Only the quality changes, and EP is
linear in it, so a live prediction rescales as
``ep * multiplier(new) / RateModel.multiplier(live)``.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from rehoboam.scoring.v2.rate import DEFAULT_SHRINKAGE_K

DECAY = 0.7  # a season's weight per season of age (M4-16)
SCORED_STATUSES = (3, 5)  # came on, started: the appearances quality is measured on


@dataclass(frozen=True)
class Appearance:
    """One scored appearance. ``known_at``: when a current-season result is known."""

    player_id: str
    season: str  # "YYYY/YYYY"
    points: float
    known_at: datetime | None = None


def _start(season: str) -> int:
    return int(season[:4])


Quality = tuple[Mapping[str, float], Mapping[str, float]]  # per player, per position


class InSeasonQuality:
    """Quality as of any moment of the current season, from what was known then."""

    def __init__(
        self,
        appearances: Iterable[Appearance],
        positions: Mapping[str, str],
        *,
        current_season: str,
        decay: float = DECAY,
        shrinkage_k: float = DEFAULT_SHRINKAGE_K,
    ):
        current = _start(current_season)
        self._positions = dict(positions)
        self._k = shrinkage_k
        sums: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        later: list[tuple[datetime, str, float]] = []
        for a in appearances:
            start = _start(a.season)
            if start > current:
                continue
            if start == current:
                if a.known_at is not None:
                    later.append((a.known_at, a.player_id, float(a.points)))
                continue
            weight = decay ** (current - start)
            sums[a.player_id][0] += weight * a.points
            sums[a.player_id][1] += weight
        self._past = {pid: (s[0], s[1]) for pid, s in sums.items()}
        later.sort(key=lambda r: r[0])
        self._current = later
        self._times = [r[0] for r in later]
        self._cache: dict[int, Quality] = {}

    def at(self, when: datetime) -> Quality:
        """Quality and position priors from every result known at ``when``."""
        seen = bisect_right(self._times, when)
        if seen not in self._cache:
            self._cache[seen] = self._fit(seen)
        return self._cache[seen]

    def multiplier(self, when: datetime, player_id: str, position: str | None) -> float:
        """What `RateModel.multiplier` would be at ``when``: his own, his position's, or 1.0."""
        quality, prior = self.at(when)
        own = quality.get(player_id)
        return own if own is not None else prior.get(position or "", 1.0)

    def _fit(self, seen: int) -> Quality:
        sums = {pid: list(s) for pid, s in self._past.items()}
        for _, pid, points in self._current[:seen]:
            s = sums.setdefault(pid, [0.0, 0.0])
            s[0] += points
            s[1] += 1.0
        total = sum(s[0] for s in sums.values())
        weight = sum(s[1] for s in sums.values())
        if total == 0.0 or weight == 0.0:
            return {}, {}
        reference = total / weight
        raw = {pid: s[0] / s[1] / reference for pid, s in sums.items()}
        by_position: dict[str, list[float]] = defaultdict(list)
        for pid, q in raw.items():
            if position := self._positions.get(pid):
                by_position[position].append(q)
        prior = {pos: sum(qs) / len(qs) for pos, qs in by_position.items()}
        quality = {
            pid: (s[1] * raw[pid] + self._k * prior.get(self._positions.get(pid, ""), 1.0))
            / (s[1] + self._k)
            for pid, s in sums.items()
        }
        return quality, prior
