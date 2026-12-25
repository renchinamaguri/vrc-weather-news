"""拡大してもボケない地図。淡色地図(地理院タイル)を 2048px 角の画像にまとめて img/t/{z}_{gx}_{gy}.jpg に置く。

z12 = 全体、z14 = 4県の全域、z16 = スポットの周り(細い道・建物まで)。ワールド側は拡大に合わせて必要な画像だけ読む。
1回の実行で作る枚数を限り(地理院のサーバに負担をかけないため)、作った画像は .mapcache に残して使い回す。
ワールドには map_cells.json の全URLを登録済み。範囲を変えたら Unity 側の登録もやり直すこと。
"""
import io
import json
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

LEVELS = (12, 14, 16)
CELL = 2048           # 1枚の大きさ(px)。タイル 8x8 枚
MAX_NEW = int(os.environ.get("MAP_MAX_NEW", "40"))
TIME_LIMIT = 240      # 秒
SPOT_MARGIN = 450     # z16 はスポットからこのpx以内にかかるマスも作る(画面の半分)
VERSION = "v1"


def wanted(spots: list, world_px) -> list:
    """作りたいマスを、大事な順に返す。"""
    reg = {int(z): {tuple(c) for c in v}
           for z, v in json.loads((Path(__file__).parent / "map_cells.json").read_text()).items()}
    near14, near16 = [], []
    for s in spots:
        if not s.get("lat"):
            continue
        x, y = world_px(s["lat"], s["lon"], 14)
        near14.append((int(x // CELL), int(y // CELL)))
        x, y = world_px(s["lat"], s["lon"], 16)
        for dx in (0, -SPOT_MARGIN, SPOT_MARGIN):
            for dy in (0, -SPOT_MARGIN, SPOT_MARGIN):
                near16.append((dx != 0 or dy != 0, int((x + dx) // CELL), int((y + dy) // CELL)))
    out = [(12,) + c for c in sorted(reg[12])]
    out += [(14,) + c for c in dict.fromkeys(near14) if c in reg[14]]
    out += [(16, a, b) for _, a, b in sorted(near16, key=lambda t: t[0]) if (a, b) in reg[16]]
    out += [(14,) + c for c in sorted(reg[14])]
    return list(dict.fromkeys(out))


def make(z: int, gx: int, gy: int, url: str, fetch, pool) -> bytes:
    from PIL import Image
    n = CELL // 256

    def one(k):
        i, j = k
        for t in range(3):
            try:
                return k, fetch(url.format(z=z, x=gx * n + i, y=gy * n + j), 20)
            except Exception as e:
                if getattr(e, "code", 0) == 404:   # 海などタイルの無い所
                    return k, None
                if t == 2:
                    raise
                time.sleep(1 + t)

    im = Image.new("RGB", (CELL, CELL), (190, 210, 255))
    got = 0
    for (i, j), data in pool.map(one, [(i, j) for i in range(n) for j in range(n)]):
        if data:
            tile = Image.open(io.BytesIO(data)).convert("RGBA")
            im.paste(tile, (i * 256, j * 256), tile)
            got += 1
    if not got:
        return b""
    b = io.BytesIO()
    im.save(b, "JPEG", quality=82, subsampling=0, optimize=True)
    return b.getvalue()


def build(spots: list, img_dir: Path, cache_dir: Path, world_px, url: str, fetch) -> list:
    """作れた画像を img/t/ に置き、使えるマスの一覧 [z番号*1億 + gx*1万 + gy] を返す。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    out = img_dir / "t"
    out.mkdir(parents=True, exist_ok=True)
    t0, made, left, size, ids = time.time(), 0, 0, 0, []
    with ThreadPoolExecutor(4) as pool:
        for z, gx, gy in wanted(spots, world_px):
            f = cache_dir / f"{VERSION}_{z}_{gx}_{gy}.jpg"
            if not f.exists():
                if made >= MAX_NEW or time.time() - t0 > TIME_LIMIT:
                    left += 1
                    continue
                try:
                    f.write_bytes(make(z, gx, gy, url, fetch, pool))
                    made += 1
                except Exception as e:
                    print("WARN map cell", z, gx, gy, e, file=sys.stderr)
                    left += 1
                    continue
            if f.stat().st_size:   # 0バイト = タイルが1枚も無い
                shutil.copyfile(f, out / f"{z}_{gx}_{gy}.jpg")
                size += f.stat().st_size
                ids.append(LEVELS.index(z) * 100000000 + gx * 10000 + gy)
    print(f"map tiles: {len(ids)} ready ({size / 1e6:.0f} MB), {made} new in {time.time() - t0:.0f}s, {left} left")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as g:
            g.write(f"map_new={made}\n")
    return ids
