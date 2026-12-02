#!/usr/bin/env python3
"""POCO-TUI Telegram bot for status and read-only device checks."""
import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request

# .env dimuat dengan loader yang sama seperti TUI/dashboard (urutan & aturan identik).
try:
    from pocotui_env import load_project_env
except ImportError:
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from pocotui_env import load_project_env
ENV_FILE = load_project_env() or "/etc/pocotui/.env"

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
ALLOWED_USER_ID = os.environ.get("TELEGRAM_ALLOWED_USER_ID", "")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "")
REMOTE_URL = os.environ.get("REMOTE_URL", "")
MODEL = os.environ.get("LLM_MODEL", "")
OFFSET = 0

NEON = "⚡"


def tg(method, data=None):
    url = f"{API_URL}/bot{TOKEN}/{method}"
    req = urllib.request.Request(url, data=json.dumps(data).encode(),
                                headers={"Content-Type": "application/json"}) if data else urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"ok": False, "error": str(e)}


def run(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return str(e)


def _battery():
    bat = run("cat /sys/class/power_supply/*/capacity 2>/dev/null | head -1").strip()
    status = run("cat /sys/class/power_supply/*/status 2>/dev/null | head -1").strip()
    return f"🔋 Battery : {bat or '?'}%" + (f" ({status})" if status else "")


def _temp():
    temp = run("cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null").strip()
    return "🌡 Temp    : " + (f"{int(temp)/1000:.1f}°C" if temp.isdigit() else "?")


def _load():
    return "⚙️ Load    : " + (run("awk '{print $1}' /proc/loadavg").strip() or "?")


def _mem():
    return "🧠 Mem     : " + (run("free -h | awk '/^Mem:/{print $3\"/\"$2}'").strip() or "?")


def _ip():
    # awk, bukan grep -P: busybox (Alpine/postmarketOS) tidak mendukung -P.
    out = run(["ip", "-4", "-o", "addr", "show"])
    addrs = [f.split("/")[0] for line in out.splitlines() for i, f in enumerate(line.split())
             if i > 0 and line.split()[i - 1] == "inet" and not f.startswith("127.")]
    return "🌐 IP      : " + (" ".join(addrs) or "?")


def hotspot_iface():
    """Interface AP yang dipakai POCO-TUI (ap0 virtual, atau wlan langsung)."""
    for path in ("/run/pocotui/state.json",):
        try:
            with open(path) as f:
                ap = json.load(f).get("ap")
            if ap:
                return ap
        except (OSError, ValueError, AttributeError):
            pass
    try:
        with open(os.environ.get("POCOTUI_CONFIG", "/etc/pocotui/config.json")) as f:
            cfg = json.load(f)
        if not cfg.get("virtual_ap", True):
            wlan = cfg.get("wlan", "auto")
            return "wlan0" if wlan in ("", "auto") else wlan
        return cfg.get("ap_name", "ap0")
    except (OSError, ValueError, AttributeError):
        return "ap0"


def _internet():
    ok = "1 received" in run("ping -c1 -W2 8.8.8.8 2>/dev/null")
    return "📡 Net     : " + ("🟢 ONLINE" if ok else "🔴 OFFLINE")


def _clients():
    out = run(["ip", "neigh", "show", "dev", hotspot_iface()]).strip()
    rows = [line for line in out.splitlines() if "lladdr" in line and "FAILED" not in line]
    return f"👥 Klien   : {len(rows)} terhubung" + ("".join("\n   " + r.split()[0] for r in rows) if rows else "")


def sms_inbox(limit=5):
    """SMS masuk terbaru. `-m any`: indeks modem berubah setelah modem reset."""
    listing = run(["mmcli", "-m", "any", "--messaging-list-sms"], timeout=15)
    paths = re.findall(r"/org/freedesktop/ModemManager1/SMS/\d+", listing)
    messages = []
    for path in paths:
        out = run(["mmcli", "-s", path, "-K"], timeout=10)
        fields, last = {}, None
        for line in out.splitlines():
            match = re.match(r"^\s*([a-z][\w.\-]*)\s*:\s?(.*)$", line)
            if match and "." in match.group(1):
                last = match.group(1)
                fields[last] = match.group(2).strip()
            elif last:
                fields[last] += "\n" + line.strip()
        if fields.get("sms.properties.pdu-type") == "submit":
            continue
        messages.append((fields.get("sms.properties.timestamp", ""), fields.get("sms.content.number", "?"),
                         fields.get("sms.content.text", "")))
    if not messages:
        if any(word in listing.lower() for word in ("error", "no such file", "not found")):
            return "⚠️ SMS tidak bisa dibaca: %s" % listing.strip()[-300:]
        return "📭 Tidak ada SMS"
    messages.sort(reverse=True)
    return "\n\n".join("✉️ %s · %s\n%s" % (n, ts[:16].replace("T", " "), text)
                       for ts, n, text in messages[:limit])


def _lte():
    out = run("mmcli -m any 2>/dev/null")
    info = [s.split("|")[-1].strip() for s in out.splitlines()
            if any(k in s for k in ("state:", "access tech:", "signal quality:", "operator name:"))]
    return "📶 LTE\n   " + ("\n   ".join(info) if info else "(modem tidak terdeteksi)")


def system_status():
    return (f"{NEON} POCO-TUI STATUS {NEON}\n"
            + "\n".join(f() for f in (_battery, _temp, _load, _mem, _ip, _internet)))


# Jawaban lokal tanpa LLM: kata kunci (ID/EN) -> fungsi pembaca data perangkat.
LOCAL_TOPICS = (
    (("baterai", "battery", "batre", "charging"), _battery),
    (("suhu", "temperature", "panas"), _temp),
    (("internet", "online", "offline", "koneksi"), _internet),
    (("klien", "clients", "terhubung"), _clients),
    (("lte", "sinyal", "signal", "operator", "modem", "4g"), _lte),
    (("ip",), _ip),
    (("ram", "memori", "memory"), _mem),
    (("cpu", "load"), _load),
)


def local_answer(text, strict=False):
    """Jawab pertanyaan umum langsung dari data perangkat; None jika tidak dikenali.

    strict: hanya pesan pendek (<= 6 kata) yang dijawab lokal, agar pertanyaan umum yang
    kebetulan memuat kata kunci ("cara menambah user docker") tetap diteruskan ke LLM.
    """
    words = set(re.findall(r"[a-z0-9]+", text.lower()))
    if strict and len(re.findall(r"\S+", text)) > 6:
        return None
    parts = [fn() for keys, fn in LOCAL_TOPICS if words & set(keys)]
    if not parts and words & {"status", "kondisi", "keadaan", "cek"}:
        return system_status()
    return "\n".join(parts) if parts else None


# BOT_LLM: auto (pakai LLM hanya jika dikonfigurasi), off (tanpa LLM), on (selalu coba LLM).
def _normalize_mode(value):
    value = (value or "").strip().lower()
    if value in ("off", "0", "false", "no", "tidak", "mati"):
        return "off"
    if value in ("on", "1", "true", "yes", "ya", "nyala"):
        return "on"
    return "auto"


LLM_MODE = _normalize_mode(os.environ.get("BOT_LLM", "auto"))


def set_llm_mode(mode):
    global LLM_MODE
    LLM_MODE = _normalize_mode(mode)


def llm_available():
    if LLM_MODE == "off":
        return False
    if LLM_MODE == "on":
        return True
    return bool((OLLAMA_URL and OLLAMA_MODEL)
                or (REMOTE_URL and MODEL and os.environ.get("LLM_API_KEY")))


NOT_UNDERSTOOD = ("Maaf, saya tidak mengerti. Coba tanya soal baterai, suhu, internet, klien, "
                  "LTE, IP, RAM, atau ketik /help.")


def ask_llm(prompt):
    if OLLAMA_URL and OLLAMA_MODEL:
        try:
            data = {"model": OLLAMA_MODEL, "prompt": prompt, "stream": False}
            req = urllib.request.Request(OLLAMA_URL, data=json.dumps(data).encode(),
                                        headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read()).get("response", "")
        except Exception:
            pass
    if not REMOTE_URL or not MODEL:
        return "LLM error: configure REMOTE_URL and LLM_MODEL in .env"
    if not os.environ.get("LLM_API_KEY"):
        return "LLM error: LLM_API_KEY is not configured in .env"
    try:
        data = {"model": MODEL, "messages": [{"role": "user", "content": prompt}], "stream": False}
        req = urllib.request.Request(REMOTE_URL, data=json.dumps(data).encode(),
                                    headers={"Content-Type": "application/json",
                                             "Authorization": f"Bearer {os.environ.get('LLM_API_KEY', '')}",
                                             "User-Agent": "curl/8.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())["choices"][0]["message"].get("content") or ""
    except Exception as e:
        return f"LLM error: {e}"


def docker_cmd(command):
    try:
        args = tuple(shlex.split(command))
    except ValueError:
        return "Perintah container tidak valid."
    allowed = {
        ("ps",): ["ps"],
        ("ps", "-a"): ["ps", "-a"],
        ("images",): ["images"],
        ("stats", "--no-stream"): ["stats", "--no-stream"],
    }
    if args not in allowed:
        return "Hanya perintah baca-saja yang diizinkan: ps [-a], images, stats --no-stream."
    for runtime in ("docker", "podman"):
        executable = shutil.which(runtime)
        if not executable:
            continue
        try:
            result = subprocess.run(
                [executable, *allowed[args]], capture_output=True, text=True, timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return "Gagal menjalankan %s: %s" % (runtime, error)
        if result.returncode == 0:
            return (result.stdout or "").strip() or "(tidak ada output)"
    return "Docker/Podman tidak tersedia atau perintah gagal."


def is_authorized_message(message):
    chat = message.get("chat", {})
    sender = message.get("from", {})
    chat_id = str(chat.get("id", ""))
    sender_id = str(sender.get("id", ""))
    if chat_id != CHAT_ID:
        return False
    if ALLOWED_USER_ID:
        return sender_id == ALLOWED_USER_ID
    return chat.get("type") == "private" and sender_id == CHAT_ID


def hotspot_control_disabled():
    return (
        "Kontrol hotspot lewat Telegram dinonaktifkan agar tidak melewati konfigurasi "
        "nftables, failover, dan fail-safe POCO-TUI. Gunakan menu Hotspot di POCO-TUI."
    )


# ---------------------------------------------------------------- unduh ISO
# Bot API Telegram hanya mengizinkan bot mengunduh file kiriman <= 20 MB, jadi ISO tidak bisa dikirim
# sebagai lampiran. Sebagai gantinya HP mengunduh langsung dari URL ke folder ISO (USB installer).
ISO_DIR = os.environ.get("ISO_DIR", "").strip() or "/var/lib/pocotui/iso"
# Bot API resmi: bot hanya boleh mengunduh file <= 20 MB. Local Bot API Server (telegram-bot-api
# --local) menaikkan batas ke 2 GB; arahkan TELEGRAM_API_URL ke server itu (mis. http://127.0.0.1:8081).
API_URL = (os.environ.get("TELEGRAM_API_URL", "").strip() or "https://api.telegram.org").rstrip("/")
LOCAL_API = API_URL != "https://api.telegram.org"
FILE_LIMIT = (2000 if LOCAL_API else 20) * 1024 * 1024
ISO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,150}\.(iso|img)$")
ISO_DOWNLOAD = {"thread": None, "stop": threading.Event(), "name": None, "done": 0, "total": 0}
ISO_LOCK = threading.Lock()          # cek "sedang mengunduh?" + mulai unduhan harus atomik
CAMERA_LOCK = threading.Lock()       # /foto bersamaan: satu per satu (kamera tidak saling dimatikan)
HEARTBEAT = "/run/pocotui-bot.heartbeat" if os.geteuid() == 0 else "/tmp/pocotui-bot.heartbeat"


def start_iso_thread(name, args):
    """Mulai unduhan ISO bila belum ada yang berjalan. None = berhasil, teks = alasan ditolak."""
    with ISO_LOCK:
        if ISO_DOWNLOAD["thread"] and ISO_DOWNLOAD["thread"].is_alive():
            return "Masih mengunduh %s. /iso status atau /iso batal" % ISO_DOWNLOAD["name"]
        ISO_DOWNLOAD["stop"].clear()
        thread = threading.Thread(target=iso_download, args=args, daemon=True)
        ISO_DOWNLOAD["thread"] = thread
        ISO_DOWNLOAD["name"] = name
        thread.start()
    return None


def notify(text):
    tg("sendMessage", {"chat_id": CHAT_ID, "text": text[:4000]})


def iso_name_from_url(url, override=None):
    name = override or urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])
    if not ISO_NAME_RE.match(name or ""):
        raise ValueError("nama file harus berakhiran .iso/.img dan hanya huruf, angka, . _ + - "
                         "(tambahkan nama: /iso <url> <nama.iso>)")
    return name


def human(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return "%.1f %s" % (size, unit)
        size /= 1024.0


def open_url(url):
    req = urllib.request.Request(url, headers={"User-Agent": "pocotui-iso/1.0"})
    response = urllib.request.urlopen(req, timeout=30)
    return response, int(response.headers.get("Content-Length") or 0)


def iso_download(url, name, sha256=None, opener=None):
    """Unduh ke ISO_DIR. opener() -> (stream, ukuran) untuk sumber selain URL (file Telegram)."""
    target = os.path.join(ISO_DIR, name)
    part = target + ".part"
    ISO_DOWNLOAD.update(name=name, done=0, total=0)
    try:
        os.makedirs(ISO_DIR, exist_ok=True)
        response, total = (opener or (lambda: open_url(url)))()
        with response:
            ISO_DOWNLOAD["total"] = total
            free = shutil.disk_usage(ISO_DIR).free
            if total and total > free - 200 * 1024 * 1024:
                raise RuntimeError("ruang kosong tidak cukup: butuh %s, tersedia %s" % (human(total), human(free)))
            notify("⬇️ Mengunduh %s%s" % (name, " (%s)" % human(total) if total else ""))
            digest = hashlib.sha256()
            last_report, last_pct = time.monotonic(), 0
            with open(part, "wb") as out:
                while True:
                    if ISO_DOWNLOAD["stop"].is_set():
                        raise RuntimeError("dibatalkan")
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    digest.update(chunk)
                    ISO_DOWNLOAD["done"] += len(chunk)
                    # Tanpa Content-Length ukuran tidak diketahui di awal: jaga sisa ruang disk.
                    if not total and ISO_DOWNLOAD["done"] % (64 * 1024 * 1024) < len(chunk) \
                            and shutil.disk_usage(ISO_DIR).free < 200 * 1024 * 1024:
                        raise RuntimeError("ruang disk hampir habis")
                    pct = int(ISO_DOWNLOAD["done"] * 100 / total) if total else 0
                    if time.monotonic() - last_report > 120 or (total and pct >= last_pct + 25):
                        last_report, last_pct = time.monotonic(), pct
                        notify("⏳ %s: %s%s" % (name, human(ISO_DOWNLOAD["done"]),
                                                " (%d%%)" % pct if total else ""))
        if total and ISO_DOWNLOAD["done"] != total:
            raise RuntimeError("unduhan tidak lengkap (%s dari %s)" % (human(ISO_DOWNLOAD["done"]), human(total)))
        if sha256 and digest.hexdigest() != sha256.lower():
            raise RuntimeError("checksum SHA-256 tidak cocok; file dibuang")
        os.replace(part, target)
        os.chmod(target, 0o644)
        notify("✅ %s selesai (%s)%s.\nPasang lewat TUI/dashboard: USB installer (ISO)."
               % (name, human(ISO_DOWNLOAD["done"]), ", SHA-256 cocok" if sha256 else ""))
    except Exception as error:
        try:
            os.unlink(part)
        except OSError:
            pass
        notify("❌ Unduhan %s gagal: %s" % (name, error))
    finally:
        ISO_DOWNLOAD.update(thread=None, name=None)


def telegram_file_opener(file_id):
    """Ambil file kiriman lewat getFile. Server lokal (--local) memberi path file di disk."""
    info = tg("getFile", {"file_id": file_id})
    if not info.get("ok"):
        raise RuntimeError(info.get("description") or info.get("error") or "getFile gagal")
    path = info["result"].get("file_path", "")
    if LOCAL_API and os.path.isabs(path) and os.path.isfile(path):
        return lambda: (open(path, "rb"), os.path.getsize(path))
    return lambda: open_url("%s/file/bot%s/%s" % (API_URL, TOKEN, urllib.parse.quote(path)))


def handle_document(document, caption=""):
    """File .iso/.img dikirim ke bot: simpan ke folder ISO (caption opsional: SHA-256)."""
    name = document.get("file_name") or ""
    size = int(document.get("file_size") or 0)
    if not name.lower().endswith((".iso", ".img")):
        return "File diterima, tetapi hanya .iso/.img yang disimpan untuk USB installer."
    if not ISO_NAME_RE.match(name):
        return "❌ Nama file hanya boleh huruf, angka, . _ + - (ganti nama file lalu kirim ulang)."
    if size > FILE_LIMIT:
        return ("❌ %s berukuran %s; Bot API Telegram membatasi unduhan bot %s.\n"
                "Pilihan: kirim link unduhan dengan /iso <url>%s"
                % (name, human(size), human(FILE_LIMIT),
                   "" if LOCAL_API else ", atau jalankan Local Bot API Server (telegram-bot-api --local) "
                   "dan atur TELEGRAM_API_URL untuk file sampai 2 GB."))
    if ISO_DOWNLOAD["thread"]:
        return "Masih mengunduh %s. /iso status atau /iso batal" % ISO_DOWNLOAD["name"]
    if os.path.exists(os.path.join(ISO_DIR, name)):
        return "%s sudah ada. Hapus dulu: /iso hapus %s" % (name, name)
    sha256 = caption.strip() if re.fullmatch(r"[0-9a-fA-F]{64}", caption.strip() or "") else None
    try:
        opener = telegram_file_opener(document["file_id"])
    except (RuntimeError, KeyError) as error:
        return "❌ Gagal mengambil file dari Telegram: %s" % error
    busy = start_iso_thread(name, ("telegram", name, sha256, opener))
    if busy:
        return busy
    return "Menyimpan %s (%s) ke %s%s" % (name, human(size), ISO_DIR, " (diverifikasi SHA-256)" if sha256 else "")


def iso_command(text):
    parts = text.split()
    sub = parts[1].lower() if len(parts) > 1 else "help"
    if sub in ("help", "bantuan"):
        return ("💿 ISO untuk USB installer\n"
                "/iso <url> [nama.iso] [sha256]  unduh ke HP\n"
                "/iso list      daftar ISO\n"
                "/iso status    progres unduhan\n"
                "/iso batal     batalkan unduhan\n"
                "/iso hapus <nama.iso>\n"
                "Atau kirim file .iso/.img langsung ke chat (caption opsional: SHA-256). "
                "Batas file kiriman: %s%s." % (human(FILE_LIMIT), "" if LOCAL_API else
                                               " (Bot API resmi); untuk ISO besar pakai link"))
    if sub == "list":
        try:
            names = sorted(n for n in os.listdir(ISO_DIR) if n.lower().endswith((".iso", ".img")))
        except OSError:
            names = []
        if not names:
            return "📭 Belum ada ISO di %s" % ISO_DIR
        lines = []
        for n in names:
            try:
                lines.append("• %s (%s)" % (n, human(os.path.getsize(os.path.join(ISO_DIR, n)))))
            except OSError:
                continue                            # symlink rusak / terhapus saat dibaca
        return "💿 ISO di %s:\n" % ISO_DIR + ("\n".join(lines) or "(kosong)")
    if sub == "status":
        if not ISO_DOWNLOAD["thread"]:
            return "Tidak ada unduhan berjalan."
        total = ISO_DOWNLOAD["total"]
        return "⏳ %s: %s%s" % (ISO_DOWNLOAD["name"], human(ISO_DOWNLOAD["done"]),
                               " dari %s" % human(total) if total else "")
    if sub in ("batal", "stop", "cancel"):
        if not ISO_DOWNLOAD["thread"]:
            return "Tidak ada unduhan berjalan."
        ISO_DOWNLOAD["stop"].set()
        return "Membatalkan unduhan %s..." % ISO_DOWNLOAD["name"]
    if sub in ("hapus", "delete", "rm"):
        name = parts[2] if len(parts) > 2 else ""
        if not ISO_NAME_RE.match(name) or not os.path.isfile(os.path.join(ISO_DIR, name)):
            return "ISO tidak ditemukan. Lihat /iso list"
        try:
            import usb_installer
            attached = usb_installer.Gadget().status().get("file", "")
        except Exception:  # noqa
            attached = ""
        if attached and os.path.realpath(attached) == os.path.realpath(os.path.join(ISO_DIR, name)):
            return "❌ %s sedang dipasang ke PC. Lepas dulu dari TUI/dashboard." % name
        os.unlink(os.path.join(ISO_DIR, name))
        return "🗑 %s dihapus" % name
    url = parts[1]
    if not url.lower().startswith(("https://", "http://")):
        return "Format: /iso <url> [nama.iso] [sha256]. Ketik /iso untuk bantuan."
    if ISO_DOWNLOAD["thread"]:
        return "Masih mengunduh %s. /iso status atau /iso batal" % ISO_DOWNLOAD["name"]
    name, sha256 = None, None
    for extra in parts[2:]:
        if re.fullmatch(r"[0-9a-fA-F]{64}", extra):
            sha256 = extra
        else:
            name = extra
    try:
        name = iso_name_from_url(url, name)
    except ValueError as error:
        return "❌ %s" % error
    if os.path.exists(os.path.join(ISO_DIR, name)):
        return "%s sudah ada. Hapus dulu: /iso hapus %s" % (name, name)
    busy = start_iso_thread(name, (url, name, sha256))
    if busy:
        return busy
    return "Mulai mengunduh %s ke %s%s" % (name, ISO_DIR, " (diverifikasi SHA-256)" if sha256 else "") + \
        ("\n⚠️ URL http:// tidak terenkripsi; sertakan SHA-256 untuk memastikan file utuh."
         if url.lower().startswith("http://") and not sha256 else "")


# ------------------------------------------------------------- keyboard & mouse USB
def hid_command(text):
    """/type <teks>, /key <kombinasi>, /mouse <dx> <dy> | click [right|double]."""
    try:
        import usb_hid
    except ImportError:
        return "Modul usb_hid tidak ditemukan; perbarui POCO-TUI."
    hid = usb_hid.HID()
    if not hid.status().get("active"):
        return "Keyboard & mouse USB belum aktif. Aktifkan dari TUI atau dashboard web."
    cmd, _, rest = text.partition(" ")
    try:
        if cmd == "/type":
            if not rest:
                return "Format: /type <teks>"
            hid.type_text(rest)
            return "⌨️ Terketik %d karakter" % len(rest)
        if cmd == "/key":
            if not rest:
                return "Format: /key ctrl+alt+del | enter | f12 | win+r ..."
            hid.key(rest.strip())
            return "⌨️ %s" % rest.strip()
        parts = rest.split()
        if parts and parts[0] == "click":
            button = "right" if "right" in parts else "left"
            hid.click(button, double="double" in parts)
            return "🖱 klik %s%s" % (button, " ganda" if "double" in parts else "")
        if len(parts) == 2:
            hid.mouse(dx=int(parts[0]), dy=int(parts[1]))
            return "🖱 gerak %s %s" % (parts[0], parts[1])
        return "Format: /mouse <dx> <dy> | /mouse click [right] [double]"
    except (usb_hid.HIDError, ValueError, OSError) as error:
        return "❌ %s" % error


def send_sms_command(text):
    """/sendsms <nomor> <pesan>"""
    import smsutil
    parts = text.split(None, 2)
    if len(parts) < 3:
        return "Format: /sendsms <nomor> <pesan>\nContoh: /sendsms 08123456789 Halo, hotspot sudah nyala."
    try:
        number = smsutil.send(parts[1], parts[2])
    except smsutil.SMSError as error:
        smsutil.record(smsutil.history_path("/tmp"), parts[1], parts[2], False, str(error))
        return "❌ %s" % error
    smsutil.record(smsutil.history_path("/tmp"), number, smsutil.clean_text(parts[2]), True)
    return "✅ SMS terkirim ke %s" % number


def usage_report():
    import multiguna as mg
    summary = mg.UsageMeter().summary()
    lines = ["📊 Pemakaian data",
             "Hari ini: ↓%s ↑%s" % tuple(mg.human_bytes(v) for v in summary["today"]),
             "Bulan ini: ↓%s ↑%s" % tuple(mg.human_bytes(v) for v in summary["month"]), ""]
    lines += ["%s  %s" % (d[5:], mg.human_bytes(rx + tx)) for d, rx, tx in summary["days"][-7:]]
    return "\n".join(lines) + "\n(diperbarui TUI tiap ±5 menit)"


def apps_report():
    import multiguna as mg
    states, error = mg.apps_status()
    if error:
        return "❌ %s" % error
    icon = {"running": "🟢", "stopped": "⚪", "none": "·"}
    return "🗄️ Server & NAS\n" + "\n".join(
        "%s %s%s" % (icon[states[k]], spec["name"], " — port %d" % spec["port"] if states[k] == "running" else "")
        for k, spec in mg.CATALOG.items()) + "\nKelola dari TUI > Multi-guna atau dashboard web."


def remote_report():
    import multiguna as mg
    ts = mg.tailscale_status()
    if not ts.get("installed"):
        return "Tailscale belum terpasang (apk add tailscale)."
    if not ts.get("running"):
        return "Tailscale tidak terhubung (%s). Hubungkan dari TUI > Multi-guna." % (ts.get("state") or "mati")
    return "🌐 Tailscale terhubung: %s (%s)" % (ts.get("ip"), ts.get("name"))


def handle(text):
    t = text.lower().strip()
    if t == "/iso" or t.startswith("/iso "):
        return iso_command(text.strip())
    if t.split(" ", 1)[0] in ("/type", "/key", "/mouse"):
        return hid_command(text.strip())
    if t in ("/status", "status"):
        return system_status()
    if t in ("/panel", "panel"):
        PLUS.send_panel()
        return None
    if t in ("/hotspot on", "/hotspot off", "/hotspot restart"):
        return PLUS.hotspot(t.split()[1])
    if t in ("/clients", "/klien", "/hotspot clients", "hotspot clients", "/hotspotclients"):
        return PLUS.clients()
    if t in ("/wifi", "wifi", "/qr"):
        return PLUS.wifi_qr()
    if t in ("/lokasi", "lokasi", "/location"):
        return PLUS.location()
    if t in ("/laporan", "laporan", "/report"):
        return PLUS.report()
    if t in ("/reboot", "/poweroff", "/daya"):
        PLUS.power_menu()
        return None
    if t.startswith("/laporan ") or t.startswith("/report "):
        at = t.split(" ", 1)[1].strip()
        value = "" if at in ("off", "mati") else at
        result = tui_control({"cmd": "set", "values": {"bot_report_time": value}})
        return ("🗒️ Laporan harian %s." % ("dimatikan" if not value else "tiap pukul " + value)) \
            if result.get("ok") else "❌ %s" % (result.get("errors") or result.get("error"))
    if t in ("/llm", "/llm status"):
        return "LLM: %s (mode %s)" % ("aktif" if llm_available() else "nonaktif", LLM_MODE)
    if t in ("/llm on", "/llm off", "/llm auto"):
        set_llm_mode(t.split()[1])
        return "Mode LLM: %s (sampai bot dimulai ulang; atur BOT_LLM di .env agar permanen)" % LLM_MODE
    if t.startswith("/ask ") or t.startswith("ask "):
        q = text.split(" ", 1)[1]
        if not llm_available():
            return local_answer(q) or "LLM nonaktif. " + NOT_UNDERSTOOD
        reply = ask_llm(q)
        if not reply or reply.startswith("LLM error"):
            return (local_answer(q) or system_status()) + "\n(LLM tidak bisa dihubungi)"
        return reply
    if t.startswith("/docker ") or t.startswith("/podman "):
        cmd = text.split(" ", 1)[1]
        return docker_cmd(cmd)[:4000]
    if t in ("/containers", "containers"):
        return docker_cmd("ps -a")[:4000]
    if t in ("/sms", "sms"):
        return sms_inbox()[:4000]
    if t in ("/lte", "lte"):
        return _lte()
    if t in ("/wifiscan", "wifiscan", "/wifi scan", "wifi scan"):
        return run("nmcli dev wifi list 2>&1 || true").strip()[:4000] or "(no output)"
    if t in ("/btscan", "btscan", "/bt scan", "bt scan"):
        return run("bluetoothctl scan on 2>/dev/null; sleep 8; bluetoothctl devices 2>&1; bluetoothctl scan off 2>/dev/null", timeout=20).strip()[:4000] or "(no output)"
    if t in ("/blescan", "blescan", "/ble scan", "ble scan"):
        return run("bluetoothctl scan on 2>/dev/null; sleep 8; bluetoothctl devices 2>&1 | grep -i 'Device' ; bluetoothctl scan off 2>/dev/null", timeout=20).strip()[:4000] or "(no output)"
    if t == "/volume" or t.startswith("/volume ") or t in ("/mute", "/unmute"):
        return volume_command(t)
    if t in ("/foto", "foto", "/photo", "/cctv", "/snapshot"):
        return photo_command() or "📷 Foto terkirim."
    if t in ("/cctv on", "/cctv off"):
        result = tui_control({"cmd": "set", "values": {"cctv_motion": t.endswith("on")}})
        return ("🚨 Mode CCTV %s." % ("AKTIF: gerakan difoto & dikirim ke sini" if t.endswith("on") else "mati")) \
            if result.get("ok") else "❌ %s" % result.get("error", "gagal")
    if t in ("/rekaman", "/cctv list"):
        events = (tui_control({"cmd": "camera", "action": "events", "limit": 5}).get("events") or [])
        if not events:
            return "📭 Belum ada rekaman gerakan."
        try:
            with open(events[0]["path"], "rb") as f:
                send_photo(f.read(), "🖼️ Rekaman terakhir %s" % events[0]["time"])
        except OSError as error:
            return "❌ %s" % error
        return "Rekaman lain: " + ", ".join(e["time"][11:] for e in events[1:]) if len(events) > 1 else "OK"
    if t in ("/kamera on", "/kamera off", "/camera on", "/camera off"):
        result = tui_control({"cmd": "camera", "action": "start" if t.endswith("on") else "stop"})
        return ("📷 Kamera %s." % ("dinyalakan" if t.endswith("on") else "dimatikan")) if result.get("ok") \
            else "❌ %s" % result.get("error", "gagal")
    if t.startswith("/sendsms") or t.startswith("/kirimsms"):
        return send_sms_command(text.strip())
    if t in ("/usage", "usage", "/kuota"):
        return usage_report()
    if t in ("/apps", "apps", "/server"):
        return apps_report()
    if t in ("/remote", "remote", "/tailscale"):
        return remote_report()
    if t in ("/hotspot clients", "hotspot clients", "/hotspotclients"):
        return _clients()[:4000]
    if t in ("/help", "help"):
        return ("⚡ NURA COMMANDS ⚡\n"
                "/panel (panel kendali live)\n/hotspot on|off|restart\n/klien (tombol putus/blokir/batasi)\n"
                "/wifi (QR)\n/lokasi\n/laporan [HH:MM|off]\n/daya (reboot/matikan)\n"
                "/status\n"
                "/hotspot clients\n"
                "/wifiscan\n/btscan\n/blescan\n"
                "/containers\n/docker ps [-a] | images | stats --no-stream\n"
                "/foto (foto kamera/CCTV)\n/cctv on|off (deteksi gerakan)\n/rekaman\n/volume [0-100|up|down|mute]\n/kamera on|off\n/sendsms <nomor> <pesan>\n/usage (pemakaian data)\n/apps (server & NAS)\n/remote (Tailscale)\n"
                "/sms\n/lte\n/iso (unduh ISO untuk USB installer)\n/type <teks> /key <tombol> /mouse (keyboard & mouse USB)\n/ask <q>\n/llm [on|off|auto]\n/help\n"
                "Atau tanya bebas: baterai, suhu, internet, klien, LTE, IP, RAM.")
    # Pertanyaan umum dijawab lokal dulu; LLM hanya untuk yang tidak dikenali.
    # Dengan LLM aktif, hanya pertanyaan pendek yang dijawab lokal (lihat local_answer).
    answer = local_answer(text, strict=llm_available())
    if answer:
        return answer
    if not llm_available():
        return NOT_UNDERSTOOD
    reply = ask_llm(f"Context:\n{system_status()}\n\nUser: {text}")
    if not reply or reply.startswith("LLM error"):
        return "LLM tidak bisa dihubungi, ini status perangkat:\n" + system_status()
    return reply


def self_check():
    last_inet = "OK"
    battery_warned = False
    while True:
        try:
            inet = "OK" if "1 received" in run("ping -c1 -W3 8.8.8.8 2>/dev/null") else "FAIL"
            if inet == "FAIL" and last_inet == "OK":
                tg("sendMessage", {"chat_id": CHAT_ID, "text": "⚠️ Internet DOWN — bot offline mode"})
            elif inet == "OK" and last_inet == "FAIL":
                tg("sendMessage", {"chat_id": CHAT_ID, "text": "✅ Internet restored"})
            bat = run("cat /sys/class/power_supply/*/capacity 2>/dev/null | head -1").strip()
            if bat.isdigit():
                if int(bat) <= 15 and not battery_warned:
                    tg("sendMessage", {"chat_id": CHAT_ID, "text": f"🔋 LOW BATTERY: {bat}%"})
                    battery_warned = True
                elif int(bat) > 20:
                    battery_warned = False   # peringatan lagi hanya setelah sempat terisi
            last_inet = inet
        except Exception:
            pass
        time.sleep(60)


# ------------------------------------------------------------------ inline keyboard
# callback_data (maks 64 byte): "c:<perintah>" menjalankan perintah teks yang sama, "m:<menu>" berpindah menu.
MENUS = {
    "main": ("⚡ POCO-TUI — pilih menu:", [
        [("📟 Panel kendali", "c:/panel"), ("📊 Status", "c:/status")],
        [("👥 Klien", "a:cl"), ("📶 QR WiFi", "a:qr"), ("📍 Lokasi", "a:loc")],
        [("📶 LTE", "c:/lte"), ("✉️ SMS", "c:/sms")],
        [("💿 ISO", "m:iso"), ("⌨️ Keyboard & mouse", "m:kbd")],
        [("📊 Pemakaian data", "c:/usage"), ("🗄️ Server & NAS", "c:/apps")],
        [("📷 Foto kamera", "c:/foto")],
        [("📡 Scan WiFi", "c:/wifiscan"), ("🌐 Remote", "c:/remote")],
        [("🧠 LLM", "m:llm"), ("❓ Bantuan", "c:/help")],
    ]),
    "iso": ("💿 ISO untuk USB installer.\nUnduh: kirim /iso <url> [nama.iso] [sha256]", [
        [("📃 Daftar ISO", "c:/iso list"), ("⏳ Status unduhan", "c:/iso status")],
        [("✖️ Batalkan unduhan", "c:/iso batal")],
        [("« Menu", "m:main")],
    ]),
    "kbd": ("⌨️ Keyboard & mouse USB (aktifkan dulu dari TUI/dashboard).\nKetik teks: /type <teks>", [
        [("Esc", "c:/key esc"), ("Tab", "c:/key tab"), ("Enter ⏎", "c:/key enter")],
        [("⬅️", "c:/key left"), ("⬆️", "c:/key up"), ("⬇️", "c:/key down"), ("➡️", "c:/key right")],
        [("Ctrl+Alt+Del", "c:/key ctrl+alt+del"), ("Alt+Tab", "c:/key alt+tab"), ("Win", "c:/key win")],
        [("F2", "c:/key f2"), ("F8", "c:/key f8"), ("F10", "c:/key f10"), ("F12", "c:/key f12"),
         ("Del", "c:/key delete")],
        [("🖱 ⬅️", "c:/mouse -80 0"), ("🖱 ⬆️", "c:/mouse 0 -80"), ("🖱 ⬇️", "c:/mouse 0 80"),
         ("🖱 ➡️", "c:/mouse 80 0")],
        [("Klik", "c:/mouse click"), ("Klik kanan", "c:/mouse click right"),
         ("Klik ganda", "c:/mouse click double")],
        [("« Menu", "m:main")],
    ]),
    "llm": ("🧠 Mode LLM bot", [
        [("Status", "c:/llm"), ("Auto", "c:/llm auto")],
        [("Nyala", "c:/llm on"), ("Mati", "c:/llm off")],
        [("« Menu", "m:main")],
    ]),
}
# Hasil perintah ini cukup ditampilkan sebagai notifikasi singkat (tanpa pesan baru di chat).
QUIET_PREFIXES = ("/key", "/mouse", "/llm")
BOT_COMMANDS = [
    ("panel", "Panel kendali live"), ("menu", "Menu tombol"), ("status", "Status perangkat"),
    ("hotspot", "/hotspot on | off | restart"), ("klien", "Perangkat terhubung + tombol"),
    ("wifi", "QR WiFi hotspot"), ("lokasi", "Lokasi GPS"), ("laporan", "Laporan / jadwal: /laporan 07:00"),
    ("daya", "Reboot / matikan HP"),
    ("lte", "Status modem LTE"), ("sms", "SMS terbaru"), ("sendsms", "Kirim SMS: /sendsms nomor pesan"), ("foto", "Foto kamera/CCTV"), ("volume", "Volume: /volume 70 | up | down | mute"), ("iso", "Unduh/daftar ISO"),
    ("type", "Ketik teks ke PC (keyboard USB)"), ("key", "Tekan tombol di PC"),
    ("mouse", "Gerak/klik mouse di PC"), ("usage", "Pemakaian data"), ("apps", "Server & NAS"),
    ("remote", "Akses jarak jauh"), ("help", "Bantuan"),
]


def keyboard_markup(menu):
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row]
                                for row in MENUS[menu][1]]}


