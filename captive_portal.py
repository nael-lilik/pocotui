#!/usr/bin/env python3
"""Minimal captive portal HTTP server for POCO-TUI."""

import http.server
import os
import socketserver
import sys

import pocotui

pocotui.load_project_env()

PORTAL_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "changeme-strong")
PORT = int(os.environ.get("CAPTIVE_PORT", "80"))

PAGE = """<!doctype html><html lang='id'><meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>POCO-TUI Captive Portal</title>
<style>body{font-family:system-ui;margin:0;padding:24px;background:#07111c;color:#e6f0f7}
main{max-width:420px;margin:auto}input{width:100%;padding:10px;margin:8px 0;border-radius:8px;border:1px solid #1d3448;background:#0c1926;color:#e6f0f7}
button{width:100%;padding:10px;border:none;border-radius:8px;background:#51e0d0;color:#07111c;font-weight:600}</style>
<main><h1>POCO-TUI Gateway</h1><p>Masuk untuk akses internet.</p>
<form method='POST' action='/login'><input type='password' name='password' placeholder='Password'><button>Masuk</button></form></main></html>"""

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        data = self.rfile.read(length).decode()
        import urllib.parse
        params = urllib.parse.parse_qs(data)
        supplied = params.get("password", [""])[0]
        if supplied == PORTAL_PASSWORD:
            body = b"<h1>Akses diberikan</h1><p>Anda sekarang terhubung.</p>"
            self.send_response(200)
        else:
            body = b"<h1>Password salah</h1><a href='/'>Kembali</a>"
            self.send_response(403)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True

def main():
    with Server(("", PORT), Handler) as httpd:
        print("Captive portal listening on %d" % PORT, flush=True)
        httpd.serve_forever()

if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("captive portal: %s" % error, file=sys.stderr)
        sys.exit(1)