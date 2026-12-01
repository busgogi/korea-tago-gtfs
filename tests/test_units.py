"""Offline unit tests. Standard library only: no key, no network."""

import collections
import csv
import datetime
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, ROOT)

import build_rt
import build_static
import config
import gtfsrt
import history
import match
import rt
import runtimes
import tago
import timetables

# ── a minimal protobuf reader, so the encoder is checked without third-party code ──


def _varint(buf, i):
    shift = value = 0
    while True:
        b = buf[i]
        i += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, i
        shift += 7


def fields(buf):
    """{field_number: [values]}; length-delimited values stay as bytes."""
    out, i = collections.defaultdict(list), 0
    while i < len(buf):
        key, i = _varint(buf, i)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 2:
            n, i = _varint(buf, i)
            value, i = buf[i : i + n], i + n
        elif wire == 5:
            value, i = struct.unpack("<f", buf[i : i + 4])[0], i + 4
        else:
            raise ValueError(f"unexpected wire type {wire}")
        out[number].append(value)
    return out


def vehicles_in(feed_bytes):
    """Decode a FeedMessage into (header, [vehicle dicts])."""
    message = fields(feed_bytes)
    header = fields(message[1][0])
    out = []
    for raw in message.get(2, []):
        entity = fields(raw)
        vp = fields(entity[4][0])
        trip = fields(vp[1][0]) if 1 in vp else {}
        pos = fields(vp[2][0])
        desc = fields(vp[8][0])
        text = lambda d, n: d[n][0].decode() if n in d else None  # noqa: E731
        num = lambda d, n: d[n][0] if n in d else None  # noqa: E731
        out.append(
            {
                "entity_id": text(entity, 1),
                "trip_id": text(trip, 1),
                "start_time": text(trip, 2),
                "start_date": text(trip, 3),
                "relationship": num(trip, 4),
                "route_id": text(trip, 5),
                "direction_id": num(trip, 6),
                "lat": pos[1][0],
                "lon": pos[2][0],
                "stop_sequence": num(vp, 3),
                "status": num(vp, 4),
                "timestamp": num(vp, 5),
                "stop_id": text(vp, 7),
                "vehicle_id": text(desc, 1),
                "label": text(desc, 2),
            }
        )
    return header, out


# ── fixtures ──────────────────────────────────────────────────────────


def stop(order, nid, lat, lon, updown=None, code=None):
    row = {
        "nodeid": nid,
        "nodenm": f"name-{nid}",
        "nodeord": order,
        "gpslati": lat,
        "gpslong": lon,
        "nodeno": code or 1000 + order,
    }
    if updown is not None:
        row["updowncd"] = updown
    return row


# A two-direction route along a north-south line, stops ~1.1 km apart.
R1_STOPS = [stop(i + 1, f"A{i}", 36.30 + 0.01 * i, 127.40, 0) for i in range(4)] + [
    stop(i + 5, f"B{i}", 36.33 - 0.01 * i, 127.401, 1) for i in range(4)
]
R1 = {
    "routeid": "R1",
    "routeno": 101,
    "routetp": "간선버스",
    "startnodenm": "south",
    "endnodenm": "north",
    "startvehicletime": "0530",
    "endvehicletime": 2230,
}

# An authority timetable for route 101 (minutes after midnight), two directions,
# departures spread across the day with a cluster around 09:00 for the sweep tests.
R1_TT = {
    "101": {
        "wd": {"out": [330, 528, 540, 552, 564, 1350], "back": [333, 531, 543, 555, 1353]},
        "sa": {"out": [330, 540, 560, 580, 1350], "back": [333, 545, 1353]},
        "su": {"out": [360, 600, 630, 1320], "back": [363, 605, 1323]},
    }
}
# Measured running times: 60 s on every segment of either direction (ords 1-4, 5-8).
R1_MODEL = runtimes.Model({"R1": {a: 60 for a in (1, 2, 3, 5, 6, 7)}}, 20)


def city_data(
    routes,
    stops,
    infos=None,
    missing=(),
    codes=None,
    name="대전광역시",
    timetable=None,
    runtimes=None,
):
    return {
        "routes": routes,
        "stops": stops,
        "missing": list(missing),
        "codes": codes or {},
        "name": name,
        "timetable": timetable,
        "runtimes": runtimes,
    }


def scheduled_city(routes=None, stops=None, timetable=None, runtimes=None, **kw):
    """One city whose route 101 has an authority timetable and measured runtimes."""
    return city_data(
        routes or [R1],
        stops or {"R1": R1_STOPS},
        timetable=timetable if timetable is not None else R1_TT,
        runtimes=runtimes if runtimes is not None else R1_MODEL,
        **kw,
    )


def assemble(cities, **overrides):
    cfg = dict(config.DEFAULTS, **overrides)
    return build_static.assemble(
        cities, cfg, datetime.date(2026, 12, 1), {"name": "test", "url": "https://example.org"}
    )


def table(files, name):
    return list(csv.DictReader(io.StringIO(files[name])))


def r1_index():
    _, index, _ = assemble({25: scheduled_city()})
    return match.prepare(json.loads(json.dumps(index)))


class StubClient:
    """Stands in for tago.Client in sweeps; counts calls like the real one."""

    map_routes = tago.Client.map_routes

    def __init__(self, buses, fail=()):
        self.buses, self.fail = buses, set(fail)
        self.calls = collections.Counter()

    def routes(self, city):
        return [{"routeid": rid} for rid in self.buses]

    def bus_locations(self, city, route_id):
        self.calls[tago.LOCATIONS] += 1
        if route_id in self.fail:
            raise tago.TagoError("boom")
        return self.buses.get(route_id, [])


