"""`forecast experiments`: compare model variants on a development window, before touching the final test.

The dev window is the 14 days before the final test window. Variants are ranked by mean Brier skill
over climatology across horizons (ties: lower calibration error); the rule was fixed before running.
Only the winner is then evaluated on the final test by `forecast train --config <name>`.
"""

from dataclasses import replace

import pandas as pd

from .dataset import HORIZONS
from .geo import FRONTLINE
from .model import BOUND_Z, Config, evaluate
from .train import REPORT_DIR, load_table

FULL = ("time", "history", "threats", "neighbors", "national")
SMALL = {"n_estimators": 200, "learning_rate": 0.05, "num_leaves": 15}
DEFAULT = {"n_estimators": 300, "learning_rate": 0.05, "num_leaves": 31}
BIG = {"n_estimators": 600, "learning_rate": 0.03, "num_leaves": 63}

CLEAR_PLACES = Config(
    "r11c_places", groups=FULL + ("wave", "clear", "recent", "places", "regime"),
    groups_by_horizon={"6h": FULL + ("wave", "clear", "recent")}, lgbm=SMALL,
    calib_days=7, calibration="conservative", bound_z=1.645, step_minutes=5, target="clear",
)
CLEAR_PHASE = Config(
    "phase", target="clear", groups=CLEAR_PLACES.groups + ("phase",),
    train_since="2026-05-01", half_life_days=45, step_minutes=5, calibration="none", calib_days=0,
    lgbm={"n_estimators": 240, "learning_rate": 0.045, "num_leaves": 31,
          "min_child_samples": 130, "reg_lambda": 4, "reg_alpha": 0.4},
)

