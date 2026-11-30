#!/usr/bin/env python3
"""
build_static.py — GTFS static builder (topology + service hours, RT-pairable).

Builds feed/gtfs.zip and feed/route_index.json from TAGO for the configured cities.
Run daily; static data changes slowly.

What this can and cannot be
  TAGO is a real-time system, not a timetable source. It gives each route's ordered
  stops, its first and last bus time, and — for some cities — its headway. So the
  feed carries REAL routes and stops, and one FREQUENCY-BASED trip per route and
  direction (frequencies.txt, exact_times=0) whose service hours and headway are
  TAGO's own. Stop times are nominal offsets (distance / NOMINAL_KMH), marked
  approximate with timepoint=0. Where TAGO gives no service hours or no headway,
  the route is published without trips unless `unknown_service: default` is set;
  nothing is invented silently. There is no shapes.txt: TAGO has no route geometry
  and straight stop-to-stop lines are worse than none.

Fail closed
  A failed request raises instead of reading as "no data". The build exits non-zero
  and writes nothing if a city's route list cannot be fetched, if too many routes
  come back without a stop list, or if the route count collapses against the
  previous build (feed/route_index.json, when present).

NO KEY -> clean no-op (exit 0). Data © 국토교통부 / TAGO via data.go.kr (NOTICE.md).
"""

import csv
import datetime
import io
import json
import os
import sys
import time
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
import config
import match
import rt
import tago

TZ = "Asia/Seoul"
NOMINAL_KMH = 22  # ~Korean city-bus average including stops
MIN_HOP = 30  # seconds; floor so coincident stops still advance time
VALID_DAYS = 90  # calendar / feed_info window, rolled forward by each build
DAY_TYPES = (
    ("wd", "WEEKDAY", (1, 1, 1, 1, 1, 0, 0), "intervaltime"),
    ("sa", "SATURDAY", (0, 0, 0, 0, 0, 1, 0), "intervalsattime"),
    ("su", "SUNDAY", (0, 0, 0, 0, 0, 0, 1), "intervalsuntime"),
)
EVERY_DAY = (1, 1, 1, 1, 1, 1, 1)


class BuildRejected(Exception):
    """The build is unfit to publish."""


def hms(seconds):
    h, r = divmod(int(seconds), 3600)
    m, s = divmod(r, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def clock_minutes(value):
    """TAGO clock value ("0530", 2230, 530) -> minutes after midnight, or None."""
    text = str(value).strip() if value is not None else ""
    if not text.isdigit() or len(text) > 4:
        return None
    text = text.zfill(4)
    hours, minutes = int(text[:2]), int(text[2:])
    if hours > 24 or minutes > 59:
        return None
    return hours * 60 + minutes


def positive_minutes(value):
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    return minutes if 0 < minutes <= 720 else None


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


def nominal_offsets(rows):
    """Seconds from the first stop, proportional to straight-line distance."""
    offsets, t = [0], 0
    for a, b in zip(rows, rows[1:]):
        km = match.metres((a["lat"], a["lon"]), (b["lat"], b["lon"])) / 1000.0
        t += max(MIN_HOP, int(km / NOMINAL_KMH * 3600))
        offsets.append(t)
    return offsets


LATEST_LAST_BUS = 4 * 60  # a last bus "before" the first is read as after midnight up to 04:00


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


def service_of(route_row, info_row, cfg):
    """Service hours and headways TAGO gives for a route.

    Returns (first, last, {"wd"|"sa"|"su": headway_minutes}, evidence), or None
    when the route must be published without trips. `evidence` is "tago" when
    every value is TAGO's and "default" when a configured default filled a gap.
    A Saturday or Sunday headway TAGO leaves blank borrows the weekday one.
    """
    source = dict(route_row)
    source.update(info_row or {})
    first, last = service_hours(source)
    floor = int(cfg["min_headway_minutes"])  # TAGO has stray 1-minute "headways"

    def headway(field):
        minutes = positive_minutes(source.get(field))
        return minutes if minutes is not None and minutes >= floor else None

    weekday = headway("intervaltime")
    evidence = "tago"
    if first is None or weekday is None:
        if cfg["unknown_service"] != "default":
            return None
        evidence = "default"
        if first is None:
            first, last = service_hours(
                {
                    "startvehicletime": cfg["default_first_bus"],
                    "endvehicletime": cfg["default_last_bus"],
                }
            )
        weekday = weekday or int(cfg["default_headway_minutes"])
    headways = {key: headway(field) or weekday for key, _, _, field in DAY_TYPES}
    return first, last, headways, evidence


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

    infos, info_failed = client.map_routes(
        lambda rid: client.route_info(city, rid), ids, cfg["workers"]
    )
    if info_failed:
        log(f"  city {city}: headway lookup failed for {len(info_failed)} routes")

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
        "infos": {rid: infos[rid][0] for rid in infos},
        "codes": codes,
        "missing": missing,
    }