def bus(plate, order, nid, lat, lon):
    return {
        "vehicleno": plate,
        "nodeord": order,
        "nodeid": nid,
        "gpslati": lat,
        "gpslong": lon,
        "nodenm": "x",
        "routenm": 101,
        "routetp": "간선버스",
    }


CFG = dict(config.DEFAULTS, cities=[25], workers=2)
POLL_ALL = dict(CFG, poll_routes_without_trips=True)
T0 = 1796083200  # 2026-12-01 09:00:00 KST, a Tuesday


class Encoder(unittest.TestCase):
    def test_header_is_full_dataset(self):
        header, _ = vehicles_in(gtfsrt.feed_message([], 123))
        self.assertEqual(header[2], [0])  # incrementality FULL_DATASET
        self.assertEqual(header[3], [123])
        self.assertEqual(header[1][0], b"2.0")

    def test_fields_land_on_their_numbers(self):
        entity = gtfsrt.vehicle_entity(
            "e1",
            36.5,
            127.5,
            1000,
            "v1",
            label="12가3456",
            license_plate="12가3456",
            route_id="R",
            trip_id="T",
            direction_id=1,
            start_date="20261201",
            start_time="09:00:00",
            schedule_relationship=gtfsrt.SCHEDULED,
            stop_id="S",
            stop_sequence=7,
            current_status=gtfsrt.IN_TRANSIT_TO,
        )
        _, (v,) = vehicles_in(gtfsrt.feed_message([entity], 1000))
        self.assertEqual((v["trip_id"], v["route_id"], v["direction_id"]), ("T", "R", 1))
        self.assertEqual(
            (v["start_date"], v["start_time"], v["relationship"]),
            ("20261201", "09:00:00", gtfsrt.SCHEDULED),
        )
        self.assertEqual((v["stop_sequence"], v["status"], v["stop_id"]), (7, 2, "S"))
        self.assertEqual((v["timestamp"], v["vehicle_id"], v["label"]), (1000, "v1", "12가3456"))
        self.assertAlmostEqual(v["lat"], 36.5, places=4)

    def test_optional_fields_are_omitted(self):
        entity = gtfsrt.vehicle_entity("e1", 36.5, 127.5, 1000, "v1", route_id="R")
        _, (v,) = vehicles_in(gtfsrt.feed_message([entity], 1000))
        self.assertEqual(v["route_id"], "R")
        for key in (
            "trip_id",
            "start_time",
            "relationship",
            "direction_id",
            "stop_sequence",
            "status",
            "stop_id",
        ):
            self.assertIsNone(v[key], key)


class Responses(unittest.TestCase):
    def test_ok_and_no_data(self):
        ok = json.dumps(
            {
                "response": {
                    "header": {"resultCode": "00"},
                    "body": {"items": {"item": {"a": 1}}, "totalCount": 1},
                }
            }
        )
        self.assertEqual(tago.rows(tago.parse_response(ok.encode())), [{"a": 1}])
        empty = json.dumps(
            {"response": {"header": {"resultCode": "00"}, "body": {"items": "", "totalCount": 0}}}
        )
        self.assertEqual(tago.rows(tago.parse_response(empty.encode())), [])
        nodata = json.dumps({"response": {"header": {"resultCode": "03"}}})
        self.assertEqual(tago.parse_response(nodata.encode()), {})

    def test_errors_are_raised_not_read_as_empty(self):
        xml = (
            b"<OpenAPI_ServiceResponse><cmmMsgHeader><returnAuthMsg>X</returnAuthMsg>"
            b"<returnReasonCode>%d</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>"
        )
        with self.assertRaises(tago.TagoQuotaError):
            tago.parse_response(xml % 22)
        with self.assertRaises(tago.TagoAuthError):
            tago.parse_response(xml % 30)
        with self.assertRaises(tago.TagoError):
            tago.parse_response(json.dumps({"response": {"header": {"resultCode": "99"}}}).encode())
        with self.assertRaises(tago.TagoError):
            tago.parse_response(b"<html>gateway timeout</html>")


class FakeOpener:
    def __init__(self, script):
        self.script, self.urls = list(script), []

    def open(self, request, timeout=None):
        self.urls.append(request.full_url)
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return io.BytesIO(step)


def page(items, total):
    return json.dumps(
        {
            "response": {
                "header": {"resultCode": "00"},
                "body": {"items": {"item": items}, "totalCount": total},
            }
        }
    ).encode()


