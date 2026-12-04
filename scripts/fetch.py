#!/usr/bin/env python3
"""天気とニュースを取得して public/data.json を書き出す（標準ライブラリのみ）。

- 天気（現在・今日・明日）: Open-Meteo（APIキー不要・座標指定・世界中OK）
- ニュース                 : RSS / Atom
"""
import json
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, date
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
OUT_DIR = ROOT / "public"
UA = {"User-Agent": "vrc-weather-news/1.1 (GitHub Actions)"}

# WMO weather code -> 日本語
WMO = {
    0: "快晴", 1: "晴れ", 2: "晴れ時々くもり", 3: "くもり",
    45: "霧", 48: "着氷性の霧",
    51: "弱い霧雨", 53: "霧雨", 55: "強い霧雨", 56: "着氷性霧雨", 57: "強い着氷性霧雨",
    61: "小雨", 63: "雨", 65: "大雨", 66: "着氷性の雨", 67: "強い着氷性の雨",
    71: "小雪", 73: "雪", 75: "大雪", 77: "霧雪",
    80: "にわか雨", 81: "強いにわか雨", 82: "激しいにわか雨",
    85: "にわか雪", 86: "強いにわか雪",
    95: "雷雨", 96: "雹を伴う雷雨", 99: "強い雹を伴う雷雨",
}

# アイコン/演出用の共通カテゴリ（WeatherEnvironment.cs と同じ番号）
CLEAR, PARTLY, CLOUDY, FOG, RAIN, SNOW, THUNDER = range(7)


def wmo_category(c: int) -> int:
    if c <= 1: return CLEAR
    if c == 2: return PARTLY
    if c == 3: return CLOUDY
    if c in (45, 48): return FOG
    if 71 <= c <= 77 or c in (85, 86): return SNOW
    if c >= 95: return THUNDER
    if 51 <= c <= 67 or 80 <= c <= 82: return RAIN
    return CLOUDY


def get(url: str, timeout: int = 20) -> bytes:
    url = urllib.parse.quote(url, safe=":/?&=+%")  # 日本語を含むURLも通す
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def to_int(v):
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ Open-Meteo
def fetch_open_meteo(city: dict, tz: str) -> dict:
    q = urllib.parse.urlencode({
        "latitude": city["lat"], "longitude": city["lon"], "timezone": tz,
        "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m,is_day,cloud_cover",
        "hourly": "precipitation_probability,weather_code",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                 "weather_code,wind_speed_10m_max",
        "forecast_days": 3, "wind_speed_unit": "ms",
    })
    return json.loads(get("https://api.open-meteo.com/v1/forecast?" + q))


def tomorrow_from_open_meteo(d: dict, tomorrow: date) -> dict:
    day = d["daily"]
    i = day["time"].index(tomorrow.isoformat())
    # 6時間ごとの降水確率（0-6, 6-12, 12-18, 18-24時）
    pops = [None] * 4
    hourly = d.get("hourly", {})
    for t, p in zip(hourly.get("time", []), hourly.get("precipitation_probability", [])):
        dt = datetime.fromisoformat(t)
        if dt.date() == tomorrow and p is not None:
            k = dt.hour // 6
            pops[k] = p if pops[k] is None else max(pops[k], p)
    code = day["weather_code"][i]
    return {
        "date": tomorrow.isoformat(),
        "desc": WMO.get(code, "不明"),
        "category": wmo_category(code),
        "max": to_int(day["temperature_2m_max"][i]),
        "min": to_int(day["temperature_2m_min"][i]),
        "pop_max": day["precipitation_probability_max"][i],
        "pops": pops,
        "wind_max": round(day["wind_speed_10m_max"][i], 1),
        "source": "Open-Meteo",
    }


