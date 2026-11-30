"""
TAGO National BIS → GTFS-RT core — South Korea.

Shared helpers: API key resolution (env first, then file), the TAGO API client,
and a dependency-free GTFS-RT protobuf builder. Imported by build_rt.py (one-shot,
CI-friendly) and server.py (always-on).

KEY RESOLUTION (in order):
  1. env  TAGO_KEY           <- GitHub Actions secret / container env (recommended)
  2. file ~/.config/tago/api_key                    <- local dev only

If NO key is found, callers should treat it as a clean no-op (exit 0), so a fork
with no secret configured publishes nothing rather than failing.

Data © Ministry of Land, Infrastructure and Transport (국토교통부) / TAGO,
via data.go.kr. License: 이용허락범위 제한 없음 (no use restriction). See NOTICE.md.
"""

import json
import os
import struct
import time
import urllib.request
import urllib.error

API_BASE = "http://apis.data.go.kr/1613000"
KEY_FILE = os.path.expanduser("~/.config/tago/api_key")

# Major metro cities (default build set). Full list of 132 via get_city_codes().
# South Korea bounding box (incl. Jeju, Ulleungdo/Dokdo). Positions outside this
# are TAGO sentinels (e.g. 30.0,125.0 for buses without a GPS fix) — dropped.
KR_BBOX = (32.5, 39.0, 124.0, 132.5)  # lat_min, lat_max, lon_min, lon_max

METRO_CITIES = [21, 22, 23, 24, 25, 26, 12, 39]
METRO_NAMES = {
    12: "Sejong", 21: "Busan", 22: "Daegu", 23: "Incheon",
    24: "Gwangju", 25: "Daejeon", 26: "Ulsan", 39: "Jeju",
}


def resolve_key():
    """Return the TAGO service key, or None if not configured (caller no-ops)."""
    key = os.environ.get("TAGO_KEY", "").strip()
    if key:
        return key
    try:
        with open(KEY_FILE) as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


# ── GTFS-RT protobuf (hand-rolled, no protoc / gtfs-realtime-bindings needed) ──

def _varint(value):
    buf = []
    while value > 0x7F:
        buf.append((value & 0x7F) | 0x80)
        value >>= 7
    buf.append(value & 0x7F)
    return bytes(buf)


def _field(fnum, wtype, data):
    return _varint((fnum << 3) | wtype) + data


def _string(fnum, val):
    enc = val.encode("utf-8")
    return _field(fnum, 2, _varint(len(enc)) + enc)


def _uint(fnum, val):
    return _field(fnum, 0, _varint(val))


def _float(fnum, val):
    return _field(fnum, 5, struct.pack("<f", val))


def _msg(fnum, data):
    return _field(fnum, 2, _varint(len(data)) + data)


def build_vehicle_pb(entity_id, lat, lng, route_id, plate, timestamp, stop_id="",
                     trip_id="", direction_id=None, stop_sequence=None):
    """One FeedEntity carrying a VehiclePosition.

    TripDescriptor fields: trip_id=1, route_id=5, direction_id=6.
    VehiclePosition fields: trip=1, position=2, current_stop_sequence=3,
    timestamp=5, stop_id=7, vehicle=8. trip_id/direction_id/stop_sequence are
    filled when the keyless binder (match.py) identifies the directional trip;
    otherwise the vehicle carries route_id only.
    """
    pos = _float(1, lat) + _float(2, lng)
    trip = b""
    if trip_id:
        trip += _string(1, trip_id)
    if route_id:
        trip += _string(5, route_id)
    if direction_id is not None:
        trip += _uint(6, int(direction_id))
    veh = _string(1, entity_id)
    if plate:
        veh += _string(2, plate) + _string(3, plate)  # id + label
    vp = _msg(2, pos) + _msg(8, veh)
    if trip:
        vp += _msg(1, trip)
    if stop_sequence is not None:
        vp += _uint(3, int(stop_sequence))  # current_stop_sequence (uint32)
    if stop_id:
        vp += _string(7, stop_id)           # stop_id (field 7, not 3)
    if timestamp:
        vp += _uint(5, int(timestamp))
    return _string(1, entity_id) + _msg(4, vp)


def build_feed(entities, ts):
    """Complete GTFS-RT FeedMessage (header + entities)."""
    header = _string(1, "2.0") + _uint(2, 2) + _uint(3, int(ts))  # incrementality FULL_DATASET
    msg = _msg(1, header)
    for e in entities:
        msg += _msg(2, e)
    return msg


# ── TAGO API ──────────────────────────────────────────────────────────

