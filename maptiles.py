#!/usr/bin/env python3
"""Peta GPS dengan tile OpenStreetMap yang di-cache di disk HP.

Tile diambil sekali dari internet lalu disimpan di /var/lib/pocotui/tiles/{z}/{x}/{y}.png; tampilan
berikutnya (dan saat offline) memakai salinan lokal. Peta dirender sebagai SVG dengan tile tertanam
(data URI), jadi tidak butuh server tile atau library tambahan (PIL/folium).

Kebijakan tile OSM: pakai User-Agent yang jelas, cache lokal, dan tanpa unduhan massal; pra-unduh
dibatasi area kecil di sekitar posisi. Server tile lain bisa diatur dengan MAP_TILE_URL.
"""

import base64
import concurrent.futures
import math
import os
import threading
import time
import urllib.request

TILE_URL = os.environ.get("MAP_TILE_URL", "").strip() or "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
ATTRIBUTION = os.environ.get("MAP_ATTRIBUTION", "").strip() or "© OpenStreetMap contributors"
ONLINE = os.environ.get("MAP_ONLINE", "1").strip().lower() not in ("0", "false", "no", "off")
CACHE_MB = int(os.environ.get("MAP_CACHE_MB", "300") or 300)
USER_AGENT = "POCO-TUI/1.0 (portable hotspot dashboard; tile cache)"
TILE = 256
MAX_ZOOM = 18
PREFETCH_LIMIT = 400


def tile_dir():
    base = os.environ.get("MAP_TILE_DIR", "").strip()
    if base:
        return base
    return "/var/lib/pocotui/tiles" if os.geteuid() == 0 else "/tmp/pocotui-%d/tiles" % os.getuid()


_fail_until = {}                     # tile -> monotonic: jangan ulangi permintaan gagal terus-menerus
_offline_until = [0.0]
_lock = threading.Lock()


