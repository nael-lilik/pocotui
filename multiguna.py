#!/usr/bin/env python3
"""Fitur multi-guna POCO-TUI: smart router, mini server/NAS, monitoring & akses jarak jauh.

Logika murni di sini (bisa diuji tanpa root); pocotui.py, dashboard dan bot hanya memanggilnya.

- Blokir iklan: daftar hosts (StevenBlack) disaring lalu dipakai dnsmasq lewat addn-hosts.
- Batas kecepatan per klien: tc HTB (unduh, di interface AP) + policer ingress (unggah).
- Katalog app: container podman sekali-klik (file share, Samba, Syncthing, media, Home Assistant).
- Pemakaian data harian dari counter interface upstream, kuota bulanan, notifikasi Telegram.
- Akses jarak jauh: Tailscale (bekerja di belakang CGNAT operator seluler, tanpa port forward).
"""

import datetime
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request

DATA_DIR = os.environ.get("POCOTUI_DATA", "/var/lib/pocotui")
SHARE_DIR = os.path.join(DATA_DIR, "share")              # folder bersama NAS (file share, Samba, media)
APPS_DIR = os.path.join(DATA_DIR, "apps")                # data persisten tiap app
ADBLOCK_FILE = os.path.join(DATA_DIR, "adblock.hosts")
USAGE_FILE = os.path.join(DATA_DIR, "usage.json")
ADBLOCK_URL = os.environ.get("ADBLOCK_URL", "").strip() or \
    "https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts"
ADBLOCK_MAX_BYTES = 30 * 1024 * 1024
DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def run(cmd, timeout=30):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, "%s tidak terpasang" % cmd[0]
    except subprocess.TimeoutExpired:
        return 124, "melebihi batas waktu"


def human_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%d %s" % (n, unit) if unit == "B" else "%.1f %s" % (n, unit)
        n /= 1024.0


# ============================================================ blokir iklan (DNS)
def parse_hosts(text):
    """Ambil domain dari file hosts; hanya entri pemblokiran (0.0.0.0/127.0.0.1) yang valid."""
    domains = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip().lower()
        parts = line.split()
        if len(parts) < 2 or parts[0] not in ("0.0.0.0", "127.0.0.1"):
            continue
        for name in parts[1:]:
            if name not in ("localhost", "localhost.localdomain", "local", "broadcasthost",
                            "0.0.0.0") and DOMAIN_RE.match(name):
                domains.add(name)
    return domains


def adblock_update(url=ADBLOCK_URL, path=ADBLOCK_FILE, opener=None):
    """Unduh dan tulis daftar blokir (format hosts 0.0.0.0). Mengembalikan jumlah domain."""
    if opener:
        text = opener(url)
    else:
        req = urllib.request.Request(url, headers={"User-Agent": "pocotui-adblock/1.0"})
        with urllib.request.urlopen(req, timeout=60) as response:
            data = response.read(ADBLOCK_MAX_BYTES + 1)
        if len(data) > ADBLOCK_MAX_BYTES:
            raise RuntimeError("daftar blokir terlalu besar")
        text = data.decode("utf-8", "replace")
    domains = parse_hosts(text)
    if len(domains) < 100:
        raise RuntimeError("daftar blokir tidak valid (%d domain)" % len(domains))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write("".join("0.0.0.0 %s\n" % d for d in sorted(domains)))
    os.replace(tmp, path)
    return len(domains)


def adblock_status(path=ADBLOCK_FILE):
    try:
        st = os.stat(path)
    except OSError:
        return {"ready": False, "domains": 0, "updated": None}
    with open(path) as f:
        count = sum(1 for _ in f)
    return {"ready": True, "domains": count, "updated": st.st_mtime}


def dnsmasq_lines(adblock, path=ADBLOCK_FILE):
    return ["addn-hosts=%s" % path] if adblock and os.path.isfile(path) else []


