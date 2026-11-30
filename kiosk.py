#!/usr/bin/env python3
"""Mode kiosk POCO-TUI: dashboard web layar penuh di layar HP.

Diluncurkan dari menu TUI (Sistem > Mode kiosk). Menjalankan compositor Wayland `cage`
dengan browser layar penuh yang membuka dashboard web lokal. Hotspot tetap berjalan.
Tahan tombol POWER ~3 detik untuk kembali ke TUI.

Bisa juga dijalankan manual dari tty: `sudo pocotui-kiosk`.
"""

import fcntl
import hashlib
import json
import os
import secrets
import select
import shutil
import signal
import ssl
import subprocess
import sys
import time
import urllib.request

import pocotui

pocotui.load_project_env()

HOLD_SECONDS = 3.0
TOKEN_SECONDS = 24 * 3600
BROWSERS = (
    # (perintah, argumen kiosk) - chromium paling andal untuk kiosk di Wayland.
    ("chromium", ["--kiosk", "--no-first-run", "--noerrdialogs", "--disable-infobars",
                  "--disable-session-crashed-bubble", "--ozone-platform=wayland"]),
    ("chromium-browser", ["--kiosk", "--no-first-run", "--noerrdialogs", "--disable-infobars",
                          "--disable-session-crashed-bubble", "--ozone-platform=wayland"]),
    ("firefox", ["--kiosk"]),
    ("firefox-esr", ["--kiosk"]),
)


def log(msg):
    print("kiosk: %s" % msg, flush=True)


def find_browser():
    wanted = os.environ.get("KIOSK_BROWSER", "").strip()
    for name, args in BROWSERS:
        if wanted and name != wanted:
            continue
        path = shutil.which(name)
        if path:
            return name, path, args
    if wanted and shutil.which(wanted):
        return wanted, shutil.which(wanted), []
    return None


def start_seatd_service():
    """Nyalakan service seatd (OpenRC/systemd) lalu tunggu socket-nya muncul."""
    for command in (["rc-service", "seatd", "start"], ["systemctl", "start", "seatd"]):
        if shutil.which(command[0]):
            subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            break
    for _ in range(20):
        if os.path.exists("/run/seatd.sock"):
            return True
        time.sleep(0.1)
    return False


def seat_wrapper(start_service=False):
    """cage butuh seat (akses DRM + input). Urutan:

    1. seatd sudah berjalan (/run/seatd.sock).
    2. Proses ini berada dalam sesi logind (XDG_SESSION_ID). /run/systemd/seats saja tidak cukup:
       elogind membuatnya, tetapi TUI di tty1 dari inittab/systemd tidak punya sesi login,
       sehingga logind menolak membuka seat ("Backend 'logind' failed to open seat").
    3. seatd-launch: menjalankan seatd sementara khusus untuk cage.
    4. Menyalakan service seatd.
    """
    if os.path.exists("/run/seatd.sock"):
        return []
    if os.environ.get("XDG_SESSION_ID") and os.path.isdir("/run/systemd/seats"):
        return []
    if shutil.which("seatd-launch"):
        return ["seatd-launch", "--"]
    if start_service and shutil.which("seatd") and start_seatd_service():
        return []
    return None


def missing_requirements():
    """Daftar paket yang kurang; kosong berarti kiosk bisa dijalankan."""
    missing = []
    if not shutil.which("cage"):
        missing.append("cage")
    if seat_wrapper() is None and not shutil.which("seatd"):
        missing.append("seatd (apk add seatd)")
    if not find_browser():
        missing.append("browser (chromium/firefox)")
    if not shutil.which("streamlit"):
        missing.append("streamlit (dashboard web)")
    return missing


def dashboard_url():
    port = os.environ.get("DASHBOARD_PORT", "7890")
    scheme = "https" if os.environ.get("DASHBOARD_TLS_CERT") else "http"
    return "%s://127.0.0.1:%s/" % (scheme, port)


def dashboard_up(url):
    context = ssl._create_unverified_context() if url.startswith("https") else None
    try:
        with urllib.request.urlopen(url, timeout=2, context=context) as response:
            return response.status < 500
    except Exception:
        return False


def ensure_dashboard(url):
    if dashboard_up(url):
        return True
    log("dashboard belum berjalan, mencoba menyalakan service...")
    for command in (["systemctl", "start", "pocotui-dashboard.service"],
                    ["rc-service", "pocotui-dashboard", "start"]):
        if shutil.which(command[0]):
            subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        if dashboard_up(url):
            return True
        time.sleep(1)
    return False


# -- token login ----------------------------------------------------------------
# Formatnya sama dengan dashboard_streamlit.py: {sha256(token): kedaluwarsa}.
def session_file():
    return os.environ.get("DASHBOARD_SESSION_FILE") or os.path.join(
        os.path.expanduser("~"), ".pocotui_dashboard_sessions.json")


def _update_sessions(change):
    path = session_file()
    # Lock & nama tmp sama dengan dashboard_streamlit.py: tidak saling menimpa sesi.
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _update_sessions_locked(path, change)


def _update_sessions_locked(path, change):
    try:
        with open(path) as f:
            sessions = json.load(f)
        if not isinstance(sessions, dict):
            sessions = {}
    except (OSError, ValueError):
        sessions = {}
    change(sessions)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(sessions, f)
    os.replace(tmp, path)


def mint_token():
    """Login otomatis: layar sentuh HP tidak praktis untuk mengetik password."""
    if not os.environ.get("DASHBOARD_PASSWORD"):
        return None
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    _update_sessions(lambda s: s.__setitem__(digest, time.time() + TOKEN_SECONDS))
    return token