def send_menu(menu="main"):
    tg("sendMessage", {"chat_id": CHAT_ID, "text": MENUS[menu][0], "reply_markup": keyboard_markup(menu)})


def tui_control(request, timeout=20):
    """Minta TUI melakukan aksi lewat kanal kontrol (unix socket root)."""
    import socket
    path = os.path.join(os.environ.get("POCOTUI_RUN") or "/run/pocotui", "control.sock")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path)
            sock.sendall((json.dumps(request) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        return json.loads(data.decode())
    except (OSError, ValueError) as error:
        return {"ok": False, "error": "POCO-TUI tidak bisa dihubungi: %s" % error}


def camera_snapshot():
    """Foto dari server kamera (dinyalakan dulu bila mati). Mengembalikan (jpeg, galat)."""
    import base64
    import ssl
    info = tui_control({"cmd": "camera"})
    if not info.get("ok"):
        return None, info.get("error", "POCO-TUI tidak berjalan")
    started = False
    if not info.get("running"):
        result = tui_control({"cmd": "camera", "action": "start"})
        if not result.get("ok"):
            return None, result.get("error", "kamera gagal dinyalakan")
        started = True
        time.sleep(3)
    scheme = "https" if info.get("tls") else "http"
    request = urllib.request.Request("%s://127.0.0.1:%d/snapshot.jpg" % (scheme, info["port"]))
    if info.get("password"):
        token = base64.b64encode(("%s:%s" % (info["user"], info["password"])).encode()).decode()
        request.add_header("Authorization", "Basic " + token)
    context = None
    if scheme == "https":
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    try:
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=25, context=context) as response:
                    return response.read(), None
            except urllib.error.HTTPError as error:
                detail = error.read(300).decode("utf-8", "replace")
                return None, "kamera: %s" % (re.sub(r"<[^>]+>", " ", detail).strip()[:250] or error)
            except OSError:
                time.sleep(2)              # server baru dinyalakan: tunggu sebentar
        return None, "server kamera tidak menjawab"
    finally:
        if started:
            tui_control({"cmd": "camera", "action": "stop"})


def send_photo(jpeg, caption="", mime="image/jpeg", filename="foto.jpg"):
    boundary = "pocotui%d" % int(time.time() * 1000)
    parts = []
    for name, value in (("chat_id", str(CHAT_ID)), ("caption", caption)):
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                      % (boundary, name, value)).encode())
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"%s\"\r\n"
                  "Content-Type: %s\r\n\r\n" % (boundary, filename, mime)).encode() + jpeg + b"\r\n")
    parts.append(("--%s--\r\n" % boundary).encode())
    request = urllib.request.Request("%s/bot%s/sendPhoto" % (API_URL, TOKEN), data=b"".join(parts),
                                     headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response).get("ok")


