import numpy as np
import pandas as pd

from ua_alert_forecast.dataset import build_table, events_from_posts
from ua_alert_forecast.geo import REGIONS
from ua_alert_forecast.stream import LiveHistory


def test_partial_clear_and_previous_durations():
    stream = LiveHistory()
    start = pd.Timestamp("2026-10-01T00:00Z")
    i = REGIONS.index("kyivska")

    def update(minutes: int, text: str):
        now = start + pd.Timedelta(minutes=minutes)
        stream.update([{"date": now.isoformat(), "text": text}], now)
        return stream.features(now + pd.Timedelta(seconds=1))

    a, b = "Броварський район (Київська обл.)", "Бучанський район (Київська обл.)"
    update(0, f"🟡 {a}")
    update(45, f"🟢 {a}")
    update(60, f"🟡 {a}")
    update(70, f"🔴 {a}")
    f = update(75, f"🟡 {b}")
    assert f["places_count"][i] == 2 and f["places_red"][i] == 1
    city = REGIONS.index("kyiv")
    assert f["phase_nb_active"][city] == 2 and f["phase_nb_red"][city] == 1
    assert np.isclose(f["phase_start_spread"][i], 15)
    f = update(80, f"🟡 Відбій червоної тривоги\n• {a}")
    assert f["places_count"][i] == 2 and f["places_red"][i] == 0
    assert np.isclose(f["phase_since_downgrade"][i], 1 / 60)
    assert f["phase_nb_red"][city] == 0
    f = update(85, f"🟢 {b}")
    assert f["active"][i] and f["places_count"][i] == 1
    assert f["phase_nb_ends_5m"][city] == 1
    assert f["phase_total_active"][i] == 1
    assert f["places_max_duration"][i] == 45
    assert np.isclose(f["places_oldest"][i], 25 + 1 / 60)
    assert not update(100, f"🟢 {a}")["active"][i]


def test_incremental_matches_replay_at_boundaries_and_after_expiry():
    t0 = pd.Timestamp("2026-10-24T01:00Z")
    posts = [
        (0, "🟡 Броварський район (Київська обл.)"),
        (4, "🛸 Бровари (Київська обл.)"),
        (10, "🔴 Київ"),
        (10.5, "🟡 Київ\nВідбій червоної тривоги, жовта тривога ще триває."),
        (11, "🟢 Київ"),
        (45, "🟡 Бучанський район (Київська обл.)"),
        (90, "🟡 Київ"),
        (123, "🟢 Київ"),
        (1460, "🟢 Бучанський район (Київська обл.)"),
        (1465, "🟡 Броварський район (Київська обл.)"),
    ]
    raw = [{"date": (t0 + pd.Timedelta(minutes=m)).isoformat(), "text": text} for m, text in posts]
    grid = pd.DatetimeIndex([t0 + pd.Timedelta(minutes=m) for m in (0, 10, 11, 14, 30, 60, 91, 1440, 1441, 1460, 1461, 1466)])
    table = build_table(events_from_posts(raw), grid[0], grid[-1], grid=grid, keep_active=True)
    stream = LiveHistory()
    for now in grid:
        due = [post for post in raw if pd.Timestamp(post["date"]) <= now]
        del raw[:len(due)]
        stream.update(due, now)
        rows = table[table.ts == now]
        for name, values in stream.features(now).items():
            expected = rows.region.cat.codes if name == "region" else rows[name]
            np.testing.assert_allclose(values, expected, atol=1e-6, err_msg=f"{now} {name}")


def test_short_clear_probabilities_only_lower_contradictory_forecasts():
    from ua_alert_forecast.live import ordered_clear

    p = ordered_clear({"15m": np.array([0.9, 0.1]), "30m": np.array([0.7, 0.3]), "1h": np.array([0.6, 0.5])})
    np.testing.assert_array_equal(p["15m"], [0.6, 0.1])
    np.testing.assert_array_equal(p["30m"], [0.6, 0.3])
    np.testing.assert_array_equal(p["1h"], [0.6, 0.5])