class ClientBehaviour(unittest.TestCase):
    def client(self, script):
        opener = FakeOpener(script)
        with mock.patch("tago.time.sleep"):
            pass
        return tago.Client("k", max_requests_per_second=1000, retries=2, opener=opener), opener

    def test_timeout_is_retried_then_raised(self):
        client, opener = self.client([TimeoutError("timed out")] * 3)
        with mock.patch("tago.time.sleep"), self.assertRaises(tago.TagoError):
            client.get(f"{tago.LOCATIONS}/x", {})
        self.assertEqual(len(opener.urls), 3)
        self.assertEqual(client.calls[tago.LOCATIONS], 3)

    def test_recovers_after_a_transient_failure(self):
        client, _ = self.client([urllib.error.URLError("reset"), page([{"a": 1}], 1)])
        with mock.patch("tago.time.sleep"):
            self.assertEqual(tago.rows(client.get(f"{tago.ROUTES}/x", {})), [{"a": 1}])

    def test_rejected_key_is_not_retried(self):
        err = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
        client, opener = self.client([err])
        with self.assertRaises(tago.TagoAuthError):
            client.get(f"{tago.ROUTES}/x", {})
        self.assertEqual(len(opener.urls), 1)

    def test_https_and_key_are_sent(self):
        client, opener = self.client([page([], 0)])
        client.get(f"{tago.ROUTES}/x", {"cityCode": 25})
        self.assertTrue(opener.urls[0].startswith("https://apis.data.go.kr/1613000/"))
        self.assertIn("serviceKey=k", opener.urls[0])

    def test_short_listing_is_an_error(self):
        client, _ = self.client([page([{"a": 1}], 3), page([], 3)])
        with self.assertRaises(tago.TagoError):
            client.paged(f"{tago.ROUTES}/x", {}, page_size=1)

    def test_paging_collects_everything(self):
        client, _ = self.client([page([{"a": 1}, {"a": 2}], 3), page({"a": 3}, 3)])
        self.assertEqual(len(client.paged(f"{tago.ROUTES}/x", {}, page_size=2)), 3)

    def test_encoded_key_is_accepted(self):
        with mock.patch.dict(os.environ, {"TAGO_KEY": "ab%2Bc%3D"}):
            self.assertEqual(tago.resolve_key(), "ab+c=")


class Timetables(unittest.TestCase):
    def test_xlsx_cell_to_minute(self):
        self.assertEqual(timetables._to_minute("5:40"), 340)
        self.assertEqual(timetables._to_minute("05:40"), 340)
        self.assertEqual(timetables._to_minute("0.25"), 360)  # Excel day-fraction
        self.assertIsNone(timetables._to_minute(""))
        self.assertIsNone(timetables._to_minute("x"))

    def test_departures_unwrap_past_midnight(self):
        self.assertEqual(timetables._unwrap([1380, 1410, 5, 20]), [1380, 1410, 1445, 1460])

    def test_ulsan_parse(self):
        rows = [
            {"ROUTENO": "100", "DIRECTION": "0", "DAYOFWEEK": "1", "TIME": "06:00"},
            {"ROUTENO": "100", "DIRECTION": "0", "DAYOFWEEK": "1", "TIME": "06:20"},
            {"ROUTENO": "100", "DIRECTION": "1", "DAYOFWEEK": "2", "TIME": "07:00"},
        ]
        parsed = timetables.parse_ulsan(rows)
        self.assertEqual(parsed["100"]["wd"]["0"], [360, 380])
        self.assertEqual(parsed["100"]["sa"]["1"], [420])

    def test_no_source_city_has_no_timetable(self):
        self.assertIsNone(timetables.load(25, {"timetable_dir": "/nonexistent"}))


class Runtimes(unittest.TestCase):
    def test_measures_segment_time_from_advancing_nodeord(self):
        with tempfile.TemporaryDirectory() as log_dir:
            # A bus crawls 1 -> 2 -> 3 over two 100 s gaps; another repeats it.
            base = T0
            for _k, (plate, t, order) in enumerate(
                [
                    ("a", base, 1),
                    ("a", base + 100, 2),
                    ("a", base + 200, 3),
                    ("b", base + 10, 1),
                    ("b", base + 120, 2),
                ]
            ):
                history.append(
                    log_dir, 25, [{"plate": plate, "route_id": "R1", "nodeord": order}], t
                )
            model = runtimes.compute(25, log_dir, days=2, now=base + 400, min_samples=1)
            self.assertAlmostEqual(model.segments["R1"][1], 105, delta=1)  # median(100,110)
            self.assertEqual(model.segments["R1"][2], 100)
            offs = model.direction_offsets("R1", [1, 2, 3], [0.5, 0.5])
            self.assertEqual(offs, [0, 105, 205])

    def test_unobserved_segment_falls_back_to_city_speed(self):
        model = runtimes.Model({"R1": {1: 120}}, city_kmh=18)
        offs = model.direction_offsets("R1", [1, 2, 3], [0.1, 1.8])
        self.assertEqual(offs[1], 120)  # measured
        self.assertEqual(offs[2] - offs[1], round(1.8 / 18 * 3600))  # 1.8 km at 18 km/h

    def test_cache_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "25.json")
            runtimes.save(path, runtimes.Model({"R1": {1: 90}}, 19.5))
            back = runtimes.load(path)
            self.assertEqual((back.segments["R1"][1], back.city_kmh), (90, 19.5))


