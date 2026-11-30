#!/usr/bin/env python3
"""Captive portal HTTP server untuk POCO-TUI.

Dijalankan otomatis oleh POCO-TUI saat hotspot aktif dengan opsi captive portal.
Klien yang belum login dialihkan (HTTP port 80) ke server ini; setelah login
IP klien ditambahkan ke daftar izin firewall (lihat pocotui.captive_allow).
"""

import hmac
import html
import http.server
import os
import socketserver
import sys
import threading
import time
import urllib.parse

import pocotui

pocotui.load_project_env()
pocotui.RUN = os.environ.get("POCOTUI_RUN", pocotui.RUN)

# Password khusus portal (bukan password dashboard admin). Kosong = klik "setuju" saja.
PORTAL_PASSWORD = os.environ.get("CAPTIVE_PASSWORD", "")
PORT = pocotui.captive_port()
BIND = os.environ.get("CAPTIVE_BIND", "")  # diisi IP gateway hotspot oleh POCO-TUI
MAX_BODY = 4096
MAX_FAILS = 5
LOCK_SECONDS = 60

_fails = {}
_fails_lock = threading.Lock()

STYLE = """<style>body{font-family:system-ui;margin:0;padding:24px;background:#07111c;color:#e6f0f7}
main{max-width:420px;margin:auto}input{width:100%;box-sizing:border-box;padding:10px;margin:8px 0;
border-radius:8px;border:1px solid #1d3448;background:#0c1926;color:#e6f0f7}
button{width:100%;padding:10px;border:none;border-radius:8px;background:#51e0d0;color:#07111c;font-weight:600}
.err{color:#ff8a8a}</style>"""


def page(message=""):
    field = ("<input type='password' name='password' placeholder='Password' autofocus>"
             if PORTAL_PASSWORD else "<input type='hidden' name='accept' value='1'>")
    button = "Masuk" if PORTAL_PASSWORD else "Setuju &amp; sambungkan"
    note = "<p class='err'>%s</p>" % html.escape(message) if message else ""
    return ("<!doctype html><html lang='id'><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>POCO-TUI Gateway</title>%s<main><h1>POCO-TUI Gateway</h1>"
            "<p>Masuk untuk akses internet.</p>%s"
            "<form method='POST' action='/login'>%s<button>%s</button></form></main></html>"
            % (STYLE, note, field, button))


def locked(ip):
    with _fails_lock:
        count, until = _fails.get(ip, (0, 0))
        return count >= MAX_FAILS and time.time() < until


def record_fail(ip):
    with _fails_lock:
        count, until = _fails.get(ip, (0, 0))
        if time.time() >= until:
            count = 0
        _fails[ip] = (count + 1, time.time() + LOCK_SECONDS)


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 15  # klien lambat/diam tidak menahan thread selamanya

    def reply(self, code, body):
        body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(200, page())

    def do_POST(self):
        ip = self.client_address[0]
        if locked(ip):
            self.reply(429, page("Terlalu banyak percobaan. Coba lagi sebentar lagi."))
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length < 0 or length > MAX_BODY:
            self.reply(413, page("Permintaan terlalu besar."))
            return
        params = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        if PORTAL_PASSWORD:
            supplied = params.get("password", [""])[0]
            ok = hmac.compare_digest(supplied.encode(), PORTAL_PASSWORD.encode())
        else:
            ok = params.get("accept", [""])[0] == "1"
        if not ok:
            record_fail(ip)
            self.reply(403, page("Password salah."))
            return
        try:
            pocotui.captive_allow(ip)
        except Exception as error:
            print("captive portal: gagal membuka akses %s: %s" % (ip, error), file=sys.stderr, flush=True)
            self.reply(500, page("Gagal membuka akses. Hubungi pemilik hotspot."))
            return
        print("captive portal: akses dibuka untuk %s" % ip, flush=True)
        self.reply(200, "<!doctype html><meta charset='utf-8'>"
                        "<meta name='viewport' content='width=device-width,initial-scale=1'>%s"
                        "<main><h1>Akses diberikan</h1><p>Anda sekarang terhubung ke internet.</p></main>"
                        % STYLE)

    def log_message(self, *args):
        pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def expire_loop():
    while True:
        time.sleep(60)
        try:
            pocotui.captive_expire()
        except Exception as error:
            print("captive portal: expire: %s" % error, file=sys.stderr, flush=True)


def main():
    threading.Thread(target=expire_loop, daemon=True).start()
    with Server((BIND, PORT), Handler) as httpd:
        print("Captive portal listening on %d" % PORT, flush=True)
        httpd.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("captive portal: %s" % error, file=sys.stderr)
        sys.exit(1)