def volume_command(t):
    """/volume, /volume 70, /volume up|down, /mute, /unmute"""
    arg = t.split(" ", 1)[1].strip() if " " in t else ""
    request = {"cmd": "audio"}
    if t == "/mute" or arg in ("mute", "bisu"):
        request["mute"] = True
    elif t == "/unmute" or arg in ("unmute", "bunyi"):
        request["mute"] = False
    elif arg in ("up", "naik", "+"):
        request["delta"] = 10
    elif arg in ("down", "turun", "-"):
        request["delta"] = -10
    elif arg.rstrip("%").isdigit():
        request["volume"] = int(arg.rstrip("%"))
    elif arg:
        return "Format: /volume [0-100 | up | down | mute | unmute]"
    result = tui_control(request)
    if not result.get("ok"):
        return "🔇 %s" % result.get("error", "gagal")
    return "🔊 Volume %s%%%s (%s)" % (result.get("volume"), " · BISU" if result.get("muted") else "",
                                    result.get("backend"))


def photo_command():
    with CAMERA_LOCK:
        jpeg, error = camera_snapshot()
    if not jpeg:
        return "📷 ❌ %s" % error
    try:
        send_photo(jpeg, "📷 POCO-TUI %s" % time.strftime("%d-%m %H:%M:%S"))
    except Exception as error:  # noqa
        return "📷 ❌ gagal mengirim foto: %s" % error
    return None                              # foto sudah terkirim


