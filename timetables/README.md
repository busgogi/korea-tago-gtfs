# Authority timetables

Some Korean cities publish the real per-trip bus **departure timetable** as open data.
This directory holds those source files, one subdirectory per TAGO city code; the build
reads them through [`src/timetables.py`](../src/timetables.py) and writes real scheduled
trips for the routes they cover. TAGO itself has no timetable, so without these a city's
routes are published with stops and realtime but **no trips** — nothing is invented.

These files are **data, not code**, and are git-ignored. Fetch them with:

```bash
python3 scripts/fetch_timetables.py            # every configured city
python3 scripts/fetch_timetables.py 24         # just Gwangju
```

They are open data (`이용허락범위: 제한 없음`, no restriction) and change roughly yearly.

## Built-in sources

| City (code) | Source | Files written here |
|---|---|---|
| Gwangju (24) | data.go.kr 15055903 (weekday) + 15055904 (holiday), XLSX | `24/weekday.xlsx`, `24/holiday.xlsx` |
| Ulsan (26) | data.go.kr 15052669 BIS API (`BusTimetable.xo`) — fetched live by the build, **not** a file; needs the key subscribed to that dataset | — |

More cities publish machine-readable timetables (Jeju, Mokpo, Naju, Paju, Chungju,
Danyang, Tongyeong, Changnyeong, Hadong, Andong, …); add an adapter in `src/timetables.py`
and an entry in `scripts/fetch_timetables.py` to ingest them.

## One caveat worth knowing

A route's departures are authoritative, but the **interior** stop times (the time at every
stop between departures) are **measured** from the realtime position history
([`src/runtimes.py`](../src/runtimes.py)), not published. So scheduled trips appear only
after `build_rt.py` has collected enough history to measure running times — expect a day or
so after first deploy. Running times are measured, never a fixed speed.
