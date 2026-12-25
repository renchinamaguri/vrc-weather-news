"""Googleマイマップ(公開)のスポット一覧 → data.json 用データ + 画像(写真/地理院地図 + QR)。

画像は 520x200 の1枚: 左 320x200 = 写真(Wikimedia Commons) か 国土地理院の地図、右 200x200 = Googleマップへ飛ぶQR。
Google の地図・写真は保存せず、リンクとQRだけでつなぐ。
"""
import hashlib
import html
import io
import json
import math
import re
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

UA = {"User-Agent": "vrc-weather-news/2.0 (GitHub Actions; hobby VRChat world)"}
PHOTO_W, PHOTO_H, QR_W = 320, 200, 200
TEX_W = PHOTO_W + QR_W
GSI_LAYERS = {  # 種類: (URL, ズーム, 出典の表記)
    "std": ("https://cyberjapandata.gsi.go.jp/xyz/std/{z}/{x}/{y}.png", 16, "地図: 地理院タイル 標準地図(国土地理院)"),
    "photo": ("https://cyberjapandata.gsi.go.jp/xyz/seamlessphoto/{z}/{x}/{y}.jpg", 16, "航空写真: 地理院タイル 全国最新写真(国土地理院)"),
}
IMG_VERSION = "v5"  # 画像の作り方を変えたら上げる(キャッシュを作り直す)
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
OK_LICENSES = ("cc by", "cc0", "public domain", "pd", "cc-by")

# 県ごとのおおよその範囲(緯度min, 緯度max, 経度min, 経度max)。範囲外の座標ミスを除外する
PREF_BOX = {
    "新潟": (36.7, 38.6, 137.6, 139.95),
    "富山": (36.25, 37.0, 136.7, 137.8),
    "石川": (36.05, 37.6, 136.2, 137.4),
    "福井": (35.3, 36.3, 135.4, 136.9),
}
GENRES = [
    ("ラーメン", ("ラーメン", "らーめん", "中華そば", "拉麺", "麺家", "ブラック")),
    ("そば・うどん", ("そば", "蕎麦", "うどん", "へぎ")),
    ("カレー", ("カレー",)),
    ("寿司・海鮮", ("寿司", "鮨", "海鮮", "回転", "魚", "のどぐろ", "カニ", "蟹", "刺身")),
    ("カフェ・甘味", ("カフェ", "珈琲", "コーヒー", "喫茶", "スイーツ", "パン", "ケーキ", "甘味", "ジェラート")),
    ("居酒屋・定食", ("居酒屋", "定食", "食堂", "酒", "焼肉", "焼鳥", "とんかつ", "カツ")),
]


def _http(url: str, timeout: int = 25, headers: dict = None) -> bytes:
    url = urllib.parse.quote(url, safe=":/?&=+%|,@#")
    req = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _pip(mod: str, pkg: str):
    try:
        return __import__(mod)
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", pkg], check=True)
        return __import__(mod)


def _text(s: str, limit: int) -> str:
    s = re.sub(r"<br\s*/?>", "\n", s or "", flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t　]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s).strip()
    s = re.sub(r"\s*\n\s*", " / ", s)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def parse_kml(data: bytes, kind: str) -> list:
    root = ET.fromstring(data)
    out = []
    for folder in root.iter():
        if not folder.tag.endswith("}Folder") and not folder.tag.endswith("Folder"):
            continue
        fname = ""
        for ch in folder:
            if ch.tag.endswith("}name") or ch.tag == "name":
                fname = (ch.text or "").strip()
                break
        if any(w in fname for w in ("下書き", "非公開")):
            continue   # 名前に「下書き」「非公開」が入ったレイヤーはボードに出さない
        pref = next((p for p in PREF_BOX if p in fname), "")
        for pm in folder:
            if not (pm.tag.endswith("}Placemark") or pm.tag == "Placemark"):
                continue
            name = desc = coords = media = ""
            for el in pm.iter():
                t = el.tag.split("}")[-1]
                if t == "name" and not name:
                    name = (el.text or "").strip()
                elif t == "description" and not desc:
                    desc = el.text or ""
                elif t == "coordinates" and not coords:
                    coords = (el.text or "").strip()
                elif t == "Data" and el.get("name") == "gx_media_links":
                    v = next((c.text for c in el if c.tag.split("}")[-1] == "value"), "") or ""
                    media = v.split()[0] if v.split() else ""
            if not name or not coords:
                continue
            try:
                lon, lat = (float(x) for x in coords.split()[0].split(",")[:2])
            except ValueError:
                continue  # Point 以外(線・面)は対象外
            out.append({"kind": kind, "pref": pref, "name": name, "desc": _text(desc, 300),
                        "lat": lat, "lon": lon, "media": media})
    return out


def clean(spots: list) -> tuple:
    """県の範囲外の座標を除き、同名・同座標の重複をまとめる。"""
    ok, dropped, seen = [], [], {}
    for s in spots:
        box = PREF_BOX.get(s["pref"])
        if not box or not (box[0] <= s["lat"] <= box[1] and box[2] <= s["lon"] <= box[3]):
            dropped.append(f"{s['kind']}:{s['pref']}:{s['name']}")
            continue
        key = (s["kind"], s["pref"], s["name"], round(s["lat"], 3), round(s["lon"], 3))
        if key in seen:
            if len(s["desc"]) > len(seen[key]["desc"]):
                seen[key]["desc"] = s["desc"]
            continue
        seen[key] = s
        ok.append(s)
    return ok, dropped


def genre_of(s: dict) -> str:
    if s["kind"] != "food":
        return ""
    t = s["name"] + s["desc"]
    for g, kws in GENRES:
        if any(k in t for k in kws):
            return g
    return "その他"


def maps_url(s: dict) -> str:
    if s.get("url"):
        return s["url"]
    return f"https://www.google.com/maps/search/?api=1&query={s['lat']:.6f},{s['lon']:.6f}"


# ---------- 画像 ----------
def _cover(img, w, h):
    from PIL import Image
    r = max(w / img.width, h / img.height)
    im = img.resize((max(1, round(img.width * r)), max(1, round(img.height * r))), Image.LANCZOS)
    l, t = (im.width - w) // 2, (im.height - h) // 2
    return im.crop((l, t, l + w, t + h))