def handle_device_callback(query, data):
    """Tombol dari notifikasi perangkat asing: dev:allow:<mac> / dev:block:<mac>."""
    parts = data.split(":", 2)
    mac = parts[2].lower() if len(parts) == 3 else ""
    if parts[1] not in ("allow", "block") or not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", mac):
        tg("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": "Tombol tidak dikenal"})
        return
    if parts[1] == "allow":
        result = tui_control({"cmd": "device", "action": "allow", "mac": mac})
        done = "✅ Diizinkan"
    else:
        result = tui_control({"cmd": "client", "action": "block", "mac": mac})
        done = "⛔ Diblokir & diputus"
    text = done if result.get("ok") else "❌ %s" % result.get("error", "gagal")
    tg("answerCallbackQuery", {"callback_query_id": query["id"], "text": text[:190]})
    message = query.get("message") or {}
    if result.get("ok") and message.get("message_id"):
        tg("editMessageText", {"chat_id": message["chat"]["id"], "message_id": message["message_id"],
                               "text": "%s\n→ %s" % (message.get("text", ""), done)})


def handle_callback(query):
    """Tombol inline ditekan: otorisasi sama dengan pesan teks (chat + pengirim)."""
    message = query.get("message") or {}
    if not is_authorized_message({"chat": message.get("chat", {}), "from": query.get("from", {})}):
        tg("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": "Tidak diizinkan"})
        return
    data = query.get("data") or ""
    if data.startswith("a:"):
        PLUS.callback(query, data)
        return
    if data.startswith("dev:"):
        handle_device_callback(query, data)
        return
    if data == "n:main":                    # dari pesan hasil perintah: menu baru, hasil tetap ada
        tg("answerCallbackQuery", {"callback_query_id": query["id"]})
        send_menu()
        return
    if data.startswith("m:") and data[2:] in MENUS:
        menu = data[2:]
        tg("answerCallbackQuery", {"callback_query_id": query["id"]})
        tg("editMessageText", {"chat_id": message["chat"]["id"], "message_id": message["message_id"],
                               "text": MENUS[menu][0], "reply_markup": keyboard_markup(menu)})
        return
    if not data.startswith("c:"):
        tg("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": "Tombol tidak dikenal"})
        return
    command = data[2:]
    # Hanya perintah yang memang ada di tombol menu (data callback tidak dipercaya begitu saja).
    allowed = {d[2:] for _t, rows in MENUS.values() for row in rows for _l, d in row if d.startswith("c:")}
    if command not in allowed:
        tg("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": "Tombol tidak dikenal"})
        return
    if command.startswith(QUIET_PREFIXES):
        try:
            reply = handle(command)
        except Exception as error:
            reply = "Error: %s" % error
        tg("answerCallbackQuery", {"callback_query_id": query["id"], "text": (reply or "OK")[:190]})
        return
    tg("answerCallbackQuery", {"callback_query_id": query["id"], "text": "⏳"})
    respond(command, menu_button=True)


