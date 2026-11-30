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
| `gtfs.zip` | Routes, stops (with rider-facing stop numbers in `stop_code`), and one frequency-based trip per route and direction |
| `vehiclePositions.pb` | GTFS-realtime VehiclePositions, all configured cities (`city/<code>.pb` per city) |
| `route_index.json` | What the realtime side needs to place buses on trips; written by the static build |
| `status.json`, `static_status.json` | Counts, call usage, sweep duration, what was left out and why |

**What is real and what is nominal.** TAGO is a real-time system, not a timetable. It
gives each route's ordered stops, its first and last bus, and — for some cities — its
headway. So:

- Routes, stops, stop order and service hours are TAGO's. Headways are TAGO's where it
  publishes them (weekday / Saturday / Sunday get separate trips when they differ).
- Trips are **frequency-based** (`frequencies.txt`, `exact_times=0`). Stop times are
  nominal offsets (distance ÷ 22 km/h) marked approximate (`timepoint=0`). There is no
  timetable to copy, and none is invented.
- A route for which TAGO gives no service hours or no headway is published **without
  trips**, and its buses are left out of the realtime feed: nothing in the static feed
  could anchor them. Set `unknown_service: default` in `config.yml` to fill such gaps
  from declared defaults instead, or `poll_routes_without_trips: true` to publish those
  buses with route and direction only. If no route at all would get a trip, the build
  refuses and says so.
- There is no `shapes.txt`. TAGO has no route geometry, and straight lines between stops
  are worse than letting the consumer match its own.

**How a bus is placed on a trip.** TAGO reports, for each bus, its route, the stop it
most recently reached and that stop's order number on the route. The static build
records the same order numbers, so direction and `stop_sequence` are read off directly.
Each placed bus carries `trip_id`, `route_id`, `direction_id`, a `start_date` /
`start_time`, and `schedule_relationship = UNSCHEDULED`, as the GTFS-realtime reference
asks for frequency-based trips. The start time is the departure slot on the route's
headway grid (first bus, first bus + headway, …) nearest to when the bus left its first
stop, and no two buses share a slot — so every bus is a distinct trip instance, also
for consumers that expand `frequencies.txt` into departures. Because TAGO names the stop
last *reached*, the feed reports `STOPPED_AT` / `INCOMING_AT` that stop or
`IN_TRANSIT_TO` the next one, according to where the bus actually is. A bus on a scheduled route that cannot be placed is published with `route_id` only
rather than on a guessed trip.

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
python3 build_static.py          # once a day (cron); writes feed/gtfs.zip + route_index.json
python3 server.py --port 8103    # sweeps in a loop and serves the latest snapshot
# GET /vehiclePositions.pb  /city/<code>.pb  /status  /gtfs.zip
```

The server answers conditional requests (`ETag`, `Last-Modified` → `304`) and gzip, and
picks up a rebuilt static index without a restart. Python 3.9+, standard library only —
no `pip install`.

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

- **Service hours and headways are only as good as TAGO's, and that varies by city.**
  Checked in December 2026 (headways on a sample of 12 routes, except where a full
  build was run):

  | City | Routes with first/last bus time | Routes with a headway |
  |---|---|---|
  | Daejeon | 123 of 123 | 123 of 123 |
  | Incheon | 363 of 363 | 12 of 12 sampled (one says 1 minute) |
  | Busan | 303 of 303 | 10 of 12 sampled — nine say exactly 10 minutes, which looks like a placeholder |
  | Ulsan | 509 of 527 | 9 of 12 sampled |
  | Gwangju | 131 of 367 | 5 of 12 sampled |
  | Daegu | 216 of 232 | 0 of 232 |
  | Sejong | 138 of 139 | 0 of 12 sampled |
  | Jeju | 0 of 986 | 0 of 12 sampled |

  With the default `unknown_service: skip`, a route missing either gets no trips. A
  headway under 2 minutes is treated as missing.
- Several cities publish no direction code; a route there is one trip covering the
  whole run, and `direction_id` is always 0.
- Some cities register each variant of a line as a separate route with the same number.
  They are published as TAGO has them. Where the variant is appended in square brackets
  (`101[…]`), the number becomes `route_short_name` and the variant `route_long_name`.
- Daegu's reported positions are the coordinates of the last stop reached, not GPS.
- `start_time` is an estimate from nominal running times; it identifies the bus's run,
  not a published departure.
- Holidays run on the ordinary weekday/Saturday/Sunday pattern, because TAGO publishes no
  holiday calendar.

## Development

```bash
python3 -m unittest discover -s tests     # offline: no key, no network
bash tests/test_pages.sh                  # the gh-pages publish script, against a local remote
ruff check . && ruff format --check .     # optional; the only tool not in the standard library
```
