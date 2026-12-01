"""
history.py — append-only log of bus positions, per city per day.

Each realtime sweep records where every bus was (its route and the order number of
the stop it had reached). `runtimes.py` reads these back to measure how long buses
actually take between stops — the running times the static feed needs. Nothing here
is published; it is local working data.

One JSON line per sweep per city:
    {"t": <epoch>, "n": <sweeps-worth>, "rows": [[plate, route_id, nodeord], ...]}
Files are <log_dir>/<city>/<YYYYMMDD>.jsonl on the Korean calendar.
"""

import datetime
import json
import os

KST = datetime.timezone(datetime.timedelta(hours=9))


def _day(ts):
    return datetime.datetime.fromtimestamp(ts, KST).strftime("%Y%m%d")


def append(log_dir, city, vehicles, ts):
    """Record one sweep's positions. `vehicles` is rt.sweep's per-city vehicle list."""
    rows = [
        [v["plate"], v["route_id"], v["nodeord"]]
        for v in vehicles
        if v.get("plate") and v.get("nodeord") is not None
    ]
    if not rows:
        return
    path = os.path.join(log_dir, str(city), f"{_day(ts)}.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": int(ts), "rows": rows}, ensure_ascii=False) + "\n")


def load(log_dir, city, days=14, now=None):
    """Yield (epoch, rows) for the most recent `days` calendar days, oldest first."""
    now = datetime.datetime.now(KST) if now is None else datetime.datetime.fromtimestamp(now, KST)
    wanted = {(now - datetime.timedelta(days=d)).strftime("%Y%m%d") for d in range(days)}
    city_dir = os.path.join(log_dir, str(city))
    if not os.path.isdir(city_dir):
        return
    for name in sorted(os.listdir(city_dir)):
        if not name.endswith(".jsonl") or name[:-6] not in wanted:
            continue
        with open(os.path.join(city_dir, name), encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                yield rec["t"], rec["rows"]
