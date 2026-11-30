# korea-tago-gtfs

Publish South Korea's national bus real-time data as **GTFS-RT**, using **your own**
[data.go.kr](https://www.data.go.kr) API key. Covers ~132 cities nationwide (every city
except Seoul) via Korea's TAGO national Bus Information System.

This repo is **bring-your-own-key**: it ships only code. It holds no credential and
publishes nothing until *you* register a free data.go.kr key and add it as a secret.
Each deployment runs on its own key, within its own quota.

## Data source & license

Real-time bus positions come from the **TAGO** APIs on data.go.kr, provided by the
**Ministry of Land, Infrastructure and Transport (국토교통부 / MOLIT)**:

- `국토교통부_(TAGO)_버스위치정보` — real-time bus GPS by route
- `국토교통부_(TAGO)_버스노선정보` — route lists

Both are published with **이용허락범위: 제한 없음** ("scope of license: no
restriction") — no KOGL type and no individual conditions attached. Redistribution as
GTFS is permitted. Attribution is **not required** but we include it anyway; see
[`NOTICE.md`](NOTICE.md). The provider's `활용가이드` (usage guide) docx is the final
word — if you deploy commercially at scale, read it and, if in doubt, contact MOLIT
(모빌리티총괄과) via the portal (1566-0025).

## Get a key (5 minutes)

1. Sign up at [data.go.kr](https://www.data.go.kr).
2. Request **활용신청** on `국토교통부_(TAGO)_버스위치정보` and `..._버스노선정보`
   (both auto-approve, free, real-time).
3. Copy your **service key** (the decoded/일반 key).

## Deploy A — GitHub Actions (zero infra, ~snapshot RT)

Good for a near-live feed with no server to run. GitHub Actions cron fires at most
every ~5 min and drifts under load, so this is a *snapshot*, not true live.

1. Fork this repo.
2. **Settings → Secrets and variables → Actions → New repository secret**:
   name `TAGO_KEY`, value = your service key.
3. The `publish-gtfs-rt` workflow runs on a cron and pushes the feed to a
   **`gh-pages`** branch. Enable Pages on that branch.
4. Your feed URLs:
   - `https://<you>.github.io/korea-tago-gtfs/vehiclePositions.pb` (RT, all cities)
   - `https://<you>.github.io/korea-tago-gtfs/city/<code>.pb` (RT, one city)
   - `https://<you>.github.io/korea-tago-gtfs/gtfs.zip` (GTFS static)
   - `https://<you>.github.io/korea-tago-gtfs/status.json`

Two workflows run: `publish-gtfs-rt` (RT snapshot, ~every 10 min) and
`publish-gtfs-static` (gtfs.zip, daily). Both no-op without `TAGO_KEY`.

Edit [`config.yml`](config.yml) to choose cities (keep it short on a free-tier key).

## Deploy B — always-on server (true live, ~30s)

For real-time freshness, run the server on any small host (Fly.io, Render, a VM, a Pi):

```bash
export TAGO_KEY=your_service_key
python3 server.py --cities 21,22,25 --interval 30 --port 8103
# GET /vehiclePositions.pb  /city/<code>.pb  /status
```

Only the Python standard library is required (Python 3.9+). No `pip install`.

## Local test

```bash
TAGO_KEY=your_service_key python3 build_rt.py       # writes ./feed/*.pb once (RT)
TAGO_KEY=your_service_key python3 build_static.py    # writes ./feed/gtfs.zip (static)
```

## City codes

`config.yml` lists the 8 metros by default. To enumerate all 132:

```bash
TAGO_KEY=xxx python3 -c "import sys;sys.path.insert(0,'src');import tago,json;\
print(json.dumps(tago.get_city_codes(tago.resolve_key()),ensure_ascii=False,indent=2))"
```

## What this is / isn't

- **Is:** a clean, attributed, open-source bridge from TAGO → **GTFS static + GTFS-RT**,
  run on the deployer's own key.
- **Isn't:** a hosted feed. There's no shared endpoint and no shared key. If you want a
  feed, you run it.

**On the static feed:** TAGO is a real-time arrival system, not a timetable source. The
static builder emits **real routes, stops and shapes** with **frequency-based trips and
nominal stop times** (it does not invent a schedule; `feed_info.txt` and `ATTRIBUTION.txt`
say so). `routes.route_id` == TAGO routeid and `stops.stop_id` == nodeid, so static and RT
pair exactly.

**On RT trip binding:** TAGO reports a vehicle's route and current stop but no trip id. The
static build writes `feed/route_index.json` (ordered stops per direction + trip id), and the
RT builder uses it to attach `trip_id`, `direction_id` and `current_stop_sequence` to each
vehicle — **no extra API calls**. When a stop is shared by both directions and the direction
can't be resolved, the vehicle is left route-only rather than bound to a guessed trip. The
always-on `server.py` additionally uses per-vehicle continuity to resolve those ties.
