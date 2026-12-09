#!/usr/bin/env python3
"""Lấy dữ liệu chuyến bay ĐẾN sân bay Cam Ranh (CXR / VVCR), ước tính số khách
theo loại máy bay, lưu vào data/flights.json và web/data.js.

Nguồn (tự chọn theo biến môi trường):
  - AeroDataBox (RapidAPI)  : đặt RAPIDAPI_KEY      -> có số hiệu, hãng, loại máy bay, nước khởi hành
  - OpenSky Network (miễn phí): mặc định nếu không có key; tuỳ chọn OPENSKY_CLIENT_ID/OPENSKY_CLIENT_SECRET
  - Mẫu (demo)              : SOURCE=sample        -> sinh dữ liệu giả để xem giao diện

Chạy: python fetcher/fetch.py
"""
import datetime as dt
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG = ROOT / "config"
DATA_FILE = ROOT / "data" / "flights.json"
WEB_DATA = ROOT / "web" / "data.js"
AIRPORT_ICAO, AIRPORT_IATA = "VVCR", "CXR"
VN_TZ = dt.timezone(dt.timedelta(hours=7))
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "400"))


def load(name):
    return json.loads((CFG / name).read_text(encoding="utf-8"))


SEATS = load("seats.json")
AIRLINES = {k: v for k, v in load("airlines.json").items() if not k.startswith("_")}
PREFIX = {k: v for k, v in load("icao_prefix_country.json").items() if not k.startswith("_")}
COUNTRY_NAMES = load("country_names.json")


# ---------------------------------------------------------------- ước tính khách
def norm_model(s):
    return re.sub(r"[\s\-_/]", "", (s or "").lower())


def estimate_seats(model, airline_iata):
    m = norm_model(model)
    if not m:
        return SEATS["default_seats"], "mặc định"
    for pat, seats in SEATS["airline_overrides"].get(airline_iata or "", {}).items():
        if re.search(pat, m):
            return seats, f"cấu hình {airline_iata}"
    for pat, seats in SEATS["generic"]:
        if re.search(pat, m):
            return seats, "theo loại máy bay"
    return SEATS["default_seats"], "mặc định"


def country_from_icao(icao):
    icao = (icao or "").upper()
    for n in (2, 1):
        if icao[:n] in PREFIX:
            return PREFIX[icao[:n]][0]
    return ""


def enrich(f):
    """Bổ sung quốc gia, nội địa/quốc tế, ghế, hệ số, khách ước tính."""
    cc = (f.get("origin_country") or country_from_icao(f.get("origin_icao"))).upper()
    f["origin_country"] = cc
    f["origin_country_name"] = COUNTRY_NAMES.get(cc, cc or "Không rõ")
    f["international"] = bool(cc) and cc != "VN"
    if not cc and f.get("origin_icao"):
        f["international"] = not f["origin_icao"].upper().startswith("VV")
    seats, basis = estimate_seats(f.get("aircraft_model"), f.get("airline_iata"))
    lf = SEATS["load_factor"]["international" if f["international"] else "domestic"]
    cancelled = "cancel" in (f.get("status") or "").lower()
    f["seats"] = seats
    f["seat_basis"] = basis
    f["load_factor"] = lf
    f["est_pax"] = 0 if cancelled else round(seats * lf)
    return f


# ---------------------------------------------------------------- HTTP helper
def http_json(url, headers=None, data=None, retries=3):
    for i in range(retries):
        try:
            h = {"User-Agent": "cxr-arrivals/1.0 (+https://github.com)", "Accept": "application/json"}
            h.update(headers or {})
            req = urllib.request.Request(url, headers=h, data=data)
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (429, 500, 502, 503) and i < retries - 1:
                time.sleep(5 * (i + 1))
                continue
            raise
        except urllib.error.URLError:
            if i < retries - 1:
                time.sleep(5 * (i + 1))
                continue
            raise


