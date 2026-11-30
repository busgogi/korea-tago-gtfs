#!/usr/bin/env python3
"""
build_static.py — GTFS static builder (topology, RT-pairable).

Builds a valid GTFS .zip from TAGO route + stop + route-stop-sequence data for the
configured cities. Writes feed/gtfs.zip. Run daily (static changes slowly).

IMPORTANT — what this can and can't be:
  TAGO is a real-time arrival system, not a timetable source. It exposes route
  topology (ordered stops per route/direction) but NO scheduled times. So this
  builds REAL routes, stops and shapes, with FREQUENCY-BASED trips whose stop_times
  are NOMINAL offsets (05:00 start, +2 min/stop) under frequencies.txt. It is not an
  invented timetable; feed_info.txt says so. The bindings that matter for pairing
  with the RT feed are exact: routes.route_id == TAGO routeid, stops.stop_id == nodeid.

NO KEY -> clean no-op (exit 0). Data © 국토교통부 / TAGO via data.go.kr (NOTICE.md).
"""

import csv
import io
import json
import math
import os
import sys
import time
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
import tago  # noqa: E402

FEED_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "feed")
TZ = "Asia/Seoul"
# Nominal stop times are DISTANCE-PROPORTIONAL: TAGO has no timetable, but it does
# give stop coordinates, so inter-stop time = haversine(dist) / NOMINAL_SPEED. This
# caps implied speed at NOMINAL_SPEED by construction, so no segment trips the
# validator's fast_travel threshold (a fixed per-stop dwell produces 200+ km/h on
# long express hops). Still not a real schedule — frequencies.txt drives service.
NOMINAL_KMH = 22      # ~Korean city-bus average incl. stops
MIN_HOP = 30          # floor, seconds, so coincident stops still advance time
START_SEC = 5 * 3600  # first stop at 05:00:00
HEADWAY = 600         # frequencies: one trip every 10 min
SERVICE_START, SERVICE_END = "05:00:00", "23:00:00"


