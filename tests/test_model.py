"""Overconfidence punishment: penalty score and the conservative calibrator."""

import numpy as np

from ua_alert_forecast.model import Config, Conservative, features_for, penalty, points, wilson


def test_penalty_weights_confident_wrong_forecasts():
    plain = penalty(np.array([0.0]), np.array([0.6]))  # wrong but not confident
    assert np.isclose(plain, -np.log(0.4))
    assert np.isclose(penalty(np.array([0.0]), np.array([0.9])), 10 * -np.log(0.1))  # said 90%, did not happen


def test_wilson_bound_widens_with_few_cases():
    lo_small, _ = wilson(np.array([9.0]), np.array([10.0]))
    lo_big, _ = wilson(np.array([900.0]), np.array([1000.0]))
    assert lo_small < lo_big < 0.9


def test_conservative_never_claims_more_than_observed():
    rng = np.random.default_rng(0)
    raw = rng.uniform(0, 1, 20000)
    y = (rng.uniform(0, 1, 20000) < 0.3 + 0.4 * raw).astype(float)  # true rate never above 0.7 or below 0.3
    cal = Conservative.fit(raw, y)
    p = cal(np.linspace(0, 1, 101))
    assert np.all(np.diff(p) >= -1e-12)  # monotone
    assert p.max() <= 0.71 and p.min() >= 0.29  # no forecast more extreme than what actually happened


def test_points_reward_confident_right_and_punish_confident_wrong():
    clim = np.array([0.3])
    right_sure, right_unsure = points(np.array([1]), np.array([0.9]), clim), points(np.array([1]), np.array([0.7]), clim)
    wrong_sure = points(np.array([0]), np.array([0.9]), clim)
    assert right_sure > 3 * right_unsure > 0  # x3 reward on top of the bigger gain
    assert wrong_sure < -10 * abs(points(np.array([0]), np.array([0.7]), clim))


def test_groups_by_horizon_override():
    columns = ["region", "hour", "weekday", "sw_near", "y_15m"]
    cfg = Config("t", groups=("time",), groups_by_horizon={"15m": ("time", "spatial")})
    assert features_for(cfg, "15m", columns) == ["region", "hour", "weekday", "sw_near"]
    assert features_for(cfg, "6h", columns) == ["region", "hour", "weekday"]


def test_short_clear_blend_uses_only_resolved_outcomes():
    from dataclasses import replace

    import pandas as pd

    from ua_alert_forecast.model import Ensemble, Split, fit

    ts = pd.date_range("2026-11-01", periods=240, freq="5min", tz="UTC")
    split = Split(ts[80], ts[160], ts[-1])
    # In the last training block, short alerts become more common. Outcomes after the cutoff are unknown.
    y = np.r_[np.tile([0, 0, 0, 1], 20), np.tile([1, 1, 1, 0], 19), np.zeros(84)]
    table = pd.DataFrame({"ts": ts, "active": True, "places_count": 1, "phase_total_active": 1, "yc_15m": y})
    config = Config("local", target="clear", groups=("places",), calibration="none", half_life_days=float("inf"),
                    lgbm={"n_estimators": 1, "n_jobs": 1, "subsample_freq": 0})
    partner = replace(config, groups=("phase",))
    blend = fit(table, "15m", split, replace(config, short_clear_partner=partner))
    assert isinstance(blend, Ensemble)
    assert [m.features for m in blend.members] == [["places_count"], ["phase_total_active"]]
    resolved = table.ts + pd.Timedelta(minutes=15) <= split.calib_end
    np.testing.assert_allclose(blend.predict(table.tail(1)), table.loc[resolved, "yc_15m"].mean())
