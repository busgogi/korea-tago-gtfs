#!/usr/bin/env python3
"""
server.py — always-on GTFS-RT server (for true live RT, ~30s freshness).

Use this when GitHub Actions' ~5-min cron isn't fresh enough. Runs on any small
host (a VM, Fly.io, Render, a Raspberry Pi) with your key in the TAGO_KEY env var.

  TAGO_KEY=xxxx python3 server.py --cities 21,22,25 --interval 30 --port 8103

Endpoints:
  /vehiclePositions.pb   combined GTFS-RT feed (all tracked cities)
  /city/<code>.pb        per-city feed
  /status                JSON status

NO KEY -> exits with a message. Data © 국토교통부 / TAGO via data.go.kr (NOTICE.md).
"""

import argparse
import json
import logging
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
import tago  # noqa: E402
import match  # noqa: E402

log = logging.getLogger("tago-server")

FEED_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "feed")


def _entity(code, v, now):
    """Build one FeedEntity from a swept vehicle, reusing its attached binding."""
    eid = v["plate"] or f"{v['route_id']}_{v['stop_id']}"
    b = v.get("bind")
    return tago.build_vehicle_pb(
        entity_id=f"{code}_{eid}", lat=v["lat"], lng=v["lon"],
        route_id=v["route_id"], plate=v["plate"],
        timestamp=int(now), stop_id=v["stop_id"],
        trip_id=(b["trip_id"] if b else ""),
        direction_id=(b["direction_id"] if b else None),
        stop_sequence=(b["stop_sequence"] if b else None))


class CityPoller:
    def __init__(self, code, name, key, index):
        self.code, self.name, self.key, self.index = code, name, key, index
        self.lock = threading.Lock()
        self.vehicles, self.feed_pb = [], b""
        self.routes = 0
        self.polls = 0
        self.last_poll = 0
        self.bound = 0
        # Per-vehicle last (direction, stop_sequence) — continuity breaks the
        # both-directions tie that a single snapshot can't. Continuous polling
        # makes this reliable here in a way the 10-min cron build can't match.
        self.track = {}

    def poll(self):
        vehicles, n_routes = tago.sweep_city(self.code, self.key)
        now = time.time()
        ents, bound = [], 0
        for v in vehicles:
            prev = self.track.get(v["plate"]) if v["plate"] else None
            b = match.bind(v["route_id"], v["stop_id"], self.index, prev=prev)
            v["bind"] = b
            if b:
                bound += 1
                if v["plate"]:
                    self.track[v["plate"]] = (b["direction_id"], b["stop_sequence"])
            ents.append(_entity(self.code, v, now))
        with self.lock:
            self.vehicles = vehicles
            self.routes = n_routes
            self.bound = bound
            self.feed_pb = tago.build_feed(ents, now)
            self.polls += 1
            self.last_poll = now
        log.info("[%s/%d] %d vehicles / %d routes / %d trip-bound", self.name,
                 self.code, len(vehicles), n_routes, bound)


class Handler(BaseHTTPRequestHandler):
    pollers = {}

    def do_GET(self):
        path = self.path.rstrip("/") or "/"
        if path == "/":
            self._text(200, self._index())
        elif path in ("/vehiclePositions", "/vehiclePositions.pb"):
            self._pb(self._combined())
        elif path == "/status":
            self._json(self._status())
        elif path.startswith("/city/"):
            try:
                code = int(path.split("/")[2].replace(".pb", ""))
            except (IndexError, ValueError):
                return self._text(404, "Use /city/<code>")
            p = self.pollers.get(code)
            if not p:
                return self._text(404, f"City {code} not tracked")
            with p.lock:
                self._pb(p.feed_pb)
        else:
            self._text(404, "Not found")

    def _combined(self):
        now = time.time()
        ents = []
        for p in self.pollers.values():
            with p.lock:
                for v in p.vehicles:
                    ents.append(_entity(p.code, v, now))
        return tago.build_feed(ents, now)

    def _status(self):
        return {str(p.code): {"name": p.name, "vehicles": len(p.vehicles),
                              "routes": p.routes, "trip_bound": p.bound,
                              "polls": p.polls, "last_poll": int(p.last_poll)}
                for p in self.pollers.values()}

    def _index(self):
        rows = [f"  /city/{c:<6d} {p.name:14s} {len(p.vehicles):>5d} veh"
                for c, p in sorted(self.pollers.items())]
        return ("TAGO GTFS-RT — South Korea\n\n"
                "  /vehiclePositions.pb  combined feed\n"
                "  /city/<code>.pb       per-city feed\n"
                "  /status               JSON\n\nCities:\n" + "\n".join(rows) +
                "\n\nData © 국토교통부 / TAGO via data.go.kr\n")

    def _pb(self, data):
        self._send(200, "application/x-protobuf", data)

    def _text(self, code, text):
        self._send(code, "text/plain; charset=utf-8", text.encode("utf-8"))

    def _json(self, obj):
        self._send(200, "application/json",
                   json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))

    def _send(self, code, ctype, data):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def poll_loop(pollers, interval):
    while True:
        for p in pollers.values():
            try:
                p.poll()
            except Exception as e:  # keep the loop alive
                log.error("[%s] poll error: %s", p.code, e)
        time.sleep(interval)


def main():
    ap = argparse.ArgumentParser(description="TAGO GTFS-RT always-on server")
    ap.add_argument("--port", type=int, default=8103)
    ap.add_argument("--interval", type=int, default=30, help="poll seconds")
    ap.add_argument("--cities", default="", help="comma codes (default: 8 metros)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    key = tago.resolve_key()
    if not key:
        log.error("No TAGO_KEY set. Export your data.go.kr key: TAGO_KEY=xxxx")
        return 1

    codes = ([int(c) for c in args.cities.split(",") if c.strip()]
             if args.cities else tago.METRO_CITIES)
    names = dict(tago.METRO_NAMES)
    if any(c not in names for c in codes):
        for c in tago.get_city_codes(key):
            try:
                names[int(c["citycode"])] = c["cityname"]
            except (KeyError, ValueError, TypeError):
                pass

    index = match.load_index(os.path.join(FEED_DIR, "route_index.json"))
    if not index:
        log.warning("No feed/route_index.json — run build_static.py first for "
                    "trip binding; serving route-only until then.")
    pollers = {c: CityPoller(c, names.get(c, f"City_{c}"), key, index) for c in codes}
    Handler.pollers = pollers
    threading.Thread(target=poll_loop, args=(pollers, args.interval),
                     daemon=True).start()
    log.info("Serving GTFS-RT on :%d (%d cities, %ds poll)",
             args.port, len(pollers), args.interval)
    HTTPServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    sys.exit(main() or 0)