def gsi_map(lat: float, lon: float, fetch=_http, layer: str = "std", marker: bool = True):
    """国土地理院のタイル(標準地図/航空写真)を並べて 320x200 を切り出し、中央にピンを描く。"""
    from PIL import Image, ImageDraw, ImageFilter
    url, z, _ = GSI_LAYERS[layer]
    n = 2 ** z
    fx = (lon + 180.0) / 360.0 * n
    fy = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    cx, cy = fx * 256, fy * 256
    x0, y0 = int((cx - PHOTO_W / 2) // 256), int((cy - PHOTO_H / 2) // 256)
    x1, y1 = int((cx + PHOTO_W / 2) // 256), int((cy + PHOTO_H / 2) // 256)
    canvas = Image.new("RGB", ((x1 - x0 + 1) * 256, (y1 - y0 + 1) * 256), (235, 235, 235))
    for tx in range(x0, x1 + 1):
        for ty in range(y0, y1 + 1):
            try:
                tile = Image.open(io.BytesIO(fetch(url.format(z=z, x=tx, y=ty)))).convert("RGB")
                canvas.paste(tile, ((tx - x0) * 256, (ty - y0) * 256))
            except Exception:
                pass
            time.sleep(0.05)
    px, py = cx - x0 * 256, cy - y0 * 256
    left, top = int(px - PHOTO_W / 2), int(py - PHOTO_H / 2)
    im = canvas.crop((left, top, left + PHOTO_W, top + PHOTO_H)).convert("RGBA")
    if not marker:
        return im.convert("RGB")
    # ピン(影つき): 先端が中心に来るしずく形
    cxp, cyp = PHOTO_W // 2, PHOTO_H // 2
    sh = Image.new("RGBA", im.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).ellipse((cxp - 10, cyp - 4, cxp + 10, cyp + 4), fill=(0, 0, 0, 120))
    im = Image.alpha_composite(im, sh.filter(ImageFilter.GaussianBlur(3)))
    d = ImageDraw.Draw(im)
    d.polygon([(cxp - 13, cyp - 30), (cxp + 13, cyp - 30), (cxp, cyp)], fill=(225, 45, 45, 255))
    d.ellipse((cxp - 17, cyp - 50, cxp + 17, cyp - 16), fill=(225, 45, 45, 255), outline=(255, 255, 255, 255), width=3)
    d.ellipse((cxp - 6, cyp - 39, cxp + 6, cyp - 27), fill=(255, 255, 255, 255))
    return im.convert("RGB")


def _pick_commons(titles: list, fetch, must_have: str = "", min_ratio: float = 1.2):
    """候補ファイルのうち、自由なライセンスの横長JPEGを1枚選ぶ。must_have があればタイトルか説明に含まれるものだけ。"""
    from PIL import Image
    if not titles:
        return None
    q = {"action": "query", "titles": "|".join(titles), "prop": "imageinfo", "iiprop": "url|extmetadata|size|mime",
         "iiurlwidth": 640, "format": "json"}
    pages = json.loads(fetch(COMMONS_API + "?" + urllib.parse.urlencode(q))).get("query", {}).get("pages", {})
    order = {t: i for i, t in enumerate(titles)}
    for p in sorted(pages.values(), key=lambda p: order.get(p.get("title"), 99)):
        ii = (p.get("imageinfo") or [{}])[0]
        if ii.get("mime") != "image/jpeg" or ii.get("width", 0) < ii.get("height", 1) * min_ratio:
            continue
        md = ii.get("extmetadata", {})
        lic = (md.get("LicenseShortName", {}).get("value") or "").lower()
        if not lic.startswith(OK_LICENSES):
            continue
        if must_have:
            hay = p.get("title", "") + _text(md.get("ImageDescription", {}).get("value", ""), 300)
            if must_have not in hay:
                continue
        artist = _text(md.get("Artist", {}).get("value", ""), 30) or "Wikimedia Commons"
        try:
            img = Image.open(io.BytesIO(fetch(ii["thumburl"]))).convert("RGB")
        except Exception:
            continue
        return _cover(img, PHOTO_W, PHOTO_H), f"{artist} / {md['LicenseShortName']['value']} (Wikimedia Commons)"
    return None


def _km(lat1, lon1, lat2, lon2) -> float:
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def wikidata_photo(lat: float, lon: float, name: str, fetch=_http):
    """Wikidata で名前から該当の項目を探し、座標が近い(2km以内)ものの代表画像(P18)を使う。"""
    key = re.sub(r"[（(].*?[）)]|【.*?】|\s+", "", name)
    if len(key) < 2:
        return None
    q = {"action": "wbsearchentities", "search": key, "language": "ja", "uselang": "ja", "limit": 5, "format": "json"}
    ids = [e["id"] for e in json.loads(fetch(WIKIDATA_API + "?" + urllib.parse.urlencode(q))).get("search", [])]
    if not ids:
        return None
    q = {"action": "wbgetentities", "ids": "|".join(ids), "props": "claims", "format": "json"}
    ents = json.loads(fetch(WIKIDATA_API + "?" + urllib.parse.urlencode(q))).get("entities", {})
    for i in ids:
        claims = ents.get(i, {}).get("claims", {})
        try:
            c = claims["P625"][0]["mainsnak"]["datavalue"]["value"]
            img = claims["P18"][0]["mainsnak"]["datavalue"]["value"]
        except (KeyError, IndexError):
            continue
        if _km(lat, lon, c["latitude"], c["longitude"]) > 2.0:
            continue
        r = _pick_commons(["File:" + img], fetch, "", 0.9)
        if r:
            return r
    return None


def commons_photo(lat: float, lon: float, name: str, fetch=_http, near_ok: bool = True):
    """自由なライセンスの写真を探す。(Image, credit) か None。
    1) Wikidata の代表画像(名前+座標が合うもの)  2) 座標の近く(1km)の Commons の写真(観光地のみ)
    3) 名前で検索した Commons の写真(名前がタイトル/説明にあるものだけ)"""
    try:
        r = wikidata_photo(lat, lon, name, fetch)
        if r:
            return r
    except Exception as e:
        print("WARN wikidata", name, e, file=sys.stderr)
    if near_ok:  # お店は「近くの別の写真」を載せると紛らわしいので、観光地だけ
        q = {"action": "query", "list": "geosearch", "gscoordinate": f"{lat}|{lon}", "gsradius": 1000,
             "gsnamespace": 6, "gslimit": 20, "format": "json"}
        res = json.loads(fetch(COMMONS_API + "?" + urllib.parse.urlencode(q)))
        r = _pick_commons([g["title"] for g in res.get("query", {}).get("geosearch", [])], fetch)
        if r:
            return r
    key = re.sub(r"[（(].*?[）)]|【.*?】|\s+", "", name)
    if len(key) < 2:
        return None
    q = {"action": "query", "list": "search", "srsearch": key, "srnamespace": 6, "srlimit": 15, "format": "json"}
    res = json.loads(fetch(COMMONS_API + "?" + urllib.parse.urlencode(q)))
    return _pick_commons([x["title"] for x in res.get("query", {}).get("search", [])], fetch, key)


def qr_image(url: str):
    from PIL import Image
    qrcode = _pip("qrcode", "qrcode")
    q = qrcode.QRCode(border=2, box_size=6, error_correction=qrcode.constants.ERROR_CORRECT_M)
    q.add_data(url)
    q.make(fit=True)
    im = q.make_image(fill_color="black", back_color="white").convert("RGB")
    return im.resize((QR_W, QR_W), Image.NEAREST)


def _bearing(la1, lo1, la2, lo2):
    p1, p2, dl = map(math.radians, (la1, la2, lo2 - lo1))
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _dist_m(la1, lo1, la2, lo2):
    return math.hypot((la2 - la1) * 111000, (lo2 - lo1) * 111000 * math.cos(math.radians(la1)))


def mapillary_photo(lat: float, lon: float, kind: str, fetch=_http):
    """対象の方を向いている Mapillary の街路写真(CC BY-SA)。無ければ None。トークンは環境変数 MAPILLARY_TOKEN。"""
    import os
    from PIL import Image, ImageOps
    token = os.environ.get("MAPILLARY_TOKEN", "").strip()
    if not token.startswith("MLY|"):
        return None
    d0 = 0.002 if kind == "sight" else 0.001
    q = urllib.parse.urlencode({"fields": "id,thumb_1024_url,compass_angle,geometry,is_pano,creator",
                                "bbox": f"{lon-d0},{lat-d0},{lon+d0},{lat+d0}", "limit": 200})
    hdr = {"Authorization": "OAuth " + token}
    data = json.loads(fetch("https://graph.mapillary.com/images?" + q, headers=hdr)).get("data", [])
    best = None
    for it in data:
        if it.get("is_pano") or "compass_angle" not in it or not it.get("thumb_1024_url"):
            continue
        lo, la = it["geometry"]["coordinates"]
        dd = _dist_m(la, lo, lat, lon)
        if dd < 15 or dd > 120:
            continue
        diff = abs((_bearing(la, lo, lat, lon) - it["compass_angle"] + 180) % 360 - 180)
        if diff > 25:
            continue
        score = diff + dd / 10
        if best is None or score < best[0]:
            best = (score, it)
    if not best:
        return None
    it = best[1]
    raw = fetch(it["thumb_1024_url"], headers=hdr)
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    im = ImageOps.fit(im, (PHOTO_W, PHOTO_H), Image.LANCZOS)
    who = (it.get("creator") or {}).get("username") or "Mapillary contributor"
    return im, f"{who} / CC BY-SA 4.0 (Mapillary)"


# ---------- フォーム投稿(管理者が「掲載=OK」にしたものだけが公開CSVに出る) ----------
MAP_HOSTS = ("maps.app.goo.gl", "goo.gl", "www.google.com", "google.com", "maps.google.com",
             "www.google.co.jp", "google.co.jp", "maps.google.co.jp")
KIND_JA = {"グルメ": "food", "観光地": "sight"}


def _drive_id(url: str) -> str:
    m = re.search(r"(?:id=|/d/)([A-Za-z0-9_-]{20,})", url or "")
    return m.group(1) if m else ""


def load_form_spots(csv_url: str, fetch=_http) -> tuple:
    """公開CSV(フォームの回答のうち掲載OKの行)を、見出しの名前で読む。
    (新しいスポット, エラー, 既存スポットの修正の提案) を返す。"""
    import csv
    import io
    import urllib.parse
    rows = list(csv.reader(io.StringIO(fetch(csv_url, 30).decode("utf-8-sig"))))
    if not rows:
        return [], [], []
    head = [h.strip() for h in rows[0]]

    def col(*names, prefix=False):
        for n in names:
            for i, h in enumerate(head):
                if (h.startswith(n) if prefix else h == n):
                    return i
        return -1
    ix = {
        "name": col("スポット名"), "kind": col("種類"), "pref": col("県"), "link": col("Googleマップのリンク"),
        "desc": col("紹介文"), "photo": col("写真"), "author": col("投稿者名（ボード", "投稿者名", prefix=True),
        "ts": col("タイムスタンプ"), "mode": col("投稿の種類"),
        "new_name": col("修正後のスポット名", prefix=True), "new_link": col("修正後のGoogleマップ", prefix=True),
        "new_desc": col("修正後の紹介文", prefix=True), "new_photo": col("差し替える写真", prefix=True),
        "new_author": col("投稿者名（修正", prefix=True),
    }

    def get(r, k):
        i = ix[k]
        return r[i].strip() if 0 <= i < len(r) else ""

    def photo_ids(v):
        return [f for f in (_drive_id(p) for p in v.split(",")) if f][:MAX_PHOTOS]

    out, errs, repl = [], [], []
    for r in rows[1:]:
        name, kind_ja, mode, ts = get(r, "name"), get(r, "kind"), get(r, "mode"), get(r, "ts")
        if not name:
            continue
        kind = KIND_JA.get(kind_ja)
        if "修正" in mode or "差し替え" in mode:   # 既存スポットの修正の提案(写真・名前・場所・紹介文)
            fids = photo_ids(get(r, "new_photo") or get(r, "photo"))
            item = {"kind": kind, "name": name, "photo_ids": fids, "ts": ts,
                    "new_name": get(r, "new_name"), "new_link": get(r, "new_link"), "new_desc": get(r, "new_desc"),
                    "author": _text(get(r, "new_author") or get(r, "author"), 20) or "匿名"}
            if not kind:
                errs.append(f"form 修正 {name}: 種類がありません"); continue
            if not (fids or item["new_name"] or item["new_link"] or item["new_desc"]):
                errs.append(f"form 修正 {name}: 修正する内容がありません"); continue
            repl.append(item)
            continue
        pref, link, desc = get(r, "pref"), get(r, "link"), get(r, "desc")
        host = urllib.parse.urlparse(link).netloc.lower()
        if not kind or pref not in ("新潟", "富山", "石川", "福井"):
            errs.append(f"form {name}: 種類/県が不正"); continue
        if host not in MAP_HOSTS or ("goo.gl" == host and "/maps" not in link):
            errs.append(f"form {name}: Googleマップ以外のリンクのため除外"); continue
        fids = photo_ids(get(r, "photo"))
        if not fids:
            errs.append(f"form {name}: 写真がありません"); continue
        out.append({"kind": kind, "pref": pref, "name": _text(name, 40), "desc": _text(desc, 150),
                    "url": link, "photo_id": fids[0], "photo_ids": fids, "author": _text(get(r, "author"), 20) or "匿名",
                    "ts": ts, "lat": 0.0, "lon": 0.0, "form": True})
    out.sort(key=lambda x: x["ts"], reverse=True)  # 新しい投稿を優先
    repl.sort(key=lambda x: x["ts"], reverse=True)
    return out, errs, repl


def _find_spot(spots: list, kind: str, name: str):
    """差し替え投稿のスポット名から、既存スポットを探す(空白・【】の違いや部分一致も許す)。"""
    want = _plain(_sheet_key(kind, name)[1])
    cands = [x for x in spots if x["kind"] == kind and not x.get("form")]
    for test in (lambda n: n == want, lambda n: want and (want in n or n in want)):
        hit = [x for x in cands if test(_plain(_sheet_key(kind, x["name"])[1]))]
        if len(hit) == 1:
            return hit[0]
    return None


GPHOTOS_HOSTS = ("photos.app.goo.gl", "photos.google.com")


def _photo_ref(link: str) -> str:
    """写真リンクを、Drive のファイルIDか Google フォトの共有URLにする。どちらでもなければ空。"""
    link = (link or "").split(",")[0].strip()
    host = urllib.parse.urlparse(link).netloc.lower()
    if host in GPHOTOS_HOSTS or host.endswith(".usercontent.google.com") or host.endswith("googleusercontent.com"):
        return link
    return _drive_id(link)


MAX_PHOTOS = 3   # 1スポットの写真の上限(ワールド側も同じ数だけURLを登録している)

# リポジトリの photos/ フォルダに置いた写真(GitHub の画面からアップロードしたもの)
PHOTO_DIR = Path(__file__).resolve().parent.parent / "photos"
PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}


def _repo_photos(sheet: bool = False, slots: bool = False) -> dict:
    """photos/ の写真を {比較用の名前: [参照…]} にする。名前の末尾の _2, -3, (2) などは同じスポットの2枚目以降。
    sheet=True なら、スプレッドシートに貼った写真(Apps Script が photos/sheet/ に置く)だけを見る。"""
    out = {}
    if not PHOTO_DIR.is_dir():
        return out
    for f in sorted(PHOTO_DIR.rglob("*")):
        if not f.is_file() or f.suffix.lower() not in PHOTO_EXTS:
            continue
        if (f.relative_to(PHOTO_DIR).parts[0] == "sheet") != sheet:
            continue
        full = unicodedata.normalize("NFKC", f.stem)
        m = re.search(r"\s*(?:[_\-](\d{1,2})|[（(](\d{1,2})[)）])$", full)
        stem = full[: m.start()] if m else full
        num = int(m.group(1) or m.group(2)) if m else 1
        out.setdefault(_plain(_sheet_key("", stem)[1]), {}).setdefault(num, _file_ref(f))
    return {k: [v[n] for n in sorted(v)] for k, v in out.items()} if not slots else out


def _file_ref(f) -> str:
    """photos/ の写真の参照。中身が変わればキャッシュも作り直すよう、短いハッシュを付ける。"""
    h = hashlib.sha1(f.read_bytes()).hexdigest()[:10]
    return f"file:{f.relative_to(PHOTO_DIR).as_posix()}#{h}"


def _named_photo(cell: str) -> str:
    """シートに書かれたファイル名(photos/ の中)を参照にする。見つからなければ空。"""
    name = unicodedata.normalize("NFKC", (cell or "").strip()).removeprefix("photos/")
    if not name or name.startswith("http"):
        return ""
    base = name[: -len(Path(name).suffix)] if Path(name).suffix.lower() in PHOTO_EXTS else name
    cands = [PHOTO_DIR / name] + [PHOTO_DIR / (base + e) for e in sorted(PHOTO_EXTS)]   # 縮小で .jpg に変わっても見つける
    for f in cands:
        if f.is_file():
            return _file_ref(f)
    return ""


def _photo_refs(cell: str) -> list:
    """1つのセルに並んだ写真リンク(カンマ・改行・空白区切り)を、最大 MAX_PHOTOS 件の参照にする。"""
    out = []
    for part in re.split(r"[\n,、]+|\s+(?=https?://)", cell or ""):
        ref = _photo_ref(part) or _named_photo(part)
        if ref and ref not in out:
            out.append(ref)
    return out[:MAX_PHOTOS]


def _sheet_key(kind: str, name: str) -> tuple:
    """シートとマイマップの名前を突き合わせるキー。先頭の【休館中】などは無視する。"""
    return kind, re.sub(r"^【[^】]*】", "", name).strip()


def _plain(text: str) -> str:
    """紹介文が同じか比べるために、空白と改行を除く。"""
    return re.sub(r"\s+", "", text or "")


def load_photo_overrides(csv_url: str, fetch=_http) -> dict:
    return load_sheet_overrides(csv_url, fetch)[0]


def load_sheet_overrides(csv_url: str, fetch=_http) -> tuple:
    """既存スポット表から (写真の参照, 紹介文) の2つの辞書を返す。キーは _sheet_key。"""
    """既存スポット用の写真リンク表(種類,県,スポット名,…,写真リンク1〜3…)。(kind,name) -> 写真の参照のリスト。
    「写真リンク」を含む見出しの列を左から順に読む(見つからなければ7列目)。1つのセルに複数貼っても読む。"""
    import csv
    import io
    rows = list(csv.reader(io.StringIO(fetch(csv_url, 30).decode("utf-8-sig"))))
    if not rows:
        return {}
    cols = [i for i, h in enumerate(rows[0]) if "写真リンク" in h] or [6]   # 写真リンク1〜3 の列(どれも見出しで探す)
    gcol = next((i for i, h in enumerate(rows[0]) if h.strip() == "系列"), -1)   # 同じ系列の店は写真を分け合う
    dcol = next((i for i, h in enumerate(rows[0]) if h.strip() == "紹介文"), -1)
    out, group_refs, members, descs = {}, {}, [], {}
    pasted = _repo_photos(sheet=True, slots=True)
    for r in rows[1:]:
        r = r + [""] * (max(cols + [gcol, dcol]) + 1 - len(r))
        kind = KIND_JA.get(r[0].strip())
        name = r[2].strip()
        group = r[gcol].strip() if gcol >= 0 else ""
        # 写真リンク1〜3: URL かファイル名。セルに写真を貼った欄は、Apps Script が photos/sheet/ に置いた写真を使う
        mine = pasted.get(_plain(_sheet_key(kind or "", name)[1]), {})
        parts = []
        for k, c in enumerate(cols):
            got = _photo_refs(r[c])
            parts += got if got else ([mine[k + 1]] if k + 1 in mine else [])
        refs = list(dict.fromkeys(parts))[:MAX_PHOTOS]
        if not (kind and name):
            continue
        if dcol >= 0 and r[dcol].strip():
            descs[_sheet_key(kind, name)] = r[dcol].strip()
        kind, name = _sheet_key(kind, name)
        if refs:
            out[(kind, name)] = refs     # 自分の行に写真があれば、それを使う(系列から分けたいとき)
            if group and group not in group_refs:
                group_refs[group] = refs
        elif group:
            members.append(((kind, name), group))
    for key, group in members:          # 写真の無い行は、同じ系列で最初に写真がある行のものを使う
        if group in group_refs:
            out[key] = group_refs[group]
    return out, descs


def _gphotos_image(link: str, fetch=_http) -> bytes:
    """Google フォトの共有リンク(写真1枚、またはアルバムなら表紙)から画像を取る。"""
    html = fetch(link, 30).decode("utf-8", "replace")
    m = re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html) \
        or re.search(r'content="([^"]+)"[^>]+property="og:image"', html)
    if not m:
        raise RuntimeError("Google フォトの共有ページに画像が見つかりません")
    url = m.group(1).replace("&amp;", "&")
    if "googleusercontent.com" in url:
        url = re.sub(r"=[^/=]*$", "", url) + "=w1280-h1280"
    return fetch(url, 40)


