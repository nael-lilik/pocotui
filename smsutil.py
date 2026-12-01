#!/usr/bin/env python3
"""Kirim SMS lewat ModemManager (mmcli) + riwayat SMS terkirim.

Dipakai TUI, dashboard (lewat kanal kontrol) dan bot Telegram. Nomor & teks divalidasi; teks
dikutip sesuai parser key=value ModemManager (tanpa escape: kutip ' atau ", tidak keduanya).
"""

import json
import os
import re
import subprocess
import threading
import time

NUMBER_RE = re.compile(r"^\+?[0-9]{3,20}$")
SMS_PATH_RE = re.compile(r"/org/freedesktop/ModemManager1/SMS/\d+")
MAX_TEXT = 900                       # ±6 segmen SMS (GSM 7-bit) / 14 segmen UCS-2 terpendek
HISTORY_MAX = 100
_lock = threading.Lock()


class SMSError(RuntimeError):
    pass


def run(cmd, timeout=30):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, "mmcli tidak terpasang (ModemManager)"
    except subprocess.TimeoutExpired:
        return 124, "modem tidak menjawab"


def normalize_number(number):
    number = re.sub(r"[\s\-().]", "", str(number or ""))
    if number.startswith("08"):                  # format lokal Indonesia -> internasional
        number = "+62" + number[1:]
    if not NUMBER_RE.match(number):
        raise SMSError("nomor tidak valid (contoh: 0812xxxx atau +62812xxxx)")
    return number


def clean_text(text):
    text = str(text or "").replace("\r\n", "\n").strip()
    text = "".join(ch for ch in text if ch == "\n" or ord(ch) >= 32)
    if not text:
        raise SMSError("isi SMS kosong")
    if len(text) > MAX_TEXT:
        raise SMSError("SMS terlalu panjang (maks %d karakter)" % MAX_TEXT)
    return text


def quote(value):
    if "'" not in value:
        return "'%s'" % value
    if '"' not in value:
        return '"%s"' % value
    return "'%s'" % value.replace("'", "’")      # keduanya ada: ganti ' dengan ’


def segments(text):
    gsm = all(ord(ch) < 128 for ch in text)
    size = len(text)
    if gsm:
        return 1 if size <= 160 else -(-size // 153)
    return 1 if size <= 70 else -(-size // 67)


def send(number, text, runner=run):
    """Buat SMS di modem, kirim, lalu hapus salinannya dari memori modem. Mengembalikan nomor."""
    number, text = normalize_number(number), clean_text(text)
    rc, out = runner(["mmcli", "-m", "any",
                      "--messaging-create-sms=number=%s,text=%s" % (quote(number), quote(text))], timeout=30)
    path = SMS_PATH_RE.search(out or "")
    if rc or not path:
        raise SMSError("gagal membuat SMS: %s" % (out[-160:] or rc))
    path = path.group(0)
    rc, out = runner(["mmcli", "-s", path, "--send"], timeout=90)
    runner(["mmcli", "-m", "any", "--messaging-delete-sms=%s" % path], timeout=15)
    if rc:
        raise SMSError("gagal mengirim: %s" % (out[-160:] or rc))
    return number


def history_path(run_dir):
    return os.path.join(run_dir if os.geteuid() != 0 else "/var/lib/pocotui", "sms-sent.json")


def load_history(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def record(path, number, text, ok, error=""):
    with _lock:
        items = load_history(path)
        items.insert(0, {"number": number, "text": text, "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                         "ok": ok, "error": error})
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(items[:HISTORY_MAX], f)
            os.replace(tmp, path)
        except OSError:
            pass
