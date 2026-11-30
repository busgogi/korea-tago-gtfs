"""
config.py — settings from config.yml, with environment overrides.

config.yml is read with a deliberately tiny parser (top-level `key: value` scalars
and one `cities:` list of integer codes) so the project stays standard-library only.
"""

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config.yml")
FEED_DIR = os.path.join(ROOT, "feed")

DEFAULTS = {
    # TAGO city codes to build. One small city fits a default data.go.kr key.
    "cities": [25],
    # Calls per day you may spend on the bus-location dataset (dev key: 10,000).
    "daily_call_budget": 10000,
    # Ceiling on request starts per second, shared by all worker threads.
    "max_requests_per_second": 8,
    "workers": 8,
    # A bus whose reported position has not changed for this long is treated as
    # parked and left out of the feed until it moves again.
    "parked_after_minutes": 15,
    # Routes are not polled outside [first bus - before, last bus + run time + after].
    "service_margin_before_minutes": 30,
    "service_margin_after_minutes": 45,
    # Poll routes the static feed has no trips for (their buses then carry route and
    # direction only). Off by default: such buses match nothing in the static feed.
    "poll_routes_without_trips": False,
    # Share of a city's routes whose live call may fail before the sweep is rejected.
    "max_failed_route_share": 0.05,
    # Static build: share of routes allowed to end up without a usable stop list.
    "max_missing_stoplist_share": 0.02,
    # Static build: refuse to publish if the route count falls by more than this
    # share against the previous build.
    "max_route_drop_share": 0.2,
    # Routes for which TAGO gives no first/last bus time or no headway:
    #   "skip"    -> publish the route and its stops but no trips (nothing invented)
    #   "default" -> fill the gap from the three settings below
    "unknown_service": "skip",
    "default_first_bus": "0530",
    "default_last_bus": "2230",
    "default_headway_minutes": 15,
    # A headway shorter than this is treated as missing, not as a bus every minute.
    "min_headway_minutes": 2,
    # schedule_relationship sent for the frequency-based trips: "unscheduled" is
    # what the GTFS-realtime reference asks for; "omit" leaves the field out for
    # consumers that reject it.
    "frequency_trip_relationship": "unscheduled",
    # agency.txt / feed_info.txt identity. publisher_url defaults to the
    # repository the workflow runs in.
    "agency_url": "https://www.tago.go.kr",
    "publisher_name": "korea-tago-gtfs (unofficial conversion of TAGO open data)",
    "publisher_url": "",
}


def _scalar(text):
    text = text.strip().strip("\"'")
    low = text.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def parse(text):
    """Parse the supported subset of YAML; unknown keys are returned as-is."""
    out, list_key = {}, None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if line[0] in " \t":
            item = line.strip()
            if list_key and item.startswith("- "):
                out[list_key].append(_scalar(item[2:]))
            continue
        list_key = None
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if value == "":
            out[key] = []
            list_key = key
        else:
            out[key] = _scalar(value)
    return out


def load(path=CONFIG_PATH, env=None):
    """Defaults, overlaid by config.yml, overlaid by environment variables.

    Environment: BUILD_CITIES="21,22" replaces the city list; TAGO_<KEY> (upper
    case, e.g. TAGO_DAILY_CALL_BUDGET) replaces a scalar setting.
    """
    env = os.environ if env is None else env
    cfg = dict(DEFAULTS)
    try:
        with open(path, encoding="utf-8") as f:
            cfg.update({k: v for k, v in parse(f.read()).items() if v != []})
    except FileNotFoundError:
        pass
    cities = env.get("BUILD_CITIES", "").strip()
    if cities:
        cfg["cities"] = [c.strip() for c in cities.split(",") if c.strip()]
    for key in DEFAULTS:
        override = env.get("TAGO_" + key.upper(), "").strip()
        if override and key != "cities":
            cfg[key] = _scalar(override)
    cfg["cities"] = [int(c) for c in cfg["cities"]]
    return cfg
