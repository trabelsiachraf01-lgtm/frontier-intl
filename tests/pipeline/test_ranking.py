"""The ranking formula: a plain average of two opinions, freshness as a multiplier, and the bar."""

import pytest

from frontier_intl.pipeline.ranking import BARS, HALF_LIFE_DAYS, freshness, rank, relevance


def test_the_judge_alone_maps_one_to_five_onto_zero_to_one():
    assert [relevance(score) for score in (1, 2, 3, 4, 5)] == [0, 0.25, 0.5, 0.75, 1]


def test_relevance_is_the_plain_average_of_the_judge_and_jev():
    assert relevance(4, jev=0.55) == pytest.approx(0.65)
    assert relevance(3, jev=0.8) == pytest.approx(0.65)
    assert relevance(5, jev=0.3) == pytest.approx(0.65)


def test_the_ai_team_bar_needs_both_opinions_to_lean_yes():
    bar = BARS["ai_team"]
    assert relevance(3) < bar  # a plain 3 from the judge alone no longer passes
    assert relevance(4, jev=0.1) < bar  # a four that Jev rejects does not pass either
    assert relevance(4, jev=0.6) >= bar


def test_freshness_halves_every_half_life_and_never_goes_above_one():
    assert freshness(0) == 1
    assert freshness(HALF_LIFE_DAYS) == pytest.approx(0.5)
    assert freshness(2 * HALF_LIFE_DAYS) == pytest.approx(0.25)
    assert freshness(-1) == 1  # a source dated slightly in the future


def test_rank_is_relevance_times_freshness():
    assert rank(4, 0.7, HALF_LIFE_DAYS) == pytest.approx(relevance(4, 0.7) / 2)
    assert rank(4, 0.7, 0) == pytest.approx(0.725)
