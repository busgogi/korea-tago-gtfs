"""
match.py — place a live bus on the static feed, with no extra API calls.

TAGO's live rows carry the bus's route, the stop it most recently reached
(`nodeid`) and that stop's order on the route (`nodeord`). The static build
records, per route and direction, the same order numbers next to the stop_times
it wrote (feed/route_index.json). Looking the order number up therefore gives the
direction and the stop_sequence directly — no guessing and no per-vehicle state.

The stop id is used as a cross-check: if the static build is out of date and the
order number now points at a different stop, the bus is placed by stop id only
when that stop occurs exactly once on the route; otherwise it is left route-only.
A wrong trip is worse than no trip.
"""

import json
import math

INDEX_VERSION = 2
# Within this distance of the reached stop the bus is reported as standing at it.
AT_STOP_METRES = 30.0


def load_index(path):
    """Load feed/route_index.json. Returns None if absent, unreadable or outdated."""
    try:
        with open(path, encoding="utf-8") as f:
            index = json.load(f)
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(index, dict) or index.get("version") != INDEX_VERSION:
        return None
    return prepare(index)


def prepare(index):
    """Add per-route lookup tables (order number / stop id -> direction, sequence)."""
    for route in index.get("routes", {}).values():
        by_ord, by_stop = {}, {}
        for d, entry in enumerate(route.get("dirs", [])):
            for i, (order, stop_id) in enumerate(zip(entry["ords"], entry["stops"]), 1):
                by_ord[order] = None if order in by_ord else (d, i)
                by_stop[stop_id] = None if stop_id in by_stop else (d, i)
        route["_by_ord"], route["_by_stop"] = by_ord, by_stop
    return index


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def bind(index, route_id, nodeord, nodeid):
    """Return {trip_id, direction_id, stop_sequence, stop_id, entry} or None.

    `trip_id` is empty when the direction has one trip per day type; the caller
    then picks from entry["trip_ids"] by service day.
    """
    route = (index or {}).get("routes", {}).get(route_id)
    if not route:
        return None
    where = route["_by_ord"].get(_as_int(nodeord))
    if where:
        d, seq = where
        if nodeid and route["dirs"][d]["stops"][seq - 1] != nodeid:
            where = None  # static is stale for this route; fall back to the stop id
    if not where and nodeid:
        where = route["_by_stop"].get(nodeid)
    if not where:
        return None
    d, seq = where
    entry = route["dirs"][d]
    return {
        "trip_id": entry.get("trip_id", ""),
        "direction_id": entry["dir"],
        "stop_sequence": seq,
        "stop_id": entry["stops"][seq - 1],
        "entry": entry,
    }


# ── geometry ──────────────────────────────────────────────────────────


def metres(a, b):
    """Great-circle distance between two (lat, lon) points."""
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    h = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2
    )
    return 2 * 6371000.0 * math.asin(math.sqrt(h))


def _off_segment(p, a, b):
    """Distance in metres from p to the segment a-b (local flat approximation)."""
    k = math.cos(math.radians(a[0]))
    ax, ay, bx, by, px, py = a[1] * k, a[0], b[1] * k, b[0], p[1] * k, p[0]
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
    return metres(p, (ay + t * dy, (ax + t * dx) / k))


def stop_status(index, binding, lat, lon):
    """Translate "most recently reached stop" into GTFS-realtime stop fields.

    TAGO names the stop a bus last reached. GTFS-realtime instead wants the stop
    the bus is at or heading to, so:
      at the reached stop (or it is the last stop)  -> STOPPED_AT   that stop
      short of it (reported on approach)            -> INCOMING_AT  that stop
      past it                                       -> IN_TRANSIT_TO the next stop
    Returns (status, stop_sequence, stop_id) using the names "STOPPED_AT",
    "INCOMING_AT", "IN_TRANSIT_TO".
    """
    entry, seq = binding["entry"], binding["stop_sequence"]
    stops, coords = entry["stops"], index.get("stops", {})
    here = coords.get(stops[seq - 1])
    last = seq == len(stops)
    if not here:
        return ("STOPPED_AT", seq, stops[seq - 1])
    bus = (lat, lon)
    if last or metres(bus, here) <= AT_STOP_METRES:
        return ("STOPPED_AT", seq, stops[seq - 1])
    ahead = coords.get(stops[seq])
    behind = coords.get(stops[seq - 2]) if seq >= 2 else None
    if behind and ahead and _off_segment(bus, behind, here) < _off_segment(bus, here, ahead):
        return ("INCOMING_AT", seq, stops[seq - 1])
    return ("IN_TRANSIT_TO", seq + 1, stops[seq])


# ── service window ────────────────────────────────────────────────────


def in_service(route, minute_of_day, before=30, after=45):
    """Is this route plausibly running at `minute_of_day` (local time)?

    `first` / `last` are the first and last departures in minutes after midnight
    (`last` exceeds 1440 when service runs past midnight); `run` is the nominal
    end-to-end running time. Unknown times mean "always in service".
    """
    first, last = route.get("first"), route.get("last")
    if first is None or last is None:
        return True
    start = first - before
    end = last + (route.get("run") or 60) + after
    return any(start <= m <= end for m in (minute_of_day, minute_of_day + 1440))