# ---------------------------------------------------------------- AeroDataBox
def fetch_aerodatabox(key):
    host = "aerodatabox.p.rapidapi.com"
    headers = {"X-RapidAPI-Key": key, "X-RapidAPI-Host": host}
    now = dt.datetime.now(VN_TZ).replace(second=0, microsecond=0)
    past_h = int(os.environ.get("ADB_PAST_HOURS", "12"))
    future_h = int(os.environ.get("ADB_FUTURE_HOURS", "12"))
    windows, t = [], now - dt.timedelta(hours=past_h)
    end = now + dt.timedelta(hours=future_h)
    while t < end:  # API giới hạn tối đa 12h mỗi lần gọi
        t2 = min(t + dt.timedelta(hours=12), end)
        windows.append((t, t2))
        t = t2
    out = []
    for a, b in windows:
        url = (f"https://{host}/flights/airports/icao/{AIRPORT_ICAO}/"
               f"{a:%Y-%m-%dT%H:%M}/{b:%Y-%m-%dT%H:%M}?" + urllib.parse.urlencode({
                   "direction": "Arrival", "withLeg": "false", "withCancelled": "true",
                   "withCodeshared": "false", "withCargo": "false", "withPrivate": "false",
                   "withLocation": "false"}))
        res = http_json(url, headers) or {}
        for x in res.get("arrivals", []):
            out.append(parse_adb(x))
        time.sleep(1.5)
    return out


def parse_adb(x):
    mv = x.get("movement") or x.get("departure") or {}
    ap = mv.get("airport", {})
    sched = (mv.get("scheduledTime") or {}).get("local", "")
    actual = ((mv.get("runwayTime") or mv.get("revisedTime") or {}).get("local", ""))
    al = x.get("airline") or {}
    ac = x.get("aircraft") or {}
    return {
        "flight_no": (x.get("number") or "").replace(" ", ""),
        "callsign": x.get("callSign", ""),
        "airline": al.get("name", ""),
        "airline_iata": al.get("iata", ""),
        "origin_iata": ap.get("iata", ""),
        "origin_icao": ap.get("icao", ""),
        "origin_name": ap.get("municipalityName") or ap.get("name", ""),
        "origin_country": ap.get("countryCode", ""),
        "sched_local": sched[:16].replace(" ", "T"),
        "actual_local": actual[:16].replace(" ", "T"),
        "status": x.get("status", ""),
        "aircraft_model": ac.get("model", ""),
        "reg": ac.get("reg", ""),
        "source": "aerodatabox",
    }


# ---------------------------------------------------------------- OpenSky
def opensky_headers():
    cid, sec = os.environ.get("OPENSKY_CLIENT_ID"), os.environ.get("OPENSKY_CLIENT_SECRET")
    if not (cid and sec):
        return {}
    tok = http_json(
        "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token",
        {"Content-Type": "application/x-www-form-urlencoded"},
        urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": cid,
                                "client_secret": sec}).encode())
    return {"Authorization": f"Bearer {tok['access_token']}"}


def fetch_opensky():
    """OpenSky cập nhật dữ liệu sân bay theo lô ban đêm -> lấy 2 ngày gần nhất."""
    h = opensky_headers()
    end = int(time.time())
    begin = end - 2 * 86400
    rows = http_json("https://opensky-network.org/api/flights/arrival?" + urllib.parse.urlencode(
        {"airport": AIRPORT_ICAO, "begin": begin, "end": end}), h) or []
    cache_f = ROOT / "data" / "aircraft_cache.json"
    cache = json.loads(cache_f.read_text()) if cache_f.exists() else {}
    out = []
    for r in rows:
        icao24 = r.get("icao24", "")
        if icao24 and icao24 not in cache:
            meta = http_json(f"https://opensky-network.org/api/metadata/aircraft/icao/{icao24}", h) or {}
            cache[icao24] = {"typecode": meta.get("typecode", ""), "model": meta.get("model", ""),
                             "reg": meta.get("registration", "")}
            time.sleep(0.5)
        meta = cache.get(icao24, {})
        cs = (r.get("callsign") or "").strip()
        al = AIRLINES.get(cs[:3], ["", ""])
        num = cs[3:].lstrip("0") if cs[:3] in AIRLINES else ""
        t = dt.datetime.fromtimestamp(r["lastSeen"], VN_TZ)
        out.append({
            "flight_no": (al[0] + num) if al[0] and num else cs,
            "callsign": cs,
            "airline": al[1], "airline_iata": al[0],
            "origin_iata": "", "origin_icao": r.get("estDepartureAirport") or "",
            "origin_name": r.get("estDepartureAirport") or "",
            "origin_country": "",
            "sched_local": t.strftime("%Y-%m-%dT%H:%M"), "actual_local": t.strftime("%Y-%m-%dT%H:%M"),
            "status": "Arrived",
            "aircraft_model": meta.get("typecode") or meta.get("model", ""),
            "reg": meta.get("reg", ""),
            "source": "opensky",
        })
    cache_f.write_text(json.dumps(cache, ensure_ascii=False, indent=0))
    return [f for f in out if f["callsign"]]