def _haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _hms(sec):
    h, r = divmod(int(sec), 3600)
    m, s = divmod(r, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _csv(rows, header):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue()


# reuse build_rt's tiny config reader
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_rt import load_cities  # noqa: E402


def main():
    key = tago.resolve_key()
    if not key:
        print("No TAGO_KEY configured — nothing to build. (exit 0)")
        return 0

    cities = load_cities()
    names = dict(tago.METRO_NAMES)
    if any(c not in names for c in cities):
        for c in tago.get_city_codes(key):
            try:
                names[int(c["citycode"])] = c["cityname"]
            except (KeyError, ValueError, TypeError):
                pass

    agency, stops_seen = [], {}
    routes, trips, stop_times, shapes, freqs = [], [], [], [], []
    route_index = {}  # route_id -> [{dir, trip_id, stops:[nodeid,...]}] for RT binding
    today = time.strftime("%Y%m%d")

    for code in cities:
        cname = names.get(code, f"City_{code}")
        aid = f"TAGO_{code}"
        agency.append([aid, f"{cname} Bus", "https://www.data.go.kr", TZ, "ko"])

        # stops for the whole city
        for s in tago.get_stops(code, key):
            nid = s.get("nodeid", "")
            if not nid or nid in stops_seen:
                continue
            try:
                lat, lon = float(s.get("gpslati", 0)), float(s.get("gpslong", 0))
            except (ValueError, TypeError):
                continue
            stops_seen[nid] = [nid, s.get("nodenm", ""), f"{lat:.6f}", f"{lon:.6f}"]

        # routes + per-route ordered stops -> trips/stop_times/shapes
        for r in tago.get_routes(code, key):
            rid = r.get("routeid", "")
            if not rid:
                continue
            routes.append([rid, aid, str(r.get("routeno", "")), "", 3])

            seq = tago.get_route_stops(code, rid, key)
            # split by direction (updowncd: 0 up / 1 down); default single dir
            dirs = {}
            for row in seq:
                d = str(row.get("updowncd", "0")) or "0"
                dirs.setdefault(d, []).append(row)
            for d, rows in dirs.items():
                rows.sort(key=lambda x: int(x.get("nodeord", 0) or 0))
                if not rows:
                    continue
                dir_id = 0 if d in ("0", "") else 1
                tid = f"{rid}_{d}"
                shp = f"shp_{rid}_{d}"
                trips.append([rid, "DAILY", tid, dir_id, shp])
                dir_stops = []  # ordered nodeids for this direction (RT binding)
                t = START_SEC
                prev = None  # (lat, lon) of previous stop
                for i, row in enumerate(rows, 1):
                    nid = row.get("nodeid", "")
                    try:
                        la, lo = float(row.get("gpslati", 0)), float(row.get("gpslong", 0))
                    except (ValueError, TypeError):
                        la = lo = None
                    if nid and nid not in stops_seen and la is not None:
                        # stop referenced by a route but missing from city list — add it
                        stops_seen[nid] = [nid, row.get("nodenm", ""),
                                           f"{la:.6f}", f"{lo:.6f}"]
                    if prev is not None and la is not None:
                        dist = _haversine_km(prev[0], prev[1], la, lo)
                        t += max(MIN_HOP, int(dist / NOMINAL_KMH * 3600))
                    stop_times.append([tid, _hms(t), _hms(t), nid, i])
                    if nid:
                        dir_stops.append(nid)
                    if la is not None:
                        shapes.append([shp, f"{la:.6f}", f"{lo:.6f}", i])
                        prev = (la, lo)
                freqs.append([tid, SERVICE_START, SERVICE_END, HEADWAY])
                route_index.setdefault(rid, []).append(
                    {"dir": dir_id, "trip_id": tid, "stops": dir_stops})
        print(f"[{code:>4}] {cname:12s} routes+stops gathered")

    files = {
        "agency.txt": _csv(agency, ["agency_id", "agency_name", "agency_url",
                                    "agency_timezone", "agency_lang"]),
        "stops.txt": _csv(list(stops_seen.values()),
                          ["stop_id", "stop_name", "stop_lat", "stop_lon"]),
        "routes.txt": _csv(routes, ["route_id", "agency_id", "route_short_name",
                                    "route_long_name", "route_type"]),
        "trips.txt": _csv(trips, ["route_id", "service_id", "trip_id",
                                  "direction_id", "shape_id"]),
        "stop_times.txt": _csv(stop_times, ["trip_id", "arrival_time",
                                            "departure_time", "stop_id", "stop_sequence"]),
        "frequencies.txt": _csv(freqs, ["trip_id", "start_time", "end_time",
                                        "headway_secs"]),
        "shapes.txt": _csv(shapes, ["shape_id", "shape_pt_lat", "shape_pt_lon",
                                    "shape_pt_sequence"]),
        "calendar.txt": _csv([["DAILY", 1, 1, 1, 1, 1, 1, 1, "20200101", "20401231"]],
                             ["service_id", "monday", "tuesday", "wednesday", "thursday",
                              "friday", "saturday", "sunday", "start_date", "end_date"]),
        "feed_info.txt": _csv(
            [["busgogi TAGO GTFS", "https://www.data.go.kr", "ko", today,
              "https://github.com/busgogi/korea-tago-gtfs"]],
            ["feed_publisher_name", "feed_publisher_url", "feed_lang", "feed_version",
             "feed_contact_url"]),
    }

    os.makedirs(FEED_DIR, exist_ok=True)
    out = os.path.join(FEED_DIR, "gtfs.zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
        z.writestr("ATTRIBUTION.txt",
                   "Data (c) 국토교통부 (MOLIT) / TAGO via data.go.kr "
                   "(이용허락범위: 제한 없음). Trips are frequency-based with nominal "
                   "stop times; TAGO provides no timetable. See NOTICE.md.\n")

    # Sidecar for the RT binder (match.py): lets build_rt/server attach trip_id +
    # direction + current_stop_sequence with no extra API calls.
    idx_path = os.path.join(FEED_DIR, "route_index.json")
    with open(idx_path, "w", encoding="utf-8") as f:
        json.dump(route_index, f, ensure_ascii=False, separators=(",", ":"))

    print(f"\nWrote {out}: {len(stops_seen)} stops, {len(routes)} routes, "
          f"{len(trips)} trips across {len(cities)} cities")
    print(f"Wrote {idx_path}: {len(route_index)} routes indexed for RT binding")
    return 0


if __name__ == "__main__":
    sys.exit(main())
