#!/usr/bin/env python3
"""
build_static.py — GTFS static builder (real routes, stops, and AUTHORITY timetables).

Builds feed/gtfs.zip and feed/route_index.json from TAGO plus, where a city
publishes one, its authority bus timetable.

What this is
  TAGO gives each route's ordered stops and its first/last bus — real topology, but
  no per-trip schedule. Some cities publish the actual departure timetable as open
  data (see src/timetables.py). This build:
    * takes routes, stops and stop order from TAGO;
    * where an authority timetable exists for a route, writes one REAL trip per
      published departure, per direction, per service day;
    * times the interior stops from MEASURED running times (src/runtimes.py, learned
      from the realtime position history) — never a synthetic speed;
    * writes NO trips for a route with no authority timetable, and none at all until
      the realtime history has enough to measure running times. Nothing is invented.
  There is no frequencies.txt and no shapes.txt.

Fail closed
  A failed request raises instead of reading as "no data". The build exits non-zero
  and writes nothing if a city's route list cannot be fetched, if too many routes
  come back without a stop list, or if the route count collapses against the
  previous build.

NO KEY -> clean no-op (exit 0). Data © 국토교통부 / TAGO via data.go.kr (NOTICE.md).
"""

import csv
import datetime
import io
import json
import os
import re
import sys
import time
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
import contextlib

import config
import match
import rt
import runtimes
import tago
import timetables

TZ = "Asia/Seoul"
VALID_DAYS = 90  # calendar / feed_info window, rolled forward by each build
LATEST_LAST_BUS = 4 * 60  # a last bus "before" the first is read as after midnight up to 04:00
DAY_SERVICE = {
    "wd": ("WEEKDAY", (1, 1, 1, 1, 1, 0, 0)),
    "sa": ("SATURDAY", (0, 0, 0, 0, 0, 1, 0)),
    "su": ("SUNDAY", (0, 0, 0, 0, 0, 0, 1)),
}


class BuildRejected(Exception):
    """The build is unfit to publish."""


