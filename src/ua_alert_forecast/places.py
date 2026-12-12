"""All-clear predictors from the places that still have an open alert."""

from collections import defaultdict, deque
from datetime import timedelta
from statistics import median
from typing import NamedTuple

import numpy as np
import pandas as pd

ALERT_EXPIRY = timedelta(hours=24)
EXPIRY_NS = pd.Timedelta(ALERT_EXPIRY).value
MINUTE = 60_000_000_000


class OpenAlert(NamedTuple):
    start: int
    typical: float
    upper: float
    red: bool


class Places:
    """Replay starts and clears in posting order. Duration estimates freeze when a place opens."""

    def __init__(self):
        self.active: dict[str, OpenAlert] = {}
        self.durations: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=30))

    def expire(self, before: int):
        # Insertion order is start order. An upgrade leaves the original start in place.
        while self.active:
            place = next(iter(self.active))
            end = self.active[place].start + EXPIRY_NS
            if end >= before:
                break
            del self.active[place]
            yield end  # a timeout supplies no observed duration

    def update(self, ts: int, place: str, kind: str, detail: str) -> None:
        current = self.active.get(place)
        if kind == "end":
            if current:
                self.durations[place].append((ts - current.start) / MINUTE)
                del self.active[place]
        elif current:
            self.active[place] = current._replace(red=detail == "red")
        elif kind == "start":
            past = sorted(self.durations[place])
            typical = median(past) if past else 60.0
            upper = past[3 * len(past) // 4] if past else 120.0
            self.active[place] = OpenAlert(ts, typical, upper, detail == "red")

    def snapshot(self, now: int | None = None) -> tuple:
        alerts = self.active.values()
        if now is not None:  # a delayed post may still precede this expiry
            alerts = [a for a in alerts if a.start + EXPIRY_NS >= now]
        if not alerts:
            return (0,) * len(COLUMNS)
        return (len(alerts), next(iter(alerts)).start, next(reversed(alerts)).start,
                sum(a.red for a in alerts), max(a.typical for a in alerts),
                sum(a.typical for a in alerts) / len(alerts), max(a.upper for a in alerts))


COLUMNS = ("places_count", "places_oldest", "places_youngest", "places_red",
           "places_max_duration", "places_mean_duration", "places_upper_duration")


def place_features(events: pd.DataFrame, t: np.ndarray) -> dict[str, np.ndarray]:
    """Index changes once, then sample the state immediately before each forecast."""
    state = Places()
    times, rows = [], [state.snapshot()]
    for event in events.itertuples():
        ts = event.ts.value
        for end in state.expire(ts):
            times.append(end)
            rows.append(state.snapshot())
        state.update(ts, event.place, event.kind, event.detail)
        times.append(ts)
        rows.append(state.snapshot())
    for end in state.expire(int(t.max()) if len(t) else 0):
        times.append(end)
        rows.append(state.snapshot())

    idx = np.searchsorted(np.asarray(times, dtype=np.int64), t, side="left")
    out = {name: np.asarray(values)[idx] for name, values in zip(COLUMNS, zip(*rows))}
    for name in ("places_oldest", "places_youngest"):
        out[name] = np.where(out["places_count"], (t - out[name]) / MINUTE, 0.0)
    return out
