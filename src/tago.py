"""
tago.py — client for the TAGO national bus API (apis.data.go.kr/1613000).

Design rule: a failed request is never reported as "no data". Every call either
returns rows or raises, so callers can refuse to publish a feed built from an
outage. Transport errors and server hiccups are retried; a rejected key or an
exhausted daily allowance is raised at once.

KEY RESOLUTION (in order):
  1. env  TAGO_KEY                 <- GitHub Actions secret / container env
  2. file ~/.config/tago/api_key   <- local development
With no key, callers no-op (exit 0): a fork without the secret publishes nothing.

Data © Ministry of Land, Infrastructure and Transport (국토교통부) / TAGO,
via data.go.kr. License: 이용허락범위 제한 없음 (no use restriction). See NOTICE.md.
"""

import collections
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

API_BASE = "https://apis.data.go.kr/1613000"
USER_AGENT = "korea-tago-gtfs (GTFS bridge for TAGO open data)"
KEY_FILE = os.path.expanduser("~/.config/tago/api_key")

# The three data.go.kr datasets this project calls (each has its own allowance).
LOCATIONS = "BusLcInfoInqireService"  # 국토교통부_(TAGO)_버스위치정보
ROUTES = "BusRouteInfoInqireService"  # 국토교통부_(TAGO)_버스노선정보
STOPS = "BusSttnInfoInqireService"  # 국토교통부_(TAGO)_버스정류소정보

# South Korea incl. Jeju and Ulleungdo/Dokdo. TAGO reports buses without a fix at
# sentinel coordinates such as (30.0, 125.0); anything outside this box is dropped.
KR_BBOX = (32.5, 39.0, 124.0, 132.5)  # lat_min, lat_max, lon_min, lon_max

METRO_NAMES = {
    12: "Sejong",
    21: "Busan",
    22: "Daegu",
    23: "Incheon",
    24: "Gwangju",
    25: "Daejeon",
    26: "Ulsan",
    39: "Jeju",
}

# data.go.kr result codes (returnReasonCode / resultCode).
_OK = {"00", "0"}
_NO_DATA = {"03", "3"}
_AUTH = {"20", "21", "30", "31", "32", "33"}
_QUOTA = {"22"}


class TagoError(Exception):
    """A request failed after retries (transport, server, or malformed reply)."""


class TagoAuthError(TagoError):
    """The key was rejected: unknown, expired, or not subscribed to the dataset."""


class TagoQuotaError(TagoError):
    """The daily call allowance for the dataset is used up."""


def resolve_key():
    """Return the TAGO service key, or None if not configured (caller no-ops)."""
    key = os.environ.get("TAGO_KEY", "").strip()
    if not key:
        try:
            with open(KEY_FILE, encoding="utf-8") as f:
                key = f.read().strip()
        except FileNotFoundError:
            return None
    # The portal shows an "encoded" and a "decoded" key; accept either.
    return urllib.parse.unquote(key) if "%" in key else (key or None)


def in_korea(lat, lon):
    return KR_BBOX[0] <= lat <= KR_BBOX[1] and KR_BBOX[2] <= lon <= KR_BBOX[3]


def rows(body):
    """Normalise TAGO's `items` (absent, "", one dict, or a list) to a list."""
    items = (body or {}).get("items")
    if not isinstance(items, dict):
        return []
    item = items.get("item", [])
    return [item] if isinstance(item, dict) else list(item or [])


def _raise_for_code(code, message, endpoint):
    detail = f"{endpoint}: result code {code} {message}".strip()
    if code in _AUTH:
        raise TagoAuthError(detail)
    if code in _QUOTA:
        raise TagoQuotaError(detail)
    raise TagoError(detail)


def parse_response(raw, endpoint=""):
    """Return the `body` dict of a TAGO reply, or raise TagoError.

    Errors arrive either as JSON with a non-zero resultCode or as an XML
    envelope (even when JSON was requested), so both are handled.
    """
    try:
        data = json.loads(raw)
    except ValueError:
        text = raw[:2000].decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)[:2000]
        code = re.search(r"<(?:returnReasonCode|resultCode)>\s*(\d+)", text)
        msg = re.search(r"<(?:returnAuthMsg|resultMsg)>\s*([^<]+)", text)
        if code:
            _raise_for_code(code.group(1), msg.group(1) if msg else "", endpoint)
        raise TagoError(f"{endpoint}: reply is not JSON ({text[:80]!r})") from None
    response = data.get("response") if isinstance(data, dict) else None
    if not isinstance(response, dict):
        raise TagoError(f"{endpoint}: reply has no `response` object")
    header = response.get("header") or {}
    code = str(header.get("resultCode", "00"))
    if code in _NO_DATA:
        return {}
    if code not in _OK:
        _raise_for_code(code, str(header.get("resultMsg", "")), endpoint)
    body = response.get("body")
    return body if isinstance(body, dict) else {}