def hms(seconds):
    h, r = divmod(int(seconds), 3600)
    m, s = divmod(r, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def clock_minutes(value):
    """TAGO clock value ("0530", 2230, 530) -> minutes after midnight, or None."""
    text_ = str(value).strip() if value is not None else ""
    if not text_.isdigit() or len(text_) > 4:
        return None
    text_ = text_.zfill(4)
    hours, minutes = int(text_[:2]), int(text_[2:])
    if hours > 24 or minutes > 59:
        return None
    return hours * 60 + minutes


def text(value):
    return "" if value is None else str(value).strip()


def valid_stop_rows(rows):
    """Stop rows usable in GTFS: an id and coordinates inside Korea.

    Every output (stops, stop_times, the RT index) is built from this one list so
    their sequences cannot drift apart. Returns (rows, dropped_count).
    """
    good, dropped = [], 0
    for row in rows:
        nid = text(row.get("nodeid"))
        try:
            lat, lon = float(row["gpslati"]), float(row["gpslong"])
            order = int(row["nodeord"])
        except (KeyError, TypeError, ValueError):
            dropped += 1
            continue
        if not nid or not tago.in_korea(lat, lon):
            dropped += 1
            continue
        good.append(
            {
                "id": nid,
                "name": text(row.get("nodenm")),
                "code": text(row.get("nodeno")),
                "lat": lat,
                "lon": lon,
                "ord": order,
                "dir": text(row.get("updowncd")) or "0",
            }
        )
    return good, dropped


def split_directions(stop_rows):
    """Group a route's stops by TAGO's up/down code, ordered by stop order.

    Cities that publish no code (or a single one) yield one direction.
    """
    groups = {}
    for row in stop_rows:
        groups.setdefault(row["dir"], []).append(row)
    return [
        (code, min(i, 1), sorted(groups[code], key=lambda r: r["ord"]))
        for i, code in enumerate(sorted(groups))
    ]


def service_hours(row):
    """(first, last) departure in minutes after midnight, or (None, None).

    Equal times mean a single departure a day. A last bus earlier than the first is
    taken as after midnight (`last` then exceeds 1440) when it is no later than
    04:00; anything else is not believed.
    """
    first = clock_minutes(row.get("startvehicletime"))
    last = clock_minutes(row.get("endvehicletime"))
    if first is None or last is None:
        return None, None
    if last < first:
        if last > LATEST_LAST_BUS:
            return None, None
        last += 24 * 60
    return first, last


def route_names(row):
    """(route_short_name, route_long_name) from a TAGO route row.

    The short name is the route number. Some cities append the variant in square
    brackets — "101[덕곡방면(서촌로경유-상행)]" — which becomes the long name; otherwise
    the long name is the two termini.
    """
    number, variant = text(row.get("routeno")), ""
    if number.endswith("]") and "[" in number:
        number, _, variant = number[:-1].partition("[")
    ends = [text(row.get("startnodenm")), text(row.get("endnodenm"))]
    termini = (ends[0] if ends[0] == ends[1] else " - ".join(ends)) if all(ends) else ""
    return number.strip() or text(row.get("routeno")), variant.strip() or termini


def _digits(s):
    return re.sub(r"\D", "", str(s))


def crosswalk(short_name, keys):
    """Match a TAGO route_short_name to an authority timetable's route key, or None."""
    sn = str(short_name).strip()
    if sn in keys:
        return sn
    d = _digits(sn)
    if not d:
        return None
    cand = [k for k in keys if _digits(k) == d]
    if len(cand) <= 1:
        return cand[0] if cand else None
    word = re.sub(r"[\d\s]", "", sn)  # a type prefix like 급행 / 좌석 / 순환
    typed = [k for k in cand if word and word in k]
    return (typed or cand)[0]


def pair_directions(n_dirs, auth):
    """Map each TAGO direction (0..n-1) to an authority direction's departures.

    `auth` is {day_type: {label: [dep_minutes]}}. Authority labels are paired to
    TAGO directions in order. Returns a list (one per TAGO direction) of
    {day_type: [dep_minutes]}; a direction with no authority partner gets {}.
    """
    labels = []
    for day in ("wd", "sa", "su"):
        if day in auth and len(auth[day]) > len(labels):
            labels = list(auth[day])
    if not labels and auth:
        labels = list(next(iter(auth.values())))
    paired = []
    for i in range(n_dirs):
        if i < len(labels):
            label = labels[i]
            paired.append({day: auth[day][label] for day in auth if label in auth[day]})
        else:
            paired.append({})
    return paired


def csv_text(header, rows):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue()


def fetch_city(client, city, cfg, log):
    """Everything TAGO knows about one city's routes. Raises TagoError/BuildRejected."""
    route_rows = [r for r in client.routes(city) if text(r.get("routeid"))]
    if not route_rows:
        raise BuildRejected(f"city {city}: TAGO returned no routes")
    ids = [text(r["routeid"]) for r in route_rows]

    stop_lists, failed = client.map_routes(
        lambda rid: client.route_stops(city, rid), ids, cfg["workers"]
    )
    # TAGO now and then answers 200 with an empty list for a route that has stops;
    # ask once more before believing it.
    for rid in [r for r in ids if r in failed or not stop_lists[r][0]]:
        try:
            time.sleep(1.0)
            stop_lists[rid] = (client.route_stops(city, rid), time.time())
            failed.pop(rid, None)
        except (tago.TagoAuthError, tago.TagoQuotaError):
            raise
        except tago.TagoError as e:
            failed[rid] = e
    missing = [rid for rid in ids if rid in failed or not stop_lists[rid][0]]
    allowed = max(1, int(len(ids) * float(cfg["max_missing_stoplist_share"])))
    if len(missing) > allowed:
        raise BuildRejected(
            f"city {city}: {len(missing)} of {len(ids)} routes have no stop list (limit {allowed})"
        )

    codes = {}
    try:
        for s in client.stops(city):
            if text(s.get("nodeid")) and text(s.get("nodeno")):
                codes[text(s["nodeid"])] = text(s["nodeno"])
    except tago.TagoQuotaError:
        raise
    except tago.TagoError as e:
        # Only used for rider-facing stop numbers; the route stop lists carry the rest.
        log(f"  city {city}: stop list unavailable ({e}); stop codes come from route data")
    return {
        "routes": route_rows,
        "stops": {rid: stop_lists[rid][0] for rid in ids if rid not in missing},
        "codes": codes,
        "missing": missing,
    }


def _seg_km(city_stops):
    """A seg_km(route_id, nodeord) -> km helper from a city's fetched stop rows."""
    coords = {}
    for rid, rows in city_stops.items():
        m = {}
        for r in rows:
            with contextlib.suppress(KeyError, TypeError, ValueError):
                m[int(r["nodeord"])] = (float(r["gpslati"]), float(r["gpslong"]))
        coords[rid] = m

    def seg_km(route_id, a):
        m = coords.get(route_id, {})
        if a in m and a + 1 in m:
            return match.metres(m[a], m[a + 1]) / 1000.0
        return 0.4

    return seg_km


def assemble(cities, cfg, today, publisher):
    """Turn fetched city data (+ its timetable and runtimes model) into GTFS tables
    and the RT index. Pure; no network.

    Each city dict may carry "timetable" ({route_key: {day: {label: [dep_min]}}} or
    None) and "runtimes" (a runtimes.Model, or None). A route gets trips only when it
    has both an authority timetable and the city has measured running times.
    """
    start = (today - datetime.timedelta(days=1)).strftime("%Y%m%d")
    end = (today + datetime.timedelta(days=VALID_DAYS)).strftime("%Y%m%d")
    agency, routes, trips, stop_times = [], [], [], []
    stops, services = {}, {}
    index = {
        "version": match.INDEX_VERSION,
        "built_at": int(time.time()),
        "timezone": TZ,
        "cities": {},
        "stops": {},
        "routes": {},
    }
    report = {}

    for city, data in cities.items():
        agency_id = f"TAGO_{city}"
        agency.append([agency_id, data["name"], cfg["agency_url"], TZ, "ko"])
        timetable = data.get("timetable") or {}
        model = data.get("runtimes")
        ready = model is not None and bool(model.segments)
        tally = {
            "routes": len(data["routes"]),
            "with_trips": 0,
            "no_stop_list": len(data["missing"]),
            "no_timetable": 0,
            "awaiting_runtimes": 0,
            "stop_rows_dropped": 0,
        }
        for row in data["routes"]:
            rid = text(row["routeid"])
            short_name, long_name = route_names(row)
            routes.append([rid, agency_id, short_name, long_name, text(row.get("routetp")), 3])
            first_h, last_h = service_hours(row)
            entry = {"city": city, "first": first_h, "last": last_h, "run": 0, "dirs": []}
            index["routes"][rid] = entry
            if rid not in data["stops"]:
                continue
            rows, dropped = valid_stop_rows(data["stops"][rid])
            tally["stop_rows_dropped"] += dropped
            dirs = [(c, d, drows) for c, d, drows in split_directions(rows) if len(drows) >= 2]
            for _, did, drows in dirs:
                de = {
                    "dir": did,
                    "ords": [s["ord"] for s in drows],
                    "stops": [s["id"] for s in drows],
                }
                entry["dirs"].append(de)
                for s in drows:
                    code = data["codes"].get(s["id"]) or s["code"]
                    stops.setdefault(
                        s["id"],
                        [s["id"], code, s["name"], f"{s['lat']:.6f}", f"{s['lon']:.6f}"],
                    )
                    index["stops"].setdefault(s["id"], [round(s["lat"], 6), round(s["lon"], 6)])

            key = crosswalk(short_name, timetable.keys()) if timetable else None
            auth = timetable.get(key) if key else None
            if not auth:
                tally["no_timetable"] += 1
                continue
            if not ready:
                tally["awaiting_runtimes"] += 1
                continue

            paired = pair_directions(len(dirs), auth)
            all_deps = []
            for (_, did, drows), deps_by_day, de in zip(dirs, paired, entry["dirs"]):
                if not deps_by_day:
                    continue
                ords = [s["ord"] for s in drows]
                dist_km = [
                    match.metres(
                        (drows[i]["lat"], drows[i]["lon"]),
                        (drows[i + 1]["lat"], drows[i + 1]["lon"]),
                    )
                    / 1000.0
                    for i in range(len(drows) - 1)
                ]
                offs = model.direction_offsets(rid, ords, dist_km)
                de["offs"] = offs
                entry["run"] = max(entry["run"], offs[-1] // 60)
                headsign = drows[-1]["name"]
                departures = {}
                for day, deps in sorted(deps_by_day.items()):
                    service_id, days = DAY_SERVICE[day]
                    services[service_id] = days
                    dep_list = []
                    for i, dep_min in enumerate(sorted(set(deps))):
                        trip_id = f"{rid}_{did}_{day}_{i}"
                        trips.append([rid, service_id, trip_id, headsign, did])
                        base = dep_min * 60
                        for seq, (s, off) in enumerate(zip(drows, offs), 1):
                            when = hms(base + off)
                            stop_times.append(
                                [trip_id, when, when, s["id"], seq, 1 if seq == 1 else 0]
                            )
                        dep_list.append([base, trip_id])
                        all_deps.append(dep_min)
                    departures[day] = sorted(dep_list)
                de["departures"] = departures
            if all_deps:
                entry["first"], entry["last"] = min(all_deps), max(all_deps)
                tally["with_trips"] += 1
        index["cities"][str(city)] = {"name": data["name"], "routes": tally["routes"]}
        report[str(city)] = dict(tally, name=data["name"])

    files = {
        "agency.txt": csv_text(
            ["agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang"], agency
        ),
        "stops.txt": csv_text(
            ["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon"],
            [stops[k] for k in sorted(stops)],
        ),
        "routes.txt": csv_text(
            [
                "route_id",
                "agency_id",
                "route_short_name",
                "route_long_name",
                "route_desc",
                "route_type",
            ],
            routes,
        ),
        "trips.txt": csv_text(
            ["route_id", "service_id", "trip_id", "trip_headsign", "direction_id"], trips
        ),
        "stop_times.txt": csv_text(
            ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "timepoint"],
            stop_times,
        ),
        "calendar.txt": csv_text(
            [
                "service_id",
                "monday",
                "tuesday",
                "wednesday",
                "thursday",
                "friday",
                "saturday",
                "sunday",
                "start_date",
                "end_date",
            ],
            [[sid, *services[sid], start, end] for sid in sorted(services)],
        ),
        "feed_info.txt": csv_text(
            [
                "feed_publisher_name",
                "feed_publisher_url",
                "feed_lang",
                "feed_start_date",
                "feed_end_date",
                "feed_version",
                "feed_contact_url",
            ],
            [
                [
                    publisher["name"],
                    publisher["url"],
                    "ko",
                    start,
                    end,
                    today.strftime("%Y%m%d"),
                    publisher["url"],
                ]
            ],
        ),
    }
    return files, index, report


def has_trips(route):
    return any("departures" in d for d in route.get("dirs", []))


def guard_against_collapse(index, previous, cfg):
    """Refuse a build whose route count fell sharply against the last one."""
    if not previous:
        return
    for city, now in index["cities"].items():
        before = (previous.get("cities") or {}).get(city, {}).get("routes")
        if before and now["routes"] < before * (1 - float(cfg["max_route_drop_share"])):
            raise BuildRejected(f"city {city}: routes fell from {before} to {now['routes']}")
    had = sum(
        1
        for r in previous.get("routes", {}).values()
        if has_trips(r) and str(r.get("city")) in index["cities"]
    )
    has = sum(1 for r in index["routes"].values() if has_trips(r))
    if had and has < had * (1 - float(cfg["max_route_drop_share"])):
        raise BuildRejected(f"routes with trips fell from {had} to {has}")


def publisher_identity(cfg):
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    url = cfg["publisher_url"] or (f"{server}/{repo}" if repo else "https://www.data.go.kr")
    return {"name": cfg["publisher_name"], "url": url}


def main():
    key = tago.resolve_key()
    if not key:
        print("No TAGO_KEY configured — nothing to build. (exit 0)")
        return 0
    cfg = config.load()
    client = tago.Client(key, cfg["max_requests_per_second"])
    index_path = os.path.join(config.FEED_DIR, "route_index.json")
    previous = match.load_index(index_path)
    log_dir = cfg["positions_log_dir"] or os.path.join(config.FEED_DIR, "history")
    cache_dir = cfg["runtimes_cache_dir"] or os.path.join(config.FEED_DIR, "runtimes")
    log = print

    try:
        names = {}
        try:
            names = {int(c["citycode"]): text(c.get("cityname")) for c in client.city_codes()}
        except (tago.TagoAuthError, tago.TagoQuotaError):
            raise
        except (tago.TagoError, KeyError, ValueError, TypeError) as e:
            log(f"city names unavailable ({e}); using built-in names")
        cities = {}
        for city in cfg["cities"]:
            data = fetch_city(client, city, cfg, log)
            data["name"] = names.get(city) or tago.METRO_NAMES.get(city, f"City {city}")
            data["runtimes"] = runtimes.load_or_compute(
                city, log_dir, cache_dir, int(cfg["runtimes_days"]), seg_km=_seg_km(data["stops"])
            )
            data["timetable"] = timetables.load(city, cfg, client)
            cities[city] = data
            tt = len(data["timetable"] or {})
            seg = len((data["runtimes"] and data["runtimes"].segments) or {})
            log(
                f"[{city:>5}] {data['name']}: {len(data['routes'])} routes, "
                f"{len(data['missing'])} without a stop list; timetable routes={tt}, "
                f"measured routes={seg}"
            )
        today = datetime.datetime.now(rt.KST).date()
        files, index, report = assemble(cities, cfg, today, publisher_identity(cfg))
        if not any(r["with_trips"] for r in report.values()):
            log(
                "NOTE: no route got trips yet — either no configured city publishes an "
                "authority timetable, or the realtime history has not measured running "
                "times (let build_rt run for a day, then rebuild). Publishing routes, "
                "stops and the index so realtime still carries directions; nothing invented."
            )
        guard_against_collapse(index, previous, cfg)
    except (tago.TagoError, BuildRejected) as e:
        print(f"BUILD REJECTED — nothing written: {e}", file=sys.stderr)
        return 1

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in files.items():
            z.writestr(name, body)
    rt.write_atomic(os.path.join(config.FEED_DIR, "gtfs.zip"), buf.getvalue())
    rt.write_atomic(index_path, json.dumps(index, ensure_ascii=False, separators=(",", ":")))
    summary = {
        "built_at": index["built_at"],
        "calls": dict(client.calls),
        "cities": report,
        "attribution": "국토교통부 (MOLIT) / TAGO via data.go.kr",
    }
    rt.write_atomic(
        os.path.join(config.FEED_DIR, "static_status.json"),
        json.dumps(summary, ensure_ascii=False, indent=2),
    )

    for city, r in report.items():
        print(
            f"[{city:>5}] {r['name']}: {r['with_trips']} of {r['routes']} routes with trips "
            f"({r['no_timetable']} have no authority timetable, "
            f"{r['awaiting_runtimes']} await measured running times, "
            f"{r['no_stop_list']} lack a stop list)"
        )
    print(
        f"Wrote feed/gtfs.zip and feed/route_index.json "
        f"({len(index['routes'])} routes indexed; calls: {dict(client.calls)})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
