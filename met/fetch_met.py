#!/usr/bin/env python3
"""
جلب توقعات MET Norway لمدن الجزائر وكتابتها في met.json
بنفس شكل الأيام والساعات الذي كان يبنيه الـ Worker (buildDays) حرفياً،
حتى يبقى دمج ARPEGE والواجهة كما هما.

الاستعمال:
    python met/fetch_met.py --out data/met.json

المصدر: MET Norway (CC BY 4.0). لا مكتبات خارجية.
"""
import argparse
import json
import math
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

MET_USER_AGENT = "meteo-algeria/1.0 (meteo.algeria1@gmail.com)"
MET_URL = "https://api.met.no/weatherapi/locationforecast/2.0/complete"
TZ_OFFSET_MS = 3600000  # الجزائر UTC+1 طوال السنة

CITIES = [
    ("الجزائر", 36.7538, 3.0588), ("تنس", 36.5104, 1.3083), ("وهران", 35.6971, -0.6308),
    ("قسنطينة", 36.365, 6.6147), ("تيارت", 35.3711, 1.317), ("جيجل", 36.8206, 5.7667),
    ("عنابة", 36.9, 7.7667), ("تلمسان", 34.8783, -1.315), ("بشار", 31.6167, -2.2167),
    ("تندوف", 27.6711, -8.1474), ("أدرار", 27.8742, -0.2939), ("تمنراست", 22.785, 5.5228),
    ("جانت", 24.5533, 9.4858), ("إليزي", 26.4833, 8.4667), ("ورقلة", 31.9493, 5.325),
    ("المنيعة", 30.5811, 2.8836), ("الوادي", 33.3683, 6.8674), ("سطيف", 36.1911, 5.4137),
    ("الجلفة", 34.6667, 3.25), ("عين صالح", 27.195, 2.4833), ("عين قزام", 19.5686, 5.7722),
    ("برج باجي مختار", 21.3283, 0.9432),
]


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------- أدوات تطابق سلوك جافاسكربت ----------------
def js_round(x):
    return math.floor(x + 0.5)  # Math.round


def r1(v):
    return None if v is None else js_round(v * 10) / 10


def total(a):
    s = 0.0
    for x in a:  # جمع بسيط من اليسار كما في reduce (بدل sum المعوَّض)
        s += x
    return s


def mean(a):
    return total(a) / len(a) if a else None


def vmax(a):
    return max(a) if a else None


def vmin(a):
    return min(a) if a else None


def apparent_temp(t, rh, ws):
    if t is None or rh is None or ws is None:
        return None
    e = (rh / 100) * 6.105 * math.exp((17.27 * t) / (237.7 + t))
    return t + 0.33 * e - 0.7 * ws - 4.0


