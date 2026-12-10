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
WEB_DATA = ROOT / "web" / "data.js"
AIRPORT_ICAO, AIRPORT_IATA = "VVCR", "CXR"
VN_TZ = dt.timezone(dt.timedelta(hours=7))
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "1500"))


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
RATELIMIT = {}  # header hạn mức RapidAPI của lần gọi gần nhất (x-ratelimit-*)


def http_json(url, headers=None, data=None, retries=3):
    for i in range(retries):
        try:
            h = {"User-Agent": "cxr-arrivals/1.0 (+https://github.com)", "Accept": "application/json"}
            h.update(headers or {})
            req = urllib.request.Request(url, headers=h, data=data)
            with urllib.request.urlopen(req, timeout=60) as r:
                rl = {k.lower(): v for k, v in r.headers.items() if k.lower().startswith("x-ratelimit")}
                if rl:
                    RATELIMIT.clear(); RATELIMIT.update(rl)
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
ADB_HOST = "aerodatabox.p.rapidapi.com"


ADB_CALLS = 0  # số lần gọi AeroDataBox trong lần chạy này (mỗi lần = 2 điểm hạn mức)


def adb_window(key, a, b):
    """Gọi FIDS cho 1 khung giờ (tối đa 12h, giờ địa phương)."""
    headers = {"X-RapidAPI-Key": key, "X-RapidAPI-Host": ADB_HOST}
    url = (f"https://{ADB_HOST}/flights/airports/icao/{AIRPORT_ICAO}/"
           f"{a:%Y-%m-%dT%H:%M}/{b:%Y-%m-%dT%H:%M}?" + urllib.parse.urlencode({
               "direction": "Arrival", "withLeg": "false", "withCancelled": "true",
               "withCodeshared": "false", "withCargo": "false", "withPrivate": "false",
               "withLocation": "false"}))
    global ADB_CALLS
    ADB_CALLS += 1
    res = http_json(url, headers) or {}
    time.sleep(1.2)
    return [parse_adb(x) for x in res.get("arrivals", [])]


def fetch_aerodatabox(key):
    now = dt.datetime.now(VN_TZ).replace(second=0, microsecond=0, tzinfo=None)
    past_h = int(os.environ.get("ADB_PAST_HOURS", "12"))
    future_h = int(os.environ.get("ADB_FUTURE_HOURS", "12"))
    t, end, out = now - dt.timedelta(hours=past_h), now + dt.timedelta(hours=future_h), []
    while t < end:  # API giới hạn tối đa 12h mỗi lần gọi
        t2 = min(t + dt.timedelta(hours=12), end)
        out += adb_window(key, t, t2)
        t = t2
    return out


def fetch_day(key, day):
    """Lấy trọn 1 ngày quá khứ: 2 lần gọi (00:00-11:59, 12:00-23:59)."""
    d0 = dt.datetime.combine(day, dt.time(0, 0))
    return (adb_window(key, d0, d0 + dt.timedelta(hours=11, minutes=59)) +
            adb_window(key, d0 + dt.timedelta(hours=12), d0 + dt.timedelta(hours=23, minutes=59)))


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
def fetch_sample(days=int(os.environ.get("SAMPLE_DAYS", "45"))):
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


# ---------------------------------------------------------------- Lưu trữ theo tháng
MONTH_DIR = ROOT / "data" / "flights"
STATE_FILE = ROOT / "data" / "backfill_state.json"


def load_store():
    flights = []
    old_file = ROOT / "data" / "flights.json"  # định dạng cũ (1 file)
    if old_file.exists():
        flights += json.loads(old_file.read_text(encoding="utf-8")).get("flights", [])
        old_file.unlink()
    if MONTH_DIR.exists():
        for p in sorted(MONTH_DIR.glob("*.json")):
            flights += json.loads(p.read_text(encoding="utf-8"))
    return flights


