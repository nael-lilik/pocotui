#!/usr/bin/env python3
"""Fitur bot Telegram lanjutan: panel kendali live, hotspot, klien interaktif, QR WiFi, lokasi,
laporan harian, dan reboot/matikan dengan konfirmasi.

Semua aksi lewat kanal kontrol TUI (tui_control) sehingga memakai jalur & validasi yang sama dengan
dashboard (firewall, failover, fail-safe tetap dijaga TUI). Data callback tombol divalidasi ulang.
"""

import re
import subprocess
import threading
import time

MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
LIMITS = [0, 512, 1024, 2048, 5120]
STATE = {"on": "🟢 AKTIF", "off": "⚪ mati", "starting": "⏳ menyala…", "stopping": "⏳ mematikan…",
         "error": "🔴 ERROR"}


class BotPlus:
    def __init__(self, tg, tui_control, chat_id, send_photo, human_bytes=None):
        self.tg, self.ctl, self.chat = tg, tui_control, chat_id
        self.send_photo = send_photo
        self.reboot_tokens = {}

    # ------------------------------------------------------------------ panel
    def panel_text(self):
        st = self.ctl({"cmd": "status"})
        if not st.get("ok"):
            return "📟 POCO-TUI\n❌ %s" % st.get("error", "TUI tidak berjalan"), st
        hs, dev, cfg = st["hotspot"], st.get("device") or {}, st.get("config") or {}
        clients = st.get("clients") or []
        lines = ["📟 POCO-TUI — %s" % time.strftime("%d-%m %H:%M:%S"),
                 "Hotspot: %s  (%s)" % (STATE.get(hs["state"], hs["state"]), cfg.get("ssid", "?")),
                 "Upstream: %s" % (hs.get("upstream") or dev.get("upstream") or "-"),
                 "Klien: %d" % len(clients),
                 "Baterai: %s%%%s" % (dev.get("battery", "?"), " ⚡" if dev.get("charging") else "")]
        if hs.get("error"):
            lines.append("⚠️ " + hs["error"])
        if st.get("busy"):
            lines.append("⏳ Sedang: %s" % st["busy"])
        flags = ["🛡️ Blokir iklan " + ("ON" if cfg.get("adblock") else "off"),
                 "🚨 CCTV " + ("ON" if cfg.get("cctv_motion") else "off")]
        lines.append(" · ".join(flags))
        return "\n".join(lines), st

    def panel_markup(self, st):
        cfg = (st.get("config") or {}) if st.get("ok") else {}
        on = st.get("ok") and st["hotspot"]["state"] == "on"
        return {"inline_keyboard": [
            [{"text": "⏻ Matikan hotspot" if on else "⏻ Nyalakan hotspot", "callback_data": "a:hs:off" if on else "a:hs:on"},
             {"text": "↻ Restart", "callback_data": "a:hs:restart"}],
            [{"text": "👥 Klien", "callback_data": "a:cl"}, {"text": "📶 QR WiFi", "callback_data": "a:qr"}],
            [{"text": "🛡️ Iklan " + ("OFF" if cfg.get("adblock") else "ON"), "callback_data": "a:tg:adblock"},
             {"text": "🚨 CCTV " + ("OFF" if cfg.get("cctv_motion") else "ON"), "callback_data": "a:tg:cctv"}],
            [{"text": "📷 Foto", "callback_data": "c:/foto"}, {"text": "📍 Lokasi", "callback_data": "a:loc"}],
            [{"text": "🔄 Segarkan", "callback_data": "a:pr"}, {"text": "⚙️ Daya", "callback_data": "a:rb:ask"}],
        ]}

    def send_panel(self):
        text, st = self.panel_text()
        self.tg("sendMessage", {"chat_id": self.chat, "text": text, "reply_markup": self.panel_markup(st)})

    def refresh_panel(self, message):
        text, st = self.panel_text()
        self.tg("editMessageText", {"chat_id": message["chat"]["id"], "message_id": message["message_id"],
                                    "text": text, "reply_markup": self.panel_markup(st)})

    # ------------------------------------------------------------------ perintah teks
    def hotspot(self, action):
        if action not in ("on", "off", "restart"):
            return "Format: /hotspot on | off | restart | clients"
        result = self.ctl({"cmd": "hotspot", "action": {"on": "start", "off": "stop"}.get(action, action)})
        if not result.get("ok"):
            return "❌ %s" % result.get("error", "gagal")
        return {"on": "⏻ Menyalakan hotspot…", "off": "⏻ Mematikan hotspot…",
                "restart": "↻ Hotspot dimulai ulang…"}[action] + " Cek /panel beberapa detik lagi."

    def clients(self):
        st = self.ctl({"cmd": "status"})
        if not st.get("ok"):
            return "❌ %s" % st.get("error", "TUI tidak berjalan")
        clients = [c for c in st.get("clients") or [] if MAC_RE.match((c.get("mac") or "").lower())]
        mg = self.ctl({"cmd": "mg", "action": "status"}, timeout=40)
        limits = mg.get("limits") or {}
        if not clients:
            self.tg("sendMessage", {"chat_id": self.chat, "text": "👥 Belum ada perangkat terhubung."})
            return
        for c in clients[:20]:
            mac = c["mac"].lower()
            limit = limits.get(mac, 0)
            text = "📱 %s\nIP %s · %s%s%s" % (c.get("name") or "tanpa nama", c.get("ip") or "-", mac,
                                              " · %s dBm" % c["sig"] if c.get("sig") is not None else "",
                                              " · batas %d kbps" % limit if limit else "")
            self.tg("sendMessage", {"chat_id": self.chat, "text": text, "reply_markup": {"inline_keyboard": [
                [{"text": "✂️ Putuskan", "callback_data": "a:ck:%s" % mac},
                 {"text": "⛔ Blokir", "callback_data": "a:cb:%s" % mac}],
                [{"text": "🐢 %s" % ("tanpa batas" if not k else "%g Mbps" % (k / 1024.0) if k >= 1024 else "%d kbps" % k),
                  "callback_data": "a:cl:%s:%d" % (mac, k)} for k in LIMITS if k != limit][:4],
            ]}})

    def wifi_qr(self):
        info = self.ctl({"cmd": "wifi_join"})
        if not info.get("ok"):
            return "❌ %s" % info.get("error", "gagal")
        try:
            png = subprocess.run(["qrencode", "-t", "PNG", "-s", "8", "-m", "2", "-o", "-", info["payload"]],
                                 capture_output=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            png = b""
        caption = "📶 WiFi: %s\nSandi: %s\nPindai QR dengan kamera HP." % (info["ssid"], info["psk"] or "(terbuka)")
        if png.startswith(b"\x89PNG"):
            self.send_photo(png, caption, "image/png", "wifi.png")
            return None
        return caption + "\n(qrencode tidak tersedia: apk add libqrencode-tools)"

    def location(self):
        gps = self.ctl({"cmd": "gps"})
        point = gps.get("point") if gps.get("ok") else None
        if not point:
            return "📍 Belum ada posisi GPS (%s)." % gps.get("error", "menunggu fix")
        self.tg("sendLocation", {"chat_id": self.chat, "latitude": point["latitude"],
                                 "longitude": point["longitude"]})
        return "📍 Posisi %s (%.6f, %.6f)" % (point.get("timestamp", "")[:16].replace("T", " "),
                                            point["latitude"], point["longitude"])

    def report(self):
        text, st = self.panel_text()
        mg = self.ctl({"cmd": "mg", "action": "status"}, timeout=40)
        lines = ["🗒️ Laporan POCO-TUI", text.split("\n", 1)[1] if "\n" in text else text]
        if mg.get("ok"):
            usage = mg["usage"]
            lines.append("Data hari ini: %s · bulan ini: %s%s" % (
                fmt_bytes(sum(usage["today"])), fmt_bytes(sum(usage["month"])),
                " / %d GB" % mg["quota_gb"] if mg.get("quota_gb") else ""))
            running = [a["name"] for a in mg.get("apps") or [] if a.get("state") == "running"]
            if running:
                lines.append("Server berjalan: " + ", ".join(running))
        sms = self.ctl({"cmd": "sms", "action": "list"}, timeout=40)
        unread = [m for m in sms.get("messages") or [] if m.get("unread")]
        if unread:
            lines.append("✉️ %d SMS belum dibaca (terbaru dari %s)" % (len(unread), unread[0]["number"]))
        return "\n".join(lines)

    # ------------------------------------------------------------------ tombol
    def callback(self, query, data):
        message = query.get("message") or {}
        answer = lambda text="": self.tg("answerCallbackQuery", {"callback_query_id": query["id"],  # noqa: E731
                                                                  "text": text[:190]})
        parts = data.split(":")
        kind = parts[1] if len(parts) > 1 else ""
        if kind == "pr":
            answer("Diperbarui")
            self.refresh_panel(message)
        elif kind == "hs" and len(parts) == 3 and parts[2] in ("on", "off", "restart"):
            answer(self.hotspot(parts[2])[:190])
            time.sleep(3)
            self.refresh_panel(message)
        elif kind == "tg" and len(parts) == 3 and parts[2] in ("adblock", "cctv"):
            st = self.ctl({"cmd": "status"})
            cfg = st.get("config") or {}
            if parts[2] == "adblock":
                result = self.ctl({"cmd": "mg", "action": "adblock", "enable": not cfg.get("adblock")})
            else:
                result = self.ctl({"cmd": "set", "values": {"cctv_motion": not cfg.get("cctv_motion")}})
            answer("OK" if result.get("ok") else "❌ %s" % result.get("error", "gagal"))
            time.sleep(1.5)
            self.refresh_panel(message)
        elif kind == "cl" and len(parts) == 2:
            answer()
            self.clients()
        elif kind in ("ck", "cb") and len(parts) == 8:
            mac = ":".join(parts[2:]).lower()
            if not MAC_RE.match(mac):
                return answer("Tombol tidak valid")
            result = self.ctl({"cmd": "client", "mac": mac, "action": "kick" if kind == "ck" else "block"})
            answer(("✂️ Diputuskan" if kind == "ck" else "⛔ Diblokir") if result.get("ok")
                   else "❌ %s" % result.get("error", "gagal"))
        elif kind == "cl" and len(parts) == 9:
            mac, kbit = ":".join(parts[2:8]).lower(), parts[8]
            if not MAC_RE.match(mac) or not kbit.isdigit() or int(kbit) not in LIMITS:
                return answer("Tombol tidak valid")
            result = self.ctl({"cmd": "mg", "action": "limit", "mac": mac, "kbit": int(kbit)})
            answer("🐢 Batas disimpan" if result.get("ok") else "❌ %s" % result.get("error", "gagal"))
        elif kind == "qr":
            answer()
            reply = self.wifi_qr()
            if reply:
                self.tg("sendMessage", {"chat_id": self.chat, "text": reply})
        elif kind == "loc":
            answer()
            self.tg("sendMessage", {"chat_id": self.chat, "text": self.location()})
        elif kind == "rb" and len(parts) == 3 and parts[2] == "ask":
            answer()
            self.power_menu()
        elif kind == "rb" and len(parts) == 4 and parts[2] in ("reboot", "poweroff"):
            created = self.reboot_tokens.pop(parts[3], None)
            if not created or time.time() - created > 60:
                return answer("Konfirmasi kedaluwarsa; tekan ⚙️ Daya lagi")
            result = self.ctl({"cmd": "power", "action": parts[2], "confirm": True})
            answer("Perangkat akan %s" % ("reboot" if parts[2] == "reboot" else "dimatikan")
                   if result.get("ok") else "❌ %s" % result.get("error", "gagal"))
            if message.get("message_id"):
                self.tg("editMessageText", {"chat_id": message["chat"]["id"], "message_id": message["message_id"],
                                            "text": "⚙️ %s diminta pukul %s" % (parts[2], time.strftime("%H:%M:%S"))})
        elif kind == "rb" and len(parts) == 3 and parts[2] == "no":
            self.reboot_tokens.clear()
            answer("Dibatalkan")
            if message.get("message_id"):
                self.tg("deleteMessage", {"chat_id": message["chat"]["id"], "message_id": message["message_id"]})
        else:
            answer("Tombol tidak dikenal")

    def power_menu(self):
        """Reboot/matikan butuh konfirmasi tombol dengan token sekali pakai (berlaku 60 detik)."""
        import secrets
        token = secrets.token_hex(4)
        self.reboot_tokens = {token: time.time()}
        self.tg("sendMessage", {"chat_id": self.chat, "text": "⚙️ Daya perangkat — yakin? (berlaku 60 detik)",
                                "reply_markup": {"inline_keyboard": [
                                    [{"text": "⟳ Reboot", "callback_data": "a:rb:reboot:%s" % token},
                                     {"text": "⏻ Matikan HP", "callback_data": "a:rb:poweroff:%s" % token}],
                                    [{"text": "Batal", "callback_data": "a:rb:no"}]]}})

    # ------------------------------------------------------------------ laporan harian
    def report_loop(self):
        """Laporan harian otomatis pada jam bot_report_time (config TUI) atau BOT_REPORT_TIME (.env)."""
        import os
        sent_day, first = None, True
        while True:
            time.sleep(30)
            try:
                cfg = (self.ctl({"cmd": "status"}).get("config") or {})
                at = (cfg.get("bot_report_time") or os.environ.get("BOT_REPORT_TIME", "")).strip()
                if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at):
                    continue
                today = time.strftime("%Y-%m-%d")
                if first:                       # bot (re)start setelah jam laporan: jangan kirim ulang
                    first = False
                    if time.strftime("%H:%M") >= at:
                        sent_day = today
                    continue
                if time.strftime("%H:%M") >= at and sent_day != today:
                    sent_day = today
                    self.tg("sendMessage", {"chat_id": self.chat, "text": self.report()})
            except Exception:  # noqa
                pass


def fmt_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%d %s" % (n, unit) if unit == "B" else "%.1f %s" % (n, unit)
        n /= 1024.0


def start_report_thread(plus):
    threading.Thread(target=plus.report_loop, daemon=True).start()
