#!/usr/bin/env python3
"""
fetch_timetables.py — download the authority bus-timetable files some cities publish
on data.go.kr into timetables/<city>/, where src/timetables.py reads them.

These are open-data FILE datasets (제한 없음 unless noted); they change rarely (yearly),
so run this occasionally, not every build. API-based timetables (e.g. Ulsan) are fetched
live by the build instead and are not handled here.

Usage:  python3 scripts/fetch_timetables.py [city ...]
Set HTTPS_PROXY to route through a proxy. Nothing here needs a data.go.kr key.
"""

import json
import os
import re
import sys
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = "https://www.data.go.kr"

# city -> [(publicDataPk, saved filename matching src/timetables.py SOURCES)]
FILE_SOURCES = {
    24: [("15055903", "weekday.xlsx"), ("15055904", "holiday.xlsx")],  # Gwangju
    # Add more as adapters are written, e.g. Jeju 3043887, Mokpo 15142567, ...
}


def _opener():
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    handlers = [urllib.request.ProxyHandler({"http": proxy, "https": proxy})] if proxy else []
    return urllib.request.build_opener(*handlers)


def fetch_file(pk, dest, opener):
    """data.go.kr's three-step file download: register -> check limit -> download."""
    ua = {"User-Agent": "korea-tago-gtfs timetable fetcher"}
    page = (
        opener.open(urllib.request.Request(f"{BASE}/data/{pk}/fileData.do", headers=ua), timeout=30)
        .read()
        .decode("utf-8", "replace")
    )
    m = re.search(r"fn_fileDataDown\('([^']+)',\s*'([^']+)'", page)
    if not m:
        print(f"  {pk}: no download link on the page (dataset moved?)")
        return False
    public_pk, detail_pk = m.group(1), m.group(2)

    def post(path, data):
        body = urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(
            f"{BASE}{path}", body, headers={**ua, "Referer": f"{BASE}/data/{pk}/fileData.do"}
        )
        return opener.open(req, timeout=60).read()

    meta = json.loads(
        post(
            "/tcs/dss/selectFileDataDownload.do",
            {"publicDataPk": public_pk, "publicDataDetailPk": detail_pk},
        )
    )
    if not meta.get("status"):
        print(f"  {pk}: download not available")
        return False
    af, fsn = meta["atchFileId"], meta["fileDetailSn"]
    name = meta["dataSetFileDetailInfo"]["dataNm"]
    limit = json.loads(post("/cmm/cmm/check-limit.json", {"atchFileId": af, "fileDetailSn": fsn}))
    if limit.get("needCaptcha"):
        print(f"  {pk}: rate-limited (captcha required) — try again later or via another IP")
        return False
    url = (
        f"{BASE}/cmm/cmm/fileDownload.do?atchFileId={af}&fileDetailSn={fsn}"
        f"&dataNm={urllib.parse.quote(name)}"
    )
    content = opener.open(urllib.request.Request(url, headers=ua), timeout=120).read()
    if len(content) < 2000:
        print(f"  {pk}: suspiciously small download ({len(content)} bytes), skipped")
        return False
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as f:
        f.write(content)
    print(f"  {pk}: {len(content):,} bytes -> {os.path.relpath(dest, ROOT)}")
    return True


def main(argv):
    cities = [int(c) for c in argv] or list(FILE_SOURCES)
    opener = _opener()
    ok = 0
    for city in cities:
        sources = FILE_SOURCES.get(city)
        if not sources:
            print(f"city {city}: no file timetable source configured")
            continue
        print(f"city {city}:")
        for pk, fname in sources:
            try:
                ok += fetch_file(pk, os.path.join(ROOT, "timetables", str(city), fname), opener)
            except Exception as e:
                print(f"  {pk}: failed ({e})")
    print(f"done: {ok} file(s) fetched")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
