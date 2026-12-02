#!/usr/bin/env python3
"""Mode kiosk POCO-TUI: dashboard web layar penuh di layar HP.

Diluncurkan dari menu TUI (Sistem > Mode kiosk). Menjalankan compositor Wayland dengan browser
layar penuh yang membuka dashboard web lokal. Hotspot tetap berjalan.

- `sway` (disarankan): layar sentuh + keyboard virtual `wvkbd` yang muncul otomatis saat kolom teks
  disentuh (input-method) dan bisa dibuka/ditutup dengan VOL+.
- `cage` (cadangan): layar sentuh saja; cage tidak mendukung layer-shell sehingga keyboard virtual
  tidak bisa tampil.

Tahan tombol POWER ~3 detik untuk kembali ke TUI.

Bisa juga dijalankan manual dari tty: `sudo pocotui-kiosk`.
"""

import fcntl
import hashlib
import glob
import json
import os
import secrets
import select
import shlex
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
CHROMIUM_ARGS = [
    "--no-first-run", "--noerrdialogs", "--disable-infobars", "--disable-session-crashed-bubble",
    "--ozone-platform=wayland",
    "--touch-events=enabled",                       # sentuhan sebagai touch, bukan mouse
    "--enable-wayland-ime", "--wayland-text-input-version=3",   # keyboard virtual otomatis
]
BROWSERS = (
    # chromium paling andal untuk kiosk di Wayland (sentuhan + input method).
    ("chromium", CHROMIUM_ARGS),
    ("chromium-browser", CHROMIUM_ARGS),
    ("firefox", []),
    ("firefox-esr", []),
)
KEYBOARDS = ("wvkbd-mobintl", "wvkbd-deskintl", "wvkbd")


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


def find_compositor():
    """KIOSK_COMPOSITOR=sway|cage; otomatis: sway (sentuh + keyboard virtual) lalu cage."""
    wanted = os.environ.get("KIOSK_COMPOSITOR", "").strip().lower()
    for name in ((wanted,) if wanted else ("sway", "cage")):
        if shutil.which(name):
            return name
    return None


def find_keyboard():
    for name in KEYBOARDS:
        path = shutil.which(name)
        if path:
            return path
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
    if not find_compositor():
        missing.append("sway (atau cage)")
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
    has_service = any(os.path.exists(p) for p in (
        "/etc/systemd/system/pocotui-dashboard.service", "/etc/init.d/pocotui-dashboard"))
    # Streamlit butuh waktu lama untuk start di HP: tunggu service, jangan jalankan salinan kedua
    # (port bentrok, service masuk loop restart, dan proses yatim tak bisa dikendalikan service).
    for _ in range(60 if has_service else 5):
        if dashboard_up(url):
            return True
        time.sleep(1)
    if has_service:
        return False
    # Tanpa service (mis. Streamlit dipasang otomatis setelah install.sh): jalankan langsung.
    script = pocotui.script_path("pocotui_dashboard.py")
    if os.path.isfile(script):
        log("service dashboard tidak ada; menjalankan %s langsung" % script)
        with open(os.path.join(pocotui.RUN, "dashboard.log"), "ab") as out:
            subprocess.Popen([sys.executable, script], stdin=subprocess.DEVNULL, stdout=out,
                             stderr=subprocess.STDOUT, start_new_session=True,
                             cwd=os.path.dirname(script))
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


def _token_marker():
    return os.path.join(pocotui.RUN, "kiosk-token")


def mint_token():
    """Login otomatis: layar sentuh HP tidak praktis untuk mengetik password."""
    if not os.environ.get("DASHBOARD_PASSWORD"):
        return None
    # Token dari kiosk sebelumnya yang tidak sempat dicabut (crash/mati listrik): cabut dulu.
    try:
        with open(_token_marker()) as f:
            stale = f.read().strip()
        if stale:
            _update_sessions(lambda s: s.pop(stale, None))
    except OSError:
        pass
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    _update_sessions(lambda s: s.__setitem__(digest, time.time() + TOKEN_SECONDS))
    pocotui.write_private(_token_marker(), digest)
    return token


def revoke_token(token):
    if token:
        digest = hashlib.sha256(token.encode()).hexdigest()
        try:
            _update_sessions(lambda s: s.pop(digest, None))
            os.unlink(_token_marker())
        except OSError:
            pass
    try:
        os.unlink(os.path.join(pocotui.RUN, "kiosk-start.html"))
    except OSError:
        pass