class StaticBuild(unittest.TestCase):
    def test_authority_timetable_becomes_real_trips(self):
        files, index, report = assemble({25: scheduled_city()})
        self.assertNotIn("frequencies.txt", files)
        self.assertNotIn("shapes.txt", files)
        trips = table(files, "trips.txt")
        # one trip per departure, per direction, per service day present
        self.assertEqual(len([t for t in trips if t["trip_id"].startswith("R1_0_wd_")]), 6)
        self.assertEqual({t["direction_id"] for t in trips}, {"0", "1"})
        self.assertEqual(report["25"]["with_trips"], 1)
        # index carries measured offsets and the departure list for the realtime side
        d0 = index["routes"]["R1"]["dirs"][0]
        self.assertEqual(d0["offs"], [0, 60, 120, 180])
        self.assertEqual([dep for dep, _tid in d0["departures"]["wd"]][:2], [330 * 60, 528 * 60])
        self.assertEqual(index["routes"]["R1"]["first"], 330)

    def test_stop_times_use_measured_interior_and_a_timepoint(self):
        files, _, _ = assemble({25: scheduled_city(codes={"A0": "04210"})})
        st = [r for r in table(files, "stop_times.txt") if r["trip_id"] == "R1_0_wd_0"]
        self.assertEqual([r["stop_id"] for r in st], ["A0", "A1", "A2", "A3"])
        # departure 330 (05:30) + measured 60 s/segment
        self.assertEqual(
            [r["departure_time"] for r in st[:3]], ["05:30:00", "05:31:00", "05:32:00"]
        )
        self.assertEqual((st[0]["timepoint"], st[1]["timepoint"]), ("1", "0"))
        stops = {s["stop_id"]: s for s in table(files, "stops.txt")}
        self.assertEqual(stops["A0"]["stop_code"], "04210")  # city list keeps leading zeros
        self.assertEqual(stops["A1"]["stop_code"], "1002")
        route = table(files, "routes.txt")[0]
        self.assertEqual(
            (route["route_short_name"], route["route_long_name"], route["route_desc"]),
            ("101", "south - north", "간선버스"),
        )
        cal = {c["service_id"] for c in table(files, "calendar.txt")}
        self.assertEqual(cal, {"WEEKDAY", "SATURDAY", "SUNDAY"})
        info = table(files, "feed_info.txt")[0]
        self.assertEqual(info["feed_start_date"], "20261130")

    def test_no_timetable_means_topology_only(self):
        files, index, report = assemble({25: city_data([R1], {"R1": R1_STOPS})})
        self.assertEqual(table(files, "trips.txt"), [])
        self.assertEqual(report["25"]["no_timetable"], 1)
        dirs = index["routes"]["R1"]["dirs"]  # still indexed: direction known for RT
        self.assertEqual(
            [(d["dir"], d["stops"][0], "departures" in d) for d in dirs],
            [(0, "A0", False), (1, "B0", False)],
        )
        self.assertFalse(build_static.has_trips(index["routes"]["R1"]))
        # the stops are still published
        self.assertEqual(
            {s["stop_id"] for s in table(files, "stops.txt")},
            {f"A{i}" for i in range(4)} | {f"B{i}" for i in range(4)},
        )

    def test_timetable_without_measured_runtimes_waits(self):
        files, _, report = assemble({25: scheduled_city(runtimes=runtimes.Model({}, 18))})
        self.assertEqual(table(files, "trips.txt"), [])
        self.assertEqual(report["25"]["awaiting_runtimes"], 1)

    def test_after_midnight_departure(self):
        tt = {"101": {"wd": {"out": [330, 1470], "back": [333]}}}  # a 24:30 last trip
        files, index, _ = assemble({25: scheduled_city(timetable=tt)})
        st = [r for r in table(files, "stop_times.txt") if r["trip_id"] == "R1_0_wd_1"]
        self.assertEqual(st[0]["departure_time"], "24:30:00")
        self.assertEqual(index["routes"]["R1"]["last"], 1470)

    def test_bad_stop_rows_cannot_shift_sequences(self):
        rows = [
            stop(1, "S1", 36.30, 127.40),
            stop(2, "", 36.31, 127.40),
            {"nodeid": "S3", "nodenm": "n", "nodeord": 3},  # no coordinates
            stop(4, "S4", 36.33, 127.40),
            stop(5, "S5", 0.0, 0.0),  # outside Korea
            stop(6, "S6", 36.35, 127.40),
        ]
        route = dict(R1, routeid="R2", routeno=102)
        _, index, report = assemble({25: city_data([route], {"R2": rows})})
        entry = index["routes"]["R2"]["dirs"][0]
        self.assertEqual((entry["stops"], entry["ords"]), (["S1", "S4", "S6"], [1, 4, 6]))
        self.assertEqual(report["25"]["stop_rows_dropped"], 3)
        prepared = match.prepare(json.loads(json.dumps(index)))
        self.assertEqual(match.bind(prepared, "R2", 6, "S6")["stop_sequence"], 3)

    def test_service_hours_are_read_carefully(self):
        hours = lambda a, b: build_static.service_hours(  # noqa: E731
            {"startvehicletime": a, "endvehicletime": b}
        )
        self.assertEqual(hours("0530", 2230), (330, 1350))
        self.assertEqual(hours("0845", "0845"), (525, 525))  # one departure a day
        self.assertEqual(hours("0530", "0030"), (330, 1470))  # last bus after midnight
        self.assertEqual(hours("0530", "0500"), (None, None))  # not believable
        self.assertEqual(hours("", 2230), (None, None))
        self.assertEqual(hours("2560", 2230), (None, None))

    def test_crosswalk_and_direction_pairing(self):
        self.assertEqual(build_static.crosswalk("101", ["순환01", "101", "급행5"]), "101")
        self.assertEqual(
            build_static.crosswalk("5", ["급행5", "좌석5"]), "급행5"
        )  # only one '5'? no:
        self.assertEqual(build_static.crosswalk("급행5", ["급행5", "좌석5"]), "급행5")  # type word
        self.assertIsNone(build_static.crosswalk("999", ["101"]))
        paired = build_static.pair_directions(2, {"wd": {"A": [1], "B": [2]}})
        self.assertEqual(paired, [{"wd": [1]}, {"wd": [2]}])
        self.assertEqual(
            build_static.pair_directions(1, {"wd": {"A": [1], "B": [2]}}), [{"wd": [1]}]
        )

    def test_bracketed_variant_moves_to_the_long_name(self):
        names = build_static.route_names
        self.assertEqual(
            names(
                {"routeno": "101[덕곡방면(서촌로경유-상행)]", "startnodenm": "a", "endnodenm": "b"}
            ),
            ("101", "덕곡방면(서촌로경유-상행)"),
        )
        self.assertEqual(
            names({"routeno": 587, "startnodenm": "a", "endnodenm": "a"}), ("587", "a")
        )
        self.assertEqual(
            names({"routeno": "급행1", "startnodenm": "a", "endnodenm": "b"}), ("급행1", "a - b")
        )

    def test_route_collapse_is_refused(self):
        _, index, _ = assemble({25: scheduled_city()})
        previous = {"cities": {"25": {"routes": 100}}, "routes": {}}
        with self.assertRaises(build_static.BuildRejected):
            build_static.guard_against_collapse(index, previous, config.DEFAULTS)
        build_static.guard_against_collapse(index, None, config.DEFAULTS)

    def test_too_many_missing_stop_lists_is_refused(self):
        class Client(StubClient):
            def routes(self, city):
                return [{"routeid": f"R{i}"} for i in range(10)]

            def route_stops(self, city, rid):
                return [] if rid in ("R1", "R2", "R3") else R1_STOPS

            def stops(self, city):
                return []

        with mock.patch("build_static.time.sleep"), self.assertRaises(build_static.BuildRejected):
            build_static.fetch_city(
                Client({}), 25, dict(config.DEFAULTS, workers=2), lambda m: None
            )

    def test_feed_without_trips_publishes_topology(self):
        # No authority timetable and no history: publish routes/stops/index, no trips,
        # and say so — don't fail. (A cold GitHub Actions run looks like this.)
        class Client(StubClient):
            def city_codes(self):
                return [{"citycode": 25, "cityname": "대전광역시"}]

            def routes(self, city):
                return [R1]

            def route_stops(self, city, rid):
                return R1_STOPS

            def stops(self, city):
                return []

        import zipfile

        out = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(config, "FEED_DIR", tmp),
            mock.patch.object(tago, "resolve_key", lambda: "k"),
            mock.patch.object(tago, "Client", lambda *a, **k: Client({})),
            mock.patch("sys.stderr", io.StringIO()),
            mock.patch("sys.stdout", out),
        ):
            self.assertEqual(build_static.main(), 0)
            written = set(os.listdir(tmp))
            with zipfile.ZipFile(os.path.join(tmp, "gtfs.zip")) as z:
                trips = z.read("trips.txt").decode().strip()
                stops = z.read("stops.txt").decode()
        self.assertIn("gtfs.zip", written)
        self.assertIn("route_index.json", written)
        self.assertIn("no route got trips yet", out.getvalue())
        self.assertEqual(
            trips, "route_id,service_id,trip_id,trip_headsign,direction_id"
        )  # header only
        self.assertIn("A0", stops)

    def test_api_outage_writes_nothing(self):
        class Down:
            def __init__(self):
                self.calls = collections.Counter()

            def __getattr__(self, name):
                def fail(*a, **k):
                    raise tago.TagoError("down")

                return fail

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(config, "FEED_DIR", tmp),
            mock.patch.object(tago, "resolve_key", lambda: "k"),
            mock.patch.object(tago, "Client", lambda *a, **k: Down()),
            mock.patch("sys.stderr", io.StringIO()),
            mock.patch("sys.stdout", io.StringIO()),
        ):
            self.assertEqual(build_static.main(), 1)
            self.assertEqual(os.listdir(tmp), [])
            self.assertEqual(build_rt.main(), 1)
            self.assertEqual(os.listdir(tmp), [])