# ---------------------------------------------------------------- Dữ liệu mẫu
def fetch_sample(days=45):
    """Sinh lịch bay giả lập dựa trên các đường bay phổ biến tới CXR (chỉ để demo giao diện)."""
    rnd = random.Random(42)
    routes = [  # (hãng IATA, tên, sân bay đi IATA, ICAO, thành phố, quốc gia, loại máy bay, số chuyến/ngày)
        ("VJ", "Vietjet Air", "HAN", "VVNB", "Hà Nội", "VN", "Airbus A321", 6),
        ("VN", "Vietnam Airlines", "HAN", "VVNB", "Hà Nội", "VN", "Airbus A321", 5),
        ("VJ", "Vietjet Air", "SGN", "VVTS", "TP.HCM", "VN", "Airbus A320", 3),
        ("VN", "Vietnam Airlines", "SGN", "VVTS", "TP.HCM", "VN", "Airbus A321 NEO", 3),
        ("QH", "Bamboo Airways", "HAN", "VVNB", "Hà Nội", "VN", "Airbus A320", 1),
        ("VJ", "Vietjet Air", "HPH", "VVCI", "Hải Phòng", "VN", "Airbus A321", 1),
        ("VU", "Vietravel Airlines", "HAN", "VVNB", "Hà Nội", "VN", "Airbus A321", 1),
        ("VJ", "Vietjet Air", "ICN", "RKSI", "Seoul", "KR", "Airbus A321", 4),
        ("KE", "Korean Air", "ICN", "RKSI", "Seoul", "KR", "Boeing 737-900", 2),
        ("7C", "Jeju Air", "ICN", "RKSI", "Seoul", "KR", "Boeing 737-800", 2),
        ("TW", "T'way Air", "ICN", "RKSI", "Seoul", "KR", "Boeing 737-800", 1),
        ("LJ", "Jin Air", "ICN", "RKSI", "Seoul", "KR", "Boeing 737-800", 1),
        ("BX", "Air Busan", "PUS", "RKPK", "Busan", "KR", "Airbus A321", 1),
        ("VJ", "Vietjet Air", "PUS", "RKPK", "Busan", "KR", "Airbus A321", 1),
        ("SU", "Aeroflot", "SVO", "UUEE", "Moscow", "RU", "Airbus A330-300", 0.3),
        ("ZF", "Azur Air", "OVB", "UNNT", "Novosibirsk", "RU", "Boeing 757-200", 0.3),
        ("KC", "Air Astana", "ALA", "UAAA", "Almaty", "KZ", "Airbus A321 NEO", 0.4),
        ("VJ", "Vietjet Air", "PVG", "ZSPD", "Thượng Hải", "CN", "Airbus A321", 0.6),
        ("VJ", "Vietjet Air", "TPE", "RCTP", "Đài Bắc", "TW", "Airbus A321", 0.5),
        ("VJ", "Vietjet Air", "BOM", "VABB", "Mumbai", "IN", "Airbus A321", 0.3),
    ]
    today = dt.datetime.now(VN_TZ).date()
    out = []
    for d in range(days, -2, -1):
        day = today - dt.timedelta(days=d)
        weekend = day.weekday() >= 4
        for al, aln, iata, icao, city, cc, model, per in routes:
            n = int(per) + (1 if rnd.random() < (per % 1) else 0)
            if weekend and rnd.random() < 0.3:
                n += 1
            for k in range(n):
                hh = rnd.choice(range(6, 24)) if cc == "VN" else rnd.choice([0, 1, 2, 22, 23, 10, 11])
                mm = rnd.choice([0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55])
                t = dt.datetime.combine(day, dt.time(hh, mm))
                fut = t > dt.datetime.now()
                out.append({
                    "flight_no": f"{al}{rnd.randint(100, 999)}", "callsign": "",
                    "airline": aln, "airline_iata": al, "origin_iata": iata, "origin_icao": icao,
                    "origin_name": city, "origin_country": cc,
                    "sched_local": t.strftime("%Y-%m-%dT%H:%M"),
                    "actual_local": "" if fut else (t + dt.timedelta(minutes=rnd.randint(-15, 40))).strftime("%Y-%m-%dT%H:%M"),
                    "status": "Expected" if fut else ("Canceled" if rnd.random() < 0.01 else "Arrived"),
                    "aircraft_model": model, "reg": "", "source": "sample",
                })
    return out


