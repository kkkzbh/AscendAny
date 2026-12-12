from __future__ import annotations

import math

from ascendany_recommendation_trainer.dataset import _fresh_ratings, _percentile_scores, _round6


def test_percentile_scores_match_midrank_semantics() -> None:
    assert _percentile_scores({1: 1.0, 2: 1.0, 3: 3.0}, low=0.0, high=1.0) == {
        1: 33.333333,
        2: 33.333333,
        3: 83.333333,
    }


def test_go_round6_uses_half_away_from_zero() -> None:
    assert _round6(0.0000005) == 0.000001
    assert _round6(-0.0000005) == -0.000001


def test_fresh_rating_is_monotonic_in_rank() -> None:
    actors = list(range(1, 6))
    ratings = _fresh_ratings(actors, {actor: actor for actor in actors})
    assert all(math.isfinite(value) for value in ratings.values())
    assert [ratings[actor] for actor in actors] == sorted(
        [ratings[actor] for actor in actors], reverse=True
    )