# -- tombol POWER -----------------------------------------------------------------
def is_touch_device(path):
    """Perangkat dengan sumbu ABS (layar sentuh) tidak boleh di-grab: compositor butuh event-nya."""
    abs_caps = pocotui.rd("/sys/class/input/%s/device/capabilities/abs" % os.path.basename(path))
    return bool(abs_caps.strip().strip("0 "))


def log_input_devices():
    """Catat perangkat input ke kiosk.log untuk diagnosis layar sentuh."""
    for ev in sorted(os.listdir("/sys/class/input")) if os.path.isdir("/sys/class/input") else []:
        if not ev.startswith("event"):
            continue
        name = pocotui.rd("/sys/class/input/%s/device/name" % ev)
        touch = "sentuh" if is_touch_device("/dev/input/" + ev) else "-"
        log("input %s: %s (%s)" % (ev, name, touch))


def open_power_keys():
    fds = []
    for path, _name, can_grab in pocotui.find_key_devices():
        if is_touch_device(path):
            can_grab = False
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


def toggle_keyboard():
    """VOL+: buka/tutup keyboard virtual (wvkbd: SIGRTMIN = toggle)."""
    for name in KEYBOARDS:
        out = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True).stdout
        for pid in out.split():
            try:
                os.kill(int(pid), signal.SIGRTMIN)
            except (OSError, ValueError):
                pass


def sway_socket():
    runtime = "/run/user/%d" % os.getuid()
    socks = sorted(glob.glob(os.path.join(runtime, "sway-ipc.*.sock")), key=os.path.getmtime)
    return socks[-1] if socks else None