# ---------------------------------------------------------------- Lưu trữ
def flight_key(f):
    return f"{f['sched_local'][:10]}|{f['flight_no'] or f['callsign']}|{f['origin_icao'] or f['origin_iata']}"


def main():
    src = os.environ.get("SOURCE", "").lower()
    key = os.environ.get("RAPIDAPI_KEY", "").strip()
    last_error = ""
    try:
        if src == "sample":
            new, source = fetch_sample(), "sample"
        elif key and src in ("", "aerodatabox"):
            new, source = fetch_aerodatabox(key), "aerodatabox"
        else:
            new, source = fetch_opensky(), "opensky"
    except Exception as e:  # vẫn xuất bản dữ liệu cũ + báo lỗi trên web
        source = "aerodatabox" if key else "opensky"
        new, last_error = [], f"{type(e).__name__}: {e}"
        hint = ("Kiểm tra secret RAPIDAPI_KEY / hạn mức AeroDataBox." if key else
                "OpenSky từ chối truy cập ẩn danh: thêm secret OPENSKY_CLIENT_ID/OPENSKY_CLIENT_SECRET hoặc RAPIDAPI_KEY.")
        last_error += " — " + hint
        print("CẢNH BÁO:", last_error, file=sys.stderr)

    store = json.loads(DATA_FILE.read_text(encoding="utf-8")) if DATA_FILE.exists() else {"flights": []}
    old = store.get("flights", [])
    if source == "sample" or any(f.get("source") == "sample" for f in old) and source != "sample":
        old = []  # không trộn dữ liệu mẫu với dữ liệu thật
    by_key = {flight_key(f): f for f in old}
    for f in new:
        if not f.get("sched_local"):
            continue
        by_key[flight_key(f)] = enrich(f)
    cutoff = (dt.datetime.now(VN_TZ) - dt.timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    flights = sorted((f for f in by_key.values() if f["sched_local"][:10] >= cutoff),
                     key=lambda f: f["sched_local"])
    # tính lại theo cấu hình hiện tại (nếu bạn sửa seats.json)
    flights = [enrich(f) for f in flights]

    official = json.loads((ROOT / "data" / "official_stats.json").read_text(encoding="utf-8"))
    out = {
        "airport": {"iata": AIRPORT_IATA, "icao": AIRPORT_ICAO, "name": "Sân bay quốc tế Cam Ranh"},
        "updated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
        "fetched_this_run": len(new),
        "last_error": last_error,
        "load_factor": SEATS["load_factor"],
        "flights": flights,
        "official_stats": official.get("months", {}),
    }
    DATA_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    WEB_DATA.write_text("window.CXR_DATA = " + json.dumps(out, ensure_ascii=False) + ";\n", encoding="utf-8")
    print(f"[{source}] lấy {len(new)} chuyến, tổng lưu {len(flights)} chuyến -> {DATA_FILE}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # để workflow báo lỗi rõ ràng
        print("LỖI:", e, file=sys.stderr)
        raise