def revoke_token(token):
    if token:
        digest = hashlib.sha256(token.encode()).hexdigest()
        try:
            _update_sessions(lambda s: s.pop(digest, None))
        except OSError:
            pass


# -- tombol POWER -----------------------------------------------------------------
def open_power_keys():
    fds = []
    for path, _name, can_grab in pocotui.find_key_devices():
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            continue
        if can_grab:
            # Ambil alih tombol fisik agar POWER tidak memicu suspend/poweroff sistem.
            try:
                fcntl.ioctl(fd, pocotui.EVIOCGRAB, 1)
            except OSError:
                pass
        fds.append(fd)
    return fds


def power_held(fds, state):
    """Baca event; True jika POWER sudah ditahan >= HOLD_SECONDS."""
    if not fds:                 # tanpa tombol: tetap kiosk sampai browser/cage berhenti
        time.sleep(0.2)
        return False
    try:
        ready, _, _ = select.select(fds, [], [], 0.2)
    except (OSError, ValueError):
        return False
    for fd in ready:
        try:
            data = os.read(fd, pocotui.EVENT.size * 32)
        except OSError:
            continue
        for off in range(0, len(data) - pocotui.EVENT.size + 1, pocotui.EVENT.size):
            _, _, typ, code, val = pocotui.EVENT.unpack_from(data, off)
            if typ == pocotui.EV_KEY and code == pocotui.KEY_POWER:
                if val == 1:
                    state["down_at"] = time.monotonic()
                elif val == 0:
                    state["down_at"] = None
    down_at = state.get("down_at")
    return bool(down_at and time.monotonic() - down_at >= HOLD_SECONDS)


# -- browser ----------------------------------------------------------------------
def launch(url):
    name, path, args = find_browser()
    runtime = "/run/user/%d" % os.getuid()
    os.makedirs(runtime, mode=0o700, exist_ok=True)
    profile = os.path.join(pocotui.RUN, "kiosk-profile")
    os.makedirs(profile, mode=0o700, exist_ok=True)
    env = os.environ.copy()
    env.update({"XDG_RUNTIME_DIR": runtime, "HOME": profile, "MOZ_ENABLE_WAYLAND": "1"})
    browser = [path] + args
    if name.startswith("chromium"):
        browser += ["--user-data-dir=%s" % profile]
        if os.geteuid() == 0:
            browser.append("--no-sandbox")       # chromium menolak jalan sebagai root tanpa ini
        if url.startswith("https"):
            browser.append("--ignore-certificate-errors")   # sertifikat self-signed, hanya 127.0.0.1
    else:
        browser += ["--profile", profile]
    browser.append(url)
    log("menjalankan %s di cage" % name)
    seat = seat_wrapper(start_service=True)
    if seat is None:
        raise RuntimeError("tidak ada seat untuk cage: pasang seatd (apk add seatd)")
    log("seat: %s" % (" ".join(seat) if seat else "seatd/logind yang sudah berjalan"))
    return subprocess.Popen(seat + ["cage", "-s", "--"] + browser, env=env,
                            stdout=subprocess.DEVNULL, stderr=open(os.path.join(pocotui.RUN, "kiosk.log"), "ab"),
                            start_new_session=True)


def stop(proc):
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass


def back_to_tui():
    """Kembali ke TUI di terminal yang sama (systemd/inittab tetap mengawasi proses ini)."""
    argv = json.loads(os.environ.get("POCOTUI_ARGV", "[]")) or [pocotui.script_path("pocotui.py")]
    os.environ.pop("POCOTUI_ARGV", None)
    # Lewat pocotui-tty bila ada: font konsol besar dipasang lagi (cage bisa mengubahnya).
    tty = shutil.which("pocotui-tty")
    if tty:
        os.execv(tty, [tty] + argv[1:])
    os.execv(sys.executable, [sys.executable] + argv)


def run():
    missing = missing_requirements()
    if missing:
        log("tidak bisa masuk mode kiosk, kurang: %s" % ", ".join(missing))
        time.sleep(4)
        return
    # Ambil alih tombol sedini mungkin: selama menunggu dashboard, POWER tidak boleh
    # sampai ke logind/acpid (bisa suspend/poweroff).
    fds = open_power_keys()
    try:
        run_kiosk(fds)
    finally:
        for fd in fds:          # menutup fd = melepas grab
            try:
                os.close(fd)
            except OSError:
                pass


def run_kiosk(fds):
    url = dashboard_url()
    if not ensure_dashboard(url):
        log("dashboard web tidak menjawab di %s" % url)
        time.sleep(4)
        return
    token = None
    try:
        token = mint_token()
    except OSError as error:
        log("gagal membuat token login: %s" % error)
    if token:
        url += "?auth=" + token
    proc = launch(url)
    state = {}
    try:
        while proc.poll() is None:
            if power_held(fds, state):
                log("POWER ditahan, kembali ke TUI")
                break
    finally:
        stop(proc)
        revoke_token(token)
    if proc.returncode not in (0, None, -signal.SIGTERM):
        log("browser berhenti (kode %s); lihat %s/kiosk.log" % (proc.returncode, pocotui.RUN))
        log("jika log menyebut 'open seat': pastikan seatd terpasang (apk add seatd)")
        time.sleep(3)


def main():
    if os.geteuid() == 0:
        os.makedirs(pocotui.RUN, exist_ok=True)
    else:
        pocotui.RUN = "/tmp/pocotui-%d" % os.getuid()
        os.makedirs(pocotui.RUN, exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    try:
        run()
    except Exception as error:
        log("error: %s" % error)
        time.sleep(4)
    if os.environ.get("POCOTUI_ARGV") is not None:
        back_to_tui()


if __name__ == "__main__":
    main()