# ============================================================ batas kecepatan
LIMIT_CHOICES = [0, 256, 512, 1024, 2048, 5120, 10240]      # kbit/s; 0 = tanpa batas


def limit_label(kbit):
    if not kbit:
        return "tanpa batas"
    return "%g Mbps" % (kbit / 1024.0) if kbit >= 1024 else "%d kbps" % kbit


def tc_commands(iface, limits):
    """limits: {ip: kbit}. Unduh dibatasi HTB di egress AP; unggah dipolisikan di ingress AP."""
    cmds = [["tc", "qdisc", "del", "dev", iface, "root"],
            ["tc", "qdisc", "del", "dev", iface, "ingress"]]
    active = {ip: k for ip, k in sorted(limits.items()) if k}
    if not active:
        return cmds
    cmds += [["tc", "qdisc", "add", "dev", iface, "root", "handle", "1:", "htb", "default", "999"],
             ["tc", "class", "add", "dev", iface, "parent", "1:", "classid", "1:999", "htb",
              "rate", "1000mbit"],
             ["tc", "qdisc", "add", "dev", iface, "handle", "ffff:", "ingress"]]
    for n, (ip, kbit) in enumerate(active.items(), start=10):
        rate = "%dkbit" % kbit
        cmds += [["tc", "class", "add", "dev", iface, "parent", "1:", "classid", "1:%d" % n, "htb",
                  "rate", rate, "ceil", rate],
                 ["tc", "qdisc", "add", "dev", iface, "parent", "1:%d" % n, "fq_codel"],
                 ["tc", "filter", "add", "dev", iface, "parent", "1:", "protocol", "ip", "prio", "1",
                  "u32", "match", "ip", "dst", "%s/32" % ip, "flowid", "1:%d" % n],
                 ["tc", "filter", "add", "dev", iface, "parent", "ffff:", "protocol", "ip", "prio", "1",
                  "u32", "match", "ip", "src", "%s/32" % ip,
                  "police", "rate", rate, "burst", "%dk" % max(16, kbit // 8), "drop", "flowid", ":1"]]
    return cmds


class SpeedLimiter:
    """Terapkan batas (MAC -> kbit) ke IP klien saat ini; hanya bila ada perubahan."""

    def __init__(self, runner=run):
        self.runner = runner
        self.applied = None

    def sync(self, iface, mac_limits, clients):
        ip_by_mac = {(c.get("mac") or "").lower(): c.get("ip") for c in clients if c.get("ip")}
        limits = {ip_by_mac[m.lower()]: k for m, k in (mac_limits or {}).items()
                  if k and m.lower() in ip_by_mac}
        signature = (iface, tuple(sorted(limits.items())))
        if signature == self.applied:
            return None
        errors = []
        for n, cmd in enumerate(tc_commands(iface, limits)):
            rc, out = self.runner(cmd, timeout=10)
            if rc and n >= 2:                 # dua perintah 'del' pertama boleh gagal
                errors.append(out[-120:])
        if errors:
            self.applied = None
            raise RuntimeError("tc: %s" % errors[0])
        self.applied = signature
        return limits

    def clear(self, iface):
        if iface:
            for cmd in tc_commands(iface, {}):
                self.runner(cmd, timeout=10)
        self.applied = None


# ============================================================ katalog app (podman)
# Port memakai jaringan host agar terjangkau dari klien hotspot maupun Tailscale.
CATALOG = {
    "files": {
        "name": "File share (web)", "group": "NAS",
        "desc": "Kelola & bagikan file lewat browser (unggah/unduh dari HP/PC klien)",
        "image": "docker.io/filebrowser/filebrowser:v2",
        "port": 8081, "args": ["-p", "8081:80"],
        "volumes": {"SHARE": "/srv", "data/database": "/database", "data/config": "/config"},
        "note": "Login awal admin; sandi acak ada di log: podman logs pocotui-files",
    },
    "samba": {
        "name": "Samba (Windows share)", "group": "NAS",
        "desc": "Folder bersama \\\\IP-HP\\Data untuk Windows/macOS/Linux",
        "image": "docker.io/dockurr/samba:latest",
        "port": 445, "args": ["-p", "445:445"],
        "env": {"NAME": "Data", "USER": "pocotui", "PASS": "@password"},
        "volumes": {"SHARE": "/storage"},
        "note": "User: pocotui, sandi dibuat otomatis (lihat detail app)",
    },
    "syncthing": {
        "name": "Syncthing (backup/sinkron)", "group": "NAS",
        "desc": "Backup otomatis folder HP/PC klien ke Poco F1",
        "image": "docker.io/syncthing/syncthing:latest",
        "port": 8384, "args": ["--network", "host"],
        "env": {"STGUIADDRESS": "0.0.0.0:8384"},
        "volumes": {"data": "/var/syncthing", "SHARE": "/var/syncthing/Share"},
    },
    "jellyfin": {
        "name": "Jellyfin (media server)", "group": "Server",
        "desc": "Streaming film/musik dari folder bersama (Share/media)",
        "image": "docker.io/jellyfin/jellyfin:latest",
        "port": 8096, "args": ["-p", "8096:8096"],
        "volumes": {"data/config": "/config", "data/cache": "/cache", "SHARE": "/media"},
    },
    "homeassistant": {
        "name": "Home Assistant", "group": "Server",
        "desc": "Otomasi rumah pintar (perangkat IoT di jaringan hotspot)",
        "image": "ghcr.io/home-assistant/home-assistant:stable",
        "port": 8123, "args": ["--network", "host"],
        "volumes": {"data": "/config"},
    },
    "uptimekuma": {
        "name": "Uptime Kuma", "group": "Monitoring",
        "desc": "Pantau website/server lain, kirim notifikasi bila mati",
        "image": "docker.io/louislam/uptime-kuma:1",
        "port": 3001, "args": ["-p", "3001:3001"],
        "volumes": {"data": "/app/data"},
    },
}
CONTAINER_PREFIX = "pocotui-"


def podman():
    return shutil.which("podman") or shutil.which("docker")


def app_secret(key):
    """Sandi acak per app (mis. Samba), disimpan 0600 di folder data app."""
    path = os.path.join(APPS_DIR, key, ".password")
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        pass
    import secrets
    value = secrets.token_urlsafe(9)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value)
    return value


def run_command(key, engine="podman"):
    spec = CATALOG[key]
    cmd = [engine, "run", "-d", "--name", CONTAINER_PREFIX + key, "--restart", "always"] + list(spec["args"])
    for name, value in spec.get("env", {}).items():
        cmd += ["-e", "%s=%s" % (name, app_secret(key) if value == "@password" else value)]
    for source, target in spec.get("volumes", {}).items():
        host = SHARE_DIR if source == "SHARE" else os.path.join(APPS_DIR, key, source)
        os.makedirs(host, exist_ok=True)
        cmd += ["-v", "%s:%s" % (host, target)]
    return cmd + [spec["image"]]


def apps_status(runner=run):
    """{key: 'running'|'stopped'|'none'} untuk semua app katalog."""
    engine = podman()
    states = {key: "none" for key in CATALOG}
    if not engine:
        return states, "podman belum terpasang (apk add podman)"
    rc, out = runner([engine, "ps", "-a", "--format", "{{.Names}} {{.State}}"], timeout=15)
    if rc:
        return states, out[-120:]
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith(CONTAINER_PREFIX):
            key = parts[0][len(CONTAINER_PREFIX):]
            if key in states:
                states[key] = "running" if parts[1].lower() in ("running", "up") else "stopped"
    return states, None


def app_action(key, action, runner=run):
    """install | start | stop | remove (data app & folder bersama tidak dihapus)."""
    if key not in CATALOG:
        raise RuntimeError("app tidak dikenal")
    engine = podman()
    if not engine:
        raise RuntimeError("podman belum terpasang (apk add podman)")
    name = CONTAINER_PREFIX + key
    if action == "install":
        rc, out = runner([engine, "pull", CATALOG[key]["image"]], timeout=1800)
        if rc:
            raise RuntimeError("gagal mengunduh image: %s" % out[-160:])
        runner([engine, "rm", "-f", name], timeout=60)
        rc, out = runner(run_command(key, os.path.basename(engine)), timeout=120)
    elif action in ("start", "stop"):
        rc, out = runner([engine, action, name], timeout=90)
    elif action == "remove":
        rc, out = runner([engine, "rm", "-f", name], timeout=90)
    else:
        raise RuntimeError("aksi tidak dikenal")
    if rc:
        raise RuntimeError(out[-160:] or "%s gagal" % action)
    return True


def app_info(key, host):
    spec = CATALOG[key]
    info = {"key": key, "name": spec["name"], "desc": spec["desc"], "group": spec["group"],
            "port": spec["port"], "note": spec.get("note", "")}
    if key == "samba":
        info["url"] = "\\\\%s\\Data" % host
        password_file = os.path.join(APPS_DIR, key, ".password")
        if os.path.isfile(password_file):
            info["note"] = "User pocotui · sandi %s" % app_secret(key)
    else:
        info["url"] = "http://%s:%d" % (host, spec["port"])
    return info


# ============================================================ pemakaian data
class UsageMeter:
    """Total unduh/unggah per hari dari counter interface (tahan reset counter & ganti interface)."""

    def __init__(self, path=USAGE_FILE):
        self.path = path
        self.lock = threading.RLock()  # update() memanggil save() sambil memegang kunci
        self.last = None              # (iface, rx, tx)
        self.days = self._load()
        self.dirty_since = None

    def _load(self):
        try:
            with open(self.path) as f:
                data = json.load(f)
            return {k: [int(v[0]), int(v[1])] for k, v in data.get("days", {}).items()}
        except (OSError, ValueError, TypeError, IndexError, AttributeError):
            return {}

    def update(self, iface, rx, tx, today=None):
        today = today or datetime.date.today().isoformat()
        with self.lock:
            if not iface:
                self.last = None
                return
            if self.last and self.last[0] == iface:
                drx = rx - self.last[1] if rx >= self.last[1] else rx
                dtx = tx - self.last[2] if tx >= self.last[2] else tx
                if drx or dtx:
                    day = self.days.setdefault(today, [0, 0])
                    day[0] += drx
                    day[1] += dtx
                    self.dirty_since = self.dirty_since or time.monotonic()
            self.last = (iface, rx, tx)
            if self.dirty_since and time.monotonic() - self.dirty_since > 300:
                self.save()

    def save(self):
        with self.lock:
            cutoff = (datetime.date.today() - datetime.timedelta(days=400)).isoformat()
            self.days = {k: v for k, v in self.days.items() if k >= cutoff}
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                tmp = self.path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump({"days": self.days}, f)
                os.replace(tmp, self.path)
                self.dirty_since = None
            except OSError:
                pass

    def summary(self, today=None):
        today = today or datetime.date.today()
        month = today.strftime("%Y-%m")
        with self.lock:
            day = self.days.get(today.isoformat(), [0, 0])
            month_total = [0, 0]
            for key, (rx, tx) in self.days.items():
                if key.startswith(month):
                    month_total[0] += rx
                    month_total[1] += tx
            last = [(k, self.days[k][0], self.days[k][1]) for k in sorted(self.days)[-14:]]
        return {"today": day, "month": month_total, "days": last}


# ============================================================ notifikasi Telegram
def telegram_send(text, opener=None, markup=None):
    """Kirim pesan langsung lewat Bot API (token & chat dari .env). False bila belum diatur."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip().split(",")[0].strip()
    if not token or not chat:
        return False
    api = (os.environ.get("TELEGRAM_API_URL", "").strip() or "https://api.telegram.org").rstrip("/")
    fields = {"chat_id": chat, "text": text[:4000]}
    if markup:
        fields["reply_markup"] = json.dumps(markup)
    body = urllib.parse.urlencode(fields).encode()
    try:
        if opener:
            opener(api, body)
        else:
            urllib.request.urlopen(urllib.request.Request("%s/bot%s/sendMessage" % (api, token), data=body),
                                   timeout=15).read()
        return True
    except Exception:  # noqa
        return False


def telegram_photo(jpeg, caption=""):
    """Kirim foto ke chat bot (multipart). False bila bot belum diatur."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip().split(",")[0].strip()
    if not token or not chat:
        return False
    api = (os.environ.get("TELEGRAM_API_URL", "").strip() or "https://api.telegram.org").rstrip("/")
    boundary = "pocotui%d" % int(time.time() * 1000)
    body = b"".join([
        ("--%s\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n%s\r\n" % (boundary, chat)).encode(),
        ("--%s\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n%s\r\n" % (boundary, caption)).encode(),
        ("--%s\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"cctv.jpg\"\r\n"
         "Content-Type: image/jpeg\r\n\r\n" % boundary).encode() + jpeg + b"\r\n",
        ("--%s--\r\n" % boundary).encode()])
    try:
        request = urllib.request.Request("%s/bot%s/sendPhoto" % (api, token), data=body,
                                         headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
        urllib.request.urlopen(request, timeout=60).read()
        return True
    except Exception:  # noqa
        return False


class Notifier:
    """Kirim notifikasi di thread latar, dengan jeda per jenis agar tidak membanjiri chat."""

    def __init__(self, sender=telegram_send, cooldown=1800):
        self.sender = sender
        self.cooldown = cooldown
        self.sent = {}

    def notify(self, kind, text, enabled=True, markup=None):
        if not enabled:
            return False
        now = time.monotonic()
        if now - self.sent.get(kind, -1e9) < self.cooldown:
            return False
        self.sent[kind] = now
        args = ("📟 POCO-TUI: " + text,) if markup is None else ("📟 POCO-TUI: " + text, None, markup)
        threading.Thread(target=self.sender, args=args, daemon=True).start()
        return True


# ============================================================ akses jarak jauh (Tailscale)
def tailscale_status(runner=run):
    if not shutil.which("tailscale"):
        return {"installed": False}
    rc, out = runner(["tailscale", "status", "--json"], timeout=10)
    if rc:
        return {"installed": True, "running": False, "error": out[-160:]}
    try:
        data = json.loads(out)
    except ValueError:
        return {"installed": True, "running": False, "error": "status tidak terbaca"}
    me = data.get("Self") or {}
    state = data.get("BackendState", "")
    return {"installed": True, "running": state == "Running", "state": state,
            "ip": (me.get("TailscaleIPs") or [None])[0], "name": me.get("HostName"),
            "auth_url": data.get("AuthURL") or None,
            "exit_node": bool(me.get("ExitNodeOption"))}


def tailscale_up(exit_node=False, runner=run):
    """Hubungkan; bila belum login, kembalikan URL login untuk dibuka di HP/PC lain."""
    if not shutil.which("tailscale"):
        raise RuntimeError("tailscale belum terpasang (apk add tailscale; rc-service tailscale start)")
    cmd = ["tailscale", "up", "--timeout=15s", "--accept-dns=false"]
    if exit_node:
        cmd.append("--advertise-exit-node")
    rc, out = runner(cmd, timeout=30)
    url = re.search(r"https://login\.tailscale\.com/\S+", out or "")
    if url:
        return {"auth_url": url.group(0)}
    if rc:
        raise RuntimeError(out[-160:] or "tailscale up gagal")
    return tailscale_status(runner)


def tailscale_down(runner=run):
    rc, out = runner(["tailscale", "down"], timeout=15)
    if rc:
        raise RuntimeError(out[-160:])
    return True
