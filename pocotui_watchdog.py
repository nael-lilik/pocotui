#!/usr/bin/env python3
"""POCO-TUI watchdog: deteksi app yang hang lalu mulai ulang otomatis.

Berjalan sebagai service terpisah (OpenRC/systemd), memeriksa tiap 30 detik:

- TUI: perintah `ping` lewat kanal kontrol dijawab oleh thread utama TUI. Tidak dijawab 3x berturut-turut
  (~90 dtk) = hang -> proses TUI dihentikan; inittab/systemd menjalankannya lagi (hotspot diadopsi ulang).
- Dashboard web: /_stcore/health tidak menjawab 3x -> service dashboard dimulai ulang.
- Bot Telegram: heartbeat loop polling tidak diperbarui > 3 menit, atau prosesnya mati padahal baru saja
  berjalan -> bot dijalankan ulang.

Restart dibatasi 3x per jam per komponen (hindari loop restart); setiap tindakan dicatat di log dan,
bila bot dikonfigurasi, dikirim ke Telegram.
"""

import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from pocotui_env import load_project_env
    load_project_env()
except Exception:  # noqa
    pass

RUN = os.environ.get("POCOTUI_RUN") or "/run/pocotui"
LOG = os.environ.get("POCOTUI_WATCHDOG_LOG", "/var/log/pocotui-watchdog.log")
INTERVAL = int(os.environ.get("WATCHDOG_INTERVAL", "30") or 30)
FAILS = 3
MAX_RESTARTS_PER_HOUR = 3
BOT_HEARTBEAT = "/run/pocotui-bot.heartbeat"
BOT_STALE = 180


def log(message):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), message)
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def notify(text):
    try:
        import multiguna
        multiguna.telegram_send("🐶 Watchdog: " + text)
    except Exception:  # noqa
        pass


def pids_matching(pattern):
    """PID proses yang cmdline-nya memuat pattern (tanpa proses ini sendiri)."""
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            with open("/proc/%s/cmdline" % entry, "rb") as f:
                cmdline = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if pattern in cmdline and "pocotui_watchdog.py" not in cmdline:
            found.append(int(entry))
    return found


def terminate(pids, grace=5):
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + grace
    while time.time() < deadline and any(os.path.exists("/proc/%d" % p) for p in pids):
        time.sleep(0.5)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def control_ping(timeout=20):
    """True = TUI menjawab, False = tidak menjawab (hang), None = TUI tidak berjalan."""
    path = os.path.join(RUN, "control.sock")
    if not os.path.exists(path):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path)
            sock.sendall(b'{"cmd": "ping"}\n')
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        return bool(json.loads(data.decode() or "{}").get("ok"))
    except ConnectionRefusedError:
        return None                      # socket sisa proses lama: TUI sedang tidak berjalan
    except (OSError, ValueError):
        return False


def dashboard_health(timeout=10):
    """True/False, atau None bila dashboard memang tidak berjalan."""
    if not pids_matching("dashboard_streamlit.py"):
        return None
    host = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
    if host in ("0.0.0.0", "", "localhost"):
        host = "127.0.0.1"
    elif host == "::":
        host = "[::1]"
    elif ":" in host:
        host = "[%s]" % host
    scheme = "https" if os.environ.get("DASHBOARD_TLS_CERT") else "http"
    url = "%s://%s:%s/_stcore/health" % (scheme, host, os.environ.get("DASHBOARD_PORT", "7890"))
    context = None
    if scheme == "https":
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(url, timeout=timeout, context=context) as response:
            return response.status == 200
    except Exception:  # noqa
        return False


def restart_service(name, fallback):
    if shutil.which("rc-service") and os.path.exists("/etc/init.d/" + name):
        return subprocess.run(["rc-service", name, "restart"], capture_output=True, timeout=60).returncode == 0
    if shutil.which("systemctl") and subprocess.run(["systemctl", "cat", name + ".service"],
                                                    capture_output=True).returncode == 0:
        return subprocess.run(["systemctl", "restart", name + ".service"], capture_output=True,
                              timeout=60).returncode == 0
    return fallback()


def spawn(command, logfile):
    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=open(logfile, "ab"), stderr=subprocess.STDOUT,
                     start_new_session=True, close_fds=True)
    return True