class Matching(unittest.TestCase):
    def setUp(self):
        self.index = r1_index()

    def test_order_number_gives_direction_and_sequence(self):
        b = match.bind(self.index, "R1", 6, "B1")
        self.assertEqual((b["direction_id"], b["stop_sequence"]), (1, 2))
        self.assertNotIn("trip_id", b)

    def test_repeated_stop_is_placed_by_order_number(self):
        loop = [
            stop(1, "A", 36.30, 127.40),
            stop(2, "B", 36.31, 127.40),
            stop(3, "C", 36.32, 127.40),
            stop(4, "A", 36.30, 127.40),
            stop(5, "D", 36.29, 127.40),
        ]
        _, index, _ = assemble({25: city_data([R1], {"R1": loop})})
        index = match.prepare(index)
        self.assertEqual(match.bind(index, "R1", 4, "A")["stop_sequence"], 4)
        self.assertEqual(match.bind(index, "R1", 1, "A")["stop_sequence"], 1)
        self.assertIsNone(match.bind(index, "R1", None, "A"))  # ambiguous without the order

    def test_stale_static_falls_back_to_a_unique_stop_or_refuses(self):
        b = match.bind(self.index, "R1", 2, "B2")  # order 2 is A1 in the static
        self.assertEqual((b["direction_id"], b["stop_sequence"]), (1, 3))
        self.assertIsNone(match.bind(self.index, "R1", 2, "ZZ"))
        self.assertIsNone(match.bind(self.index, "nope", 1, "A0"))
        self.assertIsNone(match.bind(None, "R1", 1, "A0"))

    def test_reached_stop_becomes_next_stop_once_passed(self):
        b = match.bind(self.index, "R1", 2, "A1")  # A1 at 36.31
        self.assertEqual(match.stop_status(self.index, b, 36.3100, 127.40), ("STOPPED_AT", 2, "A1"))
        self.assertEqual(
            match.stop_status(self.index, b, 36.3094, 127.40), ("INCOMING_AT", 2, "A1")
        )
        self.assertEqual(
            match.stop_status(self.index, b, 36.3150, 127.40), ("IN_TRANSIT_TO", 3, "A2")
        )
        last = match.bind(self.index, "R1", 4, "A3")
        self.assertEqual(
            match.stop_status(self.index, last, 36.35, 127.40), ("STOPPED_AT", 4, "A3")
        )

    def test_service_window(self):
        route = {"first": 330, "last": 1350, "run": 40}
        self.assertTrue(match.in_service(route, 9 * 60))
        self.assertTrue(match.in_service(route, 5 * 60))  # 30 min before first bus
        self.assertFalse(match.in_service(route, 3 * 60))
        self.assertTrue(match.in_service(route, 23 * 60 + 30))  # last bus still running
        self.assertFalse(match.in_service(route, 1 * 60))
        self.assertTrue(
            match.in_service({"first": 330, "last": 1500, "run": 40}, 60)
        )  # past midnight
        self.assertTrue(match.in_service({"first": None, "last": None}, 180))