def local_keys(now_ms):
    out = []
    for o in range(3):
        ms = now_ms + TZ_OFFSET_MS + o * 86400000
        out.append(datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d"))
    return out


# ---------------- ربط رموز MET بأسماء الأيقونات ----------------
def map_symbol(code):
    if not code:
        return "cloudy"
    night = code.endswith("_night")
    base = code
    for suf in ("_day", "_night", "_polartwilight"):
        if base.endswith(suf):
            base = base[: -len(suf)]
            break
    dn = "night" if night else "day"
    thunder = "andthunder" in base
    b = base.replace("andthunder", "")
    for pre in ("light", "heavy"):
        if b.startswith(pre):
            b = b[len(pre):]
            break
    shower = b.endswith("showers")
    kind = b.replace("showers", "")
    if kind == "clearsky":
        return "clear-night" if night else "clear-day"
    if kind in ("fair", "partlycloudy"):
        return f"partly-cloudy-{dn}"
    if kind == "cloudy":
        return "cloudy"
    if kind == "fog":
        return "fog"
    if kind == "rain":
        if thunder:
            return f"thunder-showers-{dn}" if shower else "thunder-rain"
        return f"showers-{dn}" if shower else "rain"
    if kind == "sleet":
        return "sleet"
    if kind == "snow":
        return f"snow-showers-{dn}" if shower else "snow"
    return "cloudy"


def severity(icon):
    s = icon or ""
    if "thunder" in s:
        return 100
    if "hail" in s:
        return 90
    if "snow" in s:
        return 70
    if "sleet" in s:
        return 65
    if "rain" in s or "showers" in s:
        return 50
    if s == "fog":
        return 30
    if s == "cloudy":
        return 20
    if "partly-cloudy" in s:
        return 10
    return 0


def day_icon(items):
    def norm(ic):
        s = str(ic if ic else "cloudy")
        return s[: -len("-night")] + "-day" if s.endswith("-night") else s

    day = [e for e in items if 7 <= e["hour"] <= 19]
    pool = day if day else items
    cnt = {}
    for e in pool:
        ic = norm(e["icon"])
        cnt[ic] = cnt.get(ic, 0) + 1
    icon, sev = None, -1
    for ic in cnt:
        sv = severity(ic)
        need = 1 if sv >= 100 else 2
        if cnt[ic] >= need and sv > sev:
            sev, icon = sv, ic
    if not icon:
        icon = sorted(cnt.items(), key=lambda kv: -kv[1])[0][0]
    return icon


def _dget(blk, key):
    if blk is None:
        return None
    det = blk.get("details")
    if det is None:
        return None
    return det.get(key)


def _first(*vals):
    for v in vals:
        if v is not None:
            return v
    return None


# ---------------- تحويل استجابة MET إلى days ----------------
def build_days(met_json, now_ms):
    keys = local_keys(now_ms)
    series = ((met_json or {}).get("properties") or {}).get("timeseries") or []
    by_day = {k: [] for k in keys}

    for ts in series:
        t = datetime.strptime(ts["time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        local = datetime.fromtimestamp(t.timestamp() + TZ_OFFSET_MS / 1000, tz=timezone.utc)
        key = local.strftime("%Y-%m-%d")
        if key not in by_day:
            continue
        d = ts.get("data") or {}
        inst = (d.get("instant") or {}).get("details") or {}
        n1, n6, n12 = d.get("next_1_hours"), d.get("next_6_hours"), d.get("next_12_hours")
        step = 1 if n1 is not None else 6
        blk = n1 if n1 is not None else (n6 if n6 is not None else n12)
        if n1 is not None:
            amount = _dget(n1, "precipitation_amount")
        elif n6 is not None and n6.get("details") is not None:
            amount = n6["details"].get("precipitation_amount")
        else:
            amount = 0
        prob = _first(_dget(n1, "probability_of_precipitation"),
                      _dget(n6, "probability_of_precipitation"),
                      _dget(n12, "probability_of_precipitation"))
        thunder_prob = _first(_dget(n1, "probability_of_thunder"),
                              _dget(n6, "probability_of_thunder"), 0)
        sym = None
        if blk is not None and blk.get("summary") is not None:
            sym = blk["summary"].get("symbol_code")
        by_day[key].append({
            "hour": local.hour,
            "temp": inst.get("air_temperature"),
            "rh": inst.get("relative_humidity"),
            "wsMs": inst.get("wind_speed"),
            "gustMs": inst.get("wind_speed_of_gust"),
            "dir": inst.get("wind_from_direction"),
            "cc": inst.get("cloud_area_fraction"),
            "pres": inst.get("air_pressure_at_sea_level"),
            "amount": amount or 0,
            "step": step,
            "prob": prob,
            "thunderProb": thunder_prob,
            "icon": map_symbol(sym),
        })

    days = []
    for k in keys:
        E = by_day[k]
        if not E:
            continue
        temps = [e["temp"] for e in E if e["temp"] is not None]
        feels = [f for f in (apparent_temp(e["temp"], e["rh"], e["wsMs"]) for e in E) if f is not None]
        ws = [e["wsMs"] * 3.6 for e in E if e["wsMs"] is not None]
        gusts = []
        for e in E:
            if e["gustMs"] is not None:
                gusts.append(e["gustMs"] * 3.6)
            elif e["wsMs"] is not None:
                gusts.append(e["wsMs"] * 3.6)
        sx = sy = 0.0
        for e in E:
            if e["dir"] is None or e["wsMs"] is None:
                continue
            a = (e["dir"] * math.pi) / 180
            sx += math.sin(a) * e["wsMs"]
            sy += math.cos(a) * e["wsMs"]
        winddir = (js_round(math.atan2(sx, sy) * 180 / math.pi) + 360) % 360 if ws else 0

        icon = day_icon(E)
        hours = []
        for e in E:
            hours.append({
                "datetime": str(e["hour"]).zfill(2) + ":00:00",
                "temp": e["temp"],
                "feels": r1(apparent_temp(e["temp"], e["rh"], e["wsMs"])),
                "precip": r1(e["amount"] / e["step"]),
                "precipprob": e["prob"],
                "icon": e["icon"],
                "cloudcover": e["cc"],
                "severerisk": e["thunderProb"],
                "windspeed": r1(e["wsMs"] * 3.6) if e["wsMs"] is not None else None,
                "windgust": r1(e["gustMs"] * 3.6) if e["gustMs"] is not None else None,
            })
        days.append({
            "datetime": k,
            "icon": icon,
            "tempmax": r1(vmax(temps)),
            "tempmin": r1(vmin(temps)),
            "temp": r1(mean(temps)),
            "feelslikemax": r1(vmax(feels)),
            "feelslikemin": r1(vmin(feels)),
            "humidity": r1(mean([e["rh"] for e in E if e["rh"] is not None])),
            "precip": r1(total([e["amount"] for e in E])),
            "precipprob": vmax([e["prob"] for e in E if e["prob"] is not None]),
            "windspeed": r1(mean(ws)),
            "windgust": r1(vmax(gusts)),
            "winddir": winddir,
            "pressure": r1(mean([e["pres"] for e in E if e["pres"] is not None])),
            "cloudcover": r1(mean([e["cc"] for e in E if e["cc"] is not None])),
            "hours": hours,
        })
    return days


# ---------------- الجلب ----------------
def fetch_city(lat, lon):
    url = f"{MET_URL}?lat={lat:.4f}&lon={lon:.4f}"
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": MET_USER_AGENT, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (429, 500, 502, 503, 504):
                break
        except Exception as e:
            last = e
        time.sleep(2 * (attempt + 1))
    raise last


def build_payload(now_ms, fetcher=fetch_city, pause=0.3):
    cities = {}
    for name, lat, lon in CITIES:
        try:
            days = build_days(fetcher(lat, lon), now_ms)
            if days:
                cities[name] = days
        except Exception as e:
            log(f"فشل {name}: {e}")
        if pause:
            time.sleep(pause)  # لطفاً بخوادم MET
    return {
        "generated": now_ms,
        "day0": local_keys(now_ms)[0],
        "source": "MET Norway (CC BY 4.0)",
        "cities": cities,
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="met.json")
    a = ap.parse_args()
    payload = build_payload(int(time.time() * 1000))
    if not payload["cities"]:
        sys.exit("لا بيانات")
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    log(f"كُتب {a.out}: {len(payload['cities'])} مدينة من {len(CITIES)}")