def form_photo(s: dict, fetch=_http):
    from PIL import Image, ImageOps
    try:
        import pillow_heif  # iPhone の HEIC 写真用
        pillow_heif.register_heif_opener()
    except Exception:
        pass
    pid = s["photo_id"]
    if pid.startswith("file:"):
        raw = (PHOTO_DIR / pid[5:].split("#")[0]).read_bytes()   # リポジトリの photos/ の写真
    elif pid.startswith("http") and "usercontent" in urllib.parse.urlparse(pid).netloc:
        raw = fetch(pid, 40)   # 画像そのもののURL(「画像アドレスをコピー」したもの)
    elif pid.startswith("http"):
        raw = _gphotos_image(pid, fetch)
    else:
        raw = fetch(f"https://drive.google.com/uc?export=download&id={pid}", 40)
    im = Image.open(io.BytesIO(raw))
    im = ImageOps.exif_transpose(im).convert("RGB")
    if not s.get("form"):
        who = s.get("photo_author")
        return _cover(im, PHOTO_W, PHOTO_H), (f"写真: {who}（投稿）" if who else "写真: 提供")
    return _cover(im, PHOTO_W, PHOTO_H), f"写真: {s.get('author') or '提供'}（投稿）"


_BUDOUX = None
CLOSERS = set("。、，．）」』】〕｣）!！?？")
DESC_COLS = 17.0   # 説明文の1行に入る全角文字数(板の幅350px / 文字20px)