def tago_get(endpoint, params, key, timeout=15):
    """GET a TAGO endpoint; return response.body dict or None."""
    params = dict(params)
    params["serviceKey"] = key
    params["_type"] = "json"
    qs = "&".join(f"{k}={urllib.request.quote(str(v))}" for k, v in params.items())
    url = f"{API_BASE}/{endpoint}?{qs}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
            return data.get("response", {}).get("body", {})
    except (urllib.error.URLError, json.JSONDecodeError, ValueError):
        return None


def get_city_codes(key):
    body = tago_get("BusLcInfoInqireService/getCtyCodeList", {"numOfRows": 200}, key)
    if not body:
        return []
    items = body.get("items", {})
    if isinstance(items, str):
        return []
    return items.get("item", [])


def get_routes(city_code, key, throttle=0.1):
    """All routes for a city (paged)."""
    routes, page = [], 1
    while True:
        body = tago_get("BusRouteInfoInqireService/getRouteNoList",
                        {"cityCode": city_code, "numOfRows": 100, "pageNo": page}, key)
        if not body:
            break
        total = body.get("totalCount", 0)
        items = body.get("items", {})
        if isinstance(items, str) or not items:
            break
        page_items = items.get("item", [])
        if isinstance(page_items, dict):
            page_items = [page_items]
        routes.extend(page_items)
        if len(routes) >= total:
            break
        page += 1
        time.sleep(throttle)
    return routes


def _get_paged(endpoint, base_params, key, throttle=0.1):
    """Generic paged TAGO fetch; returns all `item` rows across pages."""
    out, page = [], 1
    while True:
        p = dict(base_params)
        p.update({"numOfRows": 100, "pageNo": page})
        body = tago_get(endpoint, p, key)
        if not body:
            break
        total = body.get("totalCount", 0)
        items = body.get("items", {})
        if isinstance(items, str) or not items:
            break
        rows = items.get("item", [])
        if isinstance(rows, dict):
            rows = [rows]
        out.extend(rows)
        if len(out) >= total or not rows:
            break
        page += 1
        time.sleep(throttle)
    return out


def get_stops(city_code, key, throttle=0.1):
    """All stops (stations) in a city: nodeid, nodenm, gpslati, gpslong, nodeno."""
    return _get_paged("BusSttnInfoInqireService/getSttnNoList",
                      {"cityCode": city_code}, key, throttle)


def get_route_stops(city_code, route_id, key, throttle=0.1):
    """Ordered stops along a route: nodeid, nodeord, updowncd, gpslati, gpslong."""
    return _get_paged("BusRouteInfoInqireService/getRouteAcctoThrghSttnList",
                      {"cityCode": city_code, "routeId": route_id}, key, throttle)


def get_bus_locations(city_code, route_id, key):
    """Live bus positions for one route."""
    body = tago_get("BusLcInfoInqireService/getRouteAcctoBusLcList",
                    {"cityCode": city_code, "routeId": route_id, "numOfRows": 200}, key)
    if not body:
        return []
    items = body.get("items", {})
    if isinstance(items, str) or not items:
        return []
    buses = items.get("item", [])
    if isinstance(buses, dict):
        buses = [buses]
    return buses


def sweep_city(city_code, key, throttle=0.1):
    """Sweep every route in a city; return (vehicles, route_count).

    Each vehicle: {plate, lat, lon, route_id, route_name, route_type, stop_id, stop_name}.
    Deduped by plate (a bus appears on one route).
    """
    routes = get_routes(city_code, key, throttle)
    vehicles, seen = [], set()
    for route in routes:
        rid = route.get("routeid", "")
        rname = str(route.get("routeno", ""))
        rtype = route.get("routetp", "")
        for bus in get_bus_locations(city_code, rid, key):
            try:
                lat, lon = float(bus.get("gpslati", 0)), float(bus.get("gpslong", 0))
            except (ValueError, TypeError):
                continue
            if lat == 0.0 and lon == 0.0:
                continue
            if not (KR_BBOX[0] <= lat <= KR_BBOX[1] and KR_BBOX[2] <= lon <= KR_BBOX[3]):
                continue  # sentinel / bad GPS outside Korea
            plate = bus.get("vehicleno", "")
            if plate and plate in seen:
                continue
            if plate:
                seen.add(plate)
            vehicles.append({
                "plate": plate, "lat": lat, "lon": lon,
                "route_id": rid, "route_name": rname, "route_type": rtype,
                "stop_id": bus.get("nodeid", ""), "stop_name": bus.get("nodenm", ""),
            })
        time.sleep(throttle)  # courtesy rate-limit between route calls
    return vehicles, len(routes)
