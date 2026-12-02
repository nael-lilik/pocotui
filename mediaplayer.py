#!/usr/bin/env python3
"""Media player kiosk: pustaka video/musik/foto dari folder bersama + server file lokal.

Berkas diputar langsung oleh browser kiosk (HTML5 <video>/<audio>) dari server HTTP kecil di
127.0.0.1 yang mendukung Range (bisa seek, tanpa memuat file ke memori). Setiap URL membawa token
acak per proses; path dibatasi ke folder media (realpath, tanpa ../ atau symlink keluar).
"""

import http.server
import mimetypes
import os
import re
import secrets
import socketserver
import threading
import urllib.parse

VIDEO = (".mp4", ".webm", ".mkv", ".mov", ".m4v", ".ogv")
AUDIO = (".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".flac", ".wav")
IMAGE = (".jpg", ".jpeg", ".png", ".gif", ".webp")
KINDS = {"video": VIDEO, "audio": AUDIO, "image": IMAGE}
MAX_FILES = 3000
RADIO_PRESETS = [
    ("RRI Pro 2 Jakarta", "https://stream-node0.rri.co.id/streaming/14/9014/rrijakartapro2.mp3"),
    ("Prambors", "https://22283.live.streamtheworld.com/PRAMBORS_FM.mp3"),
    ("Radio Paradise", "https://stream.radioparadise.com/mp3-128"),
    ("SomaFM Groove Salad", "https://ice1.somafm.com/groovesalad-128-mp3"),
]
for ext, mime in ((".mkv", "video/x-matroska"), (".m4a", "audio/mp4"), (".opus", "audio/ogg"),
                  (".flac", "audio/flac"), (".webp", "image/webp")):
    mimetypes.add_type(mime, ext)


def media_dirs():
    configured = os.environ.get("MEDIA_DIRS", "").strip()
    if configured:
        dirs = [d.strip() for d in configured.split(":") if d.strip()]
    else:
        dirs = [os.environ.get("POCOTUI_SHARE", "/var/lib/pocotui/share"), "/root/Media"]
        home = "/home"
        users = sorted(os.listdir(home)) if os.path.isdir(home) else []
        dirs += [os.path.join(home, user, sub) for user in users for sub in ("Videos", "Music", "Pictures")]
    return [os.path.realpath(d) for d in dirs if os.path.isdir(d)]


def kind_of(name):
    lower = name.lower()
    for kind, exts in KINDS.items():
        if lower.endswith(exts):
            return kind
    return None


def scan(dirs=None):
    """[{path, name, rel, kind, size, mtime}] terbaru dulu; folder tersembunyi dilewati."""
    items = []
    for base in dirs if dirs is not None else media_dirs():
        for root, subdirs, files in os.walk(base):
            subdirs[:] = sorted(d for d in subdirs if not d.startswith("."))
            for name in sorted(files):
                kind = kind_of(name)
                if not kind or name.startswith("."):
                    continue
                path = os.path.join(root, name)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                items.append({"path": path, "name": name, "rel": os.path.relpath(path, base),
                              "folder": os.path.relpath(root, base), "kind": kind,
                              "size": st.st_size, "mtime": st.st_mtime})
                if len(items) >= MAX_FILES:
                    return items
    items.sort(key=lambda i: i["mtime"], reverse=True)
    return items


def allowed(path, dirs=None):
    real = os.path.realpath(path)
    return any(real.startswith(base.rstrip("/") + "/") for base in (dirs if dirs is not None else media_dirs())) \
        and os.path.isfile(real) and kind_of(real) is not None


class MediaServer:
    """Server file media di 127.0.0.1 (port acak), dengan token dan dukungan HTTP Range."""

    def __init__(self, host="127.0.0.1", port=0):
        self.token = secrets.token_urlsafe(16)
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parts = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(parts.query)
                if not secrets.compare_digest(query.get("t", [""])[0], server.token):
                    return self.send_error(403)
                path = urllib.parse.unquote(parts.path[len("/f"):]) if parts.path.startswith("/f/") else ""
                if not path or not allowed(path):
                    return self.send_error(404)
                path = os.path.realpath(path)            # yang dibuka = yang diperiksa (tanpa celah symlink)
                try:
                    handle = open(path, "rb")
                    size = os.fstat(handle.fileno()).st_size
                except OSError:
                    return self.send_error(404)
                with handle:
                    self.respond(handle, path, size, rng=re.match(r"bytes=(\d*)-(\d*)",
                                                                 self.headers.get("Range", "")))

            def respond(self, handle, path, size, rng):
                start, end = 0, size - 1
                if rng and (rng.group(1) or rng.group(2)):
                    if rng.group(1):
                        start = int(rng.group(1))
                        end = int(rng.group(2)) if rng.group(2) else end
                    else:
                        start = max(0, size - int(rng.group(2)))
                    if start >= size or start > end:
                        self.send_response(416)
                        self.send_header("Content-Range", "bytes */%d" % size)
                        self.end_headers()
                        return
                    end = min(end, size - 1)
                    self.send_response(206)
                    self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
                else:
                    self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    handle.seek(start)
                    remaining = end - start + 1
                    while remaining > 0:
                        chunk = handle.read(min(262144, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.httpd = Server((host, port), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self, path):
        return "http://127.0.0.1:%d/f%s?t=%s" % (self.port, urllib.parse.quote(path), self.token)


def human_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%d %s" % (n, unit) if unit == "B" else "%.1f %s" % (n, unit)
        n /= 1024.0