CONFIGS = [
    # Which inputs matter
    Config("feat_time", groups=("time",)),
    Config("feat_+history", groups=("time", "history")),
    Config("feat_+threats", groups=("time", "history", "threats")),
    Config("feat_full", groups=FULL),
    # Which calibration
    Config("cal_none", calibration="none"),
    Config("cal_isotonic_7d", calibration="isotonic", calib_days=7),
    Config("cal_isotonic_21d", calibration="isotonic", calib_days=21),
    Config("cal_platt_7d", calibration="platt", calib_days=7),
    # Model size and family (feat_full above is the default size with Platt 21d)
    Config("lgbm_small", lgbm=SMALL),
    Config("lgbm_big", lgbm=BIG),
    Config("logreg", family="logreg"),
    # Combinations: average of calibrated outputs
    Config("ens_lgbm_3sizes", members=(Config("s", lgbm=SMALL), Config("d"), Config("b", lgbm=BIG))),
    Config("ens_lgbm_logreg", members=(Config("d"), Config("l", family="logreg"))),
    # Round 2, added after round 1: combine the best calibration (Platt 7d) with the best size (small)
    Config("r2_small_platt7d", lgbm=SMALL, calib_days=7),
    Config("r2_ens3_platt7d", calib_days=7, members=(Config("s", lgbm=SMALL, calib_days=7), Config("d", calib_days=7), Config("b", lgbm=BIG, calib_days=7))),
    # Round 3: radar channels via the local student classifier, on top of the round-2 winner
    Config("r3_small_platt7d_radar", groups=FULL + ("radar",), lgbm=SMALL, calib_days=7),
    # Round 4 (user question: does radar carry signal on its own, or does it duplicate the alert channel?)
    Config("r4_time_radar", groups=("time", "radar"), lgbm=SMALL, calib_days=7),
    Config("r4_time_history_radar", groups=("time", "history", "radar"), lgbm=SMALL, calib_days=7),
    Config("r4_time_history_threats", groups=("time", "history", "threats"), lgbm=SMALL, calib_days=7),
    Config("r4_time_history_threats_radar", groups=("time", "history", "threats", "radar"), lgbm=SMALL, calib_days=7),
    # Round 5 (user question: do neighbors help on their own?)
    Config("r5_no_national", groups=("time", "history", "threats", "neighbors"), lgbm=SMALL, calib_days=7),
    Config("r5_no_neighbors", groups=("time", "history", "threats", "national"), lgbm=SMALL, calib_days=7),
    # Round 6: radar v2 (now_in vs heading_to, count-weighted). Rounds 3-4 above were run with v1 radar features;
    # the "radar" group now holds v2 features, so rerunning them measures v2.
    Config("r6_full_radar2", groups=FULL + ("radar",), lgbm=SMALL, calib_days=7),
    Config("r6_time_history_radar2", groups=("time", "history", "radar"), lgbm=SMALL, calib_days=7),
    # Round 7: student finds oblasts with one head and picks each one's role with two more; adds national radar
    # counts that include posts naming no oblast (launches, take-offs). Same groups as round 6.
    Config("r7_full_radar", groups=FULL + ("radar",), lgbm=SMALL, calib_days=7),
    Config("r7_time_history_radar", groups=("time", "history", "radar"), lgbm=SMALL, calib_days=7),
    # Round 8: alert-wave timing (minutes since the latest neighbor siren, second-ring neighbors) on the round-2 winner
    Config("r8_full_wave", groups=FULL + ("wave",), lgbm=SMALL, calib_days=7),
    # All-clear (rows under alert; label: the oblast's alert ends within the horizon). c1 = first round.
    Config("c1_clear_time", groups=("time", "clear"), lgbm=SMALL, calib_days=7, target="clear"),
    Config("c1_clear_full", groups=FULL + ("wave", "clear"), lgbm=SMALL, calib_days=7, target="clear"),
    Config("c1_clear_full_radar", groups=FULL + ("wave", "clear", "radar", "clear_radar"), lgbm=SMALL, calib_days=7, target="clear"),
    # Round p1 (user: punish confident wrong forecasts): conservative calibration caps each forecast at the 99% Wilson
    # bound of how often forecasts at that level came true on the calibration days.
    Config("p1_start_conservative", groups=FULL + ("wave",), lgbm=SMALL, calib_days=7, calibration="conservative"),
    Config("p1_clear_conservative", groups=FULL + ("wave", "clear"), lgbm=SMALL, calib_days=7, calibration="conservative", target="clear"),
    # Round f1 (user: the 15-minute forecast matters most). Run on a 5-minute table (live forecasts every 30 s, earlier
    # rounds trained only on :00/:15/:30/:45) and scored at 15m by `points` (confident right x3, confident wrong x10).
    # "_g15" trains on the old 15-minute grid only; "recent" = last-minutes features; z = conservative bound width.
    *[
        Config(f"f1{t}_{name}", groups=FULL + ("wave",) + (("clear",) if t == "c" else ()) + extra, lgbm=lgbm, calib_days=7,
               calibration=cal, bound_z=z, step_minutes=5, train_grid_minutes=grid, target="clear" if t == "c" else "start")
        for t in ("s", "c")
        for name, extra, grid, lgbm, cal, z in [
            ("base_g15", (), 15, SMALL, "platt", BOUND_Z),
            ("base", (), None, SMALL, "platt", BOUND_Z),
            ("base_cons", (), None, SMALL, "conservative", BOUND_Z),
            ("recent_g15", ("recent",), 15, SMALL, "platt", BOUND_Z),
            ("recent", ("recent",), None, SMALL, "platt", BOUND_Z),
            ("recent_default", ("recent",), None, DEFAULT, "platt", BOUND_Z),
            ("recent_cons", ("recent",), None, SMALL, "conservative", BOUND_Z),
            ("recent_cons_z1.6", ("recent",), None, SMALL, "conservative", 1.645),
            ("recent_cons_z1", ("recent",), None, SMALL, "conservative", 1.0),
        ]
    ],
    # Round f2 (user, Kyiv): the f1 winners plus @nebo_raketa keyword features for Kyiv city and oblast.
    Config("f2s_nebo", groups=FULL + ("wave", "recent", "nebo"), lgbm=SMALL, calib_days=7, calibration="conservative", step_minutes=5),
    Config("f2c_nebo", groups=FULL + ("wave", "clear", "recent", "nebo"), lgbm=SMALL, calib_days=7, calibration="conservative",
           step_minutes=5, target="clear"),
    # Round k1 (user, Kyiv: forecasts should be decisive). Scored on Kyiv city by scripts/kyiv_eval.py. Plain Platt
    # (the conservative cap held confident forecasts back). "kyiv" = Kyiv-oblast raion sirens and threat-town
    # distance to Kyiv; "regime" = post-2026-09-06 flag; "_only" = trained on Kyiv city rows only.
    *[
        Config(f"k1_{name}", groups=FULL + ("wave", "recent") + extra, lgbm=SMALL, calib_days=7, step_minutes=5, **kw)
        for name, extra, kw in [
            ("base", (), {}),
            ("kyiv", ("kyiv",), {}),
            ("kyiv_regime", ("kyiv", "regime"), {}),
            ("kyiv_hl21", ("kyiv", "regime"), {"half_life_days": 21}),
            ("kyiv_only", ("kyiv", "regime"), {"regions": ("kyiv",)}),
            ("kyiv_nebo", ("kyiv", "regime", "nebo"), {}),
        ]
    ],
    # Round r9 (walk-forward loop): the conservative cap at a 90% Wilson bound (z=1.645) instead of 99%,
    # which was pulling long-horizon forecasts toward 50% and costing Brier at every horizon; siren starts
    # also get the "spatial" group (distance- and sector-weighted neighbour activity, wave centre motion).
    Config("r9s_recent_cons", groups=FULL + ("wave", "recent", "spatial"), lgbm=SMALL, calib_days=7,
           calibration="conservative", bound_z=1.645, step_minutes=5),
    Config("r9c_recent_cons", groups=FULL + ("wave", "clear", "recent"), lgbm=SMALL, calib_days=7,
           calibration="conservative", bound_z=1.645, step_minutes=5, target="clear"),
    CLEAR_PLACES,
    replace(CLEAR_PLACES, name="r12c_phase", short_clear_partner=CLEAR_PHASE),
    # Round r10: per-horizon feature groups, spatial at 15m/30m only. Against r9 on four windows it changed 1h
    # by +0.00004 and 6h by +0.00032 Brier (both intervals include zero), so r9 stays the pair to use.
    Config("r10s_recent_cons", groups=FULL + ("wave", "recent"),
           groups_by_horizon={"15m": FULL + ("wave", "recent", "spatial"),
                              "30m": FULL + ("wave", "recent", "spatial")},
           lgbm=SMALL, calib_days=7, calibration="conservative", bound_z=1.645, step_minutes=5),
]
BY_NAME = {c.name: c for c in CONFIGS}


