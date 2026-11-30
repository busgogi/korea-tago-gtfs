"""
match.py — keyless RT → trip binder.

The live bus-location feed gives a vehicle's route and its CURRENT stop (nodeid),
but no trip id and (usually) no direction. This module binds each vehicle to one
of the route's directional trips from the static feed, so the GTFS-RT feed can
carry trip_id + direction_id + current_stop_sequence instead of a bare route_id.

ZERO extra API calls: build_static.py already fetches each route's ordered stops
to build the GTFS zip, so it also writes feed/route_index.json — the ordered
stop-id list per direction plus that direction's trip_id. The binder just reads
that file; it never calls the network.

Binding rule (one snapshot):
  1. route has a single direction        -> bind it.
  2. current stop in exactly one direction -> bind that direction.
  3. current stop in BOTH directions      -> ambiguous. Resolve only when a prior
     (direction, stop_sequence) for this vehicle is known and the same direction
     is still advancing forward within a sane step; otherwise REFUSE.

Refusing on ambiguity (returning None -> the caller emits a route-only vehicle)
is deliberate: a wrong trip_id is worse than no trip_id. stop_sequence is 1-based
to line up with stop_times.txt.
"""

import json

# Max stops a vehicle may advance between two observations and still be treated as
# the same continuing trip. Generous enough for a ~10-min cron gap, tight enough
# that a full wrap-around (loop route flipping direction) is refused, not guessed.
ADVANCE_MARGIN = 20


def load_index(path):
    """Load feed/route_index.json; return {} if absent (binder then no-ops)."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def _result(entry, seq):
    return {
        "trip_id": entry["trip_id"],
        "direction_id": int(entry.get("dir", 0)),
        "stop_sequence": seq,
    }


def bind(route_id, nodeid, index, prev=None):
    """Bind one vehicle to a directional trip.

    route_id : TAGO routeid (== routes.route_id in the static).
    nodeid   : the vehicle's current stop (== stops.stop_id).
    index    : the loaded route_index (route_id -> list of direction entries).
    prev     : optional (direction_id, stop_sequence) last bound for THIS vehicle,
               used only to break a both-directions tie by forward continuity.

    Returns {trip_id, direction_id, stop_sequence} or None when unbindable
    (caller should then emit the vehicle with route_id only).
    """
    if not route_id or not nodeid:
        return None
    dirs = index.get(route_id)
    if not dirs:
        return None

    # Every direction whose ordered stop list contains this stop.
    cands = []  # (entry, 1-based seq)
    for entry in dirs:
        stops = entry.get("stops", [])
        try:
            seq = stops.index(nodeid) + 1
        except ValueError:
            continue
        cands.append((entry, seq))

    if not cands:
        return None
    if len(cands) == 1:
        entry, seq = cands[0]
        return _result(entry, seq)

    # Ambiguous: the stop belongs to more than one direction. Only continuity
    # saves it — same direction as last time, still moving forward within margin.
    if prev is not None:
        pdir, pseq = prev
        for entry, seq in cands:
            if int(entry.get("dir", 0)) == int(pdir) and pseq <= seq <= pseq + ADVANCE_MARGIN:
                return _result(entry, seq)
    return None  # refuse rather than guess
