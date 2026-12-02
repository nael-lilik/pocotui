#!/usr/bin/env python3
"""Perawatan perangkat: batas pengisian baterai, kesehatan baterai, dan perintah lewat SMS.

Batas pengisian: HP yang dicolok 24 jam rawan baterai menggembung bila terus di 100%. Metode dipilih
dari yang didukung kernel, urut paling andal:
  1. charge_control_end_threshold (+ start_threshold)  -> kernel menahan sendiri
  2. charge_behaviour = inhibit-charge / auto            -> ditahan/dilepas oleh POCO-TUI (histeresis)
  3. input_suspend / charging_enabled / battery_charging_enabled -> idem
Bila tidak ada, fitur dilaporkan tidak didukung (tidak ada yang diubah).
"""

import glob
import os
import re

PS_ROOT = "/sys/class/power_supply"
LIMIT_CHOICES = [0, 60, 70, 80, 85, 90]        # 0 = mati (isi penuh)
HYSTERESIS = 5


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _write(path, value):
    with open(path, "w") as f:
        f.write(str(value))


def battery_dir(root=PS_ROOT):
    for ps in sorted(glob.glob(os.path.join(root, "*"))):
        if _read(os.path.join(ps, "type")) == "Battery" and _read(os.path.join(ps, "capacity")) is not None:
            return ps
    return None


def find_control(root=PS_ROOT):
    """(metode, path) kontrol pengisian yang tersedia & bisa ditulis, atau (None, None)."""
    supplies = sorted(glob.glob(os.path.join(root, "*")))
    for ps in supplies:
        path = os.path.join(ps, "charge_control_end_threshold")
        if os.path.exists(path) and os.access(path, os.W_OK):
            return "threshold", path
    for ps in supplies:
        path = os.path.join(ps, "charge_behaviour")
        if os.path.exists(path) and "inhibit-charge" in (_read(path) or "") and os.access(path, os.W_OK):
            return "behaviour", path
    for ps in supplies:
        for name, method in (("input_suspend", "suspend"), ("charging_enabled", "enable"),
                             ("battery_charging_enabled", "enable")):
            path = os.path.join(ps, name)
            if os.path.exists(path) and os.access(path, os.W_OK):
                return method, path
    return None, None


class ChargeLimiter:
    """Dipanggil berkala; mengembalikan status untuk ditampilkan."""

    def __init__(self, root=PS_ROOT):
        self.root = root
        self.method, self.path = find_control(root)
        # Kernel menyimpan status "tahan pengisian" walau TUI mati/restart: baca keadaan sebenarnya,
        # kalau tidak, pengisian bisa tertahan selamanya (baterai habis).
        value = (_read(self.path) or "") if self.method else ""
        self.paused = ((self.method == "behaviour" and "[inhibit-charge]" in value)
                       or (self.method == "behaviour" and value.strip() == "inhibit-charge")
                       or (self.method == "suspend" and value.strip() == "1")
                       or (self.method == "enable" and value.strip() == "0"))

    def supported(self):
        return self.method is not None

    def _set_charging(self, allow):
        if self.method == "behaviour":
            _write(self.path, "auto" if allow else "inhibit-charge")
        elif self.method == "suspend":
            _write(self.path, "0" if allow else "1")
        elif self.method == "enable":
            _write(self.path, "1" if allow else "0")
        self.paused = not allow

    def apply(self, limit, pct):
        """limit 0 = isi penuh (lepas semua penahanan)."""
        if not self.method:
            return "tidak didukung kernel"
        if self.method == "threshold":
            target = limit or 100
            if _read(self.path) != str(target):
                start = os.path.join(os.path.dirname(self.path), "charge_control_start_threshold")
                has_start = os.path.exists(start) and os.access(start, os.W_OK)
                start_value = max(0, target - HYSTERESIS) if limit else 0
                # Driver mewajibkan start < end: saat menurunkan, tulis start dulu; saat menaikkan, end dulu.
                current = int(_read(self.path) or 100) if (_read(self.path) or "").isdigit() else 100
                if has_start and target < current:
                    _write(start, start_value)
                    _write(self.path, target)
                else:
                    _write(self.path, target)
                    if has_start:
                        _write(start, start_value)
            return "ditahan kernel di %d%%" % target if limit else "isi penuh"
        if not limit or pct is None:
            if self.paused:
                self._set_charging(True)
            return "isi penuh"
        if pct >= limit and not self.paused:
            self._set_charging(False)
        elif pct <= limit - HYSTERESIS and self.paused:
            self._set_charging(True)
        return "pengisian ditahan (%d%%)" % pct if self.paused else "mengisi sampai %d%%" % limit

    def release(self):
        """Saat keluar: jangan tinggalkan HP dalam keadaan tidak mengisi."""
        if self.method and self.method != "threshold" and self.paused:
            try:
                self._set_charging(True)
            except OSError:
                pass


def battery_health(root=PS_ROOT):
    ps = battery_dir(root)
    if not ps:
        return {}

    def num(name):
        value = _read(os.path.join(ps, name))
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    full, design = num("charge_full") or num("energy_full"), num("charge_full_design") or num("energy_full_design")
    temp = num("temp")
    return {
        "pct": num("capacity"), "status": _read(os.path.join(ps, "status")),
        "health": _read(os.path.join(ps, "health")), "cycles": num("cycle_count"),
        "temp_c": temp / 10.0 if temp is not None else None,
        "capacity_pct": round(full * 100.0 / design, 1) if full and design else None,
        "voltage_v": (num("voltage_now") or 0) / 1e6 or None,
    }


# ============================================================ perintah lewat SMS
SMS_COMMANDS = {
    "STATUS": "ringkasan hotspot, baterai, sinyal",
    "HOTSPOT ON": "nyalakan hotspot",
    "HOTSPOT OFF": "matikan hotspot",
    "LOKASI": "posisi GPS terakhir (link peta)",
    "REBOOT": "mulai ulang HP",
    "BANTUAN": "daftar perintah",
}


def parse_sms_command(text, pin):
    """'POCO <PIN> <PERINTAH>' -> perintah (huruf besar) atau None. PIN wajib (nomor pengirim bisa dipalsukan)."""
    if not pin:
        return None
    words = (text or "").strip().split()
    if len(words) < 3 or words[0].upper() != "POCO" or words[1] != pin:
        return None
    command = " ".join(words[2:]).upper()
    return command if command in SMS_COMMANDS else "BANTUAN"


def owner_numbers(raw):
    numbers = set()
    for part in re.split(r"[,\s]+", raw or ""):
        part = re.sub(r"[^\d+]", "", part)
        if part.startswith("08"):
            part = "+62" + part[1:]
        if len(part) >= 6:
            numbers.add(part)
    return numbers


def same_number(a, b):
    """Bandingkan nomor tanpa peduli awalan 0/+62 (cocokkan 9 digit terakhir)."""
    da, db = re.sub(r"\D", "", a or ""), re.sub(r"\D", "", b or "")
    return len(da) >= 6 and len(db) >= 6 and da[-9:] == db[-9:]