def summarize(res: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Per predictor: metrics averaged over horizons (ranked by the selection rule), and skill/ece per horizon."""
    summary = (
        res.groupby("predictor", sort=False)
        .agg(skill=("skill", "mean"), brier=("brier", "mean"), ece=("ece", "mean"), auc=("auc", "mean"),
             points=("points", "mean"), conf_right=("conf_right", "mean"), penalty=("penalty", "mean"), conf_wrong=("conf_wrong", "mean"), conf_promised=("conf_promised", "mean"),
             low_pred=("low_pred", "mean"), low_obs=("low_obs", "mean"), high_pred=("high_pred", "mean"),
             high_obs=("high_obs", "mean"), n_high=("n_high", "sum"))
        .sort_values(["skill", "ece"], ascending=[False, True])
    )
    per_h = res.pivot(index="predictor", columns="horizon", values=["skill", "points", "penalty", "conf_wrong"]).loc[summary.index]
    per_h.columns = [f"{m}_{h}" for m, h in per_h.columns]
    return summary, per_h


def run(only: list[str] | None = None, report: str = "experiments", step_minutes: int = 15, horizons: list[str] | None = None) -> None:
    configs = [c for c in CONFIGS if not only or c.name in only]
    radar = any(g in c.groups for c in configs for g in ("radar", "clear_radar"))
    nebo = any("nebo" in c.groups for c in configs)
    table = load_table(with_radar=radar, step=pd.Timedelta(minutes=step_minutes), with_nebo=nebo)
    dev_end = table["ts"].max() - pd.Timedelta(days=14)
    rows = []
    for config in configs:
        _, metrics, _ = evaluate(table, dev_end, config, horizons=tuple(horizons or HORIZONS))
        clim = metrics[metrics.predictor == "climatology"].set_index(["subset", "horizon"])["brier"]
        own = metrics[metrics.predictor == config.name].copy()
        own["skill"] = 1 - own["brier"] / pd.MultiIndex.from_frame(own[["subset", "horizon"]]).map(clim)
        rows.append(own)
        print(f"{config.name:18s} skill {own[own.subset == 'all']['skill'].mean():.3f}  rear {own[own.subset == 'rear']['skill'].mean():.3f}", flush=True)
    res = pd.concat(rows)
    text = (
        "# Experiments (dev window)\n\n"
        f"Dev test window: 14 days ending {dev_end:%Y-%m-%d %H:%M} UTC, forecast every {step_minutes} min. Final test window not used here.\n\n"
        "skill = 1 - brier / brier(climatology), higher is better. ece = calibration error, lower is better.\n"
        "low_* / high_*: mean predicted vs observed among forecasts below 10% / at or above 90%.\n"
        "penalty: log loss with confident wrong forecasts (<= 20% and it happened, >= 80% and it did not) counted 10x.\n"
        "conf_wrong: share of confident forecasts that were wrong; conf_promised: share they promised to be wrong.\n"
        "points: log2 score gained over climatology per 100 forecasts, confident right x3, confident wrong x10; higher is better.\n"
        "conf_right: share of all forecasts that were confident and right.\n"
        f"rear = all regions except {', '.join(sorted(FRONTLINE))}.\n"
    )
    for subset, title in [("all", "All regions"), ("rear", "Rear regions")]:
        summary, per_h = summarize(res[res.subset == subset])
        text += f"\n## {title}, averaged over horizons\n\n{summary.round(4).to_markdown()}\n\n## {title}, per horizon\n\n{per_h.round(4).to_markdown()}\n"
        print(f"\n{title}\n{summary.round(3).to_string()}")
    (REPORT_DIR / f"{report}.md").write_text(text)