class Sweeps(unittest.TestCase):
    def setUp(self):
        self.index = r1_index()
        self.clock = [T0]
        patcher = mock.patch("tago.time.time", lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)

    def sweep(self, client, state, cfg=CFG):
        return rt.sweep(client, cfg, self.index, state, now=self.clock[0])

    def test_bound_vehicle_carries_scheduled_trip_and_true_timestamp(self):
        client = StubClient({"R1": [bus("12가3456", 2, "A1", 36.3150, 127.40)]})
        state = rt.new_state()
        snap = self.sweep(client, state)
        _, (v,) = vehicles_in(rt.encode(snap)["vehiclePositions.pb"])
        self.assertEqual((v["route_id"], v["direction_id"]), ("R1", 0))
        self.assertTrue(v["trip_id"].startswith("R1_0_wd_"))
        self.assertEqual(
            (v["status"], v["stop_sequence"], v["stop_id"]), (gtfsrt.IN_TRANSIT_TO, 3, "A2")
        )
        self.assertEqual(v["timestamp"], T0)
        # left stop 1 about 08:59; nearest authority departure is 09:00
        self.assertEqual((v["start_date"], v["start_time"]), ("20261201", "09:00:00"))
        self.assertEqual(v["relationship"], gtfsrt.SCHEDULED)
        self.assertEqual(snap["cities"][25]["status"]["trip_bound"], 1)

    def test_start_time_is_kept_for_the_run_and_reset_on_a_new_one(self):
        client = StubClient({"R1": [bus("p", 1, "A0", 36.300, 127.40)]})
        state = rt.new_state()
        first = vehicles_in(rt.encode(self.sweep(client, state))["vehiclePositions.pb"])[1][0]
        self.assertEqual(first["start_time"], "09:00:00")
        self.clock[0] += 600
        client.buses["R1"] = [bus("p", 3, "A2", 36.320, 127.40)]
        later = vehicles_in(rt.encode(self.sweep(client, state))["vehiclePositions.pb"])[1][0]
        self.assertEqual(later["start_time"], first["start_time"])
        self.assertEqual(later["timestamp"], T0 + 600)
        self.clock[0] += 600
        client.buses["R1"] = [bus("p", 1, "A0", 36.3001, 127.40)]
        again = vehicles_in(rt.encode(self.sweep(client, state))["vehiclePositions.pb"])[1][0]
        self.assertNotEqual(again["start_time"], first["start_time"])

    def test_buses_on_one_pattern_get_distinct_departures(self):
        client = StubClient(
            {
                "R1": [
                    bus("p", 2, "A1", 36.3150, 127.40),
                    bus("q", 2, "A1", 36.3151, 127.40),
                    bus("r", 2, "A1", 36.3152, 127.40),
                ]
            }
        )
        state = rt.new_state()
        _, vs = vehicles_in(rt.encode(self.sweep(client, state))["vehiclePositions.pb"])
        # the three departures nearest 08:59 are 08:48, 09:00, 09:12
        self.assertEqual(sorted(v["start_time"] for v in vs), ["08:48:00", "09:00:00", "09:12:00"])
        self.assertEqual(len({v["trip_id"] for v in vs}), 3)
        self.clock[0] += 120
        _, again = vehicles_in(rt.encode(self.sweep(client, state))["vehiclePositions.pb"])
        self.assertEqual(
            {v["entity_id"]: v["start_time"] for v in vs},
            {v["entity_id"]: v["start_time"] for v in again},
        )

    def test_unplaced_vehicle_is_route_only(self):
        client = StubClient({"R1": [bus("p", 99, "ZZ", 36.31, 127.40)]})
        _, (v,) = vehicles_in(rt.encode(self.sweep(client, rt.new_state()))["vehiclePositions.pb"])
        self.assertEqual(v["route_id"], "R1")
        for key in ("trip_id", "stop_id", "stop_sequence", "status", "start_time"):
            self.assertIsNone(v[key], key)

    def test_unplaced_vehicle_on_a_one_way_route_still_gets_its_direction(self):
        one_way = [stop(i + 1, f"S{i}", 36.30 + 0.01 * i, 127.40) for i in range(4)]
        _, index, _ = assemble({25: city_data([R1], {"R1": one_way})})
        self.index = match.prepare(index)
        client = StubClient({"R1": [bus("p", 99, "ZZ", 36.31, 127.40)]})
        snap = self.sweep(client, rt.new_state(), dict(CFG, poll_routes_without_trips=True))
        _, (v,) = vehicles_in(rt.encode(snap)["vehiclePositions.pb"])
        self.assertEqual((v["route_id"], v["direction_id"], v["trip_id"]), ("R1", 0, None))

    def test_run_after_midnight_belongs_to_the_previous_service_day(self):
        tt = {"101": {"wd": {"out": [1470], "back": [1475]}}}  # only a 24:30 trip
        _, index, _ = assemble({25: scheduled_city(timetable=tt)})
        self.index = match.prepare(index)
        self.clock[0] = T0 + 15 * 3600 + 20 * 60  # 00:20 KST on Wednesday
        client = StubClient({"R1": [bus("p", 1, "A0", 36.300, 127.40)]})
        _, (v,) = vehicles_in(rt.encode(self.sweep(client, rt.new_state()))["vehiclePositions.pb"])
        self.assertEqual((v["start_date"], v["start_time"]), ("20261201", "24:30:00"))

    def test_route_without_trips_still_reports_direction(self):
        _, index, _ = assemble({25: city_data([R1], {"R1": R1_STOPS})})
        self.index = match.prepare(index)
        client = StubClient({"R1": [bus("p", 6, "B1", 36.32, 127.401)]})
        snap = self.sweep(client, rt.new_state(), dict(CFG, poll_routes_without_trips=True))
        _, (v,) = vehicles_in(rt.encode(snap)["vehiclePositions.pb"])
        self.assertEqual((v["route_id"], v["direction_id"]), ("R1", 1))
        for key in ("trip_id", "start_time", "stop_id", "stop_sequence", "status"):
            self.assertIsNone(v[key], key)
        self.assertEqual(snap["cities"][25]["status"]["trip_bound"], 0)

    def test_morning_bus_is_not_mistaken_for_last_night(self):
        tt = {"101": {"wd": {"out": [420, 1470], "back": [425]}}}  # 07:00 and a 24:30 trip
        _, index, _ = assemble({25: scheduled_city(timetable=tt)})
        self.index = match.prepare(index)
        self.clock[0] = T0 - 2 * 3600  # 07:00 KST
        client = StubClient({"R1": [bus("p", 1, "A0", 36.300, 127.40)]})
        _, (v,) = vehicles_in(rt.encode(self.sweep(client, rt.new_state()))["vehiclePositions.pb"])
        self.assertEqual((v["start_date"], v["start_time"]), ("20261201", "07:00:00"))

    def test_weekend_trip_is_chosen_by_korean_weekday(self):
        self.clock[0] = T0 + 4 * 86400  # Saturday 09:00 KST
        client = StubClient({"R1": [bus("p", 2, "A1", 36.315, 127.40)]})
        _, (v,) = vehicles_in(rt.encode(self.sweep(client, rt.new_state()))["vehiclePositions.pb"])
        self.assertTrue(v["trip_id"].startswith("R1_0_sa_"))

    def test_positions_are_logged_when_configured(self):
        with tempfile.TemporaryDirectory() as log_dir:
            client = StubClient({"R1": [bus("p", 2, "A1", 36.315, 127.40)]})
            cfg = dict(CFG, positions_log_dir=log_dir)
            rt.sweep(client, cfg, self.index, rt.new_state(), now=self.clock[0])
            recorded = list(history.load(log_dir, 25, days=1, now=self.clock[0]))
            self.assertEqual(recorded[0][1], [["p", "R1", 2]])

    def test_parked_bus_is_left_out_until_it_moves(self):
        client = StubClient({"R1": [bus("p", 1, "A0", 36.300, 127.40)]})
        state = rt.new_state()
        self.assertEqual(self.sweep(client, state)["cities"][25]["status"]["vehicles"], 1)
        self.clock[0] += 14 * 60
        self.assertEqual(self.sweep(client, state)["cities"][25]["status"]["vehicles"], 1)
        self.clock[0] += 2 * 60
        snap = self.sweep(client, state)
        self.assertEqual(
            (
                snap["cities"][25]["status"]["vehicles"],
                snap["cities"][25]["status"]["parked_left_out"],
            ),
            (0, 1),
        )
        client.buses["R1"] = [bus("p", 1, "A0", 36.3004, 127.40)]
        self.assertEqual(self.sweep(client, state)["cities"][25]["status"]["vehicles"], 1)

    def test_unusable_positions_are_dropped(self):
        client = StubClient(
            {
                "R1": [
                    bus("a", 1, "A0", 30.0, 125.0),
                    bus("b", 1, "A0", 0, 0),
                    bus("c", 1, "A0", "36.30", "127.40"),
                    bus("c", 2, "A1", 36.31, 127.40),
                ]
            }
        )
        snap = self.sweep(client, rt.new_state())
        s = snap["cities"][25]["status"]
        self.assertEqual(
            (s["vehicles"], s["dropped"]),
            (1, {"no_position": 1, "outside_korea": 1, "duplicate": 1}),
        )

    def test_rejected_sweep_counts_its_calls_but_changes_nothing_else(self):
        index = match.prepare(
            {
                "version": match.INDEX_VERSION,
                "stops": {},
                "cities": {},
                "routes": {
                    f"R{i}": {"city": 25, "first": None, "last": None, "dirs": []}
                    for i in range(10)
                },
            }
        )
        client = StubClient({}, fail={"R1", "R2", "R3"})
        state = rt.new_state()
        with self.assertRaises(rt.SweepRejected):
            rt.sweep(client, POLL_ALL, index, state, now=T0)
        self.assertEqual((state["calls"], state["last_sweep"], state["vehicles"]), (10, 0, {}))

    def test_city_wide_silence_is_not_published_as_an_empty_feed(self):
        def index_with(first, last):
            routes = {
                f"R{i}": {"city": 25, "first": first, "last": last, "dirs": []} for i in range(25)
            }
            return match.prepare(
                {"version": match.INDEX_VERSION, "stops": {}, "cities": {}, "routes": routes}
            )

        running = index_with(330, 1350)  # 05:30-22:30, and it is 09:00
        with self.assertRaises(rt.SweepRejected):
            rt.sweep(StubClient({}), POLL_ALL, running, rt.new_state(), now=T0)
        one_bus = StubClient({"R3": [bus("p", 1, "x", 36.3, 127.4)]})
        snap = rt.sweep(one_bus, POLL_ALL, running, rt.new_state(), now=T0)
        self.assertEqual(snap["cities"][25]["status"]["vehicles"], 1)
        for quiet in (index_with(None, None), index_with(560, 1350)):
            snap = rt.sweep(StubClient({}), POLL_ALL, quiet, rt.new_state(), now=T0)
            self.assertEqual(snap["cities"][25]["status"]["vehicles"], 0)

    def test_routes_outside_service_hours_are_not_polled(self):
        plan = rt.plan(StubClient({}), CFG, self.index, T0 - 7 * 3600)  # 02:00 KST
        self.assertEqual((plan[25]["ids"], plan[25]["out_of_service"]), ([], 1))
        plan = rt.plan(StubClient({}), CFG, self.index, T0)
        self.assertEqual((plan[25]["ids"], plan[25]["out_of_service"]), (["R1"], 0))

    def test_without_an_index_the_route_list_is_asked(self):
        plan = rt.plan(StubClient({"R9": []}), CFG, None, T0)
        self.assertEqual((plan[25]["ids"], plan[25]["total"]), (["R9"], 1))

    def test_routes_the_static_feed_does_not_schedule_are_not_polled(self):
        _, index, _ = assemble({25: city_data([R1], {"R1": R1_STOPS})})
        index = match.prepare(index)
        plan = rt.plan(StubClient({}), CFG, index, T0)
        self.assertEqual((plan[25]["ids"], plan[25]["without_trips"]), ([], 1))
        self.assertEqual(rt.calls_needed(plan), 0)
        opted_in = dict(CFG, poll_routes_without_trips=True)
        self.assertEqual(rt.plan(StubClient({}), opted_in, index, T0)[25]["ids"], ["R1"])