# ------------------------------------------------------------------ 気象庁（明日の予報）
# https://www.jma.go.jp/bosai/forecast/data/forecast/{office}.json （非公式・仕様変更の可能性あり）
JMA_NAMES = {
    "100": "晴れ", "101": "晴れ時々くもり", "102": "晴れ一時雨", "103": "晴れ時々雨",
    "104": "晴れ一時雪", "105": "晴れ時々雪", "110": "晴れのち時々くもり", "111": "晴れのちくもり",
    "112": "晴れのち一時雨", "113": "晴れのち時々雨", "114": "晴れのち雨", "115": "晴れのち一時雪",
    "117": "晴れのち雪",
    "200": "くもり", "201": "くもり時々晴れ", "202": "くもり一時雨", "203": "くもり時々雨",
    "204": "くもり一時雪", "205": "くもり時々雪", "206": "くもり一時雨か雪", "207": "くもり時々雨か雪",
    "210": "くもりのち時々晴れ", "211": "くもりのち晴れ", "212": "くもりのち一時雨",
    "213": "くもりのち時々雨", "214": "くもりのち雨", "215": "くもりのち一時雪", "217": "くもりのち雪",
    "218": "くもりのち雨か雪",
    "300": "雨", "301": "雨時々晴れ", "302": "雨時々止む", "303": "雨時々雪", "304": "雨か雪",
    "306": "大雨", "308": "雨で暴風を伴う", "309": "雨一時雪", "311": "雨のち晴れ", "313": "雨のちくもり",
    "314": "雨のち時々雪", "315": "雨のち雪",
    "400": "雪", "401": "雪時々晴れ", "402": "雪時々止む", "403": "雪時々雨", "405": "大雪",
    "406": "風雪強い", "407": "暴風雪", "409": "雪一時雨", "411": "雪のち晴れ", "413": "雪のちくもり",
    "414": "雪のち雨",
}


def jma_category(code: str, text: str) -> int:
    if "雷" in text: return THUNDER
    if "雪" in text: return SNOW
    if "雨" in text or code.startswith("3"): return RAIN
    if "霧" in text or code == "209": return FOG
    if code.startswith("1"):
        return CLEAR if code in ("100", "110", "111") else PARTLY
    return CLOUDY