def _cw(ch: str) -> float:
    return 0.55 if ord(ch) < 0x2E80 and not ("\uff00" <= ch <= "\uffef") else 1.0


def _tw(t: str) -> float:
    return sum(_cw(c) for c in t)


def phrase_wrap(text: str, cols: float = DESC_COLS) -> str:
    """文節(BudouX)の切れ目で改行を入れる。VRChat(TextMeshPro)は日本語を文字単位で折り返してしまうため、こちらで折る。"""
    global _BUDOUX
    if not text:
        return text
    try:
        if _BUDOUX is None:
            import budoux
            _BUDOUX = budoux.load_default_japanese_parser()
        import re
        out = []
        for para in text.replace("\u200b", "").split("\n"):
            toks = []
            for ph in _BUDOUX.parse(para):
                toks += re.findall(r"\S+\s*|\s+", ph)    # 英単語はスペースでも区切る
            line, w = "", 0.0
            for tok in toks:
                tw = _tw(tok)
                if tw > cols:                    # 1語が1行より長いときだけ文字で折る
                    if line:
                        out.append(line); line, w = "", 0.0
                    for ch in tok:
                        if w + _cw(ch) > cols:
                            carry = ""
                            if ch in CLOSERS and len(line) > 1:   # 行頭に閉じ括弧・句読点が来ないよう、直前の1文字も一緒に送る
                                carry, line = line[-1], line[:-1]
                            out.append(line); line, w = carry, _cw(carry) if carry else 0.0
                        line += ch; w += _cw(ch)
                    continue
                if line and w + tw > cols:
                    out.append(line.rstrip()); line, w = "", 0.0
                line += tok; w += tw
            out.append(line.rstrip())
        return "\n".join(out)
    except Exception as e:
        print("WARN phrase_wrap", e, file=sys.stderr)
        return text