def save_store(flights):
    MONTH_DIR.mkdir(parents=True, exist_ok=True)
    by_month = {}
    for f in flights:
        by_month.setdefault(f["sched_local"][:7], []).append(f)
    for p in MONTH_DIR.glob("*.json"):
        if p.stem not in by_month:
            p.unlink()
    for m, fs in by_month.items():
        p = MONTH_DIR / f"{m}.json"
        txt = "[\n" + ",\n".join(json.dumps(f, ensure_ascii=False, sort_keys=True) for f in fs) + "\n]\n"
        if not p.exists() or p.read_text(encoding="utf-8") != txt:  # chỉ ghi tháng thay đổi
            p.write_text(txt, encoding="utf-8")


def run_backfill(key, merge):
    """Lấy dữ liệu quá khứ lùi dần từ hôm qua về BACKFILL_FROM, tối đa BACKFILL_DAYS ngày/lần chạy."""
    n = int(os.environ.get("BACKFILL_DAYS", "0") or 0)
    cfg = os.environ.get("BACKFILL_FROM", "2025-01-01")
    today = dt.datetime.now(VN_TZ).date()
    # AeroDataBox chỉ trả dữ liệu trong 365 ngày gần nhất -> không gọi (tốn điểm) cho ngày cũ hơn
    start = max(dt.date.fromisoformat(cfg), today - dt.timedelta(days=int(os.environ.get("ADB_MAX_HISTORY_DAYS", "364"))))
    st = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    if st.get("config_from", st.get("from")) != cfg:  # tương thích file trạng thái cũ
        st = {"config_from": cfg, "next_day": (today - dt.timedelta(days=1)).isoformat(), "days_done": 0, "flights": 0}
    st["from"], st["config_from"] = start.isoformat(), cfg
    if n <= 0 or not key:
        return st, ""
    # Giữ hạn mức tháng: chừa đủ điểm cho các lần cập nhật định kỳ còn lại trong tháng,
    # phần dư mới dùng lấy dữ liệu cũ (mỗi ngày quá khứ = 2 lần gọi = 4 điểm).
    budget = int(os.environ.get("ADB_MONTHLY_UNITS", "380"))
    per_call, runs_per_day = 2, int(os.environ.get("ADB_RUNS_PER_DAY", "3"))
    month = today.strftime("%Y-%m")
    use = st.get("usage") or {}
    if use.get("month") != month:  # tháng mới: ước lượng phần đã dùng từ đầu tháng
        use = {"month": month, "units": (today.day - 1) * runs_per_day * per_call}
    use["units"] += ADB_CALLS * per_call  # lần cập nhật định kỳ vừa chạy
    nxt = (today.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    reserve = ((nxt - today).days * runs_per_day - 1) * per_call
    spare = budget - use["units"] - reserve
    # Nếu RapidAPI trả về số điểm còn lại và thời điểm reset thật thì dùng số đó (chính xác hơn ước lượng)
    rem, rst = RATELIMIT.get("x-ratelimit-api-units-remaining"), RATELIMIT.get("x-ratelimit-api-units-reset")
    if rem and rst:
        runs_left = int(int(rst) / 86400 * runs_per_day) + 1
        spare = int(rem) - runs_left * per_call - int(os.environ.get("ADB_SAFETY_UNITS", "10"))
        use["remaining"], use["reset_days"] = int(rem), round(int(rst) / 86400, 1)
    n = max(0, min(n, spare // (2 * per_call)))
    st["usage"] = use
    day, err = dt.date.fromisoformat(st["next_day"]), ""
    for _ in range(n):
        if day < start:
            break
        try:
            got = fetch_day(key, day)
        except Exception as e:
            err = f"Dừng lấy dữ liệu cũ tại ngày {day}: {type(e).__name__}: {e} (có thể đã hết hạn mức tháng)"
            print("CẢNH BÁO:", err, file=sys.stderr)
            break
        merge(got)
        use["units"] += 2 * per_call
        st["days_done"] += 1
        st["flights"] += len(got)
        print(f"  backfill {day}: {len(got)} chuyến")
        day -= dt.timedelta(days=1)
    st["next_day"] = day.isoformat()
    st["done"] = day < start
    STATE_FILE.write_text(json.dumps(st, indent=1))
    return st, err


# ---------------------------------------------------------------- Dữ liệu cho web (gọn)
def build_web(flights, meta, detail_days=60):
    """Tổng hợp theo ngày × nơi đi × hãng × loại máy bay để web nhẹ; chi tiết chỉ giữ N ngày gần nhất."""
    origins, airlines, aircraft = {}, {}, {}
    def idx(d, k, v):
        if k not in d:
            d[k] = (len(d), v)
        return d[k][0]
    agg = {}
    for f in flights:
        oi = idx(origins, f["origin_icao"] or f["origin_iata"] or f["origin_name"],
                 [f["origin_iata"], f["origin_icao"], f["origin_name"], f["origin_country"], f["origin_country_name"]])
        ai = idx(airlines, f["airline"] or f["airline_iata"], [f["airline"] or f["airline_iata"] or "Không rõ", f["airline_iata"]])
        ki = idx(aircraft, f"{f['aircraft_model']}|{f['seats']}", [f["aircraft_model"] or "Không rõ", f["seats"]])
        k = (f["sched_local"][:10], oi, ai, ki, int(f["international"]))
        a = agg.setdefault(k, [0, 0, 0])
        if f["est_pax"]:
            a[0] += 1
            a[1] += f["est_pax"]
        else:
            a[2] += 1
    cutoff = (dt.datetime.now(VN_TZ).date() - dt.timedelta(days=detail_days)).isoformat()
    keep = ["sched_local", "actual_local", "flight_no", "airline", "airline_iata", "origin_name", "origin_iata",
            "origin_icao", "origin_country", "origin_country_name", "international", "aircraft_model", "reg",
            "status", "seats", "load_factor", "est_pax"]
    detail = [{k: f.get(k) for k in keep} for f in flights if f["sched_local"][:10] >= cutoff]
    srt = lambda d: [v for _, v in sorted(d.values())]
    return {**meta, "origins": srt(origins), "airlines": srt(airlines), "aircraft": srt(aircraft),
            "agg": [[*k, *v] for k, v in sorted(agg.items())], "flights": detail, "detail_from": cutoff}


def main():
    src = os.environ.get("SOURCE", "").lower()
    key = os.environ.get("RAPIDAPI_KEY", "").strip()
    old = load_store()
    if src == "sample" or (any(f.get("source") == "sample" for f in old) and src != "sample"):
        old = []  # không trộn dữ liệu mẫu với dữ liệu thật
    by_key = {flight_key(f): f for f in old}

    def merge(new):
        for f in new:
            if f.get("sched_local"):
                by_key[flight_key(f)] = enrich(f)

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
    merge(new)
    backfill, bf_err = run_backfill(key if source == "aerodatabox" else "", merge)

    cutoff = (dt.datetime.now(VN_TZ) - dt.timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    flights = sorted((enrich(f) for f in by_key.values() if f["sched_local"][:10] >= cutoff),
                     key=lambda f: (f["sched_local"], f["flight_no"]))
    save_store(flights)

    official = json.loads((ROOT / "data" / "official_stats.json").read_text(encoding="utf-8"))
    meta = {
        "airport": {"iata": AIRPORT_IATA, "icao": AIRPORT_ICAO, "name": "Sân bay quốc tế Cam Ranh"},
        "updated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
        "fetched_this_run": len(new),
        "last_error": last_error,
        "backfill": {**backfill, "error": bf_err},
        "quota": dict(RATELIMIT),
        "load_factor": SEATS["load_factor"],
        "official_stats": official.get("months", {}),
        "official_periods": official.get("periods", []),
        "airport_stats": official.get("airport", []),
    }
    web = build_web(flights, meta)
    WEB_DATA.write_text("window.CXR_DATA = " + json.dumps(web, ensure_ascii=False, separators=(",", ":")) + ";\n",
                        encoding="utf-8")
    print("Hạn mức RapidAPI:", json.dumps(RATELIMIT))
    print(f"[{source}] lấy {len(new)} chuyến mới, tổng lưu {len(flights)} chuyến, "
          f"{len(web['agg'])} dòng tổng hợp, web/data.js {WEB_DATA.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
