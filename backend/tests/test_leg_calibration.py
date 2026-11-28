"""The AI Generation leg correction: it may only make numbers more honest."""

import datetime as dt
import random

import pytest

from app.leg_calibration import (
    CEILING, FLOOR, MIN_MARKET_LEGS, GradedLeg, LegCalibration, fit_curve, mean_log_loss,
)

T0 = dt.datetime(2026, 1, 1)


def _legs(market, claimed, landed_rate, n, seed=0):
    rng = random.Random(seed)
    return [GradedLeg(T0 + dt.timedelta(hours=i), market, claimed, rng.random() < landed_rate) for i in range(n)]


def test_an_overconfident_market_is_pulled_down_and_an_honest_one_left_alone():
    legs = _legs("Draw No Bet", 0.76, 0.66, 800, seed=1) + _legs("Total Goals 1.5", 0.77, 0.77, 800, seed=2)
    cal = LegCalibration.fit(legs)

    assert cal.apply("Draw No Bet", 0.76) == pytest.approx(0.66, abs=0.03)
    assert cal.apply("Total Goals 1.5", 0.77) == pytest.approx(0.77, abs=0.03)
    assert mean_log_loss(legs, cal) < mean_log_loss(legs)


def test_a_thin_band_stays_close_to_the_claim():
    """Ten legs that all lost say little; shrinkage keeps the band near its claim."""

    legs = _legs("Double Chance", 0.80, 0.80, MIN_MARKET_LEGS, seed=3)
    legs += [GradedLeg(T0, "Double Chance", 0.92, False) for _ in range(10)]
    cal = LegCalibration(curves={"Double Chance": fit_curve(legs)})
    assert 0.75 < cal.apply("Double Chance", 0.92) < 0.92  # moved down, but nowhere near "never lands"


def test_the_correction_never_reverses_the_order_within_a_market():
    rng = random.Random(4)
    legs = [GradedLeg(T0, "Double Chance", p, rng.random() < (0.9 if p < 0.7 else 0.5))
            for p in [0.6 + 0.3 * rng.random() for _ in range(2000)]]
    curve = fit_curve(legs)
    ys = [y for _, y in curve]
    assert ys == sorted(ys)


def test_unknown_markets_low_claims_and_extremes():
    cal = LegCalibration(curves={"Match Result": [(0.6, 0.55), (0.9, 0.99)]})
    assert cal.apply("Other Market", 0.8) == 0.8
    assert cal.apply("Match Result", 0.40) == 0.40          # below the fitted range
    assert cal.apply("Match Result", 0.75) == pytest.approx(0.77)
    assert cal.apply("Match Result", 0.99) == CEILING
    assert LegCalibration(curves={"X": [(0.5, 0.0)]}).apply("X", 0.5) == FLOOR


def test_too_few_legs_gives_no_curve():
    assert fit_curve(_legs("Match Result", 0.7, 0.7, MIN_MARKET_LEGS - 1)) is None


def test_it_round_trips_through_storage_and_a_broken_row_changes_nothing(db_session):
    from app.db.models import AppSetting

    cal = LegCalibration(curves={"Match Result": [(0.7, 0.66)]}, legs=123, validation={"raw_log_loss": 0.6})
    cal.save(db_session)
    loaded = LegCalibration.load(db_session)
    assert loaded.curves == {"Match Result": [(0.7, 0.66)]} and loaded.legs == 123

    db_session.get(AppSetting, "leg_calibration").value = "{not json"
    db_session.commit()
    assert LegCalibration.load(db_session).curves == {}
