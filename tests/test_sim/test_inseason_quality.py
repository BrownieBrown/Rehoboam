"""M4-16: the replay and the live plan read EP with in-season quality, as of each prediction."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from rehoboam.scoring.v2.inseason import Appearance, InSeasonQuality
from rehoboam.scoring.v2.rate import RateModel
from rehoboam.sim import backtest, engine, history
from rehoboam.sim.engine import Policy
from rehoboam.sim.history import Prediction
from tests.test_sim.test_flipbook_engine import _world

UTC = timezone.utc
T0 = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
POSITIONS = {"a": "Midfielder", "b": "Midfielder", "c": "Midfielder"}
# The quality the stored predictions were made with.
LIVE = RateModel(
    base_rate={5: 90.0},
    quality={"a": 1.0, "b": 2.0},
    position_prior={"Midfielder": 0.5},
    shrinkage_k=0.0,
)


def _quality() -> InSeasonQuality:
    """a and b equal before the season; a scores 300 in a match known at T0 + 1 day."""
    past = [Appearance(p, "2025/2026", 100) for p in ("a", "b") for _ in range(10)]
    now = [Appearance("a", "2026/2027", 300, T0 + timedelta(days=1))]
    return InSeasonQuality(
        past + now, POSITIONS, current_season="2026/2027", decay=1.0, shrinkage_k=0.0
    )


class TestRescalingPredictions:
    def test_each_prediction_moves_to_the_quality_known_when_it_was_made(self):
        q = _quality()
        before, after = T0, T0 + timedelta(days=2)
        preds = {
            "a": (Prediction(before, 50.0, 7), Prediction(after, 50.0, 8)),
            "b": (Prediction(before, 60.0, 7),),
        }
        out = engine.rescale_predictions(preds, POSITIONS, q, LIVE)
        assert out["a"][0].ep == pytest.approx(50.0 * q.multiplier(before, "a", None) / 1.0)
        assert out["a"][1].ep == pytest.approx(50.0 * q.multiplier(after, "a", None) / 1.0)
        assert out["a"][1].ep > out["a"][0].ep  # the 300 counts only once it is known
        assert out["b"][0].ep == pytest.approx(60.0 * 1.0 / 2.0)  # live had b at 2.0

    def test_a_player_without_a_quality_moves_between_position_priors(self):
        q = _quality()
        preds = {"c": (Prediction(T0, 40.0, 7),)}
        out = engine.rescale_predictions(preds, POSITIONS, q, LIVE)
        assert out["c"][0].ep == pytest.approx(40.0 * q.at(T0)[1]["Midfielder"] / 0.5)

    def test_everything_but_ep_is_kept(self):
        pred = Prediction(T0, 50.0, 7, p_appear=0.9)
        out = engine.rescale_predictions({"a": (pred,)}, POSITIONS, _quality(), LIVE)
        assert out["a"][0] == replace(pred, ep=out["a"][0].ep)


class TestTheWorld:
    def _world(self):
        world = _world()
        pid = next(iter(world.predictions))
        return replace(
            world,
            predictions={pid: world.predictions[pid]},
            positions={pid: "Midfielder"},
            quality=_quality(),
            scored_with=LIVE,
            blends=((T0, None),),
        )

    def test_it_rescales_once_and_drops_blends_fitted_on_the_old_ep(self):
        world = self._world()
        once = engine.with_inseason_quality(world)
        assert once.quality_applied
        assert once.blends == ()
        assert engine.with_inseason_quality(once) is once

    def test_asking_for_it_without_the_history_fails_loudly(self):
        with pytest.raises(ValueError):
            engine.with_inseason_quality(replace(self._world(), quality=None))

    def test_the_backtest_applies_it_only_when_the_policy_asks(self):
        world = self._world()
        off = backtest._with_blends(world, Policy())
        on = backtest._with_blends(world, Policy(inseason_quality=True))
        assert not off.quality_applied and off.predictions == world.predictions
        assert on.quality_applied


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _Conn:
    def __init__(self, *results):
        self._results = list(results)

    def execute(self, *_args, **_kwargs):
        return _Rows(self._results.pop(0))


def test_a_current_result_is_known_after_the_whistle_and_the_next_ingest():
    rows = [
        {"player_id": "a", "season": "2025/2026", "points": 80, "match_date": None},
        {
            "player_id": "a",
            "season": "2026/2027",
            "points": 90,
            "match_date": "2026-10-03T13:30:00Z",
        },
        {"player_id": "a", "season": "2026/2027", "points": 90, "match_date": None},
    ]
    conn = _Conn(rows, [{"player_id": "a", "position": "Midfielder"}])
    apps, positions = history.load_quality_history(conn, current_season="2026/2027")
    whistle = datetime(2026, 10, 3, 13, 30, tzinfo=UTC) + history.MATCH_LENGTH
    assert apps == (
        Appearance("a", "2025/2026", 80),
        Appearance("a", "2026/2027", 90, whistle + history.RESULT_LAG),
        Appearance("a", "2026/2027", 90, None),
    )
    assert positions == {"a": "Midfielder"}