def _cjk_font(size: int):
    from PIL import ImageFont
    import glob
    for pat in ("/usr/share/fonts/**/NotoSansCJK*Bold*.ttc", "/usr/share/fonts/**/NotoSansCJK*.ttc",
                "/usr/share/fonts/**/NotoSansCJK*.otf", "/usr/share/fonts/**/*CJK*", "/usr/share/fonts/**/*Gothic*"):
        for f in sorted(glob.glob(pat, recursive=True)):
            try:
                return ImageFont.truetype(f, size)
            except Exception:
                continue
    return None


def is_placeholder_credit(credit: str) -> bool:
    """本物の料理・観光地の写真ではない(道路の写真・航空写真)ときは True。"""
    return credit.endswith("(Mapillary)") or credit == GSI_LAYERS["photo"][2]


def add_wanted_label(tex, text: str = "画像提供求む..."):
    """写真エリア(左320x200)の右下に小さく「画像提供求む...」を入れる(2倍で描いて縮小するので滑らか)。"""
    from PIL import Image, ImageDraw
    font = _cjk_font(22)
    if font is None:
        print("WARN no CJK font; label skipped", file=sys.stderr)
        return tex
    S = 2
    d0 = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    box = d0.textbbox((0, 0), text, font=font)
    w, h = box[2] - box[0], box[3] - box[1]
    pad_x, pad_y = 8 * S, 6 * S
    layer = Image.new("RGBA", (w + pad_x * 2, h + pad_y * 2), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.rounded_rectangle((0, 0, layer.width - 1, layer.height - 1), radius=6 * S, fill=(0, 0, 0, 170))
    d.text((pad_x - box[0], pad_y - box[1]), text, font=font, fill=(255, 255, 255, 255))
    layer = layer.resize((max(1, layer.width // S), max(1, layer.height // S)), Image.LANCZOS)
    out = tex.convert("RGBA")
    out.alpha_composite(layer, (PHOTO_W - layer.width - 8, PHOTO_H - layer.height - 8))
    return out.convert("RGB")


def build_image(s: dict, fetch=_http) -> tuple:
    """(合成画像, クレジット文) を返す。"""
    from PIL import Image
    photo, credit = None, ""
    own = bool(s.get("form") or s.get("photo_id"))   # 投稿・写真リンクで写真が指定されたもの
    if own:
        try:
            photo, credit = form_photo(s, fetch)
        except Exception as e:
            if s.get("form"):
                raise
            print("WARN photo link", s["name"], e, file=sys.stderr)   # 共有されていない等 → 自動の写真に戻す
            own = False
            s["_photo_failed"] = True   # この回は自動の写真を使うが、キャッシュせず次回また写真リンクを試す
    if photo is None and not own:  # グルメも検索する(見つかるのは有名店だけ)
        try:
            r = commons_photo(s["lat"], s["lon"], s["name"], fetch, near_ok=(s["kind"] == "sight"))
            if r:
                photo, credit = r
        except Exception as e:
            print("WARN commons", s["name"], e, file=sys.stderr)
    if photo is None and not own:
        try:
            r = mapillary_photo(s["lat"], s["lon"], s["kind"], fetch)
            if r:
                photo, credit = r
        except Exception as e:
            print("WARN mapillary", s["name"], e, file=sys.stderr)
    if photo is None:
        layer = "photo"
        photo, credit = gsi_map(s["lat"], s["lon"], fetch, layer), GSI_LAYERS[layer][2]
    return compose_tex(s, photo), credit


def compose_tex(s: dict, photo):
    """写真(左)と Googleマップの QR(右)を並べた1枚にする。"""
    from PIL import Image
    tex = Image.new("RGB", (TEX_W, PHOTO_H), (255, 255, 255))
    tex.paste(photo, (0, 0))
    tex.paste(qr_image(maps_url(s)), (PHOTO_W, (PHOTO_H - QR_W) // 2))
    return tex


def extra_images(s: dict, i: int, img_dir, cache_dir, fetch=_http) -> int:
    """2枚目以降の写真を img/sNNN_1.jpg, sNNN_2.jpg … に書く。書けた枚数を返す。"""
    n = 0
    for ref in (s.get("photo_ids") or [])[1:MAX_PHOTOS]:
        key = hashlib.sha1(f"{IMG_VERSION}|extra|{ref}|{maps_url(s)}".encode()).hexdigest()[:16]
        cj = cache_dir / f"{key}.jpg"
        try:
            if not cj.exists():
                photo, _ = form_photo(dict(s, photo_id=ref), fetch)
                compose_tex(s, photo).save(cj, "JPEG", quality=82)
            n += 1
            (img_dir / f"s{i:03d}_{n}.jpg").write_bytes(cj.read_bytes())
        except Exception as e:
            print("WARN extra photo", s["name"], e, file=sys.stderr)  # 取れなかった分は飛ばす(次回また試す)
    return n


# ---------- 北陸全体の地図とピン用サムネイル ----------
MAP_Z = 9
MAP_BBOX = (135.35, 35.25, 140.15, 38.60)  # 西経, 南緯, 東経, 北緯
MAP_URL = "https://cyberjapandata.gsi.go.jp/xyz/pale/{z}/{x}/{y}.png"
MAP_CREDIT = "地図: 地理院タイル 淡色地図(国土地理院)"
THUMB, ATLAS_COLS = 128, 16


def _world_px(lat: float, lon: float, z: int = MAP_Z) -> tuple:
    n = 256 * 2 ** z
    return ((lon + 180.0) / 360.0 * n,
            (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)


def map_origin() -> tuple:
    x0, y0 = _world_px(MAP_BBOX[3], MAP_BBOX[0])
    x1, y1 = _world_px(MAP_BBOX[1], MAP_BBOX[2])
    return int(x0), int(y0), int(x1 - x0), int(y1 - y0)


def map_xy(lat: float, lon: float) -> tuple:
    ox, oy, w, h = map_origin()
    x, y = _world_px(lat, lon)
    return round(x - ox, 4), round(y - oy, 4)   # 細かい地図まで拡大するので、約1m の精度で渡す


def build_map(cache_dir, fetch=_http):
    """淡色地図のタイルを並べて北陸全体を1枚にする(1度作ればキャッシュを使う)。"""
    from PIL import Image
    cp = cache_dir / f"map_z{MAP_Z}_{'_'.join(str(v) for v in MAP_BBOX)}.jpg"
    if cp.exists():
        return Image.open(cp)
    ox, oy, w, h = map_origin()
    tx0, ty0, tx1, ty1 = ox // 256, oy // 256, (ox + w) // 256, (oy + h) // 256
    canvas = Image.new("RGB", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256), (230, 236, 240))
    for tx in range(tx0, tx1 + 1):
        for ty in range(ty0, ty1 + 1):
            try:
                tile = Image.open(io.BytesIO(fetch(MAP_URL.format(z=MAP_Z, x=tx, y=ty)))).convert("RGB")
                canvas.paste(tile, ((tx - tx0) * 256, (ty - ty0) * 256))
            except Exception as e:
                print("WARN map tile", tx, ty, e, file=sys.stderr)
            time.sleep(0.05)
    im = canvas.crop((ox - tx0 * 256, oy - ty0 * 256, ox - tx0 * 256 + w, oy - ty0 * 256 + h))
    im.save(cp, "JPEG", quality=85)
    return im


def thumb_from_tex(tex, kind: str):
    """スポット画像(左320x200が写真)から、ピン用の丸みのある正方形サムネイルを作る。"""
    from PIL import Image, ImageDraw
    ph = tex.crop((0, 0, PHOTO_W, PHOTO_H))
    side = PHOTO_H
    l = (PHOTO_W - side) // 2
    sq = ph.crop((l, 0, l + side, side)).resize((THUMB - 12, THUMB - 12), Image.LANCZOS)
    col = (255, 150, 40) if kind == "food" else (60, 160, 255)
    cell = Image.new("RGB", (THUMB, THUMB), col)
    cell.paste(sq, (6, 6))
    ImageDraw.Draw(cell).rectangle((0, 0, THUMB - 1, THUMB - 1), outline=(255, 255, 255), width=2)
    return cell


def resolve_maps_link(url: str, cache_dir, fetch_redirect=None):
    """Googleマップのリンク(短縮含む)から緯度経度を取り出す。結果はキャッシュ。"""
    import urllib.request
    cf = cache_dir / "maplinks.json"
    try:
        memo = json.loads(cf.read_text(encoding="utf-8"))
    except Exception:
        memo = {}
    if url in memo:
        return tuple(memo[url]) if memo[url] else None

    def parse(u):
        d = urllib.parse.unquote(u)
        for pat in (r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)",
                    r"[?&](?:q|query|ll|destination)=(-?\d+\.\d+),\s*(-?\d+\.\d+)",
                    r"@(-?\d+\.\d+),(-?\d+\.\d+)"):
            m = re.search(pat, d)
            if m:
                return float(m.group(1)), float(m.group(2))
        return None

    ll = parse(url)
    if not ll:
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=20) as r:  # リダイレクトをたどる
                ll = parse(r.geturl()) or parse(r.read(400000).decode("utf-8", "ignore"))
        except Exception as e:
            print("WARN maps link", url, e, file=sys.stderr)
    if ll and not (34.5 < ll[0] < 39.0 and 135.0 < ll[1] < 140.5):
        ll = None
    memo[url] = list(ll) if ll else None
    cf.write_text(json.dumps(memo, ensure_ascii=False), encoding="utf-8")
    return ll


def build_all(cfg: dict, out_dir: Path, cache_dir: Path, fetch=_http) -> tuple:
    """スポットを取得し、画像を public/img/s000.jpg… に書く。(spots, errors, dropped) を返す。"""
    _pip("PIL", "pillow")  # Actions の標準環境には無いので入れる
    _pip("qrcode", "qrcode")
    errors, raw = [], []
    for m in cfg.get("maps", []):
        kc = cache_dir / f"kml_{m['kind']}.kml"
        try:
            data = fetch(f"https://www.google.com/maps/d/kml?mid={m['mid']}&forcekml=1", 40)
            got = parse_kml(data, m["kind"])
            withm = [x["name"] for x in got if x.get("media")]
            print(f"mymaps {m['kind']}: {len(got)} spots, {len(withm)} with photos: {'、'.join(withm[:60])}")
            # 荒らし・誤削除対策: 前回より半分以下に減ったら、前回の正常なデータを使う
            prev = parse_kml(kc.read_bytes(), m["kind"]) if kc.exists() else []
            if prev and len(got) < len(prev) * 0.5:
                errors.append(f"spots {m.get('label', m['kind'])}: {len(prev)}件→{len(got)}件に急減したため前回のデータを使用")
                got = prev
            else:
                cache_dir.mkdir(parents=True, exist_ok=True)
                kc.write_bytes(data)
            raw += got
        except Exception as e:
            errors.append(f"spots {m.get('label', m['kind'])}: {e}")
            if kc.exists():
                raw += parse_kml(kc.read_bytes(), m["kind"])
    spots, dropped = clean(raw)
    repl = []
    try:
        named = _repo_photos()   # photos/ にスポット名のファイルがあれば、その写真を使う(シートや投稿があればそちらを優先)
        for x in spots:
            refs = named.get(_plain(_sheet_key(x["kind"], x["name"])[1]))
            if refs and not x.get("form"):
                x["photo_id"], x["photo_ids"] = refs[0], refs[:MAX_PHOTOS]
    except Exception as e:
        errors.append(f"photos folder: {e}")
    if cfg.get("form_csv"):
        try:
            _pip("pillow_heif", "pillow-heif")
        except Exception:
            pass
        try:
            fs, ferr, repl = load_form_spots(cfg["form_csv"], fetch)
            errors += ferr
            have = {(x["kind"], x["name"]) for x in fs}
            spots = fs + [x for x in spots if (x["kind"], x["name"]) not in have]
        except Exception as e:
            errors.append(f"form csv: {e}")
    if cfg.get("photo_csv"):
        try:
            _pip("pillow_heif", "pillow-heif")
        except Exception:
            pass
        try:
            ov, descs = load_sheet_overrides(cfg["photo_csv"], fetch)
            for x in spots:
                key = _sheet_key(x["kind"], x["name"])
                d = descs.get(key)   # シートで書き換えた紹介文(マイマップと同じなら何もしない)
                if d and not x.get("form") and _plain(d) != _plain(x["desc"]):
                    x["desc"] = _text(d, 300)
                refs = ov.get(key)  # Drive のID、または Google フォトの共有URL
                if refs and not x.get("form"):
                    x["photo_id"] = refs[0]
                    x["photo_ids"] = refs
        except Exception as e:
            errors.append(f"photo csv: {e}")
    done = set()
    cache_dir.mkdir(parents=True, exist_ok=True)
    for r in repl:   # 承認された修正の提案(新しいものを優先。シートの写真リンク・紹介文より優先する)
        x = _find_spot(spots, r["kind"], r["name"])
        if x is None:
            errors.append(f"form 差し替え {r['name']}: 既存スポットが見つかりません"); continue
        if id(x) in done:
            continue
        done.add(id(x))
        if r["photo_ids"]:
            x["photo_id"], x["photo_ids"], x["photo_author"] = r["photo_ids"][0], r["photo_ids"], r["author"]
        if r["new_desc"]:
            x["desc"] = _text(r["new_desc"], 300)
        if r["new_link"]:
            host = urllib.parse.urlparse(r["new_link"]).netloc.lower()
            ll = resolve_maps_link(r["new_link"], cache_dir) if host in MAP_HOSTS else None
            if ll:
                x["lat"], x["lon"] = ll
                x["url"] = r["new_link"]
            else:
                errors.append(f"form 修正 {r['name']}: 場所のリンクを読めませんでした")
        if r["new_name"]:
            x["name"] = _text(r["new_name"], 40)
    spots = spots[: cfg.get("max_slots", 200)]
    cache_dir.mkdir(parents=True, exist_ok=True)
    for s in spots:
        if s.get("form") and not s["lat"]:
            ll = resolve_maps_link(s["url"], cache_dir)
            if ll:
                s["lat"], s["lon"] = ll

    img_dir = out_dir / "img"
    img_dir.mkdir(parents=True, exist_ok=True)
    for old in img_dir.glob("s*.jpg"):
        old.unlink()
    cache_dir.mkdir(parents=True, exist_ok=True)
    from PIL import Image
    result, thumbs = [], []
    for i, s in enumerate(spots):
        kstr = f"{IMG_VERSION}|{s['kind']}|{s['name']}|{s['lat']:.5f}|{s['lon']:.5f}"
        if s.get("form"):  # マイマップ分は以前のキャッシュをそのまま使えるよう、フォーム分だけ項目を足す
            kstr += f"|{s['photo_id']}|{s['url']}|{s['author']}"
        elif s.get("photo_id"):
            kstr += f"|photo2|{s['photo_id']}|{s.get('photo_author', '')}"
        key = hashlib.sha1(kstr.encode()).hexdigest()[:16]
        cj, cm = cache_dir / f"{key}.jpg", cache_dir / f"{key}.json"
        try:
            if cj.exists() and cm.exists():
                credit = json.loads(cm.read_text(encoding="utf-8"))["credit"]
            else:
                tex, credit = build_image(s, fetch)
                tex.save(cj, "JPEG", quality=82)
                cm.write_text(json.dumps({"credit": credit}, ensure_ascii=False), encoding="utf-8")
            if is_placeholder_credit(credit):
                add_wanted_label(Image.open(cj).convert("RGB")).save(img_dir / f"s{i:03d}.jpg", "JPEG", quality=82)
            else:
                (img_dir / f"s{i:03d}.jpg").write_bytes(cj.read_bytes())
            src = Image.open(cj).convert("RGB")
            if credit == GSI_LAYERS["photo"][2] and s["lat"]:  # 航空写真は赤いピン無しの絵をサムネイルに使う
                ct = cache_dir / f"{key}_t.jpg"
                if not ct.exists():
                    gsi_map(s["lat"], s["lon"], fetch, "photo", marker=False).save(ct, "JPEG", quality=82)
                src = Image.open(ct).convert("RGB")
            thumbs.append((i, thumb_from_tex(src, s["kind"])))
            if s.get("_photo_failed"):
                cj.unlink(missing_ok=True)
                cm.unlink(missing_ok=True)
        except Exception as e:
            errors.append(f"spot image {s['name']}: {e}")
            credit = ""
        rec = {"i": i, "kind": s["kind"], "pref": s["pref"], "name": s["name"], "desc": phrase_wrap(s["desc"]), "desc2": phrase_wrap(s["desc"], 36.0),
               "genre": genre_of(s), "url": maps_url(s), "credit": credit}
        if credit and not s.get("_photo_failed") and len(s.get("photo_ids") or []) > 1:
            extra = extra_images(s, i, img_dir, cache_dir, fetch)
            if extra:
                rec["n"] = 1 + extra   # 写真の枚数(ワールドで自動で切り替える)
        if s["lat"]:
            rec["mx"], rec["my"] = map_xy(s["lat"], s["lon"])
        result.append(rec)

    # ピン用サムネイルを1枚にまとめる(VRChat の画像読み込みは5秒に1枚なので)
    try:
        rows = (len(spots) + ATLAS_COLS - 1) // ATLAS_COLS
        atlas = Image.new("RGB", (ATLAS_COLS * THUMB, max(1, rows) * THUMB), (40, 40, 40))
        for i, t in thumbs:
            atlas.paste(t, ((i % ATLAS_COLS) * THUMB, (i // ATLAS_COLS) * THUMB))
        atlas.save(img_dir / "atlas.jpg", "JPEG", quality=80)
    except Exception as e:
        errors.append(f"atlas: {e}")
    try:
        build_map(cache_dir, fetch).save(img_dir / "map.jpg", "JPEG", quality=85)
    except Exception as e:
        errors.append(f"map: {e}")
    try:   # 拡大したとき用の細かい地図
        import tiles
        _TILE_IDS[:] = tiles.build(spots, img_dir, Path(__file__).resolve().parent.parent / ".mapcache", _world_px, MAP_URL, fetch)
    except Exception as e:
        errors.append(f"map tiles: {e}")
    return result, errors, dropped


_TILE_IDS = []


def map_info(n_spots: int) -> dict:
    ox, oy, w, h = map_origin()
    rows = (n_spots + ATLAS_COLS - 1) // ATLAS_COLS
    return {"w": w, "h": h, "thumb": THUMB, "cols": ATLAS_COLS, "atlas_w": ATLAS_COLS * THUMB,
            "atlas_h": max(1, rows) * THUMB, "credit": MAP_CREDIT,
            "ox": ox, "oy": oy, "tiles": _TILE_IDS}