def close_app_window():
    """VOL-: tutup jendela situs yang sedang tampil (bukan dashboard) lalu kembali ke dashboard."""
    sock = sway_socket()
    if not sock or not shutil.which("swaymsg"):
        return
    try:
        out = subprocess.run(["swaymsg", "-s", sock, "-t", "get_tree"], capture_output=True, text=True,
                             timeout=3).stdout
        tree = json.loads(out or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return

    def walk(node):
        yield node
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            yield from walk(child)
    focused = next((n for n in walk(tree) if n.get("focused") and n.get("type") == "con"), None)
    if not focused or "dash" in (focused.get("marks") or []) or "POCO-TUI" in (focused.get("name") or ""):
        return                                   # dashboard sendiri tidak ditutup (keluar = tahan POWER)
    subprocess.run(["swaymsg", "-s", sock, "[con_id=%d] kill" % focused["id"]], capture_output=True, timeout=3)
    subprocess.run(["swaymsg", "-s", sock, '[con_mark="dash"] focus'], capture_output=True, timeout=3)


def power_held(fds, state):
    """Baca event; True jika POWER sudah ditahan >= HOLD_SECONDS. VOL+ membuka/menutup keyboard."""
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
            if typ == pocotui.EV_KEY and code == pocotui.KEY_VOLUP and val == 1:
                toggle_keyboard()
            if typ == pocotui.EV_KEY and code == pocotui.KEY_VOLDOWN and val == 1:
                close_app_window()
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
    compositor = find_compositor()
    browser = [path] + args
    if name.startswith("chromium"):
        # sway: jendela app biasa (bukan --kiosk/fullscreen) agar keyboard virtual mendorong
        # halaman ke atas, tidak menutupinya. cage: --kiosk layar penuh.
        # URL berisi token login tidak boleh muncul di argv (/proc/*/cmdline bisa dibaca semua akun):
        # browser membuka file lokal 0600 yang langsung mengalihkan ke dashboard.
        start = start_page(url)
        browser.append("--app=%s" % start if compositor == "sway" else "--kiosk")
        if compositor != "sway":
            browser.append(start)
        browser += ["--user-data-dir=%s" % profile]
        if os.geteuid() == 0:
            browser.append("--no-sandbox")       # chromium menolak jalan sebagai root tanpa ini
            browser.append("--test-type")        # sembunyikan bilah peringatan "--no-sandbox"
        if url.startswith("https"):
            browser.append("--ignore-certificate-errors")   # sertifikat self-signed, hanya 127.0.0.1
    else:
        browser += ["--kiosk", "--profile", profile, start_page(url)]
    seat = seat_wrapper(start_service=True)
    if seat is None:
        raise RuntimeError("tidak ada seat untuk %s: pasang seatd (apk add seatd)" % compositor)
    log("seat: %s" % (" ".join(seat) if seat else "seatd/logind yang sudah berjalan"))
    log_input_devices()
    if compositor == "sway":
        command = seat + ["sway", "-c", write_sway_config(browser)]
        if not find_keyboard():
            log("wvkbd tidak ada: keyboard virtual tidak tersedia (apk add wvkbd-mobintl)")
    else:
        log("cage: layar sentuh saja, tanpa keyboard virtual (pasang sway + wvkbd-mobintl)")
        command = seat + ["cage", "-s", "--"] + browser
    log("menjalankan %s di %s" % (name, compositor))
    return subprocess.Popen(command, env=env,
                            stdout=subprocess.DEVNULL, stderr=open(os.path.join(pocotui.RUN, "kiosk.log"), "ab"),
                            start_new_session=True)


def keyboard_supports(keyboard, flag):
    """wvkbd keluar bila diberi opsi yang tidak dikenal (versi lama tanpa --auto)."""
    try:
        out = subprocess.run([keyboard, "--help"], capture_output=True, text=True, timeout=3)
        return flag in (out.stdout + out.stderr)
    except (OSError, subprocess.TimeoutExpired):
        return False


def write_sway_config(browser):
    """Konfigurasi sway khusus kiosk: tanpa bar/border, keyboard virtual tersembunyi, keluar
    saat browser ditutup."""
    keyboard = find_keyboard()
    lines = [
        "# Dibuat otomatis oleh POCO-TUI kiosk.py",
        "default_border none",
        "default_floating_border none",
        # Situs dari pintasan terbuka sebagai tab: judul tab hanya tampil bila ada >1 jendela,
        # bisa diketuk untuk kembali ke dashboard.
        "workspace_layout tabbed",
        "hide_edge_borders --smart-titles both",
        "font pango:sans 15",
        'for_window [title="POCO-TUI"] mark dash',
        "focus_follows_mouse no",
        "seat * hide_cursor 1000",
        "output * bg #07111c solid_color",
        "input type:touch events enabled",
    ]
    if keyboard:
        # --auto: muncul sendiri saat kolom teks disentuh (input-method-v2); --hidden: awal tersembunyi.
        flags = " --hidden" + (" --auto" if keyboard_supports(keyboard, "--auto") else "")
        lines.append("exec %s%s" % (shlex.quote(keyboard), flags))
    lines.append("exec sh -c %s" % shlex.quote("%s; swaymsg exit" % shlex.join(browser)))
    path = os.path.join(pocotui.RUN, "kiosk-sway.conf")
    pocotui.write_private(path, "\n".join(lines) + "\n")
    return path


def start_page(url):
    """Halaman lokal (0600) yang mengalihkan ke URL dashboard; mengembalikan URL file://."""
    path = os.path.join(pocotui.RUN, "kiosk-start.html")
    safe = url.replace("&", "&amp;").replace('"', "&quot;")
    pocotui.write_private(path, '<!doctype html><meta charset="utf-8">'
                          '<meta http-equiv="refresh" content="0;url=%s">' % safe)
    return "file://" + path


TERMINAL_PORT = 7681


def start_terminal():
    """Terminal web (ttyd) untuk tab Terminal di kiosk. Hanya di loopback (browser kiosk ada di
    HP ini) dan lewat `login`: tetap perlu user + sandi, tidak ada shell root tanpa autentikasi."""
    ttyd = shutil.which("ttyd")
    if not ttyd:
        log("ttyd tidak ada: tab Terminal tidak tersedia (apk add ttyd)")
        return None
    login = shutil.which("login") or "/bin/login"
    cmd = [ttyd, "-i", "lo", "-p", str(TERMINAL_PORT), "-t", "fontSize=17", "-t", "disableLeaveAlert=true"]
    try:
        help_text = subprocess.run([ttyd, "--help"], capture_output=True, text=True, timeout=5)
        if "--writable" in help_text.stdout + help_text.stderr:
            cmd.append("-W")                 # ttyd >= 1.7: default hanya-baca
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        return subprocess.Popen(cmd + [login], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=open(os.path.join(pocotui.RUN, "kiosk.log"), "ab"),
                                start_new_session=True)
    except OSError as error:
        log("ttyd gagal: %s" % error)
        return None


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
    # Tampilan kiosk: halaman ringkas layar sentuh (tombol besar, QR WiFi), bukan dashboard desktop.
    url += "?view=kiosk"
    if token:
        url += "&auth=" + token
    terminal = start_terminal()
    proc = launch(url)
    state = {}
    try:
        while proc.poll() is None:
            if power_held(fds, state):
                log("POWER ditahan, kembali ke TUI")
                break
    finally:
        stop(proc)
        if terminal:
            stop(terminal)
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
