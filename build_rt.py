#!/usr/bin/env python3
"""
build_rt.py — one-shot GTFS-realtime builder (CI / cron friendly).

Sweeps the configured cities once and writes under ./feed/:
  vehiclePositions.pb   combined feed, all cities
  city/<code>.pb        per-city feed
  status.json           counts, call usage, sweep duration
  state.json            call counter and per-vehicle memory for the next run

Exit codes
  0  feed written — or deliberately nothing written: no key, or the daily call
     budget says it is not time for another sweep.
  1  the sweep was rejected (key refused, allowance exhausted, too many failed
     calls). Nothing is written, so a previously published feed is left as it is,
     with its true, ageing timestamps.

A scheduled GitHub Actions run is a snapshot, not live data: see README. For live
positions run server.py on an always-on host.
Data © 국토교통부 / TAGO via data.go.kr (see NOTICE.md).
"""

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
import config
import match
import rt
import tago


def main():
    key = tago.resolve_key()
    if not key:
        print(
            "No TAGO_KEY configured — nothing to publish. "
            "Add your data.go.kr key as the TAGO_KEY secret. (exit 0)"
        )
        return 0

    cfg = config.load()
    feed = config.FEED_DIR
    index = match.load_index(os.path.join(feed, "route_index.json"))
    if index is None:
        print(
            "No usable feed/route_index.json (run build_static.py first): "
            "vehicles will carry route_id only."
        )
    state_path = os.path.join(feed, "state.json")
    state = rt.load_state(state_path)
    client = tago.Client(key, cfg["max_requests_per_second"])
    now = time.time()

    try:
        routes = rt.plan(client, cfg, index, now)
        needed = rt.calls_needed(routes)
        ok, reason, _ = rt.due(cfg, state, now, needed)
        if not ok:
            print(f"No sweep this run — {reason}. (exit 0)")
            return 0
        snapshot = rt.sweep(client, cfg, index, state, routes=routes)
    except tago.TagoQuotaError as e:
        # Remember that today's allowance is gone so later runs do not retry.
        state["calls"] = int(cfg["daily_call_budget"])
        rt.save_state(state_path, state)
        print(f"SWEEP REJECTED — allowance exhausted, nothing published: {e}", file=sys.stderr)
        return 1
    except (tago.TagoError, rt.SweepRejected) as e:
        print(f"SWEEP REJECTED — nothing published: {e}", file=sys.stderr)
        return 1

    names = {int(c): v.get("name") for c, v in (index or {}).get("cities", {}).items()}
    doc = rt.status(snapshot, cfg, state, names, index)
    rt.write_feeds(feed, snapshot, doc)
    rt.save_state(state_path, state)

    for code, c in doc["cities"].items():
        print(
            f"[{code:>5}] {c['name']}: {c['vehicles']} vehicles ({c['trip_bound']} on a trip, "
            f"{c['parked_left_out']} parked left out) / {c['routes_polled']} of {c['routes']} "
            f"routes polled ({c['routes_without_trips']} have no trips in the static feed, "
            f"{c['routes_out_of_service']} out of service hours), {c['routes_failed']} failed"
        )
    print(
        f"Total {doc['total_vehicles']} vehicles in {doc['sweep_seconds']}s; "
        f"{doc['calls_today']} of {doc['daily_call_budget']} calls used today "
        f"-> feed/vehiclePositions.pb"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
