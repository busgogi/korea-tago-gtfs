#!/usr/bin/env python3
"""
build_rt.py — one-shot GTFS-RT builder (CI / cron friendly).

Sweeps the configured cities ONCE, writes GTFS-RT protobuf files under ./feed/,
then exits. Designed for a GitHub Actions cron that commits ./feed to a pages
branch. For true live (<=30s) RT, run server.py on an always-on host instead.

NO KEY -> clean no-op (exit 0): a fork without TAGO_KEY set publishes nothing.

Outputs:
  feed/vehiclePositions.pb   combined feed, all cities
  feed/city/<code>.pb        per-city feed
  feed/status.json           build metadata (counts, timestamp, cities)

Config: cities come from config.yml ("cities:" list of codes) if present,
else env BUILD_CITIES ("21,22,25"), else the 8 metro defaults.
Data © 국토교통부 / TAGO via data.go.kr (see NOTICE.md).
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
import tago  # noqa: E402
import match  # noqa: E402

FEED_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "feed")


def load_cities():
    cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yml")
    if os.path.exists(cfg):
        # tiny YAML read: lines like "  - 21" under "cities:" (no PyYAML dependency)
        codes, in_cities = [], False
        for line in open(cfg, encoding="utf-8"):
            s = line.rstrip()
            if s.strip().startswith("#") or not s.strip():
                continue
            if s.startswith("cities:"):
                in_cities = True
                continue
            if in_cities:
                t = s.strip()
                if t.startswith("- "):
                    try:
                        codes.append(int(t[2:].split("#")[0].strip()))
                    except ValueError:
                        pass
                elif not s.startswith((" ", "\t")):
                    in_cities = False
        if codes:
            return codes
    env = os.environ.get("BUILD_CITIES", "").strip()
    if env:
        return [int(c) for c in env.split(",") if c.strip()]
    return tago.METRO_CITIES


def main():
    key = tago.resolve_key()
    if not key:
        print("No TAGO_KEY configured — nothing to publish. "
              "Add your data.go.kr key as the TAGO_KEY secret. (exit 0)")
        return 0

    cities = load_cities()
    names = dict(tago.METRO_NAMES)
    # fill unknown names from the city-code API (one cheap call)
    if any(c not in names for c in cities):
        for c in tago.get_city_codes(key):
            try:
                names[int(c["citycode"])] = c["cityname"]
            except (KeyError, ValueError, TypeError):
                pass

    # Route index from the static build lets us attach trip_id/direction/stop_seq
    # with no extra API calls. Absent (static not built yet) -> route-only feed.
    index = match.load_index(os.path.join(FEED_DIR, "route_index.json"))

    os.makedirs(os.path.join(FEED_DIR, "city"), exist_ok=True)
    now = time.time()
    combined, status = [], {}
    bound_total = 0

    for code in cities:
        name = names.get(code, f"City_{code}")
        vehicles, n_routes = tago.sweep_city(code, key)
        ents, bound = [], 0
        for v in vehicles:
            eid = v["plate"] or f"{v['route_id']}_{v['stop_id']}"
            b = match.bind(v["route_id"], v["stop_id"], index)
            if b:
                bound += 1
            ents.append(tago.build_vehicle_pb(
                entity_id=f"{code}_{eid}", lat=v["lat"], lng=v["lon"],
                route_id=v["route_id"], plate=v["plate"],
                timestamp=int(now), stop_id=v["stop_id"],
                trip_id=(b["trip_id"] if b else ""),
                direction_id=(b["direction_id"] if b else None),
                stop_sequence=(b["stop_sequence"] if b else None)))
        combined.extend(ents)
        bound_total += bound
        with open(os.path.join(FEED_DIR, "city", f"{code}.pb"), "wb") as f:
            f.write(tago.build_feed(ents, now) if ents else tago.build_feed([], now))
        status[str(code)] = {"name": name, "vehicles": len(vehicles),
                             "routes": n_routes, "trip_bound": bound}
        print(f"[{code:>4}] {name:12s} {len(vehicles):>5d} vehicles / "
              f"{n_routes:>4d} routes / {bound:>5d} trip-bound")

    with open(os.path.join(FEED_DIR, "vehiclePositions.pb"), "wb") as f:
        f.write(tago.build_feed(combined, now))
    with open(os.path.join(FEED_DIR, "status.json"), "w", encoding="utf-8") as f:
        json.dump({
            "generated_at": int(now),
            "generated_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "total_vehicles": len(combined),
            "trip_bound": bound_total,
            "cities": status,
            "attribution": "국토교통부 (MOLIT) / TAGO via data.go.kr",
        }, f, ensure_ascii=False, indent=2)

    print(f"\nTotal: {len(combined)} vehicles ({bound_total} trip-bound) across "
          f"{len(cities)} cities -> feed/vehiclePositions.pb")
    return 0


if __name__ == "__main__":
    sys.exit(main())