class Budget(unittest.TestCase):
    def test_pacing_spreads_the_allowance_over_the_day(self):
        cfg = dict(config.DEFAULTS, daily_call_budget=1500)
        state = rt.new_state()
        ok, _, interval = rt.due(cfg, state, T0, 100)  # 15 h left, 15 sweeps affordable
        self.assertTrue(ok)
        self.assertAlmostEqual(interval, 3600, delta=1)
        state["last_sweep"] = T0
        self.assertFalse(rt.due(cfg, state, T0 + 600, 100)[0])
        self.assertTrue(rt.due(cfg, state, T0 + 3600, 100)[0])

    def test_spent_budget_stops_sweeps_until_the_next_korean_day(self):
        cfg = dict(config.DEFAULTS, daily_call_budget=1000)
        state = dict(rt.new_state(), day="20261201", calls=950)
        ok, reason, _ = rt.due(cfg, state, T0, 100)
        self.assertFalse(ok)
        self.assertIn("budget", reason)
        self.assertTrue(rt.due(cfg, state, T0 + 86400, 100)[0])
        self.assertEqual(state["calls"], 0)


class Config(unittest.TestCase):
    def test_parse_and_overrides(self):
        text = (
            "cities:\n  - 25   # Daejeon\n  - 21\n"
            "daily_call_budget: 50000\ntrip_schedule_relationship: unscheduled\n"
        )
        self.assertEqual(
            config.parse(text),
            {
                "cities": [25, 21],
                "daily_call_budget": 50000,
                "trip_schedule_relationship": "unscheduled",
            },
        )
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as f:
            f.write(text)
        try:
            cfg = config.load(f.name, env={"BUILD_CITIES": "12", "TAGO_WORKERS": "3"})
        finally:
            os.unlink(f.name)
        self.assertEqual(
            (cfg["cities"], cfg["workers"], cfg["daily_call_budget"]), ([12], 3, 50000)
        )

    def test_shipped_config_fits_a_default_key(self):
        cfg = config.load(env={})
        self.assertLessEqual(cfg["daily_call_budget"], 10000)
        self.assertEqual(len(cfg["cities"]), 1)


if __name__ == "__main__":
    unittest.main()