def deg2pixel(lat, lon, zoom):
    """Koordinat piksel global Web Mercator pada zoom tertentu."""
    lat = max(-85.05112878, min(85.05112878, lat))
    n = TILE * (2 ** zoom)
    x = (lon + 180.0) / 360.0 * n
    y = (1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n
    return x, y


def tile_path(z, x, y):
    return os.path.join(tile_dir(), str(z), str(x), "%d.png" % y)


def cached_tile(z, x, y):
    try:
        with open(tile_path(z, x, y), "rb") as f:
            return f.read()
    except OSError:
        return None


def fetch_tile(z, x, y, timeout=6):
    """Ambil dari cache; bila tidak ada dan online, unduh lalu simpan. None bila tidak tersedia."""
    data = cached_tile(z, x, y)
    if data or not ONLINE:
        return data
    key = (z, x, y)
    now = time.monotonic()
    if now < _offline_until[0] or now < _fail_until.get(key, 0):
        return None
    url = TILE_URL.format(z=z, x=x, y=y)
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(2 * 1024 * 1024)
        if not data.startswith((b"\x89PNG", b"\xff\xd8")):
            raise ValueError("bukan gambar")
    except Exception as error:  # noqa
        with _lock:
            _fail_until[key] = now + 300
            if isinstance(error, OSError) and not str(error).startswith("HTTP Error 4"):
                _offline_until[0] = now + 60        # jaringan mati: jangan tunggu timeout tiap tile
        return None
    path = tile_path(z, x, y)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        pass
    return data


def cache_stats():
    count = size = 0
    for root, _dirs, files in os.walk(tile_dir()):
        for name in files:
            if name.endswith(".png"):
                count += 1
                try:
                    size += os.path.getsize(os.path.join(root, name))
                except OSError:
                    pass
    return {"tiles": count, "bytes": size, "dir": tile_dir()}


def prune(limit_mb=CACHE_MB):
    """Hapus tile paling lama diakses bila cache melebihi batas."""
    entries = []
    for root, _dirs, files in os.walk(tile_dir()):
        for name in files:
            path = os.path.join(root, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            entries.append((max(st.st_atime, st.st_mtime), st.st_size, path))
    total = sum(e[1] for e in entries)
    limit = limit_mb * 1024 * 1024
    removed = 0
    for _t, size, path in sorted(entries):
        if total <= limit:
            break
        try:
            os.remove(path)
            total -= size
            removed += 1
        except OSError:
            pass
    return removed


def clear():
    import shutil
    shutil.rmtree(tile_dir(), ignore_errors=True)


def valid_points(points):
    out = []
    for point in points or []:
        try:
            lat, lon = float(point["latitude"]), float(point["longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180:
            out.append((lat, lon))
    return out


def choose_zoom(points, width, height, pad=40, max_zoom=17):
    if len(points) < 2:
        return 16
    for zoom in range(max_zoom, 1, -1):
        xs, ys = zip(*(deg2pixel(lat, lon, zoom) for lat, lon in points))
        if max(xs) - min(xs) <= width - 2 * pad and max(ys) - min(ys) <= height - 2 * pad:
            return zoom
    return 2


def render_svg(points, width=800, height=420, zoom=None, fetch=True, budget=6.0):
    """SVG peta: tile (cache/unduh paralel dengan batas waktu) + lintasan + posisi terakhir.
    Mengembalikan (svg, info) dengan info = {zoom, tiles, cached, missing}."""
    pts = valid_points(points)
    if not pts:
        return None, {"zoom": None, "tiles": 0, "missing": 0}
    zoom = max(2, min(MAX_ZOOM, int(zoom or choose_zoom(pts, width, height))))
    pix = [deg2pixel(lat, lon, zoom) for lat, lon in pts]
    cx = (min(p[0] for p in pix) + max(p[0] for p in pix)) / 2
    cy = (min(p[1] for p in pix) + max(p[1] for p in pix)) / 2
    if len(pts) == 1 or zoom >= 16:
        cx, cy = pix[-1]                           # posisi terakhir di tengah
    left, top = cx - width / 2, cy - height / 2
    n = 2 ** zoom
    tiles = [(tx, ty) for tx in range(int(left // TILE), int((left + width) // TILE) + 1)
             for ty in range(int(top // TILE), int((top + height) // TILE) + 1) if 0 <= ty < n]
    images = {}
    getter = fetch_tile if fetch else cached_tile
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=6)
    futures = {pool.submit(getter, zoom, tx % n, ty): (tx, ty) for tx, ty in tiles}
    try:
        for future in concurrent.futures.as_completed(futures, timeout=budget):
            data = future.result()
            if data:
                images[futures[future]] = data
    except concurrent.futures.TimeoutError:
        pass                                        # tile yang belum selesai muncul di refresh berikutnya
    finally:
        # Jangan menunggu unduhan yang lambat (with-block akan menunggu semuanya): batas waktu ditepati,
        # unduhan yang sudah berjalan tetap selesai di latar dan masuk cache.
        pool.shutdown(wait=False, cancel_futures=True)
    parts = []
    for tx, ty in tiles:
        x, y = tx * TILE - left, ty * TILE - top
        data = images.get((tx, ty))
        if data:
            mime = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
            parts.append('<image x="%.1f" y="%.1f" width="%d" height="%d" href="data:%s;base64,%s"/>'
                         % (x, y, TILE, TILE, mime, base64.b64encode(data).decode()))
        else:
            parts.append('<rect x="%.1f" y="%.1f" width="%d" height="%d" class="miss"/>' % (x, y, TILE, TILE))
    coords = [(px - left, py - top) for px, py in pix]
    path = " ".join("%.1f,%.1f" % c for c in coords)
    current = coords[-1]
    svg = (
        '<svg viewBox="0 0 {w} {h}" role="img" aria-label="Peta GPS" '
        'style="width:100%;height:auto;border-radius:12px;background:#0b1a26">'
        '<style>.miss{{fill:#0e2232;stroke:#1d3448}}.path{{fill:none;stroke:#e5484d;stroke-width:4;'
        'stroke-linecap:round;stroke-linejoin:round;opacity:.85}}.cur{{fill:#2f80ed;stroke:#fff;stroke-width:3}}'
        '.halo{{fill:#2f80ed;opacity:.2}}.attr{{font:11px sans-serif;fill:#333}}.attrbg{{fill:#fff;opacity:.7}}</style>'
        '{tiles}{line}<circle cx="{cx:.1f}" cy="{cy:.1f}" r="16" class="halo"/>'
        '<circle cx="{cx:.1f}" cy="{cy:.1f}" r="7" class="cur"/>'
        '<rect x="{ax}" y="{ay}" width="190" height="16" class="attrbg"/>'
        '<text x="{tx}" y="{ty}" class="attr">{attr}</text></svg>'
    ).format(w=width, h=height, tiles="".join(parts),
             line='<polyline points="%s" class="path"/>' % path if len(coords) > 1 else "",
             cx=current[0], cy=current[1], ax=width - 190, ay=height - 16, tx=width - 186, ty=height - 4,
             attr=ATTRIBUTION.replace("&", "&amp;").replace("<", "&lt;"))
    return svg, {"zoom": zoom, "tiles": len(tiles), "missing": len(tiles) - len(images)}


RADIUS_CHOICES = [1, 2, 5, 10, 25, 50]


def prefetch_zooms(radius_km):
    """Radius besar = zoom maksimum lebih rendah, agar jumlah tile tetap wajar (kebijakan tile OSM)."""
    if radius_km <= 2:
        return range(10, 17)
    if radius_km <= 5:
        return range(10, 16)
    if radius_km <= 10:
        return range(9, 15)
    return range(8, 14)                  # 25-50 km: sampai zoom 13 (jalan utama & nama tempat)


def estimate_tiles(lat, radius_km, zooms=None):
    zooms = zooms or prefetch_zooms(radius_km)
    total = 0
    for zoom in zooms:
        span = 2 * radius_km / (40075.0 * max(0.1, math.cos(math.radians(lat))) / 2 ** zoom)
        total += int(span + 2) * int(2 * radius_km / (40075.0 / 2 ** zoom) + 2)
    return total


def prefetch(lat, lon, radius_km=2.0, zooms=None, limit=None, delay=0.05, progress=None):
    zooms = zooms or prefetch_zooms(radius_km)
    limit = limit or (PREFETCH_LIMIT if radius_km <= 5 else 1200)
    """Simpan tile area sekitar posisi untuk dipakai offline (dibatasi agar sopan ke server tile)."""
    wanted = []
    for zoom in zooms:
        dlat = radius_km / 111.0
        dlon = radius_km / (111.0 * max(0.1, math.cos(math.radians(lat))))
        x0, y0 = deg2pixel(lat + dlat, lon - dlon, zoom)
        x1, y1 = deg2pixel(lat - dlat, lon + dlon, zoom)
        n = 2 ** zoom
        for tx in range(int(x0 // TILE), int(x1 // TILE) + 1):
            for ty in range(int(y0 // TILE), int(y1 // TILE) + 1):
                if 0 <= ty < n:
                    wanted.append((zoom, tx % n, ty))
    wanted = wanted[:limit]
    done = failed = 0
    for i, (z, x, y) in enumerate(wanted):
        if cached_tile(z, x, y):
            done += 1
        elif fetch_tile(z, x, y, timeout=10):
            done += 1
            time.sleep(delay)
        else:
            failed += 1
        if progress:
            progress(i + 1, len(wanted))
    prune()
    return {"total": len(wanted), "ok": done, "failed": failed}