import botplus  # noqa: E402
PLUS = botplus.BotPlus(lambda method, data=None: tg(method, data), lambda request, timeout=20: tui_control(request, timeout),
                       CHAT_ID, lambda *a: send_photo(*a))


def respond(text, menu_button=False):
    try:
        reply = handle(text)
    except Exception as error:
        reply = "Error: %s" % error
    if reply is None:                      # perintah sudah mengirim pesannya sendiri (panel, foto, dll.)
        return
    if not isinstance(reply, str) or not reply.strip():
        reply = "(tidak ada jawaban)"
    payload = {"chat_id": CHAT_ID, "text": reply[:4000]}
    if menu_button:
        payload["reply_markup"] = {"inline_keyboard": [[{"text": "☰ Menu", "callback_data": "n:main"}]]}
    tg("sendMessage", payload)


def main():
    global OFFSET
    parser = argparse.ArgumentParser(description="POCO-TUI Telegram status bot")
    parser.parse_args()
    missing = [key for key, value in (("TELEGRAM_BOT_TOKEN", TOKEN), ("TELEGRAM_CHAT_ID", CHAT_ID)) if not value]
    if missing:
        raise SystemExit("Missing required .env setting(s): %s" % ", ".join(missing))
    tg("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in BOT_COMMANDS]})
    tg("sendMessage", {"chat_id": CHAT_ID, "text": f"{NEON} POCO-TUI bot online {NEON}",
                       "reply_markup": keyboard_markup("main")})
    threading.Thread(target=self_check, daemon=True).start()
    botplus.start_report_thread(PLUS)
    while True:
        res = tg("getUpdates", {"offset": OFFSET, "timeout": 25})
        if res.get("ok"):                  # heartbeat untuk watchdog: hanya saat polling benar-benar berhasil
            try:
                with open(HEARTBEAT, "w") as f:
                    f.write(str(int(time.time())))
            except OSError:
                pass
        if res.get("ok"):
            for u in res.get("result", []):
                OFFSET = u["update_id"] + 1
                if u.get("callback_query"):
                    threading.Thread(target=handle_callback, args=(u["callback_query"],), daemon=True).start()
                    continue
                msg = u.get("message", {})
                if not is_authorized_message(msg):
                    continue
                if msg.get("document"):
                    def save(document=msg["document"], caption=msg.get("caption", "")):
                        try:
                            reply = handle_document(document, caption)
                        except Exception as error:  # noqa
                            reply = "❌ %s" % error
                        notify(reply)
                    threading.Thread(target=save, daemon=True).start()
                    continue
                text = msg.get("text", "")
                if not text:
                    continue
                if text.strip().lower().split("@")[0] in ("/menu", "/start", "menu"):
                    threading.Thread(target=send_menu, daemon=True).start()
                    continue
                # Diproses di thread terpisah agar perintah lambat (/btscan) tidak memblokir polling.
                threading.Thread(target=respond, args=(text,), daemon=True).start()
        time.sleep(1)


def remove_heartbeat(*_args):
    """Bot dihentikan dengan benar: watchdog tidak menghidupkannya lagi."""
    try:
        os.unlink(HEARTBEAT)
    except OSError:
        pass
    raise SystemExit(0)


if __name__ == "__main__":
    import signal
    signal.signal(signal.SIGTERM, remove_heartbeat)
    signal.signal(signal.SIGINT, remove_heartbeat)
    main()