class Component:
    def __init__(self, name):
        self.name = name
        self.fails = 0
        self.restarts = []

    def allowed(self):
        now = time.time()
        self.restarts = [t for t in self.restarts if now - t < 3600]
        return len(self.restarts) < MAX_RESTARTS_PER_HOUR

    def record(self, ok):
        """True bila sudah saatnya restart."""
        if ok is None or ok:
            self.fails = 0
            return False
        self.fails += 1
        return self.fails >= FAILS


def restart_tui():
    pid_text = ""
    try:
        with open(os.path.join(RUN, "tui.pid")) as f:
            pid_text = f.read().strip()
    except OSError:
        pass
    pids = [int(pid_text)] if pid_text.isdigit() else []
    pids = [p for p in pids if os.path.exists("/proc/%d" % p)]
    # Hanya TUI yang diawasi inittab/systemd (induknya PID 1) yang dihentikan: TUI yang dijalankan
    # manual dari SSH tidak akan hidup lagi sendiri.
    supervised = []
    for pid in pids:
        try:
            with open("/proc/%d/stat" % pid) as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        try:
            parent = os.path.basename(os.readlink("/proc/%d/exe" % ppid))
        except OSError:
            parent = ""
        # Hanya init/systemd (PID 1, langsung atau lewat pocotui-tty yang exec). Shell SSH di Alpine juga
        # busybox, jadi "busybox" saja bukan tanda diawasi.
        if ppid == 1 or parent == "systemd":
            supervised.append(pid)
    if not supervised:
        raise RuntimeError("TUI tidak diawasi inittab/systemd (dijalankan manual?)")
    pids = supervised
    # Kiosk (proses anak TUI) dan browsernya ikut ditutup agar layar kembali ke TUI baru.
    terminate(pids_matching("kiosk.py"), grace=5)
    terminate(pids, grace=8)
    return bool(pids)


def restart_dashboard():
    def fallback():
        terminate(pids_matching("dashboard_streamlit.py"))
        command = shutil.which("pocotui-dashboard")
        return bool(command) and spawn([command], "/var/log/pocotui-dashboard.log")
    return restart_service("pocotui-dashboard", fallback)


def restart_bot():
    bot = shutil.which("telegram-bot")
    if not bot:
        return False
    # Semua salinan bot (juga yang dijalankan sebagai telegram_bot.py): dua poller = 409 Conflict.
    terminate(sorted(set(pids_matching(bot) + pids_matching("telegram_bot.py"))))
    return spawn([bot], "/var/log/pocotui-telegram.log")


def check_bot():
    """True/False, atau None bila bot tidak dipakai."""
    try:
        age = time.time() - os.path.getmtime(BOT_HEARTBEAT)
    except OSError:
        return None                          # bot belum pernah berjalan: tidak dipantau
    bot = shutil.which("telegram-bot") or "telegram-bot"
    running = bool(pids_matching(bot) or pids_matching("telegram_bot.py"))
    if not running:
        # Crash baru-baru ini -> hidupkan lagi. Bot yang dihentikan dengan benar menghapus heartbeat-nya.
        return False if age < 900 else None
    return age < BOT_STALE


def main():
    if os.geteuid() != 0:
        raise SystemExit("watchdog harus dijalankan sebagai root")
    log("watchdog mulai (interval %ds)" % INTERVAL)
    components = [
        (Component("TUI"), control_ping, restart_tui),
        (Component("dashboard web"), dashboard_health, restart_dashboard),
        (Component("bot Telegram"), check_bot, restart_bot),
    ]
    time.sleep(min(INTERVAL, 60))           # beri waktu semua layanan naik setelah boot
    while True:
        for component, check, restart in components:
            try:
                due = component.record(check())
            except Exception as error:  # noqa
                log("ERR cek %s: %s" % (component.name, error))
                continue
            if not due:
                continue
            component.fails = 0
            if not component.allowed():
                log("%s tidak sehat, tetapi sudah %d restart dalam 1 jam; menunggu" % (
                    component.name, MAX_RESTARTS_PER_HOUR))
                continue
            component.restarts.append(time.time())
            try:
                ok = restart()
            except Exception as error:  # noqa
                ok, error_text = False, str(error)
            else:
                error_text = ""
            message = "%s tidak merespons; %s" % (
                component.name, "dimulai ulang" if ok else "gagal dimulai ulang %s" % error_text)
            log(message)
            notify(message)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
