"""Tests for rehoboam.scoring.v2.inseason: quality that keeps learning in-season."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from rehoboam.scoring.v2.features import FeatureRow
from rehoboam.scoring.v2.inseason import Appearance, InSeasonQuality
from rehoboam.scoring.v2.rate import RateModel, fit_rate

UTC = timezone.utc
CURRENT = "2026/2027"
T0 = datetime(2026, 9, 1, tzinfo=UTC)
POSITIONS = {"starter": "Midfielder", "sub": "Midfielder", "fresh": "Midfielder", "fw": "Forward"}


def _past(pid: str, season: str, points: float, n: int = 10) -> list[Appearance]:
    return [Appearance(pid, season, points)] * n


def _now(pid: str, points: float, known_at: datetime) -> Appearance:
    return Appearance(pid, CURRENT, points, known_at)


def _feature_row(a: Appearance) -> FeatureRow:
    return FeatureRow(a.player_id, a.season, 1, 5, 90.0, 5, 5, int(a.points))


class TestItIsFitRateWhenNothingIsWeighted:
    def test_decay_one_with_no_current_results_reproduces_fit_rate(self):
        apps = (
            _past("starter", "2024/2025", 110)
            + _past("sub", "2023/2024", 20)
            + _past("sub", "2025/2026", 60, n=3)
            + _past("fw", "2025/2026", 80, n=7)
        )
        fitted = fit_rate([_feature_row(a) for a in apps], POSITIONS)
        q, prior = InSeasonQuality(apps, POSITIONS, current_season=CURRENT, decay=1.0).at(T0)
        assert q == pytest.approx(fitted.quality)
        assert prior == pytest.approx(fitted.position_prior)


class TestRecentSeasonsCountMore:
    def test_a_bench_player_turned_starter_is_judged_more_on_the_starts(self):
        # Two seasons at 25 off the bench, then a season at 118 as a starter.
        apps = (
            _past("sub", "2023/2024", 25)
            + _past("sub", "2024/2025", 25)
            + _past("sub", "2025/2026", 118)
            + _past("starter", "2025/2026", 80, n=30)
        )
        pooled, _ = InSeasonQuality(apps, POSITIONS, current_season=CURRENT, decay=1.0).at(T0)
        decayed, _ = InSeasonQuality(apps, POSITIONS, current_season=CURRENT, decay=0.5).at(T0)
        assert decayed["sub"] > pooled["sub"]


class TestTheCurrentSeasonIsSeenOnlyOnceKnown:
    def _model(self):
        apps = _past("starter", "2025/2026", 100, n=20) + _past("fw", "2025/2026", 60, n=20)
        apps += [_now("starter", 10, T0 + timedelta(days=d)) for d in (1, 8, 15)]
        return InSeasonQuality(apps, POSITIONS, current_season=CURRENT, decay=0.7)

    def test_a_result_is_not_used_before_it_is_known(self):
        model = self._model()
        before, _ = model.at(T0)
        same, _ = model.at(T0 + timedelta(days=1) - timedelta(seconds=1))
        assert same == before

    def test_bad_results_this_season_lower_the_quality_as_they_arrive(self):
        model = self._model()
        q = [model.at(T0 + timedelta(days=d))[0]["starter"] for d in (0, 1, 8, 15)]
        assert q[0] > q[1] > q[2] > q[3]

    def test_a_newcomer_gets_his_own_quality_once_he_has_played(self):
        apps = _past("fw", "2025/2026", 60, n=20) + _past("starter", "2025/2026", 60, n=20)
        apps += [_now("fresh", 150, T0)]
        model = InSeasonQuality(apps, POSITIONS, current_season=CURRENT, decay=0.7)
        q, prior = model.at(T0 - timedelta(seconds=1))
        assert "fresh" not in q
        q, prior = model.at(T0)
        assert q["fresh"] > prior["Midfielder"]

    def test_a_current_season_result_without_a_time_is_never_used(self):
        apps = _past("fw", "2025/2026", 60, n=20) + [Appearance("fresh", CURRENT, 150)]
        q, _ = InSeasonQuality(apps, POSITIONS, current_season=CURRENT).at(T0 + timedelta(days=365))
        assert "fresh" not in q

    def test_a_later_season_is_ignored(self):
        apps = _past("fw", "2025/2026", 60, n=20) + _past("fw", "2027/2028", 500)
        q, _ = InSeasonQuality(apps, POSITIONS, current_season=CURRENT, decay=1.0).at(T0)
        only, _ = InSeasonQuality(
            _past("fw", "2025/2026", 60, n=20), POSITIONS, current_season=CURRENT, decay=1.0
        ).at(T0)
        assert q == pytest.approx(only)


class TestTheMultiplier:
    def test_it_falls_back_to_the_position_prior_then_one(self):
        apps = _past("fw", "2025/2026", 60, n=20) + _past("starter", "2025/2026", 100, n=20)
        model = InSeasonQuality(apps, POSITIONS, current_season=CURRENT)
        q, prior = model.at(T0)
        assert model.multiplier(T0, "fw", "Forward") == q["fw"]
        assert model.multiplier(T0, "unknown", "Forward") == prior["Forward"]
        assert model.multiplier(T0, "unknown", None) == 1.0

    def test_the_live_rate_model_exposes_the_multiplier_predict_uses(self):
        rate = RateModel(
            base_rate={5: 90.0}, quality={"a": 1.4}, position_prior={"Defender": 0.9}, shrinkage_k=5
        )
        assert rate.multiplier("a", "Defender") == 1.4
        assert rate.multiplier("b", "Defender") == 0.9
        assert rate.multiplier("b", None) == 1.0
        assert rate.predict("b", 5, "Defender") == pytest.approx(90.0 * 0.9)
