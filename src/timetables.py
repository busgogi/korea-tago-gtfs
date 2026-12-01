"""
timetables.py — load a city's AUTHORITY departure timetable.

TAGO gives only first/last/headway. Some cities publish the real per-trip departure
times as open data (a file on data.go.kr, or a city BIS API). This module reads those
and returns, per route, the authority's departure clock times by day type and
direction. Where no authority publishes a timetable, there is none — nothing is
synthesised (see the project's "authority timetables only" rule).

Return shape (minutes after midnight; a value > 1440 is after midnight):
    {route_key: {"wd"|"sa"|"su": {direction_label: [dep_minute, ...]}}}

Raw source files are expected under <timetable_dir>/<city>/ (fetch them with
scripts/fetch_timetables.py). `route_key` is the route number as the authority writes
it; build_static crosswalks it to a TAGO route by short name.
"""

import csv
import os
import re

import xlsx

# Which cities have an authority timetable, and how to read it.
# adapter: a function below. files: source files under <timetable_dir>/<city>/.
SOURCES = {
    24: {"adapter": "gwangju_xlsx", "files": {"wd": "weekday.xlsx", "hol": "holiday.xlsx"}},
    26: {"adapter": "ulsan_api"},
}


def _to_minute(cell):
    """A timetable cell -> minutes after midnight, or None.

    Accepts "H:MM"/"HH:MM" and Excel day-fractions (0.0-2.0, as the XLSX stores times).
    """
    cell = str(cell or "").strip()
    if not cell:
        return None
    m = re.search(r"(\d{1,2}):(\d{2})", cell)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    try:
        frac = float(cell)
    except ValueError:
        return None
    return round(frac * 1440) if 0 <= frac < 2 else None


def _unwrap(mins):
    """Sort departures and lift any that have crossed midnight past 24:00."""
    out, prev = [], None
    for m in mins:
        if prev is not None and m < prev - 60:
            m += 24 * 60
        out.append(m)
        prev = m
    return sorted(out)


def _sheet_departures(grid):
    """One route sheet -> {direction_label: [dep_minute]} (header row names the dirs)."""
    header = next(
        (i for i, r in enumerate(grid) if r and str(r[0]).strip().startswith("회수")), None
    )
    if header is None:
        return {}
    dirs = {}
    for col in range(1, len(grid[header])):
        label = str(grid[header][col]).strip()
        if not label:
            continue
        times = [_to_minute(r[col]) for r in grid[header + 1 :] if col < len(r)]
        times = [t for t in times if t is not None]
        if len(times) >= 2:
            dirs[label] = _unwrap(times)
    return dirs


def gwangju_xlsx(city, source_dir, client, files):
    """Gwangju: one .xlsx per day type, one sheet per route (weekday + holiday)."""
    out = {}
    day_map = {"wd": ["wd"], "hol": ["sa", "su"]}  # no Saturday file: Sat follows holiday
    for file_key, fname in files.items():
        path = os.path.join(source_dir, str(city), fname)
        if not os.path.exists(path):
            continue
        for sheet, grid in xlsx.load(path).items():
            dirs = _sheet_departures(grid)
            if not dirs:
                continue
            for day in day_map.get(file_key, [file_key]):
                out.setdefault(sheet.strip(), {})[day] = dirs
    return out


def generic_csv(city, source_dir, client, files, cols):
    """A per-departure CSV: one row per departure.

    `cols` maps the roles route/direction/day/time to column names; `day` and
    `direction` are optional. Day values are matched loosely to wd/sa/su.
    """
    out = {}
    path = os.path.join(source_dir, str(city), files["csv"])
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            rk = str(row.get(cols["route"], "")).strip()
            t = _to_minute(row.get(cols["time"]))
            if not rk or t is None:
                continue
            day = _day_type(row.get(cols.get("day"), "")) if cols.get("day") else "wd"
            label = str(row.get(cols.get("direction"), "0")).strip() or "0"
            out.setdefault(rk, {}).setdefault(day, {}).setdefault(label, []).append(t)
    for days in out.values():
        for dirs in days.values():
            for label in dirs:
                dirs[label] = _unwrap(dirs[label])
    return out


def _day_type(text):
    text = str(text or "")
    if any(k in text for k in ("토", "sat", "Sat", "SAT")):
        return "sa"
    if any(k in text for k in ("일", "공휴", "휴", "sun", "Sun", "SUN", "hol")):
        return "su"
    return "wd"


# ── Ulsan BIS API (openapi.its.ulsan.kr) — needs the key subscribed to dataset
#    15052669 on data.go.kr. Parser is unit-tested; the live path is thin. ──

_ULSAN_DAY = {"1": "wd", "2": "sa", "3": "su"}  # weekday / Saturday / weekend-holiday


def parse_ulsan(rows):
    """Ulsan BusTimetable.xo rows -> {route_key: {day: {direction: [min]}}}."""
    out = {}
    for r in rows:
        rk = str(r.get("ROUTENO") or r.get("ROUTEID") or "").strip()
        t = _to_minute(r.get("TIME"))
        if not rk or t is None:
            continue
        day = _ULSAN_DAY.get(str(r.get("DAYOFWEEK") or r.get("dayOfWeek") or "1"), "wd")
        label = str(r.get("DIRECTION") or "0").strip() or "0"
        out.setdefault(rk, {}).setdefault(day, {}).setdefault(label, []).append(t)
    for days in out.values():
        for dirs in days.values():
            for label in dirs:
                dirs[label] = _unwrap(dirs[label])
    return out


def ulsan_api(city, source_dir, client):
    """Live Ulsan timetable. `client` must expose ulsan_timetable() -> rows. Degrades
    to {} if unavailable (e.g. the key is not yet subscribed to the dataset)."""
    if client is None or not hasattr(client, "ulsan_timetable"):
        return {}
    try:
        return parse_ulsan(client.ulsan_timetable())
    except Exception:
        return {}


def load(city, cfg, client=None):
    """The authority timetable for `city`, or None if the city publishes none."""
    source = SOURCES.get(int(city))
    if not source:
        return None
    source_dir = cfg.get("timetable_dir") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "timetables"
    )
    adapter = source["adapter"]
    if adapter == "gwangju_xlsx":
        data = gwangju_xlsx(city, source_dir, client, source["files"])
    elif adapter == "ulsan_api":
        data = ulsan_api(city, source_dir, client)
    elif adapter == "generic_csv":
        data = generic_csv(city, source_dir, client, source["files"], source["cols"])
    else:
        return None
    return data or None
