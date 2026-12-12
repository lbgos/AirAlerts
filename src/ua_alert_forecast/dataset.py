"""Turn parsed alert events into a training table: one row per (region, forecast time T).

Leakage rule: every feature for time T uses only events with ts < T. Labels look at (T, T + horizon].
Rows where the region is already under alert at T are dropped: "will a siren start" is undefined then,
and the UI shows "alert active now" instead.
"""

import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd

from .alerts import KYIV_CITY, parse_post
from .geo import NEIGHBORS, REGIONS, RING2
from .kyiv import RING_RAIONS, distance_to_kyiv
from .nebo import GROUPS as NEBO_GROUPS
from .nebo import KYIV_REGIONS as NEBO_REGIONS
from .places import ALERT_EXPIRY, place_features

Horizon = Literal["15m", "30m", "1h", "3h", "6h"]
HORIZONS: dict[Horizon, pd.Timedelta] = {
    "15m": pd.Timedelta(minutes=15),
    "30m": pd.Timedelta(minutes=30),
    "1h": pd.Timedelta(hours=1),
    "3h": pd.Timedelta(hours=3),
    "6h": pd.Timedelta(hours=6),
}
STEP = pd.Timedelta(minutes=15)
THREAT_GROUPS = {"drone": ["drone"], "kab": ["kab"], "missile": ["high_speed"], "other": ["shelling", "explosions", "recon", "aviation"]}
SERIES_KEYS = ("start", "end", "threat", "downgrade", "red", "yellow", *THREAT_GROUPS)
WINDOWS = {"30m": pd.Timedelta(minutes=30), "1h": pd.Timedelta(hours=1), "3h": pd.Timedelta(hours=3)}
RECENT = pd.Timedelta(minutes=10)  # window of the last-minutes features (group "recent"), aimed at the 15m horizon


def events_from_posts(posts: Iterable[dict]) -> pd.DataFrame:
    """Parse raw posts ({"date", "text", ...} as saved by the scraper) into a sorted event table."""
    rows = [e.__dict__ for post in posts for e in parse_post(post["text"], pd.Timestamp(post["date"]).to_pydatetime())]
    df = pd.DataFrame(rows, columns=["ts", "kind", "detail", "oblast", "place"])
    # pandas 3 defaults to microseconds; everything here works in int64 nanoseconds (Timestamp.value).
    df["ts"] = pd.to_datetime(df["ts"], utc=True).dt.as_unit("ns")
    return df.sort_values("ts", kind="stable").reset_index(drop=True)


def load_events(path: Path) -> pd.DataFrame:
    """Parse a raw channel dump (data/raw/<channel>.jsonl) into a sorted event table.
    Skips a trailing line without a newline: live mode may be appending to the file while a refit reads it."""
    with path.open() as f:
        return events_from_posts(json.loads(line) for line in f if line.endswith("\n"))


def alert_intervals(events: pd.DataFrame, by_place: bool = False) -> dict:
    """Per region, disjoint sorted [start, end) intervals (int64 ns) when any place in it was under alert.
    With `by_place`, the same per (region, place) instead, for places that ever had a siren.

    Places open on a start event and close on an end event for the same place, or after ALERT_EXPIRY.
    """
    open_at: dict[tuple[str, str], pd.Timestamp] = {}
    spans: dict = {} if by_place else {r: [] for r in REGIONS}

    def close(key: tuple[str, str], end: pd.Timestamp) -> None:
        start = open_at.pop(key)
        spans.setdefault(key if by_place else key[0], []).append((start.value, min(end, start + ALERT_EXPIRY).value))

    for ev in events[events["kind"].isin(["start", "end"])].itertuples():
        key = (ev.oblast, ev.place)
        if key in open_at and ev.ts - open_at[key] > ALERT_EXPIRY:
            close(key, ev.ts)
        if ev.kind == "start":
            open_at.setdefault(key, ev.ts)
        elif key in open_at:
            close(key, ev.ts)
    for key in list(open_at):
        close(key, open_at[key] + ALERT_EXPIRY)

    merged = {}
    for region, ss in spans.items():
        out: list[list[int]] = []
        for s, e in sorted(ss):
            if out and s <= out[-1][1]:
                out[-1][1] = max(out[-1][1], e)
            else:
                out.append([s, e])
        merged[region] = np.array(out, dtype=np.int64).reshape(-1, 2)
    return merged


