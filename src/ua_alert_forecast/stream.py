"""Incremental features for a single live forecast, in REGIONS order."""

from bisect import bisect_left
from collections import defaultdict, deque
from collections.abc import Iterable

import numpy as np
import pandas as pd

from .alerts import KYIV_CITY, parse_post
from .dataset import (
    REFORM, SERIES_KEYS, THREAT_GROUPS, clearance_features, events_from_posts,
    kyiv_features, kyiv_features_blank, regional_features,
)
from .geo import REGIONS
from .places import COLUMNS, EXPIRY_NS, MINUTE, Places

_GROUP = {detail: name for name, details in THREAT_GROUPS.items() for detail in details}


class Region:
    def __init__(self):
        self.places = Places()
        self.times: dict[str, list[int]] = defaultdict(list)
        self.intervals: deque[tuple[int, int]] = deque()
        self.starts_in_alert = 0
        self.pruned_at = 0

    def add(self, ts: int, kind: str, detail: str, place: str) -> None:
        if ts - self.pruned_at > EXPIRY_NS:
            for series in self.times.values():
                del series[:bisect_left(series, ts - EXPIRY_NS)]
            while self.intervals and self.intervals[0][1] < ts - EXPIRY_NS:
                self.intervals.popleft()
            self.pruned_at = ts
        self.times[kind].append(ts)
        if kind == "threat":
            self.times[_GROUP[detail]].append(ts)
            return
        if detail in ("red", "yellow"):
            self.times[detail].append(ts)
        for _ in self.places.expire(ts):
            pass
        if kind != "start" and place not in self.places.active:
            return
        self.places.update(ts, place, kind, detail)
        # The end of an open interval is provisional. Each additional place can extend it.
        end = next(reversed(self.places.active.values())).start + EXPIRY_NS if self.places.active else ts
        if self.intervals and ts <= self.intervals[-1][1]:
            self.intervals[-1] = (self.intervals[-1][0], end)
        else:
            self.intervals.append((ts, end))
            self.starts_in_alert = 0
        self.starts_in_alert += kind == "start"

    def active_at(self, ts: int) -> bool:
        for start, end in reversed(self.intervals):
            if start < ts:
                return ts <= end
        return False


class LiveHistory:
    """Consume each post once, deferring posts at the forecast timestamp until the next poll."""

    def __init__(self):
        self.regions = {r: Region() for r in REGIONS}
        self.pending = deque()
        self.last_post_at = None
        self.last_id = 0
        self.recent = deque()

    def update(self, posts: Iterable[dict], now: pd.Timestamp) -> None:
        for post in posts:
            self.last_id = post.get("id", self.last_id)
            self.last_post_at = post["date"]
            self.pending.append((pd.Timestamp(post["date"]), post["text"]))
            self._consume(now)

    def _consume(self, now: pd.Timestamp) -> None:
        while self.pending and self.pending[0][0] < now:
            ts, text = self.pending.popleft()
            self.recent.append((ts, text))
            while self.recent[0][0].value < ts.value - EXPIRY_NS:
                self.recent.popleft()
            for event in parse_post(text, ts):
                self.regions[event.oblast].add(ts.value, event.kind, event.detail, event.place)

    def features(self, now: pd.Timestamp, with_kyiv: bool = False) -> dict[str, np.ndarray]:
        self._consume(now)
        t = now.value
        regions = list(self.regions.values())

        def count(key: str, minutes: int) -> np.ndarray:
            cutoff = t - minutes * MINUTE
            return np.array([len(s) - bisect_left(s, cutoff) for s in series[key]], dtype=np.float32)[:, None]

        def age(key: str) -> np.ndarray:
            return np.array([min((t - s[-1]) / MINUTE, 1440.) if s else 1440. for s in series[key]])[:, None]

        series = {key: [r.times[key] for r in regions] for key in SERIES_KEYS}
        active = np.array([r.active_at(t) for r in regions])
        previous = np.array([r.active_at(t - 15 * MINUTE) for r in regions])
        local = now.tz_convert("Europe/Kyiv")
        n = len(regions)
        f = {
            "region": np.arange(n),
            "active": active,
            "hour": np.full(n, local.hour + local.minute / 60),
            "weekday": np.full(n, local.weekday()),
            "reform": np.full(n, now >= REFORM),
            "clr_alert_minutes": np.array([(t - r.intervals[-1][0]) / MINUTE if a else 0. for r, a in zip(regions, active)]),
            "clr_starts_in_alert": np.array([r.starts_in_alert if a else 0 for r, a in zip(regions, active)]),
        }
        snapshots = [r.places.snapshot(t) for r in regions]
        f.update({name: np.asarray(values) for name, values in zip(COLUMNS, zip(*snapshots))})
        for name in ("places_oldest", "places_youngest"):
            f[name] = np.where(active, (t - f[name]) / MINUTE, 0.)
        hour_ago = np.array([r.active_at(t - 60 * MINUTE) for r in regions])
        common = regional_features(count, age, active[:, None], previous[:, None], hour_ago[:, None])
        common.update(clearance_features({k: f[k][:, None] for k in COLUMNS}, count, age))
        f.update({k: v[:, 0] for k, v in common.items()})
        if with_kyiv:
            events = events_from_posts({"date": ts, "text": text} for ts, text in self.recent)
            ky = kyiv_features(events, np.array([t]))
            for name, blank in kyiv_features_blank(ky).items():
                f[name] = np.full(n, blank[0])
                f[name][REGIONS.index(KYIV_CITY)] = ky[name][0]
        return f
