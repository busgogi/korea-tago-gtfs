"""
rt.py — one realtime sweep: poll TAGO, place each bus on the static feed, and
encode GTFS-realtime VehiclePositions. Shared by build_rt.py and server.py.

What a sweep guarantees:
  * It stays inside the daily call allowance (`daily_call_budget`), spacing sweeps
    so the allowance lasts the whole day.
  * A sweep in which too many calls failed is rejected, not published.
  * Each vehicle's timestamp is the moment its route was fetched — the latest time
    TAGO vouched for that position. Timestamps are never refreshed afterwards.
  * Buses outside their route's service hours are not polled, and a bus whose
    position has not changed for `parked_after_minutes` is left out.
"""

import datetime
import json
import os
import time

import gtfsrt
import history
import match
import tago

KST = datetime.timezone(datetime.timedelta(hours=9))
STATE_VERSION = 1
FORGET_VEHICLE_AFTER = 6 * 3600
EMPTY_CITY_ROUTES = 20  # this many running routes with zero buses between them is not believed
_STATUS = {
    "INCOMING_AT": gtfsrt.INCOMING_AT,
    "STOPPED_AT": gtfsrt.STOPPED_AT,
    "IN_TRANSIT_TO": gtfsrt.IN_TRANSIT_TO,
}
_RELATIONSHIP = {"unscheduled": gtfsrt.UNSCHEDULED, "scheduled": gtfsrt.SCHEDULED}


class SweepRejected(Exception):
    """The sweep is unfit to publish (for example, too many failed calls)."""


# ── state carried between sweeps ──────────────────────────────────────


def new_state():
    return {"version": STATE_VERSION, "day": "", "calls": 0, "last_sweep": 0, "vehicles": {}}


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, ValueError):
        return new_state()
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
        return new_state()
    for key, value in new_state().items():
        state.setdefault(key, value)
    return state


