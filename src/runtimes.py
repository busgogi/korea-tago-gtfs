"""
runtimes.py — MEASURED inter-stop running times from the position history.

The authority timetables give when each trip leaves its first stop; they do not give
the time at every stop, which GTFS needs. We measure that from how real buses move:
for each vehicle, when its stop-order number advances from a to b between two sweeps,
the elapsed time is shared across those segments (by straight-line distance if known),
and the per-segment median is the running time. Segments never yet observed fall back
to the city's own measured median speed — still measured, never a fixed constant.

No synthetic schedule is produced here; this only fills the interior of trips whose
departures come from an authority.
"""

import collections
import json
import os
import statistics

import history

MIN_HOP = 10  # seconds; a floor so coincident stops still advance the clock
MAX_ADVANCE = 8  # nodeord jump beyond this between sweeps is a loop-wrap, not travel
MAX_GAP = 1800  # seconds between sweeps beyond which a transition is not trusted
DEFAULT_KMH = 18  # only if a city has no measured speed at all yet


class Model:
    """Measured segment times for one city, with a city-speed fallback."""

    def __init__(self, segments, city_kmh):
        self.segments = segments  # {route_id: {from_nodeord: seconds}}
        self.city_kmh = city_kmh or DEFAULT_KMH

    def measured_segments(self, route_id):
        return len(self.segments.get(route_id, {}))

    def direction_offsets(self, route_id, ords, dist_km):
        """Cumulative seconds from the first stop, for a direction's ordered stops.

        `ords` are the stops' TAGO order numbers; `dist_km[i]` is the straight-line
        distance from stop i to i+1 (used only to pro-rate a fallback over unobserved
        segments). Measured segment times are used where they exist.
        """
        seg = self.segments.get(route_id, {})
        offs = [0]
        for i in range(1, len(ords)):
            a0, a1 = ords[i - 1], ords[i]
            span = max(1, a1 - a0)
            fallback = (dist_km[i - 1] / span) / self.city_kmh * 3600
            delta = sum(seg.get(a, fallback) for a in range(a0, a1))
            offs.append(offs[-1] + max(MIN_HOP, round(delta)))
        return offs


def compute(city, log_dir, days=14, now=None, seg_km=None, min_samples=2):
    """Build a Model for `city` from the last `days` of position history.

    `seg_km(route_id, from_nodeord) -> km` lets a multi-stop advance be split by
    distance; without it the split is even. `min_samples` segments below it are left
    to the city-speed fallback.
    """
    obs = collections.defaultdict(lambda: collections.defaultdict(list))
    for t, rows in history.load(log_dir, city, days, now):
        for plate, route_id, nodeord in rows:
            if nodeord is not None:
                obs[route_id][plate].append((t, int(nodeord)))

    samples = collections.defaultdict(lambda: collections.defaultdict(list))
    for route_id, vehicles in obs.items():
        for pts in vehicles.values():
            pts.sort()
            compact = []
            for t, o in pts:
                if not compact or compact[-1][1] != o:
                    compact.append((t, o))
            for (t1, a), (t2, b) in zip(compact, compact[1:]):
                if not (a < b <= a + MAX_ADVANCE) or not (MIN_HOP <= t2 - t1 <= MAX_GAP):
                    continue
                if seg_km:
                    dists = [max(0.02, seg_km(route_id, a + i)) for i in range(b - a)]
                else:
                    dists = [1.0] * (b - a)
                total = sum(dists)
                for i in range(b - a):
                    samples[route_id][a + i].append((t2 - t1) * dists[i] / total)

    segments, speeds = {}, []
    for route_id, segs in samples.items():
        med = {a: statistics.median(v) for a, v in segs.items() if len(v) >= min_samples}
        if med:
            segments[route_id] = med
            if seg_km:
                speeds += [seg_km(route_id, a) / (s / 3600) for a, s in med.items() if s > 0]
    city_kmh = statistics.median(speeds) if speeds else DEFAULT_KMH
    return Model(segments, round(city_kmh, 1))


def save(path, model):
    from rt import write_atomic

    write_atomic(
        path,
        json.dumps(
            {"city_kmh": model.city_kmh, "segments": model.segments},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    )


def load(path):
    """Read a cached Model, or None."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError):
        return None
    segments = {r: {int(a): s for a, s in segs.items()} for r, segs in data["segments"].items()}
    return Model(segments, data.get("city_kmh"))


def load_or_compute(city, log_dir, cache_dir, days=14, now=None, seg_km=None):
    """A cached Model if one was written today, else compute and cache it."""
    path = os.path.join(cache_dir, f"{city}.json")
    if os.path.exists(path) and now is None:
        age = __import__("time").time() - os.path.getmtime(path)
        if age < 20 * 3600:
            model = load(path)
            if model:
                return model
    model = compute(city, log_dir, days, now, seg_km)
    if model.segments:
        os.makedirs(cache_dir, exist_ok=True)
        save(path, model)
    return model
