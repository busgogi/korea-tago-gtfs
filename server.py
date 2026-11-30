#!/usr/bin/env python3
"""
server.py — always-on GTFS-realtime server.

Sweeps TAGO in a loop and serves the latest accepted snapshot:

  TAGO_KEY=xxxx python3 server.py --port 8103

  /vehiclePositions.pb   combined GTFS-realtime feed
  /city/<code>.pb        one city
  /status                JSON: counts, call usage, age of the snapshot
  /gtfs.zip              the static feed, if feed/gtfs.zip exists

How fresh the feed is depends on your call allowance, not on this program: every
sweep costs one call per route in service, and sweeps are spaced so the daily
budget (`daily_call_budget` in config.yml) lasts all day. Positions refreshed
every minute for a 120-route city need about 170,000 calls a day; the default
10,000 buys one sweep roughly every 15-20 minutes. --interval sets the shortest
gap between sweeps.

A sweep that fails is not served: the previous snapshot stays up with its
original timestamps, so consumers can see its age and discard it.

Cities come from config.yml (or --cities). The static index (feed/route_index.json)
is re-read whenever build_static.py replaces it.
Data © 국토교통부 / TAGO via data.go.kr (NOTICE.md).
"""

import argparse
import email.utils
import gzip
import hashlib
import json
import logging
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
import config
import match
import rt
import tago

log = logging.getLogger("tago-server")


class Feed:
    """The latest accepted snapshot, already encoded."""

    def __init__(self):
        self.lock = threading.Lock()
        self.files = {}
        self.status = {"note": "no sweep completed yet"}
        self.last_error = ""

    def publish(self, files, status):
        """Store a snapshot. Bodies are hashed and gzipped once, not per request."""
        modified = email.utils.formatdate(status["generated_at"], usegmt=True)
        prepared = {
            path: {
                "raw": data,
                "gzip": gzip.compress(data, 6, mtime=0),
                "etag": f'"{hashlib.sha256(data).hexdigest()[:32]}"',
                "modified": modified,
            }
            for path, data in files.items()
        }
        with self.lock:
            self.files, self.status, self.last_error = prepared, status, ""

    def get(self, path):
        with self.lock:
            return self.files.get(path)


class Sweeper(threading.Thread):
    def __init__(self, client, cfg, feed, min_interval):
        super().__init__(daemon=True)
        self.client, self.cfg, self.feed, self.min_interval = client, cfg, feed, min_interval
        self.index_path = os.path.join(config.FEED_DIR, "route_index.json")
        self.state_path = os.path.join(config.FEED_DIR, "state.json")
        self.index, self.index_mtime = None, None
        self.state = rt.load_state(self.state_path)

    def reload_index(self):
        try:
            mtime = os.path.getmtime(self.index_path)
        except OSError:
            mtime = None
        if mtime != self.index_mtime:
            self.index, self.index_mtime = match.load_index(self.index_path), mtime
            if self.index is None:
                log.warning(
                    "no usable %s — serving route-only vehicles; run build_static.py",
                    self.index_path,
                )
            else:
                log.info("static index loaded: %d routes", len(self.index.get("routes", {})))

    def once(self):
        """Run one sweep if due. Returns seconds to wait before trying again."""
        self.reload_index()
        now = time.time()
        routes = rt.plan(self.client, self.cfg, self.index, now)
        needed = rt.calls_needed(routes)
        ok, reason, interval = rt.due(self.cfg, self.state, now, needed)
        if not ok:
            log.info("no sweep: %s", reason)
            return max(self.min_interval, min(300.0, interval / 4 or 300.0))
        snapshot = rt.sweep(self.client, self.cfg, self.index, self.state, routes=routes)
        names = {int(c): v.get("name") for c, v in (self.index or {}).get("cities", {}).items()}
        doc = rt.status(snapshot, self.cfg, self.state, names, self.index)
        self.feed.publish(rt.encode(snapshot), doc)
        rt.save_state(self.state_path, self.state)
        log.info(
            "sweep: %d vehicles (%d on a trip) in %ds, %d calls today",
            doc["total_vehicles"],
            doc["trip_bound"],
            doc["sweep_seconds"],
            doc["calls_today"],
        )
        return max(self.min_interval, interval)

    def run(self):
        while True:
            try:
                wait = self.once()
            except tago.TagoQuotaError as e:
                self.state["calls"] = int(self.cfg["daily_call_budget"])
                self.feed.last_error = str(e)
                log.error("allowance exhausted; keeping the last snapshot: %s", e)
                wait = 600
            except (tago.TagoError, rt.SweepRejected) as e:
                self.feed.last_error = str(e)
                log.error("sweep rejected; keeping the last snapshot: %s", e)
                wait = max(self.min_interval, 60)
            except Exception:  # keep the loop alive on anything unexpected
                log.exception("unexpected error in sweep loop")
                wait = 60
            time.sleep(wait)