def write_atomic(path, data):
    """Write bytes or text so readers never observe a half-written file."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
    os.replace(tmp, path)


def save_state(path, state):
    write_atomic(path, json.dumps(state, ensure_ascii=False, separators=(",", ":")))


# ── planning ──────────────────────────────────────────────────────────


def _kst(now):
    return datetime.datetime.fromtimestamp(now, KST)


def has_trips(route):
    """Does the static feed schedule this route (at least one direction with trips)?"""
    return any("departures" in d for d in route.get("dirs", []))


def plan(client, cfg, index, now):
    """Routes to poll per city right now.

    Returns {city: {"ids": [...], "total": n, "out_of_service": n, "without_trips": n}}.

    With a static index, only routes the static feed schedules are polled: a bus on
    a route with no trips has nothing to be matched to, and may lie outside the area
    the static feed covers (`poll_routes_without_trips: true` polls them anyway, as
    route + direction). Routes outside their service hours are skipped. With no
    index at all, every route TAGO lists is polled and buses carry route_id only.
    """
    local = _kst(now)
    minute = local.hour * 60 + local.minute
    known = (index or {}).get("routes", {})
    out = {}
    for city in cfg["cities"]:
        if index is None:
            ids = sorted(str(r["routeid"]) for r in client.routes(city) if r.get("routeid"))
            out[city] = {"ids": ids, "total": len(ids), "out_of_service": 0, "without_trips": 0}
            continue
        ids = sorted(rid for rid, r in known.items() if r.get("city") == city)
        wanted = [rid for rid in ids if cfg["poll_routes_without_trips"] or has_trips(known[rid])]
        running = [
            rid
            for rid in wanted
            if match.in_service(
                known[rid],
                minute,
                cfg["service_margin_before_minutes"],
                cfg["service_margin_after_minutes"],
            )
        ]
        out[city] = {
            "ids": running,
            "total": len(ids),
            "out_of_service": len(wanted) - len(running),
            "without_trips": len(ids) - len(wanted),
        }
    return out


def calls_needed(routes):
    return sum(len(r["ids"]) for r in routes.values())


def due(cfg, state, now, calls_needed):
    """(ok, reason, seconds_between_sweeps) under the daily call budget.

    The remaining allowance is spread evenly over what is left of the day
    (Korean time, on which the portal's counters are assumed to reset).
    """
    local = _kst(now)
    day = local.strftime("%Y%m%d")
    if state.get("day") != day:
        state["day"], state["calls"] = day, 0
    remaining = int(cfg["daily_call_budget"]) - int(state["calls"])
    if calls_needed == 0:
        return True, "no route in service", 0
    if calls_needed > remaining:
        return (
            False,
            (
                f"daily budget spent ({state['calls']} of "
                f"{cfg['daily_call_budget']} calls used today)"
            ),
            0,
        )
    midnight = (local + datetime.timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    seconds_left = (midnight - local).total_seconds()
    interval = seconds_left * calls_needed / remaining
    waited = now - float(state.get("last_sweep") or 0)
    if waited < interval * 0.9:
        return (
            False,
            (
                f"paced: next sweep in {interval - waited:.0f}s "
                f"({calls_needed} calls per sweep, {remaining} left today)"
            ),
            interval,
        )
    return True, "due", interval


# ── sweep ─────────────────────────────────────────────────────────────


def _between_first_and_last(route, minute):
    """True only when TAGO gives the route's hours and `minute` lies inside them."""
    if not route or route.get("first") is None or route.get("last") is None:
        return False
    return any(route["first"] <= m <= route["last"] for m in (minute, minute + 24 * 60))


def _vehicles(city, results):
    """Flatten per-route rows into vehicle dicts; drop unusable positions."""
    out, seen, dropped = [], set(), {"no_position": 0, "outside_korea": 0, "duplicate": 0}
    for route_id in sorted(results):
        buses, observed_at = results[route_id]
        for bus in buses:
            try:
                lat, lon = float(bus["gpslati"]), float(bus["gpslong"])
            except (KeyError, TypeError, ValueError):
                dropped["no_position"] += 1
                continue
            if lat == 0.0 and lon == 0.0:
                dropped["no_position"] += 1
                continue
            if not tago.in_korea(lat, lon):
                dropped["outside_korea"] += 1
                continue
            plate = str(bus.get("vehicleno") or "").strip()
            vid = f"{city}_{plate}" if plate else f"{city}_{route_id}_{bus.get('nodeord', '')}"
            if vid in seen:
                dropped["duplicate"] += 1
                continue
            seen.add(vid)
            out.append(
                {
                    "id": vid,
                    "plate": plate,
                    "lat": lat,
                    "lon": lon,
                    "route_id": route_id,
                    "nodeid": str(bus.get("nodeid") or ""),
                    "nodeord": bus.get("nodeord"),
                    "observed_at": observed_at,
                }
            )
    return out, dropped


def _day_type(day):
    return "sa" if day.weekday() == 5 else "su" if day.weekday() == 6 else "wd"


def _hms(seconds):
    seconds = int(seconds)
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _run_start(route, entry, departed_at, taken):
    """(trip_id, start_date, start_time, key) for the scheduled trip a run is on.

    The run left its first stop at about `departed_at` (epoch seconds). Among the
    authority departures for the service day — today's and yesterday's, so a bus just
    after midnight can still match a 24:xx departure of the previous service day — the
    nearest departure no other bus holds is chosen. `trip_id` is "" when the service
    day has no departures listed (the caller then leaves the bus route+direction only).
    """
    local = _kst(departed_at)
    best = None
    for back in (0, 1):
        svc = local.date() - datetime.timedelta(days=back)
        deps = entry.get("departures", {}).get(_day_type(svc), [])
        if not deps:
            continue
        midnight = datetime.datetime.combine(svc, datetime.time(), KST).timestamp()
        date = svc.strftime("%Y%m%d")
        for base, trip_id in deps:
            key = (trip_id, date, _hms(base))
            if key in taken:
                continue
            gap = abs(midnight + base - departed_at)
            if best is None or gap < best[0]:
                best = (gap, trip_id, date, _hms(base), key)
    if best is None:
        return "", "", "", None
    return best[1], best[2], best[3], best[4]


def _entity(vehicle, index, memory, cfg, taken):
    """Encode one vehicle; updates its `memory` record (the scheduled run it is on).

    `taken` holds the (trip_id, start_date, start_time) of every run in progress, so
    two buses never share a scheduled trip instance.
    """
    fields = dict(
        entity_id=vehicle["id"],
        lat=vehicle["lat"],
        lon=vehicle["lon"],
        timestamp=vehicle["observed_at"],
        vehicle_id=vehicle["id"],
        label=vehicle["plate"],
        license_plate=vehicle["plate"],
        route_id=vehicle["route_id"],
    )
    route = (index or {}).get("routes", {}).get(vehicle["route_id"]) or {}
    binding = match.bind(index, vehicle["route_id"], vehicle["nodeord"], vehicle["nodeid"])
    if not binding:
        memory.pop("trip", None)
        if len(route.get("dirs", [])) == 1:
            # The stop could not be placed, but the route only runs one way.
            fields["direction_id"] = route["dirs"][0]["dir"]
        return gtfsrt.vehicle_entity(**fields), False

    entry, seq = binding["entry"], binding["stop_sequence"]
    if "departures" not in entry:
        # The route is in the static feed without trips: direction is all we can say.
        memory.pop("trip", None)
        fields["direction_id"] = binding["direction_id"]
        return gtfsrt.vehicle_entity(**fields), False
    run = dict(memory.get("trip") or {})  # a copy: a rejected sweep must not alter state
    if not run or run["dir"] != binding["direction_id"] or seq < run["seq"]:
        # A new run of this pattern: estimate when it left the first stop from the
        # measured running time, then match it to the nearest authority departure.
        trip_id, date, clock, key = _run_start(
            route, entry, vehicle["observed_at"] - entry["offs"][seq - 1], taken
        )
        if not trip_id:  # no departure for this service day — direction only
            memory.pop("trip", None)
            fields["direction_id"] = binding["direction_id"]
            return gtfsrt.vehicle_entity(**fields), False
        run = {"id": trip_id, "dir": binding["direction_id"], "date": date, "time": clock}
        taken.add(key)
    run["seq"] = seq
    memory["trip"] = run

    status, stop_sequence, stop_id = match.stop_status(
        index, binding, vehicle["lat"], vehicle["lon"]
    )
    fields.update(
        trip_id=run["id"],
        direction_id=binding["direction_id"],
        start_date=run["date"],
        start_time=run["time"],
        schedule_relationship=_RELATIONSHIP.get(
            str(cfg.get("trip_schedule_relationship", "scheduled")).lower()
        ),
        stop_id=stop_id,
        stop_sequence=stop_sequence,
        current_status=_STATUS[status],
    )
    return gtfsrt.vehicle_entity(**fields), True


def sweep(client, cfg, index, state, now=None, routes=None):
    """Poll TAGO once and return a snapshot dict. Raises SweepRejected / TagoError.

    `state` is updated in place. Calls are always counted, since a rejected sweep
    spent them too; per-vehicle memory and the sweep time change only when the
    sweep is accepted.
    """
    started = time.time() if now is None else now
    routes = routes if routes is not None else plan(client, cfg, index, started)
    before = client.calls[tago.LOCATIONS]
    parked_after = float(cfg["parked_after_minutes"]) * 60
    known = (index or {}).get("routes", {})
    local = _kst(started)
    minute = local.hour * 60 + local.minute
    memory = state["vehicles"]
    seen_now, cities, observed = {}, {}, {}
    taken = {
        (r["trip"]["id"], r["trip"]["date"], r["trip"]["time"])
        for r in memory.values()
        if r.get("trip")
    }

    for city, planned in routes.items():
        route_ids = planned["ids"]
        try:
            results, failed = client.map_routes(
                lambda rid, c=city: client.bus_locations(c, rid), route_ids, cfg["workers"]
            )
            allowed = max(1, int(len(route_ids) * float(cfg["max_failed_route_share"])))
            if len(failed) > allowed:
                sample = next(iter(failed.values()))
                raise SweepRejected(
                    f"city {city}: {len(failed)} of {len(route_ids)} route calls "
                    f"failed (limit {allowed}); e.g. {sample}"
                )
            # Every call "succeeded", yet not one bus on routes TAGO itself says are
            # between their first and last departure: an upstream fault, not an empty city.
            running = [
                rid
                for rid in route_ids
                if rid in results and _between_first_and_last(known.get(rid), minute)
            ]
            if len(running) >= EMPTY_CITY_ROUTES and not any(results[rid][0] for rid in running):
                raise SweepRejected(
                    f"city {city}: no bus on any of {len(running)} routes that should be running"
                )
        except (tago.TagoError, SweepRejected):
            state["calls"] = int(state.get("calls", 0)) + client.calls[tago.LOCATIONS] - before
            raise
        vehicles, dropped = _vehicles(city, results)
        observed[city] = vehicles
        entities, bound, parked = [], 0, 0
        for v in vehicles:
            record = dict(memory.get(v["id"]) or {})
            if record.get("pos") != [v["lat"], v["lon"]]:
                record["pos"], record["since"] = [v["lat"], v["lon"]], v["observed_at"]
            record["seen"] = v["observed_at"]
            seen_now[v["id"]] = record
            if v["observed_at"] - record["since"] >= parked_after:
                parked += 1
                record.pop("trip", None)
                continue
            entity, is_bound = _entity(v, index, record, cfg, taken)
            entities.append((v["id"], entity))
            bound += is_bound
        entities.sort()
        cities[city] = {
            "entities": [e for _, e in entities],
            "status": {
                "routes": planned["total"],
                "routes_polled": len(route_ids),
                "routes_out_of_service": planned["out_of_service"],
                "routes_without_trips": planned["without_trips"],
                "routes_failed": len(failed),
                "vehicles": len(entities),
                "trip_bound": bound,
                "parked_left_out": parked,
                "dropped": dropped,
            },
        }

    finished = time.time() if now is None else now
    # Record this sweep's positions so runtimes.py can measure inter-stop running times.
    log_dir = cfg.get("positions_log_dir")
    if log_dir:
        for city, vehicles in observed.items():
            history.append(log_dir, city, vehicles, finished)
    used = client.calls[tago.LOCATIONS] - before
    for vid, record in memory.items():
        if vid not in seen_now and finished - record.get("seen", 0) < FORGET_VEHICLE_AFTER:
            seen_now[vid] = record
    state["vehicles"] = seen_now
    state["calls"] = int(state.get("calls", 0)) + used
    state["last_sweep"] = started
    return {
        "generated_at": int(finished),
        "started_at": int(started),
        "calls": used,
        "cities": cities,
    }


# ── output ────────────────────────────────────────────────────────────


def encode(snapshot):
    """{relative path: bytes} for every feed file of a snapshot."""
    stamp = snapshot["generated_at"]
    files, combined = {}, []
    for city, data in sorted(snapshot["cities"].items()):
        files[f"city/{city}.pb"] = gtfsrt.feed_message(data["entities"], stamp)
        combined.extend(data["entities"])
    files["vehiclePositions.pb"] = gtfsrt.feed_message(combined, stamp)
    return files


def status(snapshot, cfg, state, names=None, index=None):
    names = names or {}
    cities = {
        str(c): dict(d["status"], name=names.get(c, tago.METRO_NAMES.get(c, f"City {c}")))
        for c, d in sorted(snapshot["cities"].items())
    }
    return {
        "generated_at": snapshot["generated_at"],
        "generated_at_iso": datetime.datetime.fromtimestamp(
            snapshot["generated_at"], datetime.timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sweep_seconds": snapshot["generated_at"] - snapshot["started_at"],
        "total_vehicles": sum(c["vehicles"] for c in cities.values()),
        "trip_bound": sum(c["trip_bound"] for c in cities.values()),
        "calls_this_sweep": snapshot["calls"],
        "calls_today": state.get("calls", 0),
        "daily_call_budget": cfg["daily_call_budget"],
        "static_index_built_at": (index or {}).get("built_at"),
        "cities": cities,
        "attribution": "국토교통부 (MOLIT) / TAGO via data.go.kr",
    }


def write_feeds(feed_dir, snapshot, status_doc):
    for rel, data in encode(snapshot).items():
        write_atomic(os.path.join(feed_dir, rel), data)
    write_atomic(
        os.path.join(feed_dir, "status.json"), json.dumps(status_doc, ensure_ascii=False, indent=2)
    )
