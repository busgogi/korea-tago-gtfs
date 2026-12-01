# korea-tago-gtfs

Turn South Korea's national bus data into **GTFS static + GTFS-realtime vehicle
positions**, using **your own** [data.go.kr](https://www.data.go.kr) API key. The source
is TAGO, the national Bus Information System, which covers 138 city codes (not Seoul).

This repo is **bring-your-own-key**: it ships only code. It holds no credential and
publishes nothing until *you* register a free data.go.kr key and add it as a secret.
Each deployment runs on its own key, within its own allowance. It is an unofficial
conversion; the feed says so in `feed_info.txt`.

## What you get

| File | Contents |
|---|---|
| `gtfs.zip` | Routes, stops (with rider-facing stop numbers in `stop_code`), and — for cities that publish an authority timetable — one real scheduled trip per published departure |
| `vehiclePositions.pb` | GTFS-realtime VehiclePositions, all configured cities (`city/<code>.pb` per city) |
| `route_index.json` | What the realtime side needs to place buses on trips; written by the static build |
| `status.json`, `static_status.json` | Counts, call usage, sweep duration, what was left out and why |
| `feed/history/`, `feed/runtimes/` | Working data: the realtime position log, and the inter-stop running times measured from it |

**Where the schedule comes from.** TAGO is a real-time system, not a timetable: it gives
each route's ordered stops and its first and last bus, but no per-trip schedule. So this
feed draws on two sources and invents nothing:

- **Departures come from an authority.** Some cities publish the actual bus timetable as
  open data — a file on data.go.kr, or a city BIS API (see
  [`src/timetables.py`](src/timetables.py) and [`timetables/`](timetables/)). Where one
  exists, the build writes one real trip per published departure, per direction, per
  service day (weekday / Saturday / Sunday). Korean rider apps show these same timetables;
  this feed reads them from the authority, not from an app.
- **Interior stop times are measured.** The authority gives when a trip leaves its first
  stop, not the time at every stop. Those are measured from how real buses move: each
  realtime sweep logs every bus's stop-order number, and [`src/runtimes.py`](src/runtimes.py)
  turns that history into per-segment running times (a median, with a city-median-speed
  fallback for segments not yet observed). Never a fixed speed; `timepoint=0` marks them
  approximate and the first stop of each trip is a timepoint.
- **No authority timetable → no trips.** A route whose city publishes no timetable is
  published with its routes and stops but no trips, and its buses carry route and
  direction only (`poll_routes_without_trips: true` keeps polling them). Trips also appear
  only once the realtime history has measured running times — expect a day or so after
  first deploy. If no route at all would get a trip, the build refuses and says so.
- There is no `frequencies.txt` and no `shapes.txt`. Korean city-bus service is dispatch-
  based, not headway-based (on one city's own timetable, 98 % of route-directions have
  irregular gaps no single headway could reproduce), so a frequency would be a fiction;
  and TAGO has no route geometry, so a consumer is better matching shapes itself.

**How a live bus is placed on a trip.** TAGO reports, for each bus, its route, the stop it
most recently reached and that stop's order number. The static build records the same
order numbers, so direction and `stop_sequence` are read off directly. Each placed bus
carries `trip_id`, `route_id`, `direction_id`, `start_date` / `start_time` and
`schedule_relationship = SCHEDULED`: the run is matched to the authority departure nearest
to when it left its first stop (estimated with the measured running time), and no two buses
share a departure. Because TAGO names the stop last *reached*, the feed reports
`STOPPED_AT` / `INCOMING_AT` that stop or `IN_TRANSIT_TO` the next, according to where the
bus actually is. A bus that cannot be placed on a trip is published with `route_id` (and
direction, where the route runs one way) rather than on a guessed trip.

## Freshness is set by your call allowance

TAGO has no "all buses in a city" call: a sweep costs **one call per route in service**.

    seconds between sweeps = 86,400 × routes / daily call allowance

| City (code) | Routes | Sweep interval on a default key (10,000 calls/day) |
|---|---|---|
| Daejeon (25) | 123 | ~18 min |
| Sejong (12) | 139 | ~20 min |
| Daegu (22) | 232 | ~33 min |
| Busan (21) | 303 | ~44 min |
| Incheon (23) | 363 | ~52 min |
| Gwangju (24) | 367 | ~53 min |
| Ulsan (26) | 527 | ~76 min |
| Jeju (39) | 986 | ~2 h 20 min |

Route counts measured December 2026. Routes outside their service hours are not polled,
so real intervals are a little shorter.

A default key therefore yields a **snapshot**, not a live feed. Some large consumers
discard vehicle positions older than three minutes; to serve them you need a sweep every
minute or two, i.e. roughly `routes × 1,000` calls a day (about 120,000 for Daejeon).
On data.go.kr, register a use case (활용사례) for the dataset and apply for a traffic
increase, then raise `daily_call_budget` in `config.yml`. The program never spends more
than that budget: sweeps are spaced to make it last the day, and a run that would
overspend is skipped.

## Data source & license

Three TAGO datasets on data.go.kr, all provided by the **Ministry of Land,
Infrastructure and Transport (국토교통부 / MOLIT)**:

- `국토교통부_(TAGO)_버스위치정보` — live bus positions by route
- `국토교통부_(TAGO)_버스노선정보` — routes, stop sequences, service hours, headways
- `국토교통부_(TAGO)_버스정류소정보` — stops and their rider-facing numbers (optional: without
  it the build still works, taking stop numbers from the route data)

All three are published with **이용허락범위: 제한 없음** ("scope of license: no
restriction"). Attribution is not required but is included anyway; see
[`NOTICE.md`](NOTICE.md). The provider's `활용가이드` (usage guide) is the final word — if
you deploy commercially at scale, read it and, if in doubt, contact MOLIT via the portal.

## Get a key (5 minutes)

1. Sign up at [data.go.kr](https://www.data.go.kr).
2. Request **활용신청** on the three datasets above (free; approval is normally automatic).
3. Copy your **service key** (either the encoded or the decoded form works).

## Deploy A — GitHub Actions (zero infra, snapshot)

1. Fork this repo.
2. **Settings → Secrets and variables → Actions → New repository secret**:
   name `TAGO_KEY`, value = your service key.
3. Run the `publish-gtfs-static` workflow once by hand (it also runs daily), then let
   `publish-gtfs-rt` run on its schedule. Both push to a **`gh-pages`** branch; enable
   Pages on it.
4. Your URLs: `https://<you>.github.io/korea-tago-gtfs/gtfs.zip`,
   `/vehiclePositions.pb`, `/city/<code>.pb`, `/status.json`.

Know what this is: GitHub starts scheduled runs late and drops some (a 10-minute
schedule has been seen to yield about one run an hour), and GitHub Pages caches files
for ten minutes. Positions published this way are minutes to hours old. It is a
zero-cost way to publish the static feed and a demonstration snapshot of the realtime
one — not a live feed.

## Deploy B — always-on server (live, given the allowance)

```bash
export TAGO_KEY=your_service_key
python3 scripts/fetch_timetables.py   # once (yearly): authority timetables -> timetables/
python3 server.py --port 8103         # sweeps in a loop, logs positions, serves the snapshot
python3 build_static.py               # once a day (cron); needs some sweep history first
# GET /vehiclePositions.pb  /city/<code>.pb  /status  /gtfs.zip
```

Run the server (or `build_rt.py`) first so it accumulates the realtime position history
`build_static.py` measures running times from — scheduled trips appear a day or so after a
cold start. The server answers conditional requests (`ETag`, `Last-Modified` → `304`) and
gzip, and picks up a rebuilt static index without a restart. Python 3.9+, standard library
only — no `pip install`.

## Failing safely

A failed request is never read as "no buses" or "no routes":

- Transport errors and server hiccups are retried; a rejected key or an exhausted
  allowance stops the run at once.
- A realtime sweep in which more than 5 % of a city's route calls failed is rejected,
  as is one that finds no bus at all on 20 or more routes that should be running.
  A static build is rejected if a city's route list cannot be fetched, if more than
  2 % of routes come back without a stop list, or if the route count falls by more
  than 20 % against the previous build.
- A rejected run exits non-zero and writes nothing, so the previous feed stays
  published — with its original timestamps, which keep ageing. Timestamps are the
  moment each route was fetched and are never refreshed afterwards.
- Buses parked for more than 15 minutes, positions outside Korea, and routes outside
  their service hours are left out, and counted in `status.json`.

## Configuration

[`config.yml`](config.yml) lists the cities and the call budget; every setting and its
default is documented in [`src/config.py`](src/config.py). Any scalar can be overridden
with an environment variable `TAGO_<SETTING>`; `BUILD_CITIES=21,22` overrides the cities.

## Known limits

- **Scheduled trips exist only for cities that publish an authority timetable.** Built in
  so far: **Gwangju** (weekday + holiday XLSX on data.go.kr) and **Ulsan** (BIS API —
  needs the key subscribed to dataset 15052669). More cities publish machine-readable
  timetables — Jeju, Mokpo, Naju, Paju, Chungju, Danyang, Tongyeong, Changnyeong, Hadong,
  Andong — and can be added as adapters in [`src/timetables.py`](src/timetables.py).
  Everywhere else (Busan, Daegu, Incheon, Daejeon, Sejong, Gyeonggi) TAGO offers only
  first/last + headway, so this feed carries those cities' routes, stops and realtime but
  no trips. (National timetable coverage is mapped in the project notes.)
- **Interior running times are measured, so they improve with time** and stay approximate
  (`timepoint=0`). Right after deploy, before any realtime history exists, even a
  timetabled city has no trips — let `build_rt.py` run for a day, then rebuild.
- The crosswalk from a city's timetable to TAGO routes is by route number; a few routes
  per city (variants, or express lines that share a number) may not match and get no trips.
- Where a city publishes no direction code (e.g. Gwangju), a route is a single direction
  and only that direction's authority departures are used; `direction_id` is 0.
- Some cities register each variant of a line as a separate route with the same number.
  Where the variant is appended in square brackets (`101[…]`), the number becomes
  `route_short_name` and the variant `route_long_name`.
- Daegu's reported positions are the coordinates of the last stop reached, not GPS.
- `start_time` is the real published departure the run was matched to; `start_date` is its
  service day. Holidays follow the authority's holiday timetable where it publishes one
  (Gwangju), otherwise the weekday/Saturday/Sunday pattern.

## Development

```bash
python3 -m unittest discover -s tests     # offline: no key, no network
bash tests/test_pages.sh                  # the gh-pages publish script, against a local remote
ruff check . && ruff format --check .     # optional; the only tool not in the standard library
```