class _Pacer:
    """Spaces request starts at least 1/max_per_second apart, across threads."""

    def __init__(self, max_per_second):
        self.gap = 1.0 / max(0.1, float(max_per_second))
        self.lock = threading.Lock()
        self.next_slot = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            slot = max(now, self.next_slot)
            self.next_slot = slot + self.gap
        if slot > now:
            time.sleep(slot - now)


class Client:
    """Thread-safe TAGO client with pacing, retries and per-dataset call counts."""

    def __init__(self, key, max_requests_per_second=8, timeout=15, retries=2, opener=None):
        self.key = key
        self.timeout = timeout
        self.retries = retries
        self.calls = collections.Counter()  # dataset -> requests sent
        self._pacer = _Pacer(max_requests_per_second)
        self._lock = threading.Lock()
        self._open = (opener or urllib.request.build_opener()).open

    # ── transport ────────────────────────────────────────────────────

    def get(self, endpoint, params):
        """GET one TAGO endpoint and return its `body`. Raises TagoError."""
        query = dict(params)
        query["serviceKey"] = self.key
        query["_type"] = "json"
        url = f"{API_BASE}/{endpoint}?{urllib.parse.urlencode(query)}"
        request = urllib.request.Request(
            url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}
        )
        dataset = endpoint.split("/", 1)[0]
        error = None
        for attempt in range(self.retries + 1):
            if attempt:
                time.sleep(min(8.0, 1.5**attempt))
            self._pacer.wait()
            with self._lock:
                self.calls[dataset] += 1
            try:
                with self._open(request, timeout=self.timeout) as response:
                    raw = response.read()
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise TagoAuthError(
                        f"{endpoint}: HTTP {e.code} — key rejected or not subscribed "
                        f"to this dataset"
                    ) from None
                error = (TagoQuotaError if e.code == 429 else TagoError)(
                    f"{endpoint}: HTTP {e.code}"
                )
                continue
            except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
                # includes timeouts raised while waiting for or reading the reply
                error = TagoError(f"{endpoint}: {type(e).__name__}: {e}")
                continue
            try:
                return parse_response(raw, endpoint)
            except (TagoAuthError, TagoQuotaError):
                raise
            except TagoError as e:
                error = e
        raise error

    def paged(self, endpoint, params, page_size=500):
        """All rows of a paged listing. Raises if the listing comes back short."""
        out, page = [], 1
        while True:
            query = dict(params)
            query.update({"numOfRows": page_size, "pageNo": page})
            body = self.get(endpoint, query)
            got = rows(body)
            out.extend(got)
            total = int(body.get("totalCount") or 0)
            if len(out) >= total:
                return out
            if not got:
                raise TagoError(f"{endpoint}: listing stopped at {len(out)} of {total} rows")
            page += 1

    # ── endpoints ────────────────────────────────────────────────────

    def city_codes(self):
        """[{citycode, cityname}, ...] for every city TAGO covers."""
        return self.paged(f"{LOCATIONS}/getCtyCodeList", {})

    def routes(self, city):
        """Routes of a city: routeid, routeno, routetp, start/end stop names and,
        for most cities, startvehicletime / endvehicletime (first / last bus)."""
        return self.paged(f"{ROUTES}/getRouteNoList", {"cityCode": city}, page_size=1000)

    def route_info(self, city, route_id):
        """One route's detail row; adds intervaltime (headway, minutes) where known."""
        got = rows(self.get(f"{ROUTES}/getRouteInfoIem", {"cityCode": city, "routeId": route_id}))
        return got[0] if got else {}

    def route_stops(self, city, route_id):
        """Ordered stops of a route: nodeid, nodenm, nodeno, nodeord, updowncd, gps."""
        return self.paged(
            f"{ROUTES}/getRouteAcctoThrghSttnList", {"cityCode": city, "routeId": route_id}
        )

    def stops(self, city):
        """Every stop in a city: nodeid, nodenm, nodeno, gpslati, gpslong."""
        return self.paged(f"{STOPS}/getSttnNoList", {"cityCode": city}, page_size=1000)

    def bus_locations(self, city, route_id):
        """Live buses on one route: vehicleno, gpslati, gpslong, nodeid, nodeord."""
        return self.paged(
            f"{LOCATIONS}/getRouteAcctoBusLcList", {"cityCode": city, "routeId": route_id}
        )

    # ── bulk helpers ─────────────────────────────────────────────────

    def map_routes(self, fn, route_ids, workers=8):
        """Run fn(route_id) for many routes in parallel.

        Returns (results, failed): results[route_id] = (value, finished_at) and
        failed[route_id] = TagoError. A rejected key or an exhausted allowance
        aborts the whole batch by re-raising.
        """
        results, failed = {}, {}
        route_ids = list(route_ids)
        if not route_ids:
            return results, failed
        fatal = []

        def one(route_id):
            if fatal:
                return
            try:
                value = fn(route_id)
                results[route_id] = (value, time.time())
            except (TagoAuthError, TagoQuotaError) as e:
                fatal.append(e)
            except TagoError as e:
                failed[route_id] = e

        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            list(pool.map(one, route_ids))
        if fatal:
            raise fatal[0]
        return results, failed