def assemble(cities, cfg, today, publisher):
    """Turn fetched city data into GTFS tables and the RT index. Pure; no network."""
    # Start a day early so the feed is already in force wherever "today" is read.
    start = (today - datetime.timedelta(days=1)).strftime("%Y%m%d")
    end = (today + datetime.timedelta(days=VALID_DAYS)).strftime("%Y%m%d")
    agency, routes, trips, stop_times, freqs = [], [], [], [], []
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
        tally = {
            "routes": len(data["routes"]),
            "with_trips": 0,
            "no_stop_list": len(data["missing"]),
            "no_service_info": 0,
            "service_from_defaults": 0,
            "stop_rows_dropped": 0,
        }
        for row in data["routes"]:
            rid = text(row["routeid"])
            short_name, long_name = route_names(row)
            routes.append([rid, agency_id, short_name, long_name, text(row.get("routetp")), 3])
            # Every route is indexed, with or without trips: the realtime side reports
            # the ones it leaves out, and can poll them if asked to.
            first, last = service_hours(row)
            entry = {"city": city, "first": first, "last": last, "run": 0, "dirs": []}
            index["routes"][rid] = entry
            if rid not in data["stops"]:
                continue
            rows, dropped = valid_stop_rows(data["stops"][rid])
            tally["stop_rows_dropped"] += dropped
            service = service_of(row, data["infos"].get(rid), cfg)
            if service is None:
                # No trips without service hours and a headway — but direction comes
                # from the stop list, so live buses on this route can still carry it.
                tally["no_service_info"] += 1
                entry["dirs"] = [
                    {"dir": d, "ords": [s["ord"] for s in drows], "stops": [s["id"] for s in drows]}
                    for _, d, drows in split_directions(rows)
                    if len(drows) >= 2
                ]
                continue
            first, last, headways, evidence = service
            entry["first"], entry["last"] = first, last
            split = len(set(headways.values())) > 1
            for code, direction_id, drows in split_directions(rows):
                if len(drows) < 2:
                    continue
                offsets = nominal_offsets(drows)
                entry["run"] = max(entry["run"], offsets[-1] // 60)
                headsign = drows[-1]["name"]
                variants = (
                    [
                        (f"{rid}_{code}_{key.upper()}", name, days, headways[key])
                        for key, name, days, _ in DAY_TYPES
                    ]
                    if split
                    else [(f"{rid}_{code}", "DAILY", EVERY_DAY, headways["wd"])]
                )
                for trip_id, service_id, days, headway in variants:
                    services[service_id] = days
                    trips.append([rid, service_id, trip_id, headsign, direction_id])
                    for seq, (stop, offset) in enumerate(zip(drows, offsets), 1):
                        when = hms(first * 60 + offset)
                        stop_times.append([trip_id, when, when, stop["id"], seq, 0])
                    # end_time is exclusive: a minute past the last bus, so a consumer
                    # that expands headways never produces a departure after it
                    freqs.append([trip_id, hms(first * 60), hms((last + 1) * 60), headway * 60, 0])
                direction = {
                    "dir": direction_id,
                    "ords": [s["ord"] for s in drows],
                    "stops": [s["id"] for s in drows],
                    "offs": offsets,
                    "headways": headways,
                }
                if split:
                    direction["trip_ids"] = {
                        key: f"{rid}_{code}_{key.upper()}" for key, _, _, _ in DAY_TYPES
                    }
                else:
                    direction["trip_id"] = f"{rid}_{code}"
                entry["dirs"].append(direction)
                for stop in drows:
                    code_ = data["codes"].get(stop["id"]) or stop["code"]
                    stops.setdefault(
                        stop["id"],
                        [
                            stop["id"],
                            code_,
                            stop["name"],
                            f"{stop['lat']:.6f}",
                            f"{stop['lon']:.6f}",
                        ],
                    )
                    index["stops"].setdefault(
                        stop["id"], [round(stop["lat"], 6), round(stop["lon"], 6)]
                    )
            if entry["dirs"]:
                tally["with_trips"] += 1
                tally["service_from_defaults"] += evidence == "default"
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
        "frequencies.txt": csv_text(
            ["trip_id", "start_time", "end_time", "headway_secs", "exact_times"], freqs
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
    return any("trip_id" in d or "trip_ids" in d for d in route.get("dirs", []))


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
            cities[city] = data
            log(
                f"[{city:>5}] {data['name']}: {len(data['routes'])} routes, "
                f"{len(data['missing'])} without a stop list"
            )
        today = datetime.datetime.now(rt.KST).date()
        files, index, report = assemble(cities, cfg, today, publisher_identity(cfg))
        if not any(r["with_trips"] for r in report.values()):
            raise BuildRejected(
                "TAGO gives none of these routes both service hours and a headway, so there "
                "are no trips to publish. Set `unknown_service: default` in config.yml to "
                "build trips from the declared defaults instead."
            )
        guard_against_collapse(index, previous, cfg)
    except (tago.TagoError, BuildRejected) as e:
        print(f"BUILD REJECTED — nothing written: {e}", file=sys.stderr)
        return 1

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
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
            f"({r['no_service_info']} lack service hours or headway, "
            f"{r['no_stop_list']} lack a stop list, {r['service_from_defaults']} from defaults)"
        )
    print(
        f"Wrote feed/gtfs.zip and feed/route_index.json "
        f"({len(index['routes'])} routes indexed; calls: {dict(client.calls)})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