class Handler(BaseHTTPRequestHandler):
    feed = None

    def do_GET(self):
        self._serve(body=True)

    def do_HEAD(self):
        self._serve(body=False)

    def _serve(self, body):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/":
            return self._send(200, "text/plain; charset=utf-8", self._index().encode(), body)
        if path == "/status":
            with self.feed.lock:
                doc = dict(self.feed.status, last_error=self.feed.last_error)
            if "generated_at" in doc:
                doc["age_seconds"] = int(time.time() - doc["generated_at"])
            return self._send(
                200,
                "application/json",
                json.dumps(doc, ensure_ascii=False, indent=2).encode(),
                body,
            )
        if path == "/gtfs.zip":
            try:
                with open(os.path.join(config.FEED_DIR, "gtfs.zip"), "rb") as f:
                    return self._send(200, "application/zip", f.read(), body)
            except OSError:
                return self._send(404, "text/plain; charset=utf-8", b"no static feed built", body)
        key = {"/vehiclePositions": "vehiclePositions.pb"}.get(path, path.lstrip("/"))
        item = self.feed.get(key)
        if item is None:
            return self._send(404, "text/plain; charset=utf-8", b"Not found", body)
        validators = {"ETag": item["etag"], "Last-Modified": item["modified"]}
        if self.headers.get("If-None-Match") == item["etag"] or (
            not self.headers.get("If-None-Match")
            and self.headers.get("If-Modified-Since") == item["modified"]
        ):
            return self._send(304, "application/x-protobuf", b"", False, validators)
        if "gzip" in self.headers.get("Accept-Encoding", ""):
            validators["Content-Encoding"] = "gzip"
            return self._send(200, "application/x-protobuf", item["gzip"], body, validators)
        self._send(200, "application/x-protobuf", item["raw"], body, validators)

    def _index(self):
        with self.feed.lock:
            paths = sorted(self.feed.files)
        return (
            "TAGO GTFS-realtime — South Korea\n\n"
            + "".join(f"  /{p}\n" for p in paths)
            + "  /status\n  /gtfs.zip\n\nData © 국토교통부 / TAGO via data.go.kr\n"
        )

    def _send(self, code, ctype, data, body, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if code != 304:
            self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Vary", "Accept-Encoding")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(data)

    def log_message(self, *args):
        pass


def main():
    ap = argparse.ArgumentParser(description="TAGO GTFS-realtime always-on server")
    ap.add_argument("--port", type=int, default=8103)
    ap.add_argument(
        "--interval",
        type=int,
        default=30,
        help="shortest gap between sweeps, seconds (the call budget may lengthen it)",
    )
    ap.add_argument("--cities", default="", help="comma-separated codes (default: config.yml)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    key = tago.resolve_key()
    if not key:
        log.error("No TAGO_KEY set. Export your data.go.kr key: TAGO_KEY=xxxx")
        return 1
    cfg = config.load()
    if args.cities:
        cfg["cities"] = [int(c) for c in args.cities.split(",") if c.strip()]

    feed = Feed()
    Handler.feed = feed
    client = tago.Client(key, cfg["max_requests_per_second"])
    Sweeper(client, cfg, feed, args.interval).start()
    log.info(
        "Serving on :%d — cities %s, budget %d calls/day",
        args.port,
        cfg["cities"],
        cfg["daily_call_budget"],
    )
    ThreadingHTTPServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    sys.exit(main() or 0)