def jma_pop(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def tomorrow_from_jma(city: dict, tomorrow: date) -> dict:
    office, area = city["jma_office"], city["jma_area"]
    data = json.loads(get(f"https://www.jma.go.jp/bosai/forecast/data/forecast/{office}.json"))
    ts = data[0]["timeSeries"]

    # 天気（コード・文章）
    wa = next(a for a in ts[0]["areas"] if a["area"]["code"] == area)
    idx = next(i for i, t in enumerate(ts[0]["timeDefines"])
               if datetime.fromisoformat(t).date() == tomorrow)
    code = wa["weatherCodes"][idx]
    text = wa["weathers"][idx].replace("　", "")
    desc = JMA_NAMES.get(code, text)

    # 降水確率（6時間ごと）
    pops = [None] * 4
    pa = next(a for a in ts[1]["areas"] if a["area"]["code"] == area)
    for t, p in zip(ts[1]["timeDefines"], pa["pops"]):
        dt = datetime.fromisoformat(t)
        if dt.date() == tomorrow:
            pops[dt.hour // 6] = jma_pop(p)
    valid = [p for p in pops if p is not None]

    # 気温（観測地点名で選ぶ。0時=最低、9時=最高）
    tmin = tmax = None
    point = city.get("jma_point")
    ta = next((a for a in ts[2]["areas"] if a["area"]["name"] == point), ts[2]["areas"][0])
    for t, v in zip(ts[2]["timeDefines"], ta["temps"]):
        dt = datetime.fromisoformat(t)
        if dt.date() == tomorrow and v != "":
            if dt.hour == 0: tmin = to_int(v)
            elif dt.hour == 9: tmax = to_int(v)

    return {
        "date": tomorrow.isoformat(),
        "desc": desc,
        "category": jma_category(code, text),
        "max": tmax,
        "min": tmin,
        "pop_max": max(valid) if valid else None,
        "pops": pops,
        "wind_max": None,
        "source": "JMA",
        "area_name": wa["area"]["name"],
    }


# ------------------------------------------------------------------ 都市ごと
def fetch_city(city: dict, tz: str, tomorrow: date) -> dict:
    om = fetch_open_meteo(city, tz)
    cur, day = om["current"], om["daily"]
    w = {
        "name": city["name"],
        "lat": city["lat"], "lon": city["lon"],
        "dx": city.get("map_dx", 0), "dy": city.get("map_dy", 0),  # 地図上の表示位置の微調整(px)
        "temp": round(cur["temperature_2m"], 1),
        "humidity": cur["relative_humidity_2m"],
        "wind": round(cur["wind_speed_10m"], 1),
        "code": cur["weather_code"],
        "desc": WMO.get(cur["weather_code"], "不明"),
        "category": wmo_category(cur["weather_code"]),
        "is_day": cur.get("is_day", 1),
        "cloud": cur.get("cloud_cover", 0),
        "utc_offset": om.get("utc_offset_seconds", 0),
        "today_max": to_int(day["temperature_2m_max"][0]),
        "today_min": to_int(day["temperature_2m_min"][0]),
        "today_pop": day["precipitation_probability_max"][0],
    }
    tm = tomorrow_from_open_meteo(om, tomorrow)
    if city.get("jma_office"):
        try:
            jm = tomorrow_from_jma(city, tomorrow)
            # 気象庁に無い値は Open-Meteo で補う
            for k in ("max", "min", "pop_max", "wind_max"):
                if jm[k] is None:
                    jm[k] = tm[k]
            jm["pops"] = [j if j is not None else o for j, o in zip(jm["pops"], tm["pops"])]
            tm = jm
        except Exception as e:  # 形式変更・通信失敗 → Open-Meteo にフォールバック
            print(f"WARN: JMA {city['name']}: {e!r}", file=sys.stderr)
    w["tomorrow"] = tm
    # 旧フィールド（互換用）
    w["tomorrow_desc"], w["tomorrow_max"], w["tomorrow_min"] = tm["desc"], tm["max"], tm["min"]
    return w


def fmt(v, unit=""):
    return "-" if v is None else f"{v}{unit}"


def weather_line(w: dict) -> str:
    return (f"<b>{w['name']}</b>  {w['desc']}  {w['temp']}℃  "
            f"<size=80%>最高{fmt(w['today_max'],'°')} / 最低{fmt(w['today_min'],'°')}  "
            f"降水{fmt(w['today_pop'],'%')}  湿度{w['humidity']}%  風{w['wind']}m/s</size>")


def now_line(w: dict) -> str:
    return (f"<b>{w['name']}</b>  {w['desc']}  {w['temp']}℃  "
            f"<size=80%>{fmt(w['today_max'],'°')}/{fmt(w['today_min'],'°')}  降水{fmt(w['today_pop'],'%')}</size>")


def forecast_line(w: dict, compact: bool = False) -> str:
    t = w["tomorrow"]
    if compact:  # 都市が多いときは1都市1行
        return (f"<b>{w['name']}</b>  {t['desc']}  "
                f"<size=80%>{fmt(t['max'],'°')}/{fmt(t['min'],'°')}  降水{fmt(t['pop_max'],'%')}</size>")
    pops = " / ".join(fmt(p, "%") for p in t["pops"])
    wind = f"最大風速 {t['wind_max']}m/s" if t["wind_max"] is not None else ""
    return (f"<b>{w['name']}</b>  {t['desc']}\n"
            f"<size=80%>  最高{fmt(t['max'],'°')} / 最低{fmt(t['min'],'°')}   "
            f"降水確率(0-6-12-18時) {pops}</size>"
            + (f"\n<size=70%>  {wind}</size>" if wind else ""))


def main() -> int:
    tz = CONFIG.get("timezone", "Asia/Tokyo")
    now = datetime.now(ZoneInfo(tz))
    tomorrow = (now + timedelta(days=1)).date()
    errors = []

    weather = []
    for c in CONFIG["cities"]:
        try:
            weather.append(fetch_city(c, tz, tomorrow))
        except Exception as e:
            errors.append(f"weather {c['name']}: {e}")

    spots, dropped = [], []
    scfg = CONFIG.get("spots")
    if scfg:
        try:
            import spots as spots_mod
            spots, serr, dropped = spots_mod.build_all(scfg, OUT_DIR, ROOT / ".cache" / "spots")
            errors += serr
        except Exception as e:
            errors.append(f"spots: {e}")
        for d in dropped:
            print("INFO: 座標が県の範囲外のため除外:", d, file=sys.stderr)

    contribute = {}
    ccfg = CONFIG.get("contribute")
    if ccfg:
        contribute = {k: ccfg.get(k, "") for k in ("title", "text", "url_food", "url_sight")}
        for kind in ("food", "sight"):
            u = ccfg.get("url_" + kind)
            if not u:
                continue
            try:
                import spots as spots_mod
                (OUT_DIR / "img").mkdir(parents=True, exist_ok=True)
                spots_mod.qr_image(u).save(OUT_DIR / "img" / f"contribute_{kind}.jpg", "JPEG", quality=90)
            except Exception as e:
                errors.append(f"contribute qr {kind}: {e}")

    wd = "月火水木金土日"[tomorrow.weekday()]
    credit = "Weather data by Open-Meteo.com (CC BY 4.0)"
    spot_credit = "スポット: 作者のGoogleマイマップ / 地図・航空写真: 地理院タイル(国土地理院・淡色地図ほか) / 写真: 投稿者・Wikimedia Commons・Mapillary"
    if any(w["tomorrow"]["source"] == "JMA" for w in weather):
        credit = "明日の予報: 気象庁 / 現在の天気: Open-Meteo.com (CC BY 4.0) / 地図: 地球地図日本"

    data = {
        "updated": now.strftime("%Y-%m-%d %H:%M"),
        "updated_unix": int(now.timestamp()),
        "tomorrow_date": tomorrow.isoformat(),
        "weather": weather,
        "weather_text": "\n".join(weather_line(w) for w in weather) or "天気を取得できませんでした",
        "list_now": "\n".join(now_line(w) for w in weather) or "天気を取得できませんでした",
        "list_tomorrow": "\n".join(forecast_line(w, True) for w in weather) or "予報を取得できませんでした",
        "forecast_title": f"明日 {tomorrow.month}/{tomorrow.day}({wd}) の天気",
        "forecast_text": "\n".join(forecast_line(w, len(weather) > 5) for w in weather) or "予報を取得できませんでした",
        "credit": credit,
        "errors": errors,
    }

    OUT_DIR.mkdir(exist_ok=True)
    # スポットは件数が多くて重いので、天気(data.json)とは別ファイルにする
    spots_data = {
        "updated": data["updated"],
        "spots": spots,
        "contribute": contribute,
        "spot_credit": spot_credit,
        "map": spots_mod.map_info(len(spots)),
    }
    (OUT_DIR / "spots.json").write_text(json.dumps(spots_data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (OUT_DIR / "data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    (OUT_DIR / "index.html").write_text(
        '<meta charset="utf-8"><p>VRChat weather/news feed: <a href="data.json">data.json</a> / <a href="spots.json">spots.json</a></p>',
        encoding="utf-8")
    for e in errors:
        print("WARN:", e, file=sys.stderr)
    print(f"wrote data.json: {len(weather)} cities, {len(spots)} spots")
    return 1 if not weather and not spots else 0


if __name__ == "__main__":
    sys.exit(main())