def is_active(intervals: np.ndarray, t: np.ndarray) -> np.ndarray:
    """Vectorised "is t inside one of the disjoint sorted intervals"."""
    if len(intervals) == 0:
        return np.zeros(len(t), dtype=bool)
    i = np.searchsorted(intervals[:, 0], t, side="left") - 1  # only alerts that started strictly before t
    return (i >= 0) & (t <= intervals[np.maximum(i, 0), 1])  # an end at exactly t is not known yet


def count_before(times: np.ndarray, t: np.ndarray, window: pd.Timedelta) -> np.ndarray:
    """Number of event times in [t - window, t), for each t. `times` must be sorted int64 ns."""
    return np.searchsorted(times, t, side="left") - np.searchsorted(times, t - window.value, side="left")


def minutes_since(times: np.ndarray, t: np.ndarray, cap_minutes: float = 24 * 60.0) -> np.ndarray:
    if len(times) == 0:
        return np.full(len(t), cap_minutes)
    i = np.searchsorted(times, t, side="left") - 1
    last = np.where(i >= 0, times[np.maximum(i, 0)], np.iinfo(np.int64).min // 2)
    return np.minimum((t - last) / 6e10, cap_minutes)


def sum_before(times: np.ndarray, weights: np.ndarray, t: np.ndarray, window: pd.Timedelta) -> np.ndarray:
    """Sum of weights of events in [t - window, t). `times` sorted int64 ns, `weights` aligned with it."""
    cs = np.concatenate([[0.0], np.cumsum(weights)])
    return cs[np.searchsorted(times, t, side="left")] - cs[np.searchsorted(times, t - window.value, side="left")]


def min_before(times: np.ndarray, values: np.ndarray, t: np.ndarray, window: pd.Timedelta, empty: float, lag_minutes: int = 0) -> np.ndarray:
    """Smallest value among events in [t - lag - window, t - lag), `empty` where there are none. `times` sorted int64 ns."""
    end = t - pd.Timedelta(minutes=lag_minutes).value
    lo = np.searchsorted(times, end - window.value, side="left")
    hi = np.searchsorted(times, end, side="left")
    vals = np.append(values, empty)  # reduceat indices may equal len(values)
    out = np.minimum.reduceat(vals, np.ravel(np.column_stack([lo, hi])))[::2]
    return np.where(hi > lo, out, empty)


# 2026-09-06 the channel switched from one air alert to yellow/red levels (first 🔴 at 01:00 UTC); siren habits
# changed with it (Kyiv city starts per month jumped), so the "regime" group flags rows after it.
REFORM = pd.Timestamp("2026-09-06T00:00Z")
DIST_CAP = 400.0  # km; "no threat near Kyiv"


def kyiv_features(events: pd.DataFrame, t: np.ndarray) -> dict[str, np.ndarray]:
    """Group "kyiv" (ky_*), for the Kyiv city rows: sirens in the seven Kyiv-oblast raions, and how close to Kyiv the
    threats named in the last minutes are (towns in kyiv.PLACES; any place inside the city = 0 km) and whether they come closer.
    """
    raion_iv = alert_intervals(events[events["oblast"] == "kyivska"], by_place=True)
    f: dict[str, np.ndarray] = {}
    ring_starts = []
    for raion, name in RING_RAIONS.items():
        iv = raion_iv.get(("kyivska", raion), np.empty((0, 2), dtype=np.int64))
        st = np.sort(events.loc[(events["kind"] == "start") & (events["oblast"] == "kyivska") & (events["place"] == raion), "ts"]
                     .to_numpy(dtype="datetime64[ns]").astype(np.int64))
        ring_starts.append(st)
        f[f"ky_{name}_active"] = is_active(iv, t).astype(np.int64)
        f[f"ky_{name}_min_since_start"] = minutes_since(st, t)
    all_ring = np.sort(np.concatenate(ring_starts))
    f["ky_ring_active"] = np.sum([f[f"ky_{n}_active"] for n in RING_RAIONS.values()], axis=0)
    f["ky_ring_min_since_start"] = minutes_since(all_ring, t)
    for wname, w in {"10m": RECENT, "30m": WINDOWS["30m"]}.items():
        f[f"ky_ring_starts_{wname}"] = count_before(all_ring, t, w)

    thr = events[events["kind"] == "threat"]
    dist = np.array([d if (d := distance_to_kyiv(o, p)) is not None else np.nan for o, p in zip(thr["oblast"], thr["place"])], dtype=float)
    known = ~np.isnan(dist)
    ts = thr["ts"].to_numpy(dtype="datetime64[ns]").astype(np.int64)[known]
    dist, detail = dist[known], thr["detail"].to_numpy()[known]
    order = np.argsort(ts, kind="stable")
    ts, dist, detail = ts[order], dist[order], detail[order]
    for wname, w in {"10m": RECENT, "30m": WINDOWS["30m"], "1h": WINDOWS["1h"]}.items():
        f[f"ky_dist_min_{wname}"] = min_before(ts, dist, t, w, DIST_CAP)
    for g, kinds in (("drone", ["drone"]), ("missile", ["high_speed"])):
        m = np.isin(detail, kinds)
        f[f"ky_dist_{g}_30m"] = min_before(ts[m], dist[m], t, WINDOWS["30m"], DIST_CAP)
    for km in (30, 60):
        near = ts[dist <= km]
        f[f"ky_near{km}_15m"] = count_before(near, t, pd.Timedelta(minutes=15))
        f[f"ky_near{km}_30m"] = count_before(near, t, WINDOWS["30m"])
    # Approach: nearest threat in the last 15 min minus nearest in the 45 min before (negative = coming closer).
    f["ky_dist_trend"] = min_before(ts, dist, t, pd.Timedelta(minutes=15), DIST_CAP) - min_before(
        ts, dist, t, pd.Timedelta(minutes=45), DIST_CAP, lag_minutes=15)
    return f


def kyiv_features_blank(f: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """The same columns for the other regions: nothing near, nothing active."""
    def blank(name: str, a: np.ndarray) -> np.ndarray:
        if "min_since" in name:
            return np.full(len(a), 24 * 60.0)
        if "_dist_" in name and not name.endswith("trend"):
            return np.full(len(a), DIST_CAP)
        return np.zeros(len(a), dtype=a.dtype)
    return {k: blank(k, v) for k, v in f.items()}


# Radar-channel events (student classifier output) grouped like the alert-channel threats.
RADAR_GROUPS = {"drone": ["shahed", "jet_drone", "recon_drone"], "missile": ["missile"], "kab": ["kab"], "aviation": ["aviation"]}
RADAR_WINDOWS = {"30m": pd.Timedelta(minutes=30), "1h": pd.Timedelta(hours=1)}
RADAR_NATIONAL_WINDOWS = {"1h": pd.Timedelta(hours=1), "3h": pd.Timedelta(hours=3)}

# Oblast approximate centres; km-scale accuracy is enough for weights that decay over 150-300 km.
CENTROIDS = {
    "vinnytska": (49.23, 28.47), "volynska": (51.00, 24.60), "dnipropetrovska": (48.45, 34.99),
    "donetska": (48.40, 37.80), "zhytomyrska": (50.50, 28.60), "zakarpatska": (48.40, 23.00),
    "zaporizka": (47.40, 35.50), "ivano_frankivska": (48.50, 24.60), "kyivska": (50.50, 30.50),
    "kirovohradska": (48.50, 32.50), "luhanska": (48.90, 39.00), "lvivska": (49.70, 24.00),
    "mykolaivska": (47.50, 32.00), "poltavska": (49.70, 34.00), "rivnenska": (50.70, 26.30),
    "sumska": (51.00, 34.00), "ternopilska": (49.40, 25.60), "khmelnytska": (49.30, 26.80),
    "cherkaska": (49.30, 32.00), "chernivetska": (48.30, 25.90), "chernihivska": (51.50, 32.00),
    "kharkivska": (49.80, 36.50), "khersonska": (46.80, 33.20), "odeska": (47.00, 30.00),
    "kyiv": (50.45, 30.52),
}


def spatial_features(active: np.ndarray, active_hour_ago: np.ndarray, s30: np.ndarray,
                     s60: np.ndarray, s60_prev: np.ndarray) -> dict[str, np.ndarray]:
    """Group "spatial" (sw_*): where the wave is, not just how many neighbours are active.

    Alert waves cross Ukraine from east/north-east to west. For every region these features weight
    all other regions' activity by distance (150/300 km decay), count recent sirens in the eastern
    half, measure the distance to the nearest active oblast and whether it is closing in, and track
    the centre of the sirens that started in the last hour and where it is moving. Only events before
    each forecast time are used. Returns one (region, time) array per feature, in REGIONS order.
    """
    n_r, n_t = active.shape
    lat = np.array([CENTROIDS[r][0] for r in REGIONS])
    lon = np.array([CENTROIDS[r][1] for r in REGIONS])
    x, y = lon * 111.32 * np.cos(np.deg2rad(48.5)), lat * 110.57
    dx, dy = x[None, :] - x[:, None], y[None, :] - y[:, None]
    dist = np.hypot(dx, dy)
    np.fill_diagonal(dist, 0.0)

    def decay(scale: float) -> np.ndarray:
        w = np.exp(-dist / scale)
        np.fill_diagonal(w, 0.0)
        return w

    east, north = (x[None, :] - x[:, None]) > 0, (y[None, :] - y[:, None]) > 0
    f = {
        "sw_active_w150": decay(150) @ active,
        "sw_active_w300": decay(300) @ active,
        "sw_starts30_w150": decay(150) @ s30,
        "sw_starts60_w300": decay(300) @ s60,
        "sw_starts60_east": (decay(150) * east) @ s60,
        "sw_starts60_ne": (decay(150) * east * north) @ s60,
        "sw_starts60_west": (decay(150) * ~east) @ s60,
    }

    def nearest_to_active(active_at: np.ndarray) -> np.ndarray:
        out = np.full((n_r, n_t), 400.0, dtype=np.float32)
        for i in range(n_r):
            out[i] = np.where(active_at, dist[i][:, None], 400.0).min(axis=0)
        return out

    nearest = nearest_to_active(active)
    f["sw_nearest_active_km"] = nearest
    # Closing speed from the same static intervals evaluated an hour earlier: works for live's single-row grid.
    f["sw_closing_1h"] = nearest_to_active(active_hour_ago) - nearest

    total, total_prev = s60.sum(axis=0), s60_prev.sum(axis=0)
    cx = np.where(total > 0, (s60 * x[:, None]).sum(axis=0) / np.maximum(total, 1), np.nan)
    cy = np.where(total > 0, (s60 * y[:, None]).sum(axis=0) / np.maximum(total, 1), np.nan)
    px = np.where(total_prev > 0, (s60_prev * x[:, None]).sum(axis=0) / np.maximum(total_prev, 1), cx)
    py = np.where(total_prev > 0, (s60_prev * y[:, None]).sum(axis=0) / np.maximum(total_prev, 1), cy)
    missing = np.isnan(cx)
    cx[missing], cy[missing] = x.mean(), y.mean()
    px[np.isnan(px)], py[np.isnan(py)] = cx[np.isnan(px)], cy[np.isnan(py)]
    has = total > 0
    f["sw_centroid_east_km"] = np.where(has, cx[None, :] - x[:, None], 0.0)
    f["sw_centroid_north_km"] = np.where(has, cy[None, :] - y[:, None], 0.0)
    f["sw_centroid_dist_km"] = np.where(has, np.hypot(cx[None, :] - x[:, None], cy[None, :] - y[:, None]), 0.0)
    vx, vy = cx - px, cy - py  # km moved in the last hour
    toward = (x[:, None] - cx[None, :]) * vx[None, :] + (y[:, None] - cy[None, :]) * vy[None, :]
    gap = np.maximum(np.hypot(x[:, None] - cx[None, :], y[:, None] - cy[None, :]), 1.0)
    f["sw_inflow_kmh"] = np.where(has, toward / gap, 0.0)
    return {k: v.astype(np.float32) for k, v in f.items()}


_NEIGHBORS = np.array([[n in NEIGHBORS[r] for n in REGIONS] for r in REGIONS], dtype=np.float32)
_RING2 = np.array([[n in RING2[r] for n in REGIONS] for r in REGIONS], dtype=np.float32)


def clearance_features(places: dict[str, np.ndarray], count: Callable[[str, int], np.ndarray],
                       age: Callable[[str], np.ndarray]) -> dict[str, np.ndarray]:
    """District-level overlap, level changes and partial clears for the short all-clear horizons."""
    active, red = places["places_count"], places["places_red"]
    ends = count("end", 5)
    return {
        "phase_nb_active": _NEIGHBORS @ active,
        "phase_total_active": np.broadcast_to(active.sum(axis=0), active.shape),
        "phase_start_spread": places["places_oldest"] - places["places_youngest"],
        "phase_since_yellow": age("yellow"),
        "phase_since_red": age("red"),
        "phase_since_downgrade": age("downgrade"),
        "phase_ends_5m": ends,
        "phase_nb_ends_5m": _NEIGHBORS @ ends,
        "phase_total_ends_5m": np.broadcast_to(ends.sum(axis=0), ends.shape),
        "phase_nb_red": _NEIGHBORS @ red,
        "phase_total_red": np.broadcast_to(red.sum(axis=0), red.shape),
    }


def regional_features(count: Callable[[str, int], np.ndarray], age: Callable[[str], np.ndarray],
                      active: np.ndarray, previous: np.ndarray, hour_ago: np.ndarray) -> dict[str, np.ndarray]:
    """Shared (region, time) features. Training searches the full grid, live looks up one instant."""
    def national(values: np.ndarray) -> np.ndarray:
        return np.broadcast_to(values.sum(axis=0), active.shape)

    def neighbor_min(values: np.ndarray) -> np.ndarray:
        if values.shape[1] == 1:
            return np.where(_NEIGHBORS, values.T, 1440.).min(axis=1, keepdims=True)
        return np.stack([values[mask].min(axis=0) for mask in _NEIGHBORS.astype(bool)])

    starts = {m: count("start", m) for m in (10, 30, 60, 180)}
    threats = count("threat", 10)
    f = {
        "min_since_start": age("start"),
        "starts_24h": count("start", 1440),
        "nb_active": _NEIGHBORS @ active,
        "national_active": national(active),
        "national_starts_1h": national(starts[60]),
    }
    for group in THREAT_GROUPS:
        for window, minutes in (("30m", 30), ("1h", 60), ("3h", 180)):
            values = count(group, minutes)
            f[f"{group}_{window}"] = values
            f[f"nb_{group}_{window}"] = _NEIGHBORS @ values
    f["national_drones_1h"] = national(f["drone_1h"])
    f["wave_nb_min_since_start"] = neighbor_min(f["min_since_start"])
    f["wave_ring2_active"] = _RING2 @ active
    for window, minutes in (("30m", 30), ("1h", 60), ("3h", 180)):
        if minutes >= 60:
            f[f"wave_ring2_starts_{window}"] = _RING2 @ starts[minutes]
        f[f"nb_starts_{window}"] = _NEIGHBORS @ starts[minutes]

    for key in ("threat", "drone", "kab", "missile", "end"):
        since = age(key)
        f[f"rc_min_since_{key}"] = since
        f[f"rc_nb_min_since_{key}"] = neighbor_min(since)
    f.update({
        "rc_threats_10m": threats,
        "rc_nb_threats_10m": _NEIGHBORS @ threats,
        "rc_nb_starts_10m": _NEIGHBORS @ starts[10],
        "rc_ring2_starts_10m": _RING2 @ starts[10],
        "rc_national_starts_10m": national(starts[10]),
        "rc_national_threats_10m": national(threats),
        "rc_national_ends_10m": national(count("end", 10)),
        "rc_nb_newly_active_15m": _NEIGHBORS @ (active & ~previous),
        "rc_national_active_change_15m": national(active) - national(previous),
    })
    for window, minutes in (("30m", 30), ("1h", 60)):
        ends = count("end", minutes)
        f[f"clr_ends_{window}"] = ends
        f[f"clr_nb_ends_{window}"] = _NEIGHBORS @ ends
    f["clr_national_ends_30m"] = national(f["clr_ends_30m"])
    f.update(spatial_features(active, hour_ago, starts[30], starts[60], count("start", 120) - starts[60]))
    return f


def build_table(
    events: pd.DataFrame,
    start: pd.Timestamp,
    end: pd.Timestamp,
    radar: pd.DataFrame | None = None,
    grid: pd.DatetimeIndex | None = None,
    keep_active: bool = False,
    step: pd.Timedelta = STEP,
    nebo: pd.DataFrame | None = None,
    compact: bool = False,
) -> pd.DataFrame:
    """Feature + label table on a grid of `step` (default 15 minutes) in [start, end). Labels need data up to end + 6h.

    Live mode passes `grid` (the forecast times, e.g. just "now") and `keep_active=True` to get an `active`
    column instead of dropping regions already under alert.

    `nebo` (optional): output of `nebo.load_events`, counted for the Kyiv city and Kyiv oblast rows (zero elsewhere).

    `radar` (optional): output of `radar.to_events` (rows per post, role and oblast, with weights). Role "heading_to" is where an object is going but not yet: the direction signal that
    neighbor sirens don't carry.
    """
    if grid is None:
        grid = pd.date_range(start.ceil(step), end, freq=step, inclusive="left", tz="UTC", unit="ns")
    t = grid.as_unit("ns").asi8
    intervals = alert_intervals(events)
    active = {r: is_active(intervals[r], t) for r in REGIONS}

    # Partition once. All event series retain the chronological order of the input.
    series = {key: {r: np.empty(0, dtype=np.int64) for r in REGIONS} for key in SERIES_KEYS}
    for (kind, r), group in events.groupby(["kind", "oblast"], sort=False):
        if kind in series:
            series[kind][r] = group["ts"].array.as_unit("ns").asi8
        if kind == "threat":
            for key, kinds in THREAT_GROUPS.items():
                series[key][r] = group.loc[group["detail"].isin(kinds), "ts"].array.as_unit("ns").asi8
    for level in ("yellow", "red"):
        for r, group in events[events.detail == level].groupby("oblast", sort=False):
            series[level][r] = group["ts"].array.as_unit("ns").asi8
    starts = series["start"]

    def count(key: str, minutes: int) -> np.ndarray:
        window = pd.Timedelta(minutes=minutes)
        return np.stack([count_before(series[key][r], t, window) for r in REGIONS]).astype(np.float32)

    def age(key: str) -> np.ndarray:
        return np.stack([minutes_since(series[key][r], t) for r in REGIONS])

    def earlier(minutes: int) -> np.ndarray:
        when = t - pd.Timedelta(minutes=minutes).value
        return np.stack([is_active(intervals[r], when) for r in REGIONS])

    common = regional_features(count, age, np.stack(list(active.values())), earlier(15), earlier(60))
    data_end = events["ts"].max().value

    def radar_series(mask: pd.Series) -> tuple[np.ndarray, np.ndarray]:
        sel = radar[mask].sort_values("ts", kind="stable")
        return sel["ts"].to_numpy(dtype="datetime64[ns]").astype(np.int64), sel["weight"].to_numpy(dtype=float)

    roles = {"now": "now_in", "head": "heading_to"}
    if radar is not None:
        radar_threat = {
            (r, role, g): radar_series(
                (radar["kind"] == "threat") & (radar["oblast"] == r) & (radar["role"] == rname) & radar["weapon"].isin(ws)
            )
            for r in REGIONS
            for role, rname in roles.items()
            for g, ws in RADAR_GROUPS.items()
        }
        radar_down = {r: radar_series((radar["kind"] == "shot_down") & (radar["oblast"] == r))[0] for r in REGIONS}
        radar_clear = {r: radar_series((radar["kind"] == "all_clear") & (radar["oblast"] == r))[0] for r in REGIONS}
        radar_impact = {r: radar_series((radar["kind"] == "impact") & (radar["oblast"] == r))[0] for r in REGIONS}
        # Country-wide threat posts per weapon group, counted once per post whether or not it names an oblast.
        radar_national = {
            (g, wname): count_before(radar_series((radar["role"] == "post") & (radar["kind"] == "threat") & radar["weapon"].isin(ws))[0], t, w)
            for g, ws in RADAR_GROUPS.items()
            for wname, w in RADAR_NATIONAL_WINDOWS.items()
        }

    if nebo is not None:
        nebo_times = {g: np.sort(nebo.loc[nebo["group"] == g, "ts"].to_numpy(dtype="datetime64[ns]").astype(np.int64)) for g in ("post", *NEBO_GROUPS)}

    by_region = events[events["kind"] != "threat"].groupby("oblast")
    places = {r: place_features(by_region.get_group(r) if r in by_region.groups else events.iloc[:0], t) for r in REGIONS}
    state = {k: np.stack([places[r][k] for r in REGIONS]) for k in ("places_count", "places_red", "places_oldest", "places_youngest")}
    common.update(clearance_features(state, count, age))
    del state
    ky = kyiv_features(events, t)
    ky_blank = kyiv_features_blank(ky)
    kyiv_time = grid.tz_convert("Europe/Kyiv")
    frames = []
    for i, r in enumerate(REGIONS):
        nb = NEIGHBORS[r]
        f: dict[str, np.ndarray] = {
            "ts": t,
            "region": np.full(len(t), r),
            "active": active[r],
            "hour": kyiv_time.hour.to_numpy() + kyiv_time.minute.to_numpy() / 60,
            "weekday": kyiv_time.weekday.to_numpy(),
            "reform": (t >= REFORM.value).astype(np.int64),
        }
        f.update({name: values[i] for name, values in common.items() if not name.startswith("clr_")})
        f.update(ky if r == KYIV_CITY else ky_blank)
        if nebo is not None:
            kyiv = r in NEBO_REGIONS
            for g, ts_ in nebo_times.items():
                for wname, w in {"10m": RECENT, "30m": WINDOWS["30m"]}.items():
                    f[f"neb_{g}_{wname}"] = count_before(ts_, t, w) if kyiv else np.zeros(len(t), dtype=np.int64)
                f[f"neb_min_since_{g}"] = minutes_since(ts_, t) if kyiv else np.full(len(t), 24 * 60.0)
        if radar is not None:
            for role in roles:
                for g in RADAR_GROUPS:
                    for wname, w in RADAR_WINDOWS.items():
                        f[f"radar_{role}_{g}_{wname}"] = sum_before(*radar_threat[(r, role, g)], t, w)
                        f[f"nb_radar_{role}_{g}_{wname}"] = np.sum([sum_before(*radar_threat[(n, role, g)], t, w) for n in nb], axis=0)
            f["radar_down_1h"] = count_before(radar_down[r], t, pd.Timedelta(hours=1))
            for (g, wname), counts in radar_national.items():
                f[f"radar_national_{g}_{wname}"] = counts
        # All-clear side, meaningful on rows under alert: how long the current alert has run, how many starts joined
        # it, and partial clears here and next door.
        iv = intervals[r]
        idx = np.searchsorted(iv[:, 0], t, side="left") - 1 if len(iv) else np.full(len(t), -1)
        cur_start = np.where(active[r], iv[np.maximum(idx, 0), 0] if len(iv) else 0, t)
        cur_end = np.where(active[r], iv[np.maximum(idx, 0), 1] if len(iv) else 0, 0)
        f.update(places.pop(r))
        f["clr_alert_minutes"] = (t - cur_start) / 6e10
        f["clr_starts_in_alert"] = np.searchsorted(starts[r], t, side="left") - np.searchsorted(starts[r], cur_start, side="left")
        f.update({name: values[i] for name, values in common.items() if name.startswith("clr_")})
        if radar is not None:
            for wname in ("30m", "1h"):
                f[f"clr_radar_clear_{wname}"] = count_before(radar_clear[r], t, WINDOWS[wname])
                f[f"clr_radar_down_{wname}"] = count_before(radar_down[r], t, WINDOWS[wname])
                f[f"clr_radar_impact_{wname}"] = count_before(radar_impact[r], t, WINDOWS[wname])
        for h, d in HORIZONS.items():
            # All-clear label (rows under alert): the region's alert ends in (t, t + d]. Ends come from all-clear posts
            # or the ALERT_EXPIRY rule, the same rule live mode uses to show "alert now".
            ended = active[r] & (cur_end <= t + d.value) & (cur_end <= data_end)
            f[f"yc_{h}"] = np.where(active[r], np.where(ended, 1.0, np.where(t + d.value <= data_end, 0.0, np.nan)), np.nan)
        for h, d in HORIZONS.items():
            # Count of starts in (t, t + d]; label unknown (NaN) when the window runs past the data.
            n = np.searchsorted(starts[r], t + d.value, side="right") - np.searchsorted(starts[r], t, side="right")
            f[f"y_{h}"] = np.where(t + d.value <= data_end, (n > 0).astype(float), np.nan)
        if compact:  # keep the training table and LightGBM input in single precision
            f = {k: np.asarray(v, dtype=np.float32) if k not in ("ts", "region", "active") else v for k, v in f.items()}
        frames.append(pd.DataFrame(f))

    del common
    table = pd.concat(frames, ignore_index=True)
    table["ts"] = pd.to_datetime(table["ts"], utc=True)
    table["region"] = table["region"].astype(pd.CategoricalDtype(REGIONS))
    if keep_active:
        return table
    return table[~table["active"]].drop(columns="active").reset_index(drop=True)


FEATURES_EXCLUDED = {"ts", "active", *(f"y_{h}" for h in HORIZONS), *(f"yc_{h}" for h in HORIZONS)}


def feature_columns(table: pd.DataFrame) -> list[str]:
    return [c for c in table.columns if c not in FEATURES_EXCLUDED]


def feature_groups(columns) -> dict[str, list[str]]:
    """Feature columns by source, so experiments can switch whole groups on and off."""
    cols = [c for c in columns if c not in FEATURES_EXCLUDED]
    groups = {
        "time": ["region", "hour", "weekday"],
        "history": ["min_since_start", "starts_24h"],
        "threats": [c for c in cols if c.split("_")[0] in THREAT_GROUPS],
        "neighbors": [c for c in cols if c.startswith("nb_") and not c.startswith("nb_radar_")],
        "national": [c for c in cols if c.startswith("national_")],
        "radar": [c for c in cols if c.startswith(("radar_", "nb_radar_"))],
        "wave": [c for c in cols if c.startswith("wave_")],
        "clear": [c for c in cols if c.startswith("clr_") and not c.startswith("clr_radar_")],
        "places": [c for c in cols if c.startswith("places_")],
        "phase": [c for c in cols if c.startswith("phase_")],
        "clear_radar": [c for c in cols if c.startswith("clr_radar_")],
        "recent": [c for c in cols if c.startswith("rc_")],
        "nebo": [c for c in cols if c.startswith("neb_")],
        "kyiv": [c for c in cols if c.startswith("ky_")],
        "spatial": [c for c in cols if c.startswith("sw_")],
        "regime": ["reform"],
    }
    known = {c for cs in groups.values() for c in cs}
    groups["extra"] = [c for c in cols if c not in known]  # columns added by research plugins
    return groups
