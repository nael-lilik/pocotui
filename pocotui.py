#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
POCO-TUI  -  Dashboard TUI + kontrol Mini Hotspot Gateway untuk Poco F1
(postmarketOS / distro Linux lain berbasis Alpine, Debian, dll).

Dikontrol sepenuhnya dengan 3 tombol fisik:
    VOL+  : naik / sebelumnya
    VOL-  : turun / berikutnya
    POWER : tekan singkat = pilih / OK,  tahan = kembali / aksi cepat

Tanpa dependensi pip - hanya Python 3 (curses) + hostapd, dnsmasq,
iptables atau nftables, iproute2.

Jalankan:   sudo python3 pocotui.py          (perangkat sebenarnya, perlu root)
            python3 pocotui.py --demo         (pratinjau di PC, data simulasi)
"""

import argparse
import collections
import curses
import fcntl
import glob
import ipaddress
import json
import locale
import math
import os
import queue
import random
import re
import secrets
import select
import shutil
import signal
import socket
import ssl
import string
import stat
import struct
import subprocess
import sys
import textwrap
import threading
import time
import urllib.parse

VERSION = "1.0"
LONG_PRESS = 0.7                       # detik, POWER ditahan = "kembali"
EV_KEY = 1
KEY_POWER, KEY_VOLDOWN, KEY_VOLUP = 116, 114, 115
EVIOCGRAB = 0x40044590
EVENT = struct.Struct("llHHi")         # struct input_event (native)
MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")

RUN = "/run/pocotui"                   # diatur ulang di main()
UPSTREAM_TABLE = "202"
UPSTREAM_RULE_PRIORITY = "100"
LEGACY_UPSTREAM_RULE_PRIORITIES = ("14200",)


try:
    from pocotui_env import load_project_env
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from pocotui_env import load_project_env

load_project_env()
import multiguna as mg  # noqa: E402  (butuh .env sudah dimuat)
import pkgmgr  # noqa: E402
import smsutil  # noqa: E402
import devicecare  # noqa: E402
import audioctl  # noqa: E402
APN = os.environ.get("APN", "")
GPS_ENABLED_VALUE = os.environ.get("GPS_ENABLED", "1").strip().lower()
if GPS_ENABLED_VALUE not in ("1", "true", "yes", "on", "0", "false", "no", "off"):
    raise ValueError("GPS_ENABLED harus berupa true/false atau 1/0")
GPS_ENABLED = GPS_ENABLED_VALUE in ("1", "true", "yes", "on")
GPS_MODEM = os.environ.get("GPS_MODEM", "0").strip()
if not re.fullmatch(r"\d+", GPS_MODEM):
    raise ValueError("GPS_MODEM harus berupa indeks modem numerik")
REDIS_URL = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0").strip()
try:
    GPS_REDIS_INTERVAL = int(os.environ.get("GPS_REDIS_INTERVAL", "60"))
    GPS_REDIS_RETENTION_DAYS = int(os.environ.get("GPS_REDIS_RETENTION_DAYS", "30"))
except ValueError as error:
    raise ValueError("GPS_REDIS_INTERVAL dan GPS_REDIS_RETENTION_DAYS harus berupa angka") from error
if GPS_REDIS_INTERVAL < 5 or GPS_REDIS_RETENTION_DAYS < 1:
    raise ValueError("GPS_REDIS_INTERVAL minimal 5 detik dan retensi minimal 1 hari")
GPS_ENABLE_LOCK = threading.Lock()


def cpu_policy_paths(root="/sys/devices/system/cpu/cpufreq"):
    paths = sorted(glob.glob(os.path.join(root, "policy[0-9]*")))
    if not paths:
        paths = sorted(glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq"))
    unique = []
    seen = set()
    for path in paths:
        real = os.path.realpath(path)
        if real not in seen and os.path.isfile(os.path.join(path, "scaling_max_freq")):
            unique.append(path)
            seen.add(real)
    return unique


def cpu_policy_status(root="/sys/devices/system/cpu/cpufreq"):
    policies = []
    for path in cpu_policy_paths(root):
        try:
            maximum = int(rd(os.path.join(path, "cpuinfo_max_freq")))
            current = int(rd(os.path.join(path, "scaling_cur_freq")))
            minimum = int(rd(os.path.join(path, "scaling_min_freq")))
            limit = int(rd(os.path.join(path, "scaling_max_freq")))
            cpus = rd(os.path.join(path, "related_cpus"), rd(os.path.join(path, "affected_cpus")))
            hardware_max_mhz = round(maximum / 1000, 0) if maximum else None
            policies.append({
                "name": os.path.basename(path), "cpus": cpus,
                "current_mhz": round(current / 1000, 0) if current else None,
                "min_mhz": round(minimum / 1000, 0) if minimum else None,
                "max_mhz": round(limit / 1000, 0) if limit else None,
                "hardware_max_mhz": hardware_max_mhz,
                "governor": rd(os.path.join(path, "scaling_governor")),
                "cluster": ("performance" if hardware_max_mhz and hardware_max_mhz >= 2200 else
                            "efficiency" if hardware_max_mhz else "unknown"),
            })
        except (OSError, ValueError):
            continue
    return policies


def apply_cpu_profile(profile, root="/sys/devices/system/cpu/cpufreq", state_path=None):
    if profile not in ("eco", "balanced", "performance"):
        raise ValueError("profil CPU tidak dikenal: %s" % profile)
    paths = cpu_policy_paths(root)
    if not paths:
        raise RuntimeError("driver cpufreq tidak menyediakan policy yang dapat dikendalikan")
    state_path = state_path or os.path.join(RUN, "cpu-policy-original.json")
    original = {}
    if os.path.isfile(state_path):
        try:
            with open(state_path, encoding="utf-8") as state_file:
                original = json.load(state_file)
        except (OSError, ValueError) as error:
            raise RuntimeError("baseline profil CPU tidak dapat dibaca: %s" % error) from error
        if not isinstance(original, dict) or not original:
            raise RuntimeError("baseline profil CPU tidak valid")
    if not original:
        for path in paths:
            original[path] = {
                "governor": rd(os.path.join(path, "scaling_governor")),
                "min": rd(os.path.join(path, "scaling_min_freq")),
                "max": rd(os.path.join(path, "scaling_max_freq")),
            }
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        temp_path = state_path + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as state_file:
            json.dump(original, state_file)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, state_path)

    errors = []
    for path in paths:
        policy = os.path.basename(path)
        governor_path = os.path.join(path, "scaling_governor")
        minimum_path = os.path.join(path, "scaling_min_freq")
        maximum_path = os.path.join(path, "scaling_max_freq")
        available = rd(os.path.join(path, "scaling_available_governors")).split()
        baseline = original.get(path, {})
        try:
            if profile == "balanced":
                target_max = int(baseline["max"])
                target_min = int(baseline["min"])
                target_governor = baseline["governor"]
                with open(maximum_path, "w", encoding="ascii") as output:
                    output.write(str(target_max))
                with open(minimum_path, "w", encoding="ascii") as output:
                    output.write(str(min(target_min, target_max)))
                if target_governor and (not available or target_governor in available):
                    with open(governor_path, "w", encoding="ascii") as output:
                        output.write(target_governor)
            else:
                maximum = int(rd(os.path.join(path, "cpuinfo_max_freq"),
                                 rd(maximum_path)))
                minimum = int(rd(minimum_path, "0"))
                frequencies = [int(value) for value in rd(
                    os.path.join(path, "scaling_available_frequencies")).split()
                               if value.isdigit()]
                if profile == "eco":
                    cap = int(maximum * 0.6)
                    target_max = max([freq for freq in frequencies if minimum <= freq <= cap],
                                     default=min(maximum, max(minimum, cap)))
                    target_governor = next((name for name in ("powersave", "schedutil", "ondemand")
                                            if name in available), None)
                    with open(minimum_path, "w", encoding="ascii") as output:
                        output.write(str(minimum))
                    with open(maximum_path, "w", encoding="ascii") as output:
                        output.write(str(target_max))
                else:
                    target_max = maximum
                    target_governor = next((name for name in ("performance", "schedutil", "ondemand")
                                            if name in available), None)
                    with open(maximum_path, "w", encoding="ascii") as output:
                        output.write(str(target_max))
                    with open(minimum_path, "w", encoding="ascii") as output:
                        output.write(str(min(minimum, target_max)))
                if not target_governor:
                    raise RuntimeError("tidak ada governor yang didukung")
                with open(governor_path, "w", encoding="ascii") as output:
                    output.write(target_governor)
        except (KeyError, OSError, ValueError, RuntimeError) as error:
            errors.append("%s: %s" % (policy, error))
    if errors:
        raise RuntimeError("gagal mengubah profil CPU: %s" % "; ".join(errors))
    if profile == "balanced":
        try:
            os.remove(state_path)
        except FileNotFoundError:
            pass
    return cpu_policy_status(root)


def parse_nmea_coordinate(value, hemisphere, degree_digits):
    if not value or hemisphere not in ("N", "S", "E", "W"):
        return None
    try:
        raw = float(value)
        degrees = int(raw // 100)
        minutes = raw - degrees * 100
        if minutes >= 60:
            return None
        result = degrees + minutes / 60.0
        limit = 90 if degree_digits == 2 else 180
        if result > limit or (result == limit and minutes != 0):
            return None
        return -result if hemisphere in ("S", "W") else result
    except (ValueError, TypeError):
        return None


def parse_gps_nmea(output):
    fix = {"latitude": None, "longitude": None, "altitude_m": None,
           "speed_kmh": None, "satellites": None, "hdop": None, "fix": 0}
    for line in (output or "").splitlines():
        line = line.strip()
        if not line.startswith("$") and "$" in line:
            line = line[line.index("$"):]
        if not line.startswith("$") or "*" in line and not re.search(r"\*[0-9A-Fa-f]{2}$", line):
            continue
        fields = line.split("*", 1)[0].split(",")
        kind = fields[0][-3:]
        if kind == "GGA" and len(fields) >= 10:
            try:
                fix["fix"] = int(fields[6] or 0)
                fix["satellites"] = int(fields[7]) if fields[7] else None
                fix["hdop"] = float(fields[8]) if fields[8] else None
                fix["altitude_m"] = float(fields[9]) if fields[9] else None
            except ValueError:
                continue
            fix["latitude"] = parse_nmea_coordinate(fields[2], fields[3], 2)
            fix["longitude"] = parse_nmea_coordinate(fields[4], fields[5], 3)
        elif kind == "RMC" and len(fields) >= 8:
            if fields[2] == "A":
                fix["latitude"] = parse_nmea_coordinate(fields[3], fields[4], 2)
                fix["longitude"] = parse_nmea_coordinate(fields[5], fields[6], 3)
            try:
                fix["speed_kmh"] = float(fields[7]) * 1.852 if fields[7] else None
            except ValueError:
                pass
    if fix["fix"] <= 0 or fix["latitude"] is None or fix["longitude"] is None:
        return None
    return fix


def terminal_track_map(points, width, height, zoom=1.0):
    width, height = max(1, width), max(1, height)
    grid = [[" " for _ in range(width)] for _ in range(height)]
    if not points:
        return ["".join(row) for row in grid]
    reference_lat, reference_lon = points[-1]["latitude"], points[-1]["longitude"]
    longitude_scale = max(0.01, math.cos(math.radians(reference_lat)))
    projected = [
        (((point["longitude"] - reference_lon + 180) % 360 - 180) * 111320 * longitude_scale,
         (point["latitude"] - reference_lat) * 111320)
        for point in points
    ]
    half_width = max(1, (width - 1) / 2.0)
    half_height = max(1, (height - 1) / 4.0)
    scale = max(
        max((abs(east) for east, _ in projected), default=0) / half_width,
        max((abs(north) for _, north in projected), default=0) / half_height,
        1.0,
    ) / max(0.25, min(8.0, zoom))
    center_x, center_y = (width - 1) / 2.0, (height - 1) / 2.0
    coords = [
        (int(round(center_x + east / scale)),
         int(round(center_y - north / (scale * 2))))
        for east, north in projected
    ]

    def line(x0, y0, x1, y1):
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
        error = dx + dy
        while True:
            if 0 <= x0 < width and 0 <= y0 < height:
                grid[y0][x0] = "+"
            if x0 == x1 and y0 == y1:
                break
            doubled = 2 * error
            if doubled >= dy:
                error += dy
                x0 += sx
            if doubled <= dx:
                error += dx
                y0 += sy

    for previous, current in zip(coords, coords[1:]):
        line(previous[0], previous[1], current[0], current[1])
    for x, y in coords:
        if 0 <= x < width and 0 <= y < height:
            grid[y][x] = "."
    x, y = coords[-1]
    if 0 <= x < width and 0 <= y < height:
        grid[y][x] = "@"
    return ["".join(row) for row in grid]


def redis_read_reply(sock):
    marker = sock.recv(1)
    if not marker:
        raise ConnectionError("Redis menutup koneksi")
    line = bytearray()
    while not line.endswith(b"\r\n"):
        part = sock.recv(1)
        if not part:
            raise ConnectionError("respons Redis tidak lengkap")
        line.extend(part)
    value = bytes(line[:-2])
    if marker == b"+":
        return value.decode("utf-8", "replace")
    if marker == b"-":
        raise RuntimeError("Redis: %s" % value.decode("utf-8", "replace"))
    if marker == b":":
        return int(value)
    if marker == b"*":
        length = int(value)
        if length == -1:
            return None
        return [redis_read_reply(sock) for _ in range(length)]
    if marker == b"$":
        length = int(value)
        if length == -1:
            return None
        data = bytearray()
        while len(data) < length + 2:
            part = sock.recv(length + 2 - len(data))
            if not part:
                raise ConnectionError("respons Redis terpotong")
            data.extend(part)
        return bytes(data[:-2])
    raise RuntimeError("jenis respons Redis tidak dikenal")


def redis_command(sock, *args):
    encoded = [str(arg).encode("utf-8") for arg in args]
    request = [b"*" + str(len(encoded)).encode() + b"\r\n"]
    for value in encoded:
        request.extend((b"$" + str(len(value)).encode() + b"\r\n", value, b"\r\n"))
    sock.sendall(b"".join(request))
    return redis_read_reply(sock)


def save_gps_record(url, record, retention_days=30):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("redis", "rediss") or not parsed.hostname:
        raise ValueError("REDIS_URL harus menggunakan redis:// atau rediss://")
    try:
        database = int(parsed.path.strip("/") or "0")
    except ValueError as error:
        raise ValueError("nomor database Redis tidak valid") from error
    if not 0 <= database <= 15:
        raise ValueError("nomor database Redis harus 0-15")
    port = parsed.port or 6379
    user = urllib.parse.unquote(parsed.username) if parsed.username else None
    password = urllib.parse.unquote(parsed.password) if parsed.password else None
    key = "pocotui:location"
    payload = json.dumps(record, separators=(",", ":"), ensure_ascii=True)
    context = ssl.create_default_context() if parsed.scheme == "rediss" else None
    with socket.create_connection((parsed.hostname, port), timeout=3) as raw:
        sock = context.wrap_socket(raw, server_hostname=parsed.hostname) if context else raw
        sock.settimeout(3)
        if password:
            if user:
                redis_command(sock, "AUTH", user, password)
            else:
                redis_command(sock, "AUTH", password)
        if database:
            redis_command(sock, "SELECT", database)
        redis_command(sock, "XADD", key, "MAXLEN", "~", "50000", "*", "record", payload)
        # Retensi berdasarkan umur (ID stream = milidetik). MINID butuh Redis >= 6.2;
        # di versi lama hanya batas MAXLEN yang berlaku.
        cutoff_ms = int((time.time() - retention_days * 86400) * 1000)
        try:
            redis_command(sock, "XTRIM", key, "MINID", "~", "%d-0" % cutoff_ms)
        except RuntimeError:
            pass
        redis_command(sock, "SET", key + ":latest", payload, "EX", retention_days * 86400)
        redis_command(sock, "EXPIRE", key, retention_days * 86400)


def enable_modem_gps(app):
    with GPS_ENABLE_LOCK:
        # Diulang tiap 5 menit: setelah ModemManager restart / modem reset, sumber lokasi
        # mati lagi dan --location-get tetap sukses tanpa NMEA.
        cached = getattr(app, "_gps_enabled_modem", None)
        if cached and cached[0] == GPS_MODEM and time.monotonic() - cached[1] < 300:
            return True, ""
        errors = []
        enabled = False
        for source in ("gps-nmea", "gps-raw"):
            rc, output = sh(["mmcli", "-m", GPS_MODEM, "--location-enable-" + source], timeout=4)
            if rc:
                errors.append(output or "ModemManager menolak sumber %s" % source)
            else:
                enabled = True
        if not enabled:
            return False, "; ".join(errors)
        app._gps_enabled_modem = (GPS_MODEM, time.monotonic())
        return True, ""


def invalidate_cache(app, cache_name):
    """Kosongkan cache; hasil fetch yang sedang berjalan (data lama) tidak akan disimpan."""
    setattr(app, cache_name + "_gen", getattr(app, cache_name + "_gen", 0) + 1)
    setattr(app, cache_name, None)


def request_cached_data(app, cache_name, fetch, max_age=5):
    cache = getattr(app, cache_name, None)
    if cache is None or time.monotonic() - cache[0] >= max_age:
        fetching_name = cache_name + "_fetching"
        if not getattr(app, fetching_name, False):
            setattr(app, fetching_name, True)
            generation = getattr(app, cache_name + "_gen", 0)

            def update():
                try:
                    result = fetch()
                except Exception as error:
                    result = (1, str(error))
                if getattr(app, cache_name + "_gen", 0) == generation:
                    setattr(app, cache_name, (time.monotonic(),) + result)
                setattr(app, fetching_name, False)

            threading.Thread(target=update, daemon=True, name=cache_name.lstrip("_")).start()
    return getattr(app, cache_name, None)


def fetch_modem_gps(app):
    enabled, error = enable_modem_gps(app)
    if not enabled:
        return 1, "Gagal mengaktifkan GPS: %s" % error
    return sh(["mmcli", "-m", GPS_MODEM, "--location-get"], timeout=4)


def fetch_gps_menu(app):
    rc, output = sh(["gpspipe", "-w", "-n", "1"], timeout=3) if which("gpspipe") else (127, "")
    return (rc, output) if rc == 0 and output.strip() else fetch_modem_gps(app)


class GPSRecorder(threading.Thread):
    def __init__(self, app):
        super().__init__(daemon=True, name="gps-redis-recorder")
        self.app = app
        self.stop_event = threading.Event()
        self.last_error_signature = None
        self.last_error_log = 0.0
        self.redis_retry_after = 0.0
        self.redis_retry_delay = GPS_REDIS_INTERVAL
        self.last_saved = None
        self.state = "menunggu fix GPS"
        self.track = collections.deque(maxlen=500)
        self.track_lock = threading.Lock()

    def report_error(self, category, error):
        now = time.monotonic()
        signature = (category, str(error))
        if signature != self.last_error_signature or now - self.last_error_log >= 900:
            hint = ""
            if category == "Redis" and isinstance(error, ConnectionRefusedError):
                hint = " (pastikan Redis berjalan dan REDIS_URL benar)"
            self.app.log("PERINGATAN %s GPS: %s%s" % (category, error, hint))
            self.last_error_signature = signature
            self.last_error_log = now

    def run(self):
        while not self.stop_event.is_set():
            phase = "GPS"
            try:
                rc, output = fetch_modem_gps(self.app)
                if rc:
                    self.state = "GPS tidak tersedia"
                    self.report_error("GPS", output or "ModemManager gagal")
                    self.stop_event.wait(GPS_REDIS_INTERVAL)
                    continue
                if not output.strip():
                    self.state = "menunggu data GPS"
                    self.stop_event.wait(GPS_REDIS_INTERVAL)
                    continue
                if self.last_error_signature and self.last_error_signature[0] == "GPS":
                    self.app.log("GPS pulih; pembacaan data berhasil")
                    self.last_error_signature = None
                location = parse_gps_nmea(output)
                stats = dict(self.app.stats.d or {})
                battery = stats.get("bat") or {}
                timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                if location:
                    point = {"latitude": location["latitude"], "longitude": location["longitude"],
                             "timestamp": timestamp}
                    with self.track_lock:
                        self.track.append(point)
                record = {
                    "timestamp": timestamp,
                    "source": "ModemManager",
                    "modem": GPS_MODEM,
                    "raw_gps_data": output,
                    "parsed_location": location,
                    "battery_percent": battery.get("pct"),
                    "battery_status": battery.get("status"),
                    "charging": bool(stats.get("charger", False)),
                    "temperature_c": stats.get("temp"),
                    "upstream_interface": stats.get("upif"),
                    "hotspot_active": self.app.hs.state == "on",
                    "client_count": len(stats.get("clients") or []),
                }
                if REDIS_URL:
                    if time.monotonic() < self.redis_retry_after:
                        remaining = max(1, int(self.redis_retry_after - time.monotonic()))
                        self.state = "Redis gagal; mencoba lagi %ds" % remaining
                    else:
                        phase = "Redis"
                        try:
                            save_gps_record(REDIS_URL, record, GPS_REDIS_RETENTION_DAYS)
                        except Exception as error:
                            self.state = "Redis tidak tersedia: %s" % str(error)[:60]
                            self.report_error("Redis", error)
                            self.redis_retry_after = time.monotonic() + self.redis_retry_delay
                            self.redis_retry_delay = min(900, max(GPS_REDIS_INTERVAL, self.redis_retry_delay * 2))
                        else:
                            self.last_saved = time.time()
                            self.redis_retry_after = 0.0
                            self.redis_retry_delay = GPS_REDIS_INTERVAL
                            if self.last_error_signature and self.last_error_signature[0] == "Redis":
                                self.app.log("Redis GPS pulih; data berhasil disimpan")
                                self.last_error_signature = None
                            self.state = ("tersimpan di Redis" if location else "data mentah tersimpan; menunggu fix")
                else:
                    self.state = "track lokal" if location else "menunggu fix GPS"
            except Exception as error:
                self.state = "%s tidak tersedia: %s" % (phase, str(error)[:60])
                self.report_error(phase, error)
            self.stop_event.wait(GPS_REDIS_INTERVAL)


def fetch_lte_data():
    return sh(["mmcli", "-m", "0"], timeout=4)


# ----------------------------------------------------------------------------
# Util
# ----------------------------------------------------------------------------
def which(x):
    return shutil.which(x)


def sh(cmd, timeout=6, inp=None):
    try:
        p = subprocess.run(cmd, shell=isinstance(cmd, str), input=inp,
                           capture_output=True, text=True, timeout=timeout)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except Exception as e:  # noqa
        return 127, str(e)


def sh_group(cmd, timeout):
    """Seperti sh(), tetapi di process group sendiri: saat batas waktu habis, semua anak (git/apk) ikut
    dihentikan. subprocess.run(timeout) hanya membunuh anak langsung lalu menunggu pipe yang masih dipegang
    cucu proses -> TUI bisa macet selamanya ("Sedang sibuk: Update")."""
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                text=True, start_new_session=True)
    except OSError as error:
        return 127, str(error)
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, (out or "").strip()
    except subprocess.TimeoutExpired:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except OSError:
                pass
            time.sleep(2)
        try:
            out, _ = proc.communicate(timeout=5)
        except Exception:  # noqa
            out = ""
        return 124, ((out or "").strip() + "\nupdate melebihi batas waktu dan dihentikan").strip()


def updater_unstick():
    """Hentikan proses update yang macet dan lepaskan kuncinya."""
    killed = 0
    for pattern in ("pocotui-update", "update.sh", "install.sh --update"):
        rc, _ = sh(["pkill", "-f", pattern], timeout=5)
        killed += rc == 0
    time.sleep(2)
    for pattern in ("pocotui-update", "update.sh", "install.sh --update"):
        sh(["pkill", "-9", "-f", pattern], timeout=5)
    for path in ("/run/pocotui-update.lock.info", "/tmp/pocotui-update.lock.info"):
        try:
            os.unlink(path)
        except OSError:
            pass
    return killed


def rd(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return default


def rdi(path, default=None):
    try:
        return int(rd(path))
    except Exception:
        return default


def wr(path, val):
    try:
        with open(path, "w") as f:
            f.write(str(val))
        return True
    except Exception:
        return False


def fmt_bytes(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%.0f %s" % (n, u)) if u == "B" else ("%.1f %s" % (n, u))
        n /= 1024.0


def fmt_rate(n):
    return fmt_bytes(n) + "/s"


def fmt_dur(s):
    s = int(max(0, s))
    return "%02d:%02d:%02d" % (s // 3600, (s % 3600) // 60, s % 60)


def list_ifaces():
    try:
        return [n for n in sorted(os.listdir("/sys/class/net")) if n != "lo"]
    except OSError:
        return []


def wifi_ifaces():
    """Return Wi-Fi interfaces reported by sysfs or the wireless driver."""
    names = {
        n for n in list_ifaces()
        if os.path.isdir("/sys/class/net/%s/wireless" % n)
        or os.path.exists("/sys/class/net/%s/phy80211" % n)
    }
    if which("iw"):
        _, out = sh(["iw", "dev"], timeout=3)
        names.update(re.findall(r"^\s*Interface\s+(\S+)\s*$", out, re.M))
    return sorted(names)


def is_wifi(n):
    return n in wifi_ifaces()


def default_routes(exclude=None):
    _, out = sh(["ip", "-4", "route", "show", "table", "all"], timeout=3)
    routes = []
    ignored = ("docker", "veth", "br-", "virbr", "tun", "tap")
    for line in out.splitlines():
        if not line.startswith("default "):
            continue
        dev = re.search(r"\bdev\s+(\S+)", line)
        table = re.search(r"\btable\s+(\S+)", line)
        if (not dev or dev.group(1) == exclude or dev.group(1).startswith(ignored)
                or table and table.group(1) == UPSTREAM_TABLE):
            continue
        metric = re.search(r"\bmetric\s+(\d+)", line)
        routes.append((dev.group(1), int(metric.group(1)) if metric else 0, line))
    return routes


def split_nmcli_row(line):
    fields, field = [], []
    escaped = False
    for char in line:
        if escaped:
            field.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            fields.append("".join(field))
            field = []
        else:
            field.append(char)
    if escaped:
        field.append("\\")
    fields.append("".join(field))
    return fields


def net_counters():
    out = {}
    try:
        for line in open("/proc/net/dev").read().splitlines()[2:]:
            n, rest = line.split(":", 1)
            f = rest.split()
            out[n.strip()] = (int(f[0]), int(f[8]))
    except Exception:
        pass
    return out


# ----------------------------------------------------------------------------
# Konfigurasi
# ----------------------------------------------------------------------------
DEFAULTS = dict(
    ssid="PocoF1-Hotspot", psk=None, band="2.4", channel=6, country="ID",
    hidden=False, max_clients=8, wlan="auto", upstream="auto",
    dns=["1.1.1.1", "1.0.0.1"], subnet="192.168.50.0/24", nat=True,
    autostart=False, brightness=60, screen_timeout=60, theme="cyan",
    ascii=False, refresh=2, blocked=[],
    virtual_ap=True, ap_name="ap0",     # AP di interface virtual; wlan0 tetap bebas
    lte_profile="",
    wifi_lock_bssid=True, idle_hotspot_timeout=1800, low_battery_shutdown=True,
    cpu_profile="balanced", auto_eco_battery=True,
    captive_portal=False,
    top_margin=2,                       # baris kosong di atas layar TUI (sebelumnya tetap 12)
    camera_user="", camera_password="",  # kosong = pakai CAMERA_USER/CAMERA_PASSWORD di .env
    adblock=False,                      # blokir iklan lewat DNS hotspot
    speed_limits={},                    # MAC -> kbit/s (unduh & unggah)
    data_quota_gb=0,                    # kuota bulanan upstream; 0 = tanpa kuota
    notify_telegram=True,               # notifikasi penting ke chat bot Telegram
    auto_update=True,                   # TUI juga memeriksa update tiap jam (cadangan cron/timer)
    charge_limit=0,                     # batas pengisian baterai (%); 0 = isi penuh
    sms_commands=False,                 # perintah lewat SMS: "POCO <PIN> STATUS"
    sms_pin="",                         # kosong = SMS_COMMAND_PIN di .env
    sms_owner="",                       # nomor pemilik (koma); kosong = SMS_OWNER di .env / semua nomor + PIN
    alert_unknown=True,                 # notifikasi Telegram + tombol blokir untuk perangkat asing
    known_macs=[],                      # perangkat yang sudah diizinkan
    camera_backend="auto",              # auto | libcamera | v4l2
    camera_rotate=0,                    # 0/90/180/270 (90/270 = portrait)
    camera_hflip=False,                 # cermin
    camera_resolution="640x480",
    camera_brightness=0,                # -100..100
    camera_contrast=100,                # persen
    camera_saturation=100,              # persen
    camera_name="",                     # id kamera libcamera; kosong = bawaan
    camera_fps=8,
    camera_quality="sedang",            # tinggi | sedang | hemat
    cctv_motion=False,                  # mode CCTV: deteksi gerakan (kamera tetap menyala)
    cctv_sensitivity="sedang",          # rendah | sedang | tinggi
    cctv_notify=True,                   # kirim foto gerakan ke Telegram
    bot_report_time="",                 # laporan harian bot Telegram (HH:MM); kosong = mati
    web_links=[                         # pintasan aplikasi web di Beranda kiosk: [nama, url]
        ["YouTube", "https://m.youtube.com"], ["Google", "https://www.google.com"],
        ["WhatsApp", "https://web.whatsapp.com"], ["Maps", "https://www.google.com/maps"],
        ["Spotify", "https://open.spotify.com"], ["Gmail", "https://mail.google.com"],
        ["Wikipedia", "https://id.wikipedia.org"], ["Netflix", "https://www.netflix.com"],
    ],
)
CAMERA_QUALITY = {"tinggi": 4, "sedang": 8, "hemat": 14}
CAMERA_RESOLUTIONS = ["320x240", "640x480", "800x600", "1280x720", "1920x1080"]
CAMERA_LEVELS = list(range(0, 201, 10))
QUOTA_CHOICES = [0, 5, 10, 20, 30, 50, 100, 200]


# Kunci .env yang hanya berfungsi sebagai nilai awal config.json.
ENV_SEED_KEYS = ("HOTSPOT_SSID", "HOTSPOT_PASSWORD", "CAMERA_WIDTH", "CAMERA_HEIGHT", "CAMERA_FPS",
                 "CAMERA_QUALITY", "CAMERA_BACKEND")


def env_seed_values(stored):
    env = os.environ.get
    seed = {}
    ssid = env("HOTSPOT_SSID", "").strip()
    if "ssid" not in stored and ssid and 1 <= len(ssid.encode()) <= 32:
        seed["ssid"] = ssid
    psk = env("HOTSPOT_PASSWORD", "")
    if "psk" not in stored and psk and 8 <= len(psk) <= 63:
        seed["psk"] = psk
    width, height = env("CAMERA_WIDTH", "").strip(), env("CAMERA_HEIGHT", "").strip()
    if "camera_resolution" not in stored and width and height:
        resolution = "%sx%s" % (width, height)
        if resolution in CAMERA_RESOLUTIONS:
            seed["camera_resolution"] = resolution
    fps = env("CAMERA_FPS", "").strip()
    if "camera_fps" not in stored and fps.isdigit() and int(fps) in (3, 5, 8, 10, 15):
        seed["camera_fps"] = int(fps)
    quality = env("CAMERA_QUALITY", "").strip()
    if "camera_quality" not in stored and quality.isdigit():
        seed["camera_quality"] = "tinggi" if int(quality) <= 5 else ("sedang" if int(quality) <= 10 else "hemat")
    backend = env("CAMERA_BACKEND", "").strip().lower()
    if "camera_backend" not in stored and backend in ("auto", "libcamera", "v4l2"):
        seed["camera_backend"] = backend
    return seed


def config_source_lines(app):
    info = config_sources(app)
    width = max(30, app.size()[1] - 6)
    lines = ["", "  config.json : %s%s" % (info["config"], "" if info["config_exists"] else " (belum ada)"),
             "  .env dipakai: %s" % (info["env"] or "(tidak ada)")]
    for path in info["env_ignored"]:
        lines.append("  DIABAIKAN   : %s" % path)
    if info["seeded"]:
        lines.append("  Nilai awal dari .env: %s" % ", ".join(info["seeded"]))
    lines += ["", "  Aturan:"]
    for rule in info["rules"]:
        lines += ["  " + chunk for chunk in textwrap.wrap("- " + rule, width)]
    lines += ["", "  Urutan pencarian .env (pertama yang ada dipakai):"]
    lines += ["    %d. %s" % (i + 1, p) for i, p in enumerate(info["env_order"])]
    return lines


def config_sources(app):
    """Untuk halaman Sumber konfigurasi: file mana yang dipakai dan siapa yang menang."""
    import pocotui_env
    loaded = os.environ.get("POCOTUI_ENV_LOADED")
    candidates = pocotui_env.env_candidates()
    ignored = [p for p in candidates if p != loaded and os.path.isfile(p)]
    return {
        "config": app.cfg.path, "config_exists": os.path.isfile(app.cfg.path),
        "env": loaded, "env_ignored": ignored, "env_order": candidates,
        "seeded": getattr(app.cfg, "seeded", []),
        "rules": [
            ".env  = rahasia & infrastruktur: token Telegram, sandi dashboard/kamera, port, TLS, APN, Redis, GPS.",
            "config.json = pengaturan yang diubah dari TUI/dashboard: WiFi, hotspot, kamera, CCTV, multi-guna, dll.",
            "HOTSPOT_SSID/HOTSPOT_PASSWORD & CAMERA_WIDTH/HEIGHT/FPS/QUALITY/BACKEND di .env hanya NILAI AWAL "
            "(dipakai bila config.json belum punya pengaturannya). Ubah selanjutnya dari TUI/dashboard.",
            "CAMERA_USER/CAMERA_PASSWORD: dari .env, kecuali diatur dari TUI/dashboard (config.json menang).",
            "Hanya SATU file .env yang dimuat (yang pertama ada dalam urutan); file lain diabaikan.",
        ],
    }


class Config:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.d = dict(DEFAULTS)
        self.d["dns"] = list(DEFAULTS["dns"])
        self.d["blocked"] = []
        self.d["speed_limits"] = {}
        self.d["known_macs"] = []
        stored = {}
        try:
            with open(path) as f:
                stored = json.load(f)
            self.d.update(stored)
        except Exception:
            pass
        # .env hanya NILAI AWAL untuk pengaturan yang juga bisa diubah dari TUI/dashboard: dipakai bila
        # config.json belum punya kuncinya. Setelah itu config.json (TUI/dashboard) yang berlaku.
        seeded = env_seed_values(stored)
        if seeded:
            self.d.update(seeded)
            self.seeded = sorted(seeded)
            self.save()                         # nilai awal tersimpan: perubahan .env berikutnya tidak membingungkan
        if self.d.get("psk") is None:          # kali pertama: sandi acak
            al = string.ascii_letters + string.digits
            self.d["psk"] = "".join(secrets.choice(al) for _ in range(10))
            self.save()

    def __getitem__(self, k):
        return self.d[k]

    def __setitem__(self, k, v):
        with self.lock:
            self.d[k] = v

    def save(self):
        # Dipanggil dari banyak thread: serialisasi penulisan agar .tmp tidak saling timpa
        # dan dict tidak berubah saat di-dump.
        with self.lock:
            try:
                data = json.dumps(self.d, indent=2)
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                tmp = self.path + ".tmp"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(data)
                os.replace(tmp, self.path)
            except Exception:
                pass

    def reset(self):
        try:
            os.remove(self.path)
        except OSError:
            pass
        self.d = dict(DEFAULTS)
        self.d["dns"] = list(DEFAULTS["dns"])
        self.d["blocked"] = []
        self.d["psk"] = None
        al = string.ascii_letters + string.digits
        self.d["psk"] = "".join(secrets.choice(al) for _ in range(10))
        self.save()


# ----------------------------------------------------------------------------
# Tombol fisik (evdev)
# ----------------------------------------------------------------------------
def find_key_devices():
    """Cari /dev/input/event* yang punya POWER / VOL+ / VOL-."""
    res = []
    wbits = struct.calcsize("l") * 8
    for ev in sorted(glob.glob("/sys/class/input/event*")):
        caps = rd(ev + "/device/capabilities/key")
        if not caps:
            continue
        try:
            words = [int(w, 16) for w in caps.split()]
        except ValueError:
            continue
        bits = set()
        for i, w in enumerate(reversed(words)):
            for b in range(wbits):
                if (w >> b) & 1:
                    bits.add(i * wbits + b)
        if not bits & {KEY_POWER, KEY_VOLUP, KEY_VOLDOWN}:
            continue
        is_keyboard = 30 in bits               # punya tombol 'A'
        res.append(("/dev/input/" + os.path.basename(ev),
                    rd(ev + "/device/name"), not is_keyboard))
    return res


class Buttons(threading.Thread):
    def __init__(self, q, grab=True):
        super().__init__(daemon=True)
        self.q = q
        self.grab = grab
        self.stop_flag = False
        self.devices = []       # untuk info/debug
        self.error = ""

    def run(self):
        fds = {}
        try:
            for path, name, can_grab in find_key_devices():
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                except OSError as e:
                    self.error = "%s: %s" % (path, e)
                    continue
                if self.grab and can_grab:
                    try:
                        fcntl.ioctl(fd, EVIOCGRAB, 1)
                    except OSError:
                        pass
                fds[fd] = path
                self.devices.append("%s (%s)" % (path, name))
        except Exception as e:  # noqa
            self.error = str(e)
        down_at, fired = None, False
        while not self.stop_flag:
            tout = 0.05 if down_at else 0.4
            try:
                r, _, _ = select.select(list(fds), [], [], tout)
            except (OSError, ValueError):
                break
            for fd in r:
                try:
                    data = os.read(fd, EVENT.size * 32)
                except BlockingIOError:
                    continue
                except OSError:
                    fds.pop(fd, None)
                    continue
                for off in range(0, len(data) - EVENT.size + 1, EVENT.size):
                    _, _, typ, code, val = EVENT.unpack_from(data, off)
                    if typ != EV_KEY:
                        continue
                    if code == KEY_VOLUP and val in (1, 2):
                        self.q.put("up")
                    elif code == KEY_VOLDOWN and val in (1, 2):
                        self.q.put("down")
                    elif code == KEY_POWER:
                        if val == 1:
                            down_at, fired = time.time(), False
                        elif val == 0:
                            if down_at and not fired:
                                self.q.put("ok")
                            down_at = None
            if down_at and not fired and time.time() - down_at >= LONG_PRESS:
                self.q.put("back")
                fired = True
        for fd in fds:                          # menutup fd = melepas grab
            try:
                os.close(fd)
            except OSError:
                pass


# ----------------------------------------------------------------------------
# Layar / backlight
# ----------------------------------------------------------------------------
class Display:
    def __init__(self, demo):
        self.demo = demo
        devs = sorted(glob.glob("/sys/class/backlight/*"))
        self.bl = devs[0] if devs else None
        self.max = rdi(self.bl + "/max_brightness", 255) if self.bl else None
        self.blanked = False

    def set_pct(self, pct):
        if self.demo or not self.bl:
            return
        wr(self.bl + "/brightness", max(1, int(self.max * pct / 100.0)))

    def blank(self, on, pct):
        self.blanked = on
        if self.demo:
            return
        if self.bl:
            wr(self.bl + "/brightness", 0 if on else max(1, int(self.max * pct / 100.0)))
        else:
            wr("/sys/class/graphics/fb0/blank", 1 if on else 0)


# ----------------------------------------------------------------------------
# Hotspot
# ----------------------------------------------------------------------------
def ensure_private_dir(path):
    """Direktori kerja milik kita, bukan symlink, mode 0700 (cegah serangan symlink di /tmp)."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise SystemExit("Direktori %s tidak aman (bukan milik pengguna ini / symlink)" % path)
    os.chmod(path, 0o700)


def private_open(path, mode=0o600):
    """Buka untuk ditulis tanpa mengikuti symlink, langsung dengan izin akhir."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    return os.fdopen(fd, "w")


def write_private(path, text, mode=0o600):
    with private_open(path, mode) as f:
        f.write(text)


def captive_port():
    try:
        return int(os.environ.get("CAPTIVE_PORT", "8088"))
    except ValueError:
        return 8088


def script_path(name):
    here = os.path.dirname(os.path.abspath(__file__))
    for base in (here, "/usr/local/bin", "/usr/bin"):
        path = os.path.join(base, name)
        if os.path.isfile(path):
            return path
    return os.path.join(here, name)


CAPTIVE_SESSION_SECONDS = 12 * 3600


def captive_allow(ip):
    """Buka akses internet untuk satu IP klien hotspot (dipanggil captive_portal.py)."""
    ip = str(ipaddress.IPv4Address(ip))
    if which("nft"):
        rc, out = sh(["nft", "add", "element", "ip", "pocotui", "captive_allowed",
                      "{ %s timeout %ds }" % (ip, CAPTIVE_SESSION_SECONDS)])
    elif which("iptables"):
        _captive_record(ip, time.time() + CAPTIVE_SESSION_SECONDS)
        rc, out = sh(["iptables", "-C", "POCOTUI_CP", "-s", ip, "-j", "RETURN"])
        if rc:
            rc, out = sh(["iptables", "-I", "POCOTUI_CP", "-s", ip, "-j", "RETURN"])
            if not rc:
                rc, out = sh(["iptables", "-t", "nat", "-I", "POCOTUI_CPNAT", "-s", ip, "-j", "RETURN"])
    else:
        rc, out = 1, "iptables / nftables belum terpasang"
    if rc:
        raise RuntimeError(out[-120:])


class _CaptiveLock:
    """Lock antar proses (portal & TUI sama-sama mengubah daftar izin) via flock."""

    def __enter__(self):
        os.makedirs(RUN, exist_ok=True)
        self.fd = os.open("%s/captive.lock" % RUN, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def _captive_db():
    return "%s/captive_allowed.json" % RUN


def _captive_load():
    try:
        with open(_captive_db()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _captive_record(ip, expires):
    try:
        with _CaptiveLock():
            _captive_record_locked(ip, expires)
    except OSError:
        pass  # tanpa catatan: izin tetap diberikan, hanya tidak kedaluwarsa otomatis


def _captive_record_locked(ip, expires):
    data = _captive_load()
    data[ip] = expires
    tmp = _captive_db() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, _captive_db())


def captive_expire():
    """iptables tidak punya timeout per elemen: cabut izin klien yang sudah lewat 12 jam."""
    if which("nft") or not which("iptables"):
        return
    with _CaptiveLock():
        _captive_expire_locked()


def _captive_expire_locked():
    data = _captive_load()
    now = time.time()
    expired = [ip for ip, until in data.items() if until <= now]
    for ip in expired:
        sh(["iptables", "-D", "POCOTUI_CP", "-s", ip, "-j", "RETURN"])
        sh(["iptables", "-t", "nat", "-D", "POCOTUI_CPNAT", "-s", ip, "-j", "RETURN"])
        del data[ip]
    if expired:
        tmp = _captive_db() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, _captive_db())


class Hotspot:
    def __init__(self, app):
        self.app = app
        self.state = "off"       # off / starting / on / stopping / error
        self.error = ""
        self.started = 0.0
        self.ap = None
        self.eff = None          # (band, channel) yang benar-benar dipakai
        self.fwd_changed = False
        self.virtual_created = False   # ap0 dibuat oleh kita (bukan cfg saat ini)
        self.stale_virtual = None      # ap0 sisa versi lama saat mode sekarang wlan langsung
        self.route_subnet = None       # subnet yang benar-benar dipakai saat start
        self.base = (0, 0)
        self.active_upstream = None
        self.lock = threading.RLock()  # koordinasi start/stop dengan UpstreamMonitor
        self.adopt()

    # -- bantu -------------------------------------------------------------
    @property
    def cfg(self):
        return self.app.cfg

    def pid(self, name):
        p = rdi("%s/%s.pid" % (RUN, name))
        return p if p and os.path.exists("/proc/%d" % p) else None

    def save_state(self):
        """Simpan apa yang kita ubah di sistem, agar stop setelah TUI di-restart tetap bersih."""
        data = {"ap": self.ap, "virtual_created": self.virtual_created,
                "fwd_changed": self.fwd_changed, "subnet": self.route_subnet}
        try:
            with open("%s/state.json" % RUN, "w") as f:
                json.dump(data, f)
        except OSError:
            pass

    def load_state(self):
        try:
            with open("%s/state.json" % RUN) as f:
                data = json.load(f)
        except (OSError, ValueError):
            # Tanpa state (hotspot dari versi lama / start gagal sebelum save_state):
            # interface bernama ap_name yang masih ada pasti interface virtual buatan kita.
            # Hanya interface bernama ap_name itu sendiri yang boleh dianggap buatan kita;
            # jangan pernah menandai self.ap (bisa wlan fisik) sebagai virtual.
            name = self.cfg["ap_name"]
            if (os.path.exists("/sys/class/net/%s" % name)
                    and name not in (self.cfg["wlan"], "wlan0", self.phy_iface())):
                if self.ap in (None, name):
                    self.ap = name
                    self.virtual_created = True
                else:
                    self.stale_virtual = name
            return
        self.virtual_created = bool(data.get("virtual_created"))
        self.fwd_changed = bool(data.get("fwd_changed"))
        self.route_subnet = data.get("subnet")
        if data.get("ap"):
            self.ap = data["ap"]

    def adopt(self):
        """Bila TUI di-restart saat hotspot masih hidup."""
        if self.app.demo:
            return
        if self.pid("hostapd") and self.pid("dnsmasq"):
            self.state = "on"
            self.ap = self.ap_iface()
            self.load_state()
            self.active_upstream = self.upstream_iface(self.ap)
            ok, error = self.set_client_route(self.active_upstream, self.ap)
            if not ok:
                self.app.log("ERR memulihkan jalur upstream: %s" % error)
            try:
                self.started = os.path.getmtime("%s/hostapd.pid" % RUN)
            except OSError:
                self.started = time.time()

    def phy_iface(self):
        """Interface WiFi fisik (induk) - biasanya wlan0, tetap dipakai sebagai klien."""
        wifis = [n for n in wifi_ifaces() if n != self.cfg["ap_name"]]
        w = self.cfg["wlan"]
        if w != "auto" and w in wifis:
            return w
        if "wlan0" in wifis:
            return "wlan0"
        return wifis[0] if wifis else None

    def wait_for_phy(self, timeout=10):
        deadline = time.monotonic() + timeout
        while True:
            phy = self.phy_iface()
            if phy:
                return phy
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.5)

    def wifi_diagnostics(self):
        names = ", ".join(wifi_ifaces()) or "(tidak ada)"
        _, rfkill = sh(["rfkill", "list", "wifi"], timeout=3) if which("rfkill") else (127, "rfkill tidak terpasang")
        _, iw = sh(["iw", "dev"], timeout=3) if which("iw") else (127, "iw tidak terpasang")
        return "Wi-Fi=%s; rfkill=%s; iw=%s" % (
            names, (rfkill or "-").replace("\n", " ")[:100], (iw or "-").replace("\n", " ")[:100])

    def ap_iface(self):
        """Nama interface tempat AP berjalan (ap0 virtual, atau langsung wlan0)."""
        return self.cfg["ap_name"] if self.cfg["virtual_ap"] else self.phy_iface()

    def sta_freq(self, phy):
        rc, out = sh(["iw", "dev", phy, "link"], timeout=3)
        m = re.search(r"freq:\s*(\d+)", out)
        return int(m.group(1)) if m else None

    def upstream_iface(self, ap):
        u = self.cfg["upstream"]
        if u != "auto":
            return u if os.path.isdir("/sys/class/net/" + u) else None
        return self.select_auto_upstream(ap)

    def select_auto_upstream(self, ap, prefer_wifi=True, exclude_ifaces=()):
        routes = [route for route in default_routes(exclude=ap) if route[0] not in exclude_ifaces]
        if not routes:
            return None
        route_ifaces = {dev for dev, _, _ in routes}
        wifi = self.select_wifi_upstream(ap, route_ifaces) if prefer_wifi else None
        if wifi:
            return wifi
        cellular = re.compile(r"^(rmnet|wwan|ppp|ccmni|pdp|cell|lte)", re.I)
        mobile = sorted((r for r in routes if cellular.search(r[0])), key=lambda r: r[1])
        if mobile:
            return mobile[0][0]
        return min(routes, key=lambda r: r[1])[0]

    def select_wifi_upstream(self, ap, route_ifaces=None):
        if route_ifaces is None:
            route_ifaces = {dev for dev, _, _ in default_routes(exclude=ap)}
        for phy in wifi_ifaces():
            if phy == ap or phy not in route_ifaces:
                continue
            _, link = sh(["iw", "dev", phy, "link"], timeout=3)
            if "Connected to " in link:
                return phy
        return None

    def radio_for_frequency(self, freq):
        if freq < 3000:
            channel = 14 if freq == 2484 else (freq - 2407) // 5
            return "2.4", channel
        if freq >= 5925:
            # 6 GHz: AP tidak bisa ikut channel ini (hostapd menolak), satu radio dipakai bersama.
            raise RuntimeError("WiFi upstream memakai 6 GHz; AP tidak bisa berjalan di radio yang sama. "
                               "Sambungkan upstream ke 2.4/5 GHz atau pakai mode AP langsung tanpa upstream WiFi")
        return "5", (freq - 5000) // 5

    def set_client_route(self, upstream, ap):
        subnet = self.route_subnet or str(self.net())
        route_args = ["ip", "-4", "route", "replace", subnet, "dev", ap,
                      "table", UPSTREAM_TABLE]
        rc, out = sh(route_args, timeout=3)
        if rc:
            return False, "route subnet: %s" % out[-100:]

        if not upstream:
            for priority in (UPSTREAM_RULE_PRIORITY,) + LEGACY_UPSTREAM_RULE_PRIORITIES:
                sh(["ip", "-4", "rule", "del", "from", subnet, "table", UPSTREAM_TABLE,
                    "priority", priority], timeout=3)
            rc, out = sh(["ip", "-4", "route", "del", "default", "table", UPSTREAM_TABLE], timeout=3)
            if rc and "No such process" not in out:
                return False, "route default: %s" % out[-100:]
            return True, ""

        _, route_out = sh(["ip", "-4", "route", "show", "default", "dev", upstream, "table", "all"], timeout=3)
        default = next((line for line in route_out.splitlines() if line.startswith("default ")), "")
        via = re.search(r"\bvia\s+(\S+)", default)
        default_args = ["ip", "-4", "route", "replace", "default"]
        if via:
            default_args += ["via", via.group(1)]
        default_args += ["dev", upstream, "table", UPSTREAM_TABLE]
        if via:
            default_args.insert(-2, "onlink")
        rc, out = sh(default_args, timeout=3)
        if rc:
            return False, "route upstream %s: %s" % (upstream, out[-100:])
        for priority in LEGACY_UPSTREAM_RULE_PRIORITIES:
            sh(["ip", "-4", "rule", "del", "from", subnet, "table", UPSTREAM_TABLE,
                "priority", priority], timeout=3)
        rc, rules = sh(["ip", "-4", "rule", "show"], timeout=3)
        if rc:
            return False, "gagal membaca policy rules: %s" % rules[-100:]
        priority_in_use = any(
            re.match(r"^\s*%s:\s+" % re.escape(UPSTREAM_RULE_PRIORITY), line)
            and not (re.search(r"\bfrom\s+%s\b" % re.escape(subnet), line)
                     and re.search(r"\b(?:lookup|table)\s+%s\b" % re.escape(UPSTREAM_TABLE), line))
            for line in rules.splitlines())
        if priority_in_use:
            return False, "prioritas ip rule %s sudah dipakai; pilih prioritas lain" % UPSTREAM_RULE_PRIORITY
        already_present = any(
            re.match(r"^\s*%s:\s+" % re.escape(UPSTREAM_RULE_PRIORITY), line)
            and re.search(r"\bfrom\s+%s\b" % re.escape(subnet), line)
            and re.search(r"\b(?:lookup|table)\s+%s\b" % re.escape(UPSTREAM_TABLE), line)
            for line in rules.splitlines())
        if not already_present:
            rc, out = sh(["ip", "-4", "rule", "add", "priority", UPSTREAM_RULE_PRIORITY,
                          "from", subnet, "table", UPSTREAM_TABLE], timeout=3)
            if rc:
                return False, "policy rule: %s" % out[-100:]
        return True, ""

    def avoid_upstream_overlap(self, ap):
        _, output = sh(["ip", "-4", "-o", "addr", "show"], timeout=3)
        occupied = []
        for line in output.splitlines():
            iface = re.search(r"^\d+:\s+(\S+)", line)
            address = re.search(r"\binet\s+([\d.]+/\d+)", line)
            if not iface or iface.group(1).split("@", 1)[0] == ap or not address:
                continue
            try:
                occupied.append((iface.group(1), ipaddress.ip_network(address.group(1), strict=False)))
            except ValueError:
                continue
        current = self.net()
        conflict = next(((name, net) for name, net in occupied if current.overlaps(net)), None)
        if not conflict:
            return
        candidates = ("192.168.50.0/24", "10.42.0.0/24", "172.20.0.0/24",
                      "192.168.100.0/24", "10.200.0.0/24", "172.31.0.0/24",
                      "192.168.200.0/24", "10.240.0.0/24")
        for candidate in candidates:
            network = ipaddress.ip_network(candidate)
            if all(not network.overlaps(active) for _, active in occupied):
                self.cfg["subnet"] = candidate
                self.cfg.save()
                self.app.log("subnet hotspot otomatis %s (bentrok dengan %s %s)"
                             % (candidate, conflict[0], conflict[1]))
                return
        raise RuntimeError("subnet hotspot %s bentrok dengan %s %s; tidak ada subnet cadangan yang aman"
                           % (current, conflict[0], conflict[1]))

    def clear_client_route(self, ap):
        # Hapus berdasarkan prioritas + tabel (bukan subnet cfg saat ini), supaya rule dari
        # subnet lama ikut terhapus jika subnet diubah saat hotspot menyala.
        for priority in (UPSTREAM_RULE_PRIORITY,) + LEGACY_UPSTREAM_RULE_PRIORITIES:
            for _ in range(8):
                rc, _out = sh(["ip", "-4", "rule", "del", "table", UPSTREAM_TABLE,
                               "priority", priority], timeout=3)
                if rc:
                    break
        sh(["ip", "-4", "route", "flush", "table", UPSTREAM_TABLE], timeout=3)

    def net(self):
        return ipaddress.ip_network(self.cfg["subnet"], strict=False)

    def gw(self):
        return str(self.net().network_address + 1)

    def cli(self, args, timeout=3):
        ap = self.ap or self.ap_iface()
        return sh("hostapd_cli -p %s/hostapd -i %s %s" % (RUN, ap, args), timeout)

    # -- konfigurasi hostapd / dnsmasq -----------------------------------------
    def write_hostapd(self, ap):
        c = self.cfg
        band, chan = self.eff or (c["band"], int(c["channel"]))
        five = band == "5"
        lines = [
            "interface=%s" % ap, "driver=nl80211", "ssid=%s" % c["ssid"],
            "country_code=%s" % c["country"], "ieee80211d=1",
            "hw_mode=%s" % ("a" if five else "g"), "channel=%d" % int(chan),
            "ieee80211n=1", "wmm_enabled=1", "max_num_sta=%d" % int(c["max_clients"]),
            "ignore_broadcast_ssid=%d" % (1 if c["hidden"] else 0),
            "ctrl_interface=%s/hostapd" % RUN, "ctrl_interface_group=0",
            "macaddr_acl=0", "deny_mac_file=%s/hostapd.deny" % RUN,
            "logger_syslog=-1", "logger_syslog_level=2",
        ]
        if five:
            lines += ["ieee80211ac=1"]
        if c["psk"]:
            lines += ["auth_algs=1", "wpa=2", "wpa_key_mgmt=WPA-PSK",
                      "rsn_pairwise=CCMP", "wpa_passphrase=%s" % c["psk"]]
        with open("%s/hostapd.deny" % RUN, "w") as f:
            f.write("".join(m + "\n" for m in c["blocked"]))
        with private_open("%s/hostapd.conf" % RUN) as f:
            f.write("\n".join(lines) + "\n")
        os.chmod("%s/hostapd.conf" % RUN, 0o600)

    def write_dnsmasq(self, ap):
        net = self.net()
        gw = self.gw()
        first = net.network_address + 10
        last = net.network_address + min(net.num_addresses - 2, 110)
        lines = [
            "interface=%s" % ap, "bind-dynamic", "listen-address=%s" % gw,
            "except-interface=lo",
            "dhcp-authoritative",
            "dhcp-broadcast",
            "dhcp-range=%s,%s,%s,12h" % (first, last, net.netmask),
            "dhcp-option=option:router,%s" % gw,
            "dhcp-option=option:dns-server,%s" % gw,
            "no-resolv", "domain-needed", "bogus-priv", "cache-size=500",
            "dhcp-leasefile=%s/dnsmasq.leases" % RUN,
            "pid-file=%s/dnsmasq.pid" % RUN,
            "log-facility=%s/dnsmasq.log" % RUN,
            "log-dhcp",
        ]
        lines += ["server=%s" % d for d in self.cfg["dns"]]
        lines += mg.dnsmasq_lines(self.cfg["adblock"])
        with open("%s/dnsmasq.conf" % RUN, "w") as f:
            f.write("\n".join(lines) + "\n")

    # -- firewall ------------------------------------------------------------
    def fw_apply(self, ap, up):
        net = str(self.net())
        nat = self.cfg["nat"]
        captive = bool(self.cfg["captive_portal"])
        if which("nft"):
            out_if = 'oifname "%s"' % up if up else 'oifname != "%s"' % ap
            script = ["table ip pocotui {",
                      " chain postrouting { type nat hook postrouting priority srcnat; policy accept;"]
            if nat:
                script.append('  ip saddr %s %s counter masquerade comment "pocotui"' % (net, out_if))
            script.append(" }")
            if captive:
                # Klien yang belum login: HTTP dialihkan ke portal, forwarding lain dibuang.
                # Chain forward ini (prioritas -10) berjalan sebelum inet filter; drop di sini final.
                script += [
                    " set captive_allowed { type ipv4_addr; flags timeout; }",
                    " chain captive_pre { type nat hook prerouting priority dstnat; policy accept;",
                    '  iifname "%s" ip saddr != @captive_allowed tcp dport 80 redirect to :%d comment "pocotui"'
                    % (ap, captive_port()),
                    " }",
                    " chain captive_fwd { type filter hook forward priority -10; policy accept;",
                    '  iifname "%s" ip saddr != @captive_allowed counter drop comment "pocotui"' % ap,
                    " }",
                ]
            script.append("}")
            rc, output = sh(["nft", "-f", "-"], inp="\n".join(script) + "\n")
            if rc:
                raise RuntimeError("nft NAT: %s" % output[-120:])

            if nat:
                forward_rules = [
                    ["iifname", ap, "oifname", up, "counter", "accept", "comment", "pocotui"]
                    if up else
                    ["iifname", ap, "oifname", "!=", ap, "counter", "accept", "comment", "pocotui"],
                    (["iifname", up] if up else ["iifname", "!=", ap])
                    + ["oifname", ap, "ct", "state", "established,related",
                       "counter", "accept", "comment", "pocotui"],
                ]
            else:
                forward_rules = [["iifname", ap, "counter", "drop", "comment", "pocotui"]]
            # Integrasi butuh table inet filter; buat jika ruleset distro tidak menyediakannya.
            if sh(["nft", "list", "table", "inet", "filter"])[0]:
                sh(["nft", "add", "table", "inet", "filter"])
            for chain, hook in (("input", "input"), ("forward", "forward")):
                if sh(["nft", "list", "chain", "inet", "filter", chain])[0]:
                    rc, output = sh(["nft", "add", "chain", "inet", "filter", chain,
                                     "{ type filter hook %s priority 0; policy accept; }" % hook])
                    if rc:
                        raise RuntimeError("nft: gagal membuat chain inet filter %s: %s"
                                           % (chain, output[-120:]))
            integration_rules = [
                ["nft", "insert", "rule", "inet", "filter", "input",
                 "iifname", ap, "counter", "accept", "comment", "pocotui"],
            ] + [
                ["nft", "insert", "rule", "inet", "filter", "forward"] + rule
                for rule in forward_rules
            ]
            for command in integration_rules:
                rc, output = sh(command)
                if rc:
                    raise RuntimeError(
                        "nft filter integration gagal (%s): %s" % (" ".join(command[-5:]), output[-120:]))
            nat_rc, nat_rules = sh(["nft", "-a", "list", "table", "ip", "pocotui"])
            input_rc, input_rules = sh(["nft", "-a", "list", "chain", "inet", "filter", "input"])
            forward_rc, forward_output = sh(["nft", "-a", "list", "chain", "inet", "filter", "forward"])
            if nat_rc or input_rc or forward_rc:
                raise RuntimeError("gagal membaca ulang ruleset nft setelah instalasi")

            def has_rule(rules, *parts):
                return any('comment "pocotui"' in line and all(part in line for part in parts)
                           for line in rules.splitlines())

            nat_oif = 'oifname "%s"' % up if up else 'oifname != "%s"' % ap
            expected_nat = has_rule(nat_rules, "ip saddr %s" % net, nat_oif, "masquerade")
            if bool(nat) != expected_nat:
                raise RuntimeError("verifikasi nft NAT gagal (subnet/interface masquerade tidak cocok)")
            if not has_rule(input_rules, 'iifname "%s"' % ap, "accept"):
                raise RuntimeError("verifikasi nft input gagal (akses klien hotspot ke perangkat)")
            if nat:
                out_match = 'oifname "%s"' % up if up else 'oifname != "%s"' % ap
                in_match = 'iifname "%s"' % up if up else 'iifname != "%s"' % ap
                if not has_rule(forward_output, 'iifname "%s"' % ap, out_match, "accept"):
                    raise RuntimeError("verifikasi nft forward gagal (jalur upstream keluar)")
                if not has_rule(forward_output, in_match, 'oifname "%s"' % ap,
                                "ct state established,related", "accept"):
                    raise RuntimeError("verifikasi nft forward gagal (paket balasan)")
            elif not has_rule(forward_output, 'iifname "%s"' % ap, "drop"):
                raise RuntimeError("verifikasi nft gagal: forwarding masih diizinkan saat NAT mati")
        elif which("iptables"):
            o = "-o %s" % up if up else "! -o %s" % ap
            i = "-i %s" % up if up else "! -i %s" % ap
            cmds = [
                "iptables -N POCOTUI_IN", "iptables -N POCOTUI_FWD",
                "iptables -t nat -N POCOTUI",
                "iptables -A POCOTUI_IN -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
                "iptables -A POCOTUI_IN -i %s -p udp -m multiport --dports 53,67 -j ACCEPT" % ap,
                "iptables -A POCOTUI_IN -i %s -p tcp --dport 53 -j ACCEPT" % ap,
                "iptables -A POCOTUI_IN -i %s -p udp --dport 68 -j ACCEPT" % ap,
                "iptables -I INPUT -j POCOTUI_IN",
            ]
            if captive:
                cmds += [
                    "iptables -N POCOTUI_CP", "iptables -t nat -N POCOTUI_CPNAT",
                    "iptables -A POCOTUI_CP -j DROP",
                    # Portal harus bisa dijangkau walau policy INPUT = DROP.
                    "iptables -A POCOTUI_IN -i %s -p tcp --dport %d -j ACCEPT" % (ap, captive_port()),
                    "iptables -t nat -A POCOTUI_CPNAT -p tcp --dport 80 -j REDIRECT --to-ports %d"
                    % captive_port(),
                    "iptables -A POCOTUI_FWD -i %s -j POCOTUI_CP" % ap,
                    "iptables -t nat -I PREROUTING -i %s -j POCOTUI_CPNAT" % ap,
                ]
            if nat:
                cmds += [
                    "iptables -A POCOTUI_FWD -i %s %s -j ACCEPT" % (ap, o),
                    "iptables -A POCOTUI_FWD %s -o %s -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT" % (i, ap),
                    "iptables -t nat -A POCOTUI -s %s %s -j MASQUERADE" % (net, o),
                ]
            else:
                # Sama dengan jalur nft: NAT mati = klien tidak diteruskan ke luar.
                cmds.append("iptables -A POCOTUI_FWD -i %s -j DROP" % ap)
            cmds += ["iptables -I FORWARD -j POCOTUI_FWD",
                     "iptables -t nat -I POSTROUTING -j POCOTUI"]
            for c in cmds:
                rc, out = sh(c)
                if rc != 0:
                    raise RuntimeError("iptables: %s" % out[-100:])
        else:
            raise RuntimeError("iptables / nftables belum terpasang")

    def fw_clear(self, ap=None):
        if which("iptables"):
            # Lompatan PREROUTING captive dihapus apa pun nama interface-nya (ap bisa None).
            _, rules = sh(["iptables", "-t", "nat", "-S", "PREROUTING"])
            for line in rules.splitlines():
                if line.startswith("-A PREROUTING") and "POCOTUI_CPNAT" in line:
                    sh(["iptables", "-t", "nat", "-D"] + line.split()[1:])
            for c in ["iptables -D INPUT -j POCOTUI_IN", "iptables -F POCOTUI_IN",
                      "iptables -X POCOTUI_IN", "iptables -D FORWARD -j POCOTUI_FWD",
                      "iptables -F POCOTUI_FWD", "iptables -X POCOTUI_FWD",
                      "iptables -F POCOTUI_CP", "iptables -X POCOTUI_CP",
                      "iptables -t nat -D POSTROUTING -j POCOTUI",
                      "iptables -t nat -F POCOTUI", "iptables -t nat -X POCOTUI",
                      "iptables -t nat -F POCOTUI_CPNAT", "iptables -t nat -X POCOTUI_CPNAT"]:
                sh(c)
        if which("nft"):
            # Rule ditandai comment "pocotui"; dihapus tanpa bergantung pada nama ap.
            for chain in ("input", "forward"):
                _, output = sh(["nft", "-a", "list", "chain", "inet", "filter", chain])
                for line in output.splitlines():
                    if 'comment "pocotui"' not in line:
                        continue
                    handle = re.search(r"# handle (\d+)", line)
                    if handle:
                        sh(["nft", "delete", "rule", "inet", "filter", chain,
                            "handle", handle.group(1)])
            sh("nft delete table ip pocotui")

    # -- start / stop --------------------------------------------------------
    def start(self):
        # Seluruh start memegang lock: stop() (mis. saat keluar TUI) menunggu start selesai
        # alih-alih membersihkan sambil start masih menyalakan hostapd/dnsmasq.
        with self.lock:
            self._start_locked()

    def _start_locked(self):
        app, c = self.app, self.cfg
        self.state, self.error = "starting", ""
        if app.demo:
            time.sleep(1.2)
            self.ap = c["ap_name"] if c["virtual_ap"] else "wlan0"
            self.eff = (c["band"], int(c["channel"]))
            self.state, self.started = "on", time.time()
            app.log("(demo) hotspot aktif")
            return
        try:
            if os.geteuid() != 0:
                raise RuntimeError("butuh root (jalankan dengan sudo/doas)")
            for b in ("hostapd", "dnsmasq", "ip", "iw"):
                if not which(b):
                    raise RuntimeError("%s belum terpasang" % b)
            if which("rfkill"):
                rc, out = sh(["rfkill", "unblock", "wifi"], timeout=3)
                if rc:
                    app.log("PERINGATAN: rfkill unblock gagal: %s" % out[-100:])
            phy = self.wait_for_phy()
            if not phy:
                raise RuntimeError("interface Wi-Fi tidak ditemukan setelah menunggu 10 detik. "
                                   "Periksa driver/firmware, airplane mode, dan rfkill. %s"
                                   % self.wifi_diagnostics())
            virtual = bool(c["virtual_ap"])
            ap = c["ap_name"] if virtual else phy
            self.ap = ap
            self.eff = (c["band"], int(c["channel"]))
            self.load_state()
            self._cleanup(self.ap or ap, quiet=True)
            self.ap = ap
            self.virtual_created = virtual
            os.makedirs(RUN, exist_ok=True)
            up = self.upstream_iface(ap) if c["upstream"] == "auto" else c["upstream"]
            up_rule = None if c["upstream"] == "auto" else c["upstream"]
            self.avoid_upstream_overlap(ap)
            # Setelah avoid_upstream_overlap: subnet bisa dipindah karena bentrok dengan LAN upstream,
            # dan ip rule/route harus memakai subnet yang benar-benar dipakai.
            self.route_subnet = str(self.net())
            app.log("AP=%s upstream=%s" % (ap, up or "(belum ada)"))

            if virtual:
                # wlan0 TIDAK disentuh: AP dibuat di interface virtual terpisah
                rc, out = sh(["iw", "dev", phy, "interface", "add", ap, "type", "__ap"])
                if rc:
                    raise RuntimeError("gagal membuat %s di %s: %s (driver mungkin tak mendukung AP+STA)"
                                       % (ap, phy, out[-70:]))
                try:                          # MAC harus beda dari wlan0
                    o = [int(x, 16) for x in rd("/sys/class/net/%s/address" % phy).split(":")]
                    o[0] |= 0x02
                    o[5] = (o[5] + 1) & 0xFF
                    sh(["ip", "link", "set", ap, "address", ":".join("%02x" % x for x in o)])
                except Exception:
                    pass
                if which("nmcli"):
                    sh(["nmcli", "dev", "set", ap, "managed", "no"])
                f = self.sta_freq(phy)        # radio tunggal: channel AP harus = channel wlan0
                if f:
                    band, ch = self.radio_for_frequency(f)
                    if (band, ch) != self.eff:
                        app.log("channel mengikuti %s: CH %d (%s GHz)" % (phy, ch, band))
                    self.eff = (band, ch)
            else:
                if which("nmcli"):
                    sh(["nmcli", "dev", "set", ap, "managed", "no"])
                if which("wpa_cli"):
                    sh(["wpa_cli", "-i", ap, "terminate"])
            net = self.net()
            sh(["ip", "link", "set", ap, "down"])
            sh(["ip", "addr", "flush", "dev", ap])
            rc, out = sh(["ip", "addr", "add", "%s/%d" % (self.gw(), net.prefixlen), "dev", ap])
            if rc:
                raise RuntimeError("ip addr: %s" % out[-80:])
            rc, out = sh(["ip", "link", "set", ap, "up"])
            if rc:
                raise RuntimeError("gagal mengaktifkan interface %s: %s" % (ap, out[-80:]))

            self.write_hostapd(ap)
            self.write_dnsmasq(ap)
            for f in ("hostapd.log",):
                open("%s/%s" % (RUN, f), "w").close()
            rc, out = sh("hostapd -B -P %s/hostapd.pid -f %s/hostapd.log %s/hostapd.conf"
                         % (RUN, RUN, RUN), timeout=10)
            if rc:
                tail = rd("%s/hostapd.log" % RUN).splitlines()[-1:] or [out[-100:]]
                raise RuntimeError("hostapd gagal: %s" % tail[0][-90:])
            ok = False
            # Channel DFS 5 GHz (52-144): hostapd wajib memantau radar (CAC) minimal 60 detik dulu.
            dfs = self.eff and self.eff[0] == "5" and 52 <= int(self.eff[1]) <= 144
            if dfs:
                app.log("channel %s DFS: menunggu pemeriksaan radar (~60 detik)" % self.eff[1])
            for _ in range(150 if dfs else 10):
                time.sleep(0.5)
                rc, out = self.cli("status")
                if "state=ENABLED" in out:
                    ok = True
                    break
                if not self.pid("hostapd"):
                    break
            if not ok:
                tail = rd("%s/hostapd.log" % RUN).splitlines()[-1:] or ["tidak ENABLED"]
                raise RuntimeError("AP tidak naik: %s" % tail[0][-90:])

            rc, out = sh("dnsmasq -C %s/dnsmasq.conf" % RUN)
            if rc:
                raise RuntimeError("dnsmasq: %s" % out[-100:])

            prev = rd("/proc/sys/net/ipv4/ip_forward")
            if prev != "1":
                wr("/proc/sys/net/ipv4/ip_forward", "1")
                self.fwd_changed = True
            self.save_state()
            ok, route_error = self.set_client_route(up, ap)
            if not ok:
                raise RuntimeError("gagal mengatur jalur upstream klien: %s" % route_error)
            self.fw_apply(ap, up_rule)
            if c["captive_portal"]:
                self.start_captive_portal()
            self.active_upstream = up
            cn = net_counters().get(ap, (0, 0))
            self.base = cn
            self.state, self.started = "on", time.time()
            app.log("hotspot aktif: %s" % c["ssid"])
            if not up:
                app.log("PERINGATAN: belum ada upstream/internet")
        except Exception as e:
            self.state, self.error = "error", str(e)
            app.log("ERROR start: %s" % e)
            try:
                self._cleanup(self.ap, quiet=True)
            except Exception:
                pass
            self.state, self.error = "error", str(e)
            raise

    def start_captive_portal(self):
        script = script_path("captive_portal.py")
        env = os.environ.copy()
        env["POCOTUI_RUN"] = RUN
        env["CAPTIVE_PORT"] = str(captive_port())
        env["CAPTIVE_BIND"] = str(self.gw())
        log = open("%s/captive.log" % RUN, "ab")
        proc = subprocess.Popen([sys.executable, script], env=env, stdout=log, stderr=log,
                                stdin=subprocess.DEVNULL, start_new_session=True)
        log.close()
        wr("%s/captive.pid" % RUN, str(proc.pid))
        time.sleep(0.5)
        if proc.poll() is not None:
            tail = rd("%s/captive.log" % RUN).splitlines()[-1:] or ["keluar"]
            raise RuntimeError("captive portal gagal: %s" % tail[0][-90:])

    def _cleanup(self, ap, quiet=False):
        with self.lock:
            self._cleanup_locked(ap)

    def _cleanup_locked(self, ap):
        for n in ("dnsmasq", "hostapd", "captive"):
            p = self.pid(n)
            if p:
                try:
                    os.kill(p, signal.SIGTERM)
                except OSError:
                    pass
        sh("pkill -f '%s/hostapd.conf'" % RUN)
        time.sleep(0.4)
        try:
            self.app.limiter.clear(ap)          # aturan tc batas kecepatan klien
        except Exception:  # noqa
            pass
        self.fw_clear(ap)
        self.clear_client_route(ap)
        self.active_upstream = None
        if self.fwd_changed:
            wr("/proc/sys/net/ipv4/ip_forward", "0")
            self.fwd_changed = False
        if ap and self.virtual_created:
            sh("ip link set %s down" % ap)          # hanya ap0 yang dihapus; wlan0 aman
            sh("iw dev %s del" % ap)
        elif ap:
            sh("ip addr flush dev %s" % ap)
            if which("nmcli"):
                sh("nmcli dev set %s managed yes" % ap)
        stale = self.stale_virtual
        if stale and stale != ap and os.path.exists("/sys/class/net/%s" % stale):
            sh(["ip", "link", "set", stale, "down"])
            sh(["iw", "dev", stale, "del"])
        self.stale_virtual = None
        self.virtual_created = False
        self.route_subnet = None
        for n in ("dnsmasq", "hostapd", "captive"):
            try:
                os.remove("%s/%s.pid" % (RUN, n))
            except OSError:
                pass
        for name in ("state.json", "captive_allowed.json"):
            try:
                os.remove("%s/%s" % (RUN, name))
            except OSError:
                pass

    def stop(self):
        with self.lock:
            self.state = "stopping"
            if self.app.demo:
                time.sleep(0.8)
                self.state = "off"
                self.app.log("(demo) hotspot dimatikan")
                return
            self._cleanup(self.ap or self.ap_iface())
            self.state, self.error = "off", ""
            self.app.log("hotspot dimatikan")


class UpstreamMonitor(threading.Thread):
    def __init__(self, app):
        super().__init__(daemon=True)
        self.app = app
        self.stop_event = threading.Event()
        self.last_lte_action = 0.0
        self.last_lte_target = None
        self.last_wifi_probe = 0.0
        self.wifi_probe_iface = None
        self.wifi_probe_result = None
        self.last_wifi_state = None
        self.lte_active = None
        self.last_route_error = None
        self.last_radio_warning = None
        self.last_lte_error = None

    def run(self):
        while not self.stop_event.wait(5):
            hs = self.app.hs
            if self.app.demo or hs.state != "on":
                continue
            try:
                wifi = self.usable_wifi(hs)
                self.sync_lte(hs, wifi)
                self.sync_upstream(hs, wifi)
                self.sync_radio(hs)
                if hs.cfg["captive_portal"]:
                    captive_expire()   # tetap jalan walau proses portal mati
            except Exception as e:
                self.app.log("ERR monitor upstream: %s" % e)

    def sync_lte(self, hs, wifi):
        profile = hs.cfg["lte_profile"]
        if hs.cfg["upstream"] != "auto" or not profile or not which("nmcli"):
            self.lte_active = None
            return
        desired_active = not bool(wifi)
        rc, output = sh(["nmcli", "-t", "--escape", "yes", "-f", "UUID",
                         "connection", "show", "--active"], timeout=5)
        if rc:
            self.lte_active = None
            message = "PERINGATAN: gagal memeriksa profil LTE: %s" % output[-100:]
            if message != self.last_lte_error:
                self.app.log(message)
                self.last_lte_error = message
            return
        self.last_lte_error = None
        active = profile in {line.strip() for line in output.splitlines()}
        self.lte_active = active
        if active == desired_active:
            self.last_lte_target = desired_active
            return
        if (self.last_lte_target == desired_active
                and time.monotonic() - self.last_lte_action < 30):
            return
        command = ["nmcli", "connection", "down" if wifi else "up", "uuid", profile]
        self.last_lte_target = desired_active
        rc, output = sh(command, timeout=25)
        self.last_lte_action = time.monotonic()
        if rc:
            self.app.log("PERINGATAN: LTE %s gagal: %s" % ("standby" if wifi else "backup", output[-100:]))
        else:
            self.last_lte_target = desired_active
            self.app.log("LTE %s" % ("standby (Wi-Fi upstream aktif)" if wifi else "backup diaktifkan"))

    def usable_wifi(self, hs):
        iface = hs.select_wifi_upstream(hs.ap)
        if not iface:
            if self.last_wifi_state is not None:
                self.app.log("Wi-Fi upstream terputus")
            self.last_wifi_state = None
            self.wifi_probe_iface = None
            self.wifi_probe_result = None
            return None
        if not which("ping"):
            return iface
        now = time.monotonic()
        if iface != self.wifi_probe_iface or now - self.last_wifi_probe >= 20:
            rc, _ = sh(["ping", "-I", iface, "-c", "1", "-W", "2", "1.1.1.1"], timeout=4)
            self.wifi_probe_iface = iface
            self.wifi_probe_result = rc == 0
            self.last_wifi_probe = now
        online = bool(self.wifi_probe_result)
        if online != self.last_wifi_state:
            self.app.log("Wi-Fi upstream %s: %s" % ("online" if online else "tanpa internet", iface))
            self.last_wifi_state = online
        return iface if online else None

    def sync_upstream(self, hs, wifi):
        if hs.cfg["upstream"] != "auto":
            return
        excluded = set() if wifi else set(wifi_ifaces())
        if not wifi and self.wifi_probe_iface:
            excluded.add(self.wifi_probe_iface)
        upstream = hs.select_auto_upstream(hs.ap, prefer_wifi=bool(wifi), exclude_ifaces=excluded)
        if upstream == hs.active_upstream:
            return
        with hs.lock:
            # Hotspot bisa saja dimatikan/di-restart selama langkah lambat di atas
            # (LTE, ping); jangan pasang ulang route ke hotspot yang sudah berhenti.
            if hs.state != "on":
                return
            ok, error = hs.set_client_route(upstream, hs.ap)
            if ok:
                old = hs.active_upstream
                hs.active_upstream = upstream
        if not ok:
            if error != self.last_route_error:
                self.app.log("ERR pindah upstream %s: %s" % (upstream or "(none)", error))
                self.last_route_error = error
            return
        self.last_route_error = None
        self.app.log("upstream otomatis: %s -> %s" % (old or "(none)", upstream or "(none)"))

    def sync_radio(self, hs):
        phy = hs.phy_iface()
        if not phy:
            return
        freq = hs.sta_freq(phy)
        if not freq:
            return
        try:
            radio = hs.radio_for_frequency(freq)
        except RuntimeError as error:
            if self.last_radio_warning != "6ghz":
                self.last_radio_warning = "6ghz"
                self.app.log("PERINGATAN: %s" % error)
            return
        if radio == hs.eff:
            self.last_radio_warning = None
            return
        if radio != self.last_radio_warning:
            self.last_radio_warning = radio
            self.app.log("PERINGATAN: channel upstream berubah ke CH %d (%s GHz); AP tidak di-restart otomatis"
                         % (radio[1], radio[0]))


# ----------------------------------------------------------------------------
# Statistik sistem (thread terpisah)
# ----------------------------------------------------------------------------
class Stats(threading.Thread):
    def __init__(self, app):
        super().__init__(daemon=True)
        self.app = app
        self.d = {}
        self.clients_sample_valid = False
        self._cpu, self._net = {}, {}
        self.hd = collections.deque(maxlen=240)     # histori down ke klien
        self.hu = collections.deque(maxlen=240)     # histori up dari klien
        self.ping = (None, 0.0)
        self._t0 = time.time()

    def run(self):
        threading.Thread(target=self._pinger, daemon=True).start()
        while True:
            try:
                self.d = self.sample_demo() if self.app.demo else self.sample()
            except Exception as e:  # noqa
                self.app.log("stats err: %s" % e)
            time.sleep(max(1, self.app.cfg["refresh"]))

    def _pinger(self):
        while True:
            if self.app.demo:
                self.ping = (round(random.uniform(18, 42), 1), time.time())
            elif not self.app.display.blanked:
                rc, out = sh("ping -c 1 -W 2 1.1.1.1", timeout=4)
                m = re.search(r"time[=<]([\d.]+)", out)
                self.ping = (float(m.group(1)) if rc == 0 and m else None, time.time())
            time.sleep(10)

    # -- sampel nyata --------------------------------------------------------
    def sample(self):
        hs = self.app.hs
        now = time.time()
        d = {"ts": now}
        cores = []
        try:
            for line in open("/proc/stat"):
                if not line.startswith("cpu"):
                    break
                p = line.split()
                v = [int(x) for x in p[1:9]]
                idle, tot = v[3] + v[4], sum(v)
                pi, pt = self._cpu.get(p[0], (idle, tot))
                self._cpu[p[0]] = (idle, tot)
                pct = 100.0 * (1 - (idle - pi) / float(tot - pt)) if tot > pt else 0.0
                if p[0] == "cpu":
                    d["cpu"] = pct
                else:
                    cores.append(pct)
        except OSError:
            pass
        d["cores"] = cores
        fr = [rdi(p) for p in sorted(glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"))]
        fr = [x / 1000.0 for x in fr if x]
        d["freq"] = max(fr) if fr else None
        try:
            mi = {}
            for line in open("/proc/meminfo"):
                k, v = line.split(":", 1)
                mi[k] = int(v.split()[0]) * 1024
            d["mem"] = (mi.get("MemTotal", 0), mi.get("MemAvailable", mi.get("MemFree", 0)))
            d["swap"] = (mi.get("SwapTotal", 0), mi.get("SwapFree", 0))
        except Exception:
            pass
        temps = []
        for z in glob.glob("/sys/class/thermal/thermal_zone*"):
            t = rdi(z + "/temp")
            if t is None:
                continue
            t = t / 1000.0 if abs(t) > 1000 else float(t)
            if -20 < t < 150:
                temps.append((rd(z + "/type"), t))
        cpu_t = [t for n, t in temps if re.search("cpu|tsens|soc|gpu", n)]
        d["temp"] = max(cpu_t) if cpu_t else (max(t for _, t in temps) if temps else None)
        bat, charger = {}, False
        # Urutan sama dengan dashboard web: baterai pertama (urut nama) yang punya capacity.
        for ps in sorted(glob.glob("/sys/class/power_supply/*")):
            typ = rd(ps + "/type")
            if typ == "Battery" and not bat and rdi(ps + "/capacity") is not None:
                i, v = rdi(ps + "/current_now"), rdi(ps + "/voltage_now")
                bat = {"pct": rdi(ps + "/capacity"), "status": rd(ps + "/status"),
                       "w": (abs(i) * abs(v) / 1e12) if i and v else None}
            elif typ != "Battery" and rdi(ps + "/online"):
                charger = True
        d["bat"], d["charger"] = bat, charger
        try:
            d["load"] = os.getloadavg()
            d["uptime"] = float(rd("/proc/uptime").split()[0])
            du = shutil.disk_usage("/")
            d["disk"] = (du.total, du.used)
        except Exception:
            pass

        # jaringan
        cn = net_counters()
        ap = hs.ap or hs.ap_iface()
        # Saat hotspot hidup, upstream sebenarnya dipilih UpstreamMonitor (termasuk failover saat WiFi
        # tersambung tapi gagal probe internet); jangan pilih ulang di sini.
        if hs.state == "on" and hs.active_upstream:
            up = hs.active_upstream
        else:
            up = hs.upstream_iface(ap) if ap else None

        def rate(iface):
            if not iface or iface not in cn:
                return (0.0, 0.0)
            rx, tx = cn[iface]
            pt, prx, ptx = self._net.get(iface, (now, rx, tx))
            self._net[iface] = (now, rx, tx)
            dt = max(0.2, now - pt)
            return (max(0.0, (rx - prx) / dt), max(0.0, (tx - ptx) / dt))

        a_rx, a_tx = rate(ap)
        u_rx, u_tx = rate(up)
        self.hd.append(a_tx)
        self.hu.append(a_rx)
        d["down"], d["up"] = a_tx, a_rx
        d["u_down"], d["u_up"] = u_rx, u_tx
        d["hd"], d["hu"] = list(self.hd), list(self.hu)
        if ap in cn:
            d["tot_down"] = max(0, cn[ap][1] - hs.base[1])
            d["tot_up"] = max(0, cn[ap][0] - hs.base[0])
        d["ap"], d["upif"] = ap, up
        ips = {}
        rc, out = sh("ip -4 -o addr show", timeout=2)
        for m in re.finditer(r"^\d+:\s+(\S+)\s+inet\s+([\d.]+)/(\d+)", out, re.M):
            ips[m.group(1)] = "%s/%s" % (m.group(2), m.group(3))
        d["ips"] = ips
        d["clients"] = self.get_clients() if hs.state == "on" else []
        d["clients_valid"] = bool(hs.state == "on" and self.clients_sample_valid)
        d["ping"] = self.ping
        return d

    def get_clients(self):
        hs = self.app.hs
        stas = {}
        rc, out = hs.cli("all_sta", timeout=2)
        self.clients_sample_valid = rc == 0
        if rc == 0:
            cur = None
            for line in out.splitlines():
                line = line.strip()
                if MAC_RE.match(line):
                    cur = line.lower()
                    stas[cur] = {}
                elif cur and "=" in line:
                    k, v = line.split("=", 1)
                    stas[cur][k] = v
        leases = {}
        for line in rd("%s/dnsmasq.leases" % RUN).splitlines():
            p = line.split()
            if len(p) >= 4:
                leases[p[1].lower()] = (p[2], "" if p[3] == "*" else p[3])
        macs = list(stas) if rc == 0 else list(leases)
        res = []
        for m in macs:
            s = stas.get(m, {})
            ip, name = leases.get(m, ("-", ""))
            sig = s.get("signal")
            res.append({
                "mac": m, "ip": ip, "name": name,
                "sig": int(sig) if sig and re.match(r"-?\d+$", sig) else None,
                "rx": int(s.get("rx_bytes", 0) or 0), "tx": int(s.get("tx_bytes", 0) or 0),
                "t": int(s.get("connected_time", 0) or 0),
            })
        return res

    # -- sampel demo ---------------------------------------------------------
    def sample_demo(self):
        t = time.time() - self._t0
        on = self.app.hs.state == "on"
        d = {"ts": time.time()}
        d["cores"] = [max(2, min(98, 30 + 25 * math.sin(t / 3 + i) + random.uniform(-8, 8))) for i in range(8)]
        d["cpu"] = sum(d["cores"]) / 8
        d["freq"] = 1400 + 900 * (d["cpu"] / 100)
        d["temp"] = 41 + 8 * math.sin(t / 20) + (4 if on else 0)
        d["mem"] = (5.7 * 2 ** 30, (2.9 + 0.4 * math.sin(t / 15)) * 2 ** 30)
        d["swap"] = (2 * 2 ** 30, 1.8 * 2 ** 30)
        d["bat"] = {"pct": max(5, 83 - int(t / 40) % 60), "status": "Charging" if int(t / 30) % 2 else "Discharging", "w": 2.6 + random.random()}
        d["charger"] = True
        d["load"] = (0.4 + 0.3 * random.random(), 0.5, 0.45)
        d["uptime"] = 7300 + t
        d["disk"] = (56 * 2 ** 30, 21 * 2 ** 30)
        down = (1.4e6 * (1 + math.sin(t / 4)) + random.uniform(0, 3e5)) if on else 0
        up = (2.2e5 * (1 + math.sin(t / 5 + 1)) + random.uniform(0, 5e4)) if on else 0
        self.hd.append(down)
        self.hu.append(up)
        d.update(down=down, up=up, u_down=up, u_up=down, hd=list(self.hd), hu=list(self.hu),
                 tot_down=int(t * 4e5) if on else 0, tot_up=int(t * 6e4) if on else 0,
                 ap="ap0", upif="wlan0", ips={"ap0": "192.168.50.1/24", "wlan0": "10.42.0.14/24"})
        d["clients"] = [
            {"mac": "a4:5e:60:12:34:56", "ip": "192.168.50.23", "name": "iPhone-Rina", "sig": -48, "rx": 3_200_000, "tx": 41_000_000, "t": int(t) + 600},
            {"mac": "3c:22:fb:aa:bb:cc", "ip": "192.168.50.31", "name": "laptop-dimas", "sig": -61, "rx": 9_000_000, "tx": 120_000_000, "t": int(t) + 120},
            {"mac": "f0:9f:c2:77:88:99", "ip": "192.168.50.44", "name": "", "sig": -72, "rx": 400_000, "tx": 2_000_000, "t": int(t)},
        ] if on else []
        d["clients_valid"] = True
        d["ping"] = self.ping
        return d


# ----------------------------------------------------------------------------
# Layar-layar UI
# ----------------------------------------------------------------------------
class Item:
    def __init__(self, label, action=None, value=None, danger=False, enabled=True, desc="", section=False):
        self.label, self.action, self.value = label, action, value
        self.danger, self.enabled = danger, enabled
        self.desc = desc            # satu baris penjelasan, tampil di bawah saat item dipilih
        self.section = section      # judul kelompok: tidak bisa dipilih


def Section(title):
    return Item(title, section=True)


class MenuScreen:
    hints = [("VOL+", "Naik"), ("VOL-", "Turun"), ("PWR", "Pilih"), ("PWR tahan", "Kembali")]

    def __init__(self, title, build, on_back=None):
        self.title, self.build, self.sel = title, build, 0
        self.on_back = on_back

    def key(self, app, ev):
        items = self.build(app)
        n = len(items)
        if not n:
            if ev in ("ok", "back"):
                app.pop()
            return
        self.sel = min(self.sel, n - 1)
        if ev in ("up", "down"):
            step = -1 if ev == "up" else 1
            for _ in range(n):                       # lompati judul kelompok
                self.sel = (self.sel + step) % n
                if not items[self.sel].section:
                    break
        elif ev == "ok":
            it = items[self.sel]
            if it.enabled and it.action:
                it.action(app)
            elif not it.enabled:
                app.toast("Tidak tersedia saat ini", "warn")
        elif ev == "back":
            app.pop()
            if self.on_back:
                self.on_back()

    def draw(self, app):
        h, w = app.size()
        items = self.build(app)
        app.header(" %s " % self.title)
        n = len(items)
        self.sel = min(self.sel, max(0, n - 1))
        while n and items[self.sel].section and self.sel < n - 1:
            self.sel += 1                            # jangan berhenti di judul kelompok
        desc = items[self.sel].desc if n else ""
        rows = h - (5 if desc else 4)               # sisakan satu baris untuk deskripsi
        top = max(0, min(self.sel - rows // 2, n - rows))
        S, c = app.sym, app.c
        for r in range(rows):
            idx = top + r
            if idx >= n:
                break
            it = items[idx]
            y = 1 + r
            if it.section:
                title = " %s " % it.label.upper()
                app.put(y, 0, " " * w, c["dim"])
                app.put(y, 1, S["h"] * 2 + title + S["h"] * max(0, w - len(title) - 4), c["dim"])
                continue
            sel = idx == self.sel
            label = it.label
            val = it.value(app) if callable(it.value) else (it.value or "")
            base = c["hl"] if sel else (c["bad"] if it.danger else (c["wh"] if it.enabled else c["dim"]))
            app.put(y, 0, " " * w, base)
            app.put(y, 1, (S["sel"] + " " if sel else "  ") + label, base)
            if val:
                vx = max(len(label) + 6, w - len(val) - 2)
                app.put(y, vx, val[:max(0, w - vx - 1)], base if sel else c["acc"])
        if top > 0:
            app.put(1, w - 2, S["up"], c["acc_b"])
        if top + rows < n:
            app.put(rows, w - 2, S["dn"], c["acc_b"])
        if desc:
            app.put(h - 3, 0, " " * w, c["dim"])
            app.put(h - 3, 1, ("i " + desc)[:w - 2], c["dim"])
        app.footer(self.hints)


class EditScreen:
    CHARS = (string.ascii_lowercase + string.digits + string.ascii_uppercase
             + "-_.@#!$%&*+=?/:, ")
    ACTIONS = ["[SIMPAN]", "[HAPUS]", "[KOSONGKAN]", "[BATAL]"]
    hints = [("VOL+/-", "Pilih karakter"), ("PWR", "Ketik"), ("PWR tahan", "Hapus 1")]

    def __init__(self, title, text, on_done, validate=None, maxlen=63, note="", on_cancel=None):
        self.title, self.text, self.on_done = title, text, on_done
        self.validate, self.maxlen, self.note = validate, maxlen, note
        self.on_cancel = on_cancel
        self.ring = list(self.CHARS) + self.ACTIONS
        self.i = 0

    def label(self, t):
        return "SPASI" if t == " " else t

    def key(self, app, ev):
        n = len(self.ring)
        if ev == "up":
            self.i = (self.i - 1) % n
        elif ev == "down":
            self.i = (self.i + 1) % n
        elif ev == "back":
            self.text = self.text[:-1]
        elif ev == "ok":
            t = self.ring[self.i]
            if t == "[SIMPAN]":
                err = self.validate(self.text) if self.validate else None
                if err:
                    app.toast(err, "bad", 4)
                else:
                    app.pop()
                    self.on_done(self.text)
            elif t == "[HAPUS]":
                self.text = self.text[:-1]
            elif t == "[KOSONGKAN]":
                self.text = ""
            elif t == "[BATAL]":
                app.pop()
                if self.on_cancel:
                    self.on_cancel()
            elif len(self.text) < self.maxlen:
                self.text += t

    def draw(self, app):
        h, w = app.size()
        c = app.c
        app.header(" %s " % self.title)
        y = 2
        if self.note:
            app.put(y, 2, self.note[:w - 4], c["dim"])
        y += 2
        app.box(y, 1, 5, w - 2, "Teks  %d/%d" % (len(self.text), self.maxlen))
        shown = self.text[-(w - 8):]
        app.put(y + 2, 3, shown, c["wh_b"])
        if int(time.time() * 2) % 2 == 0:
            app.put(y + 2, 3 + len(shown), "_", c["acc_b"])
        y += 7
        app.put(y, 2, "Pilih karakter / aksi (putar dengan VOL+ / VOL-):", c["dim"])
        y += 2
        n = len(self.ring)
        cur = " " + self.label(self.ring[self.i]) + " "

        def pad(t):
            return "%-3s" % t if len(t) < 3 else t
        for span in range(5, 0, -1):          # pakai tetangga sebanyak yang muat
            left = [pad(self.label(self.ring[(self.i - k) % n])) for k in range(span, 0, -1)]
            right = [pad(self.label(self.ring[(self.i + k) % n])) for k in range(1, span + 1)]
            total = sum(len(p) + 1 for p in left) + len(cur) + 2 + sum(len(p) + 1 for p in right)
            if total <= w - 2:
                break
        x = max(1, (w - total) // 2)
        for t in left:
            app.put(y, x, t, c["dim"])
            x += len(t) + 1
        app.put(y, x, "[", c["acc_b"])
        app.put(y, x + 1, cur, c["hl"])
        app.put(y, x + 1 + len(cur), "]", c["acc_b"])
        cx = x + 1 + len(cur) // 2
        x += len(cur) + 3
        for t in right:
            app.put(y, x, t, c["dim"])
            x += len(t) + 1
        app.put(y + 1, cx, app.sym["up"], c["acc_b"])
        app.footer(self.hints)


class TextView:
    def __init__(self, title, lines, follow=False, ok_label="Tutup", on_ok=None):
        self.title, self.lines, self.follow = title, lines, follow
        self.stick, self.pos = follow, 0
        self.ok_label, self.on_ok = ok_label, on_ok

    @property
    def hints(self):
        return [("VOL+", "Atas"), ("VOL-", "Bawah"), ("PWR", self.ok_label), ("PWR tahan", "Kembali")]

    def get(self, app):
        return self.lines(app) if callable(self.lines) else self.lines

    def key(self, app, ev):
        h, _ = app.size()
        rows = h - 3
        maxpos = max(0, len(self.get(app)) - rows)
        if ev == "up":
            self.pos = max(0, (maxpos if self.stick else self.pos) - 1)
            self.stick = False
        elif ev == "down":
            self.pos = min(maxpos, self.pos + 1)
            self.stick = self.follow and self.pos >= maxpos
        elif ev == "ok":
            (self.on_ok or (lambda a: a.pop()))(app)
        elif ev == "back":
            app.pop()

    def draw(self, app):
        h, w = app.size()
        lines = self.get(app)
        rows = h - 3
        maxpos = max(0, len(lines) - rows)
        if self.stick:
            self.pos = maxpos
        self.pos = min(self.pos, maxpos)
        app.header(" %s " % self.title, "%d/%d " % (min(len(lines), self.pos + rows), len(lines)))
        for r in range(rows):
            i = self.pos + r
            if i >= len(lines):
                break
            app.put(1 + r, 1, lines[i][:w - 2], app.c["wh"])
        app.footer(self.hints)


class TerminalMapScreen:
    hints = [("VOL+", "Zoom +"), ("VOL-", "Zoom -"), ("PWR tahan", "Kembali")]

    def __init__(self):
        self.zoom = 1.0

    def key(self, app, ev):
        if ev == "up":
            self.zoom = min(8.0, self.zoom * 1.5)
        elif ev == "down":
            self.zoom = max(0.25, self.zoom / 1.5)
        elif ev in ("ok", "back"):
            app.pop()

    def draw(self, app, dashboard=False):
        h, w = app.size()
        if not dashboard:
            app.header(" Peta GPS Lokal ", "VOL+/-: zoom ")
        if not GPS_ENABLED:
            app.put(2, 2, "GPS dinonaktifkan oleh GPS_ENABLED di .env", app.c["warn"])
            if not dashboard:
                app.footer(self.hints)
            return

        points, current, recorder = self.get_points(app)
        if not points:
            status = recorder.state if recorder else "GPS tidak tersedia"
            h, w = app.size()
            lines = [("Menunggu posisi GPS", app.c["warn_b"]), ("", 0)]
            lines += [(line, app.c["dim"]) for line in textwrap.wrap(status, max(10, w - 6))]
            lines += [("", 0)] + [(line, app.c["dim"]) for line in textwrap.wrap(
                "Peta menggambar jejak lokal tanpa internet. Bawa HP ke luar ruangan agar GPS "
                "mendapat sinyal satelit.", max(10, w - 6))]
            top = max(2, (h - len(lines)) // 2)
            for i, (line, attr) in enumerate(lines):
                app.put(top + i, max(1, (w - len(line)) // 2), line, attr)
            if not dashboard:
                app.footer(self.hints)
            return

        map_y, map_x = 2, 1
        map_h = max(3, h - 6)
        map_w = max(1, w - 2)
        self.draw_map(app, points, current, recorder, map_x, map_y, map_w, map_h)
        if not dashboard:
            app.footer(self.hints)

    def get_points(self, app):
        cache = request_cached_data(app, "_gps_cache", lambda: fetch_modem_gps(app))
        current = None
        if cache and cache[1] == 0:
            current = parse_gps_nmea(cache[2])
        recorder = getattr(app, "gps_recorder", None)
        points = []
        if recorder:
            with recorder.track_lock:
                points = list(recorder.track)
        if current:
            if not points or (points[-1]["latitude"], points[-1]["longitude"]) != (
                    current["latitude"], current["longitude"]):
                points.append(current)
        return points, current, recorder

    def draw_map(self, app, points, current, recorder, x, y, width, height, preview=False):
        lines = terminal_track_map(points, width, height, self.zoom)
        for row, text in enumerate(lines):
            app.put(y + row, x, text, app.c["dim"])
        if preview:
            latest = points[-1]
            location = "%0.4f,%0.4f" % (latest["latitude"], latest["longitude"])
            app.put(y + height, x, "%d titik  @ %s" % (len(points), location), app.c["acc"])
            return

        latest = points[-1]
        app.put(y + height, x,
                "@ posisi terkini  . lintasan  N ^  |  %.6f, %.6f"
                % (latest["latitude"], latest["longitude"]), app.c["acc_b"])
        fix_details = []
        if current:
            fix_details.append("%d sat" % (current.get("satellites") or 0))
            if current.get("altitude_m") is not None:
                fix_details.append("%.0f m" % current["altitude_m"])
            if current.get("speed_kmh") is not None:
                fix_details.append("%.1f km/j" % current["speed_kmh"])
        else:
            fix_details.append("GPS menunggu fix")
        app.put(y + height + 1, x,
                "%d titik sesi  |  zoom %.1fx  |  %s  |  %s"
                % (len(points), self.zoom, ", ".join(fix_details),
                   recorder.state if recorder else "GPS aktif"),
                app.c["dim"])


class DashScreen:
    TABS = ["Ringkasan", "Jaringan", "Klien", "Trafik", "Peta", "Log"]
    hints = [("VOL+", "Tab kiri"), ("VOL-", "Tab kanan"), ("PWR", "Menu"), ("PWR tahan", "Hotspot")]

    def __init__(self):
        self.tab = 0
        self.map_screen = TerminalMapScreen()

    def key(self, app, ev):
        if ev == "up":
            self.tab = (self.tab - 1) % len(self.TABS)
        elif ev == "down":
            self.tab = (self.tab + 1) % len(self.TABS)
        elif ev == "ok":
            app.push(main_menu(app))
        elif ev == "back":
            toggle_hotspot(app)

    def draw(self, app):
        h, w = app.size()
        hs, S = app.hs, app.sym
        d = app.stats.d or {}
        state = {"on": "AKTIF", "off": "MATI", "starting": "MEMULAI", "stopping": "MENGHENTIKAN",
                 "error": "ERROR"}[hs.state]
        bat = d.get("bat") or {}
        btxt = ""
        if bat.get("pct") is not None:
            chg = "+" if (bat.get("status") or "").lower().startswith("charg") else ""
            btxt = "%d%%%s  " % (bat["pct"], chg)
        clients = len(d.get("clients") or [])
        chips = [
            "%s %s" % (S["on"] if hs.state == "on" else S["off"], state),
            time.strftime("%H:%M"),
            btxt.strip(),
            ("%d klien" % clients) if hs.state == "on" else "",
            ("%s %s" % (S["upl"], hs.active_upstream)) if hs.state == "on" and hs.active_upstream else "",
        ]
        app.header(" %s POCO-TUI " % S["logo"], app.status_chips(chips))
        app.tabbar(1, self.TABS, self.tab)
        y0, y1 = 2, h - 2
        if self.tab == 4:
            self.map_screen.draw(app, dashboard=True)
            app.footer(self.hints)
            return
        screen_index = self.tab if self.tab < 4 else self.tab - 1
        [self.ov, self.nw, self.cl, self.tr, self.lg][screen_index](app, d, y0, y1, w)
        app.footer(self.hints)

    # -- tab: ringkasan ------------------------------------------------------------
    def ov(self, app, d, y0, y1, w):
        two = w >= 100
        cw = w // 2 if two else w
        lw = cw - 1 if two else w            # sisakan 1 kolom celah antar panel
        inner = lw - 4
        panels = [("HOTSPOT", self.rows_hotspot(app, d, inner)),
                  ("JARINGAN", self.rows_net(app, d, inner)),
                  ("SISTEM", self.rows_sys(app, d, (w - cw) - 4 if two else inner)),
                  None,  # LTE ada di tab Jaringan
                  ("GPS", self.rows_gps(app, d, (w - cw) - 4 if two else inner))]
        if two:
            y = y0
            for t, r in panels[:2]:
                y += app.panel(y, 0, lw, t, r, (y1 - y0) // 2)
            # Right column keeps the home view compact and includes a map preview.
            half = (y1 - y0) // 2
            y2 = y0
            y2 += app.panel(y2, cw, w - cw, panels[2][0], panels[2][1], half)
            if y1 - y2 >= 9:                 # cukup ruang: panel GPS + peta
                y2 += app.panel(y2, cw, w - cw, panels[4][0], panels[4][1], (y1 - y2) // 2)
            self.map_preview(app, y2, cw, w - cw, y1 - y2)
        else:
            y = y0
            for t, r in panels[:2]:
                if y1 - y < 3:
                    return
                y += app.panel(y, 0, w, t, r, max(3, (y1 - y0) // 4))
            remaining = y1 - y
            if remaining >= 5:
                self.map_preview(app, y, 0, w, min(6, remaining))
                y += min(6, remaining)
            if y1 - y >= 3:
                y += app.panel(y, 0, w, panels[2][0], panels[2][1], y1 - y)
            if y1 - y >= 3:
                app.panel(y, 0, w, panels[4][0], panels[4][1], y1 - y)

    def map_preview(self, app, y, x, width, height):
        if height < 4 or width < 12:
            return
        screen = self.map_screen
        points, current, recorder = screen.get_points(app)
        app.box(y, x, height, width, "PETA GPS")
        if not points:
            app.put(y + 1, x + 2, "Menunggu fix GPS", app.c["dim"])
            return
        map_width = width - 4
        map_height = min(3, height - 2)
        screen.draw_map(app, points, current, recorder, x + 2, y + 1,
                        map_width, map_height, preview=True)

    def rows_hotspot(self, app, d, inner):
        c, S, hs, cfg = app.c, app.sym, app.hs, app.cfg
        dim, wh = c["dim"], c["wh_b"]
        st = hs.state
        if st == "on":
            badge = [(S["on"] + " AKTIF", c["good_b"]), ("  " + fmt_dur(time.time() - hs.started), dim)]
        elif st in ("starting", "stopping"):
            badge = [(S["wait"] + " " + ("MEMULAI..." if st == "starting" else "MENGHENTIKAN..."), c["warn_b"])]
        elif st == "error":
            badge = [(S["bad"] + " ERROR", c["bad_b"])]
        else:
            badge = [(S["off"] + " MATI", dim)]
        rows = [[("Status   ", dim)] + badge]
        if st == "error":
            rows.append([("Sebab    ", dim), (hs.error[:inner - 9], c["bad"])])
        psk = cfg["psk"]
        rows.append([("SSID     ", dim), (cfg["ssid"], wh), ("  (tersembunyi)" if cfg["hidden"] else "", dim)])
        rows.append([("Sandi    ", dim), (S["mask"] * len(psk) if psk else "(terbuka)", c["acc"]),
                     ("  lihat: Menu > Hotspot" if psk else "", dim)])
        band, chan = (hs.eff if hs.state == "on" and hs.eff else (cfg["band"], cfg["channel"]))
        rows.append([("Radio    ", dim), ("%s  %s GHz  CH %s  %s" % (hs.ap if hs.state == "on" and hs.ap else hs.ap_iface(), band, chan, "WPA2" if psk else "OPEN"), c["wh"]),
                     ("  (ikut wlan0)" if hs.state == "on" and hs.eff and hs.eff != (cfg["band"], int(cfg["channel"])) else "", dim)])
        try:
            gw = "%s/%d" % (hs.gw(), hs.net().prefixlen)
        except Exception:
            gw = "?"
        rows.append([("Gateway  ", dim), (gw, c["wh"]), ("   DNS " + ",".join(cfg["dns"][:1]), dim)])
        up = hs.active_upstream if st == "on" else d.get("upif")
        uip = (d.get("ips") or {}).get(up, "") if up else ""
        mode = "AUTO" if cfg["upstream"] == "auto" else "MANUAL"
        rows.append([("Upstream ", dim),
                     (mode + "  " + (up or "(belum ada)") + ("  " + uip if uip else ""),
                      c["wh"] if up else c["warn"]),
                     ("   NAT " + ("ON" if cfg["nat"] else "OFF"), dim)])
        ms, ts = d.get("ping", (None, 0))
        if not ts:
            inet = [("memeriksa...", dim)]
        elif ms is None:
            inet = [(S["off"] + " tidak ada", c["bad"])]
        else:
            inet = [(S["on"] + " online  %.0f ms" % ms, c["good"])]
        rows.append([("Internet ", dim)] + inet)
        n = len(d.get("clients") or [])
        rows.append([("Klien    ", dim), ("%d / %d" % (n, cfg["max_clients"]), c["acc_b"])])
        # checklist komponen
        hp = bool(hs.pid("hostapd"))
        dn = bool(hs.pid("dnsmasq"))
        fwd = rd("/proc/sys/net/ipv4/ip_forward") == "1"
        rows.append([("hostapd ", dim), ((S["on"] if hp else S["off"]) + (" aktif" if hp else " mati"), c["good"] if hp else c["bad"])])
        rows.append([("dnsmasq ", dim), ((S["on"] if dn else S["off"]) + (" aktif" if dn else " mati"), c["good"] if dn else c["bad"])])
        rows.append([("ip_fwd   ", dim), ((S["on"] if fwd else S["off"]) + (" 1" if fwd else " 0"), c["good"] if fwd else c["bad"])])
        rows.append([("NAT      ", dim), (("aktif" if hs.state == "on" and cfg["nat"] else "mati"), c["good"] if (hs.state == "on" and cfg["nat"]) else dim)])
        return rows

    def nw(self, app, d, y0, y1, w):
        c, hs = app.c, app.hs
        monitor = app.upstream_monitor
        dim = c["dim"]
        up = hs.active_upstream if hs.state == "on" else d.get("upif")
        uip = (d.get("ips") or {}).get(up, "") if up else ""
        wifi_iface = monitor.wifi_probe_iface
        if wifi_iface and monitor.wifi_probe_result is not None:
            wifi_status = "online" if monitor.wifi_probe_result else "tersambung, internet gagal"
            wifi_color = c["good"] if monitor.wifi_probe_result else c["bad"]
        else:
            wifi_status, wifi_color = "tidak terhubung / belum diuji", dim
        profile = app.cfg["lte_profile"]
        if app.cfg["upstream"] != "auto":
            lte_status, lte_color = "nonaktif (mode manual)", dim
        elif not profile:
            lte_status, lte_color = "profil backup belum dipilih", dim
        elif monitor.lte_active is True:
            lte_status, lte_color = "aktif", c["good"]
        elif monitor.lte_active is False:
            lte_status, lte_color = "standby", c["warn"]
        else:
            lte_status, lte_color = "status belum diketahui", dim
        route_kind = "Wi-Fi" if up and (
            up == wifi_iface or re.match(r"^(wlan|wlp|wlx|wifi)", up, re.I)) else (
                "LTE" if up and re.match(r"^(rmnet|wwan|ppp|ccmni|pdp|cell|lte)", up, re.I) else "lainnya")
        rows = [
            [("Mode       ", dim), ("otomatis" if app.cfg["upstream"] == "auto" else "manual", c["acc"])],
            [("Jalur aktif", dim), ((route_kind + " / " + up) if up else "belum ada upstream",
                                    c["good"] if up else c["bad"])],
            [("Alamat IPv4", dim), (uip or "-", c["wh"])],
            [("Wi-Fi      ", dim), ((wifi_iface + ": " if wifi_iface else "") + wifi_status, wifi_color)],
            [("LTE backup ", dim), (lte_status, lte_color)],
            [("Ping sistem", dim), ("online %.0f ms" % d["ping"][0] if d.get("ping", (None, 0))[0] is not None
                                    else "tidak terjangkau", c["good"] if d.get("ping", (None, 0))[0] is not None else c["warn"])],
        ]
        y = y0
        if w >= 100:
            left_w = w // 2
            app.panel(y, 0, left_w - 1, "UPSTREAM", rows, y1 - y)
            app.panel(y, left_w, w - left_w, "MODEM LTE", self.rows_lte(app, d, w - left_w - 4),
                      y1 - y)
            return
        used = app.panel(y, 0, w, "UPSTREAM", rows, max(3, (y1 - y0) // 2))
        y += used
        if y < y1:
            app.panel(y, 0, w, "MODEM LTE", self.rows_lte(app, d, w - 4), y1 - y)

    def rows_net(self, app, d, inner):
        c, S = app.c, app.sym
        dim = c["dim"]
        hd, hu = d.get("hd") or [], d.get("hu") or []
        sw = max(6, inner - 9 - 12)
        vmax_d = max([10240] + hd[-sw:])
        vmax_u = max([10240] + hu[-sw:])
        rows = [
            [(S["dnl"] + " klien  ", dim), ("@spark", hd, sw, vmax_d, c["acc"]),
             (" " + fmt_rate(d.get("down", 0)).rjust(11), c["wh_b"])],
            [(S["upl"] + " klien  ", dim), ("@spark", hu, sw, vmax_u, c["good"]),
             (" " + fmt_rate(d.get("up", 0)).rjust(11), c["wh_b"])],
            [("Sesi     ", dim), ("%s %s   %s %s" % (S["dnl"], fmt_bytes(d.get("tot_down", 0)), S["upl"], fmt_bytes(d.get("tot_up", 0))), c["wh"])],
            [("Upstream ", dim), ("%s %s  %s %s" % (S["dnl"], fmt_rate(d.get("u_down", 0)), S["upl"], fmt_rate(d.get("u_up", 0))), c["wh"])],
        ]
        return rows

    def rows_sys(self, app, d, inner):
        c, S = app.c, app.sym
        dim = c["dim"]

        def barrow(label, pct, tail="", inv=False):
            tl = len(tail) + 1 if tail else 0
            bw = max(6, inner - 9 - 5 - tl)
            col = app.level_color(pct, inv)
            seg = [(label.ljust(9), dim), ("@bar", pct, bw, col), (" %3.0f%%" % pct, c["wh_b"])]
            if tail:
                seg.append((" " + tail, dim))
            return seg

        rows = [barrow("CPU", d.get("cpu", 0), "%.1fGHz" % (d["freq"] / 1000.0) if d.get("freq") else "")]
        cores = d.get("cores") or []
        tmp = d.get("temp")
        rows.append([("Core     ", dim), ("@spark", cores, len(cores), 100, c["acc"]),
                     ("  Suhu ", dim),
                     ("%.1f%sC" % (tmp, S["deg"]) if tmp is not None else "n/a",
                      app.level_color((tmp or 0) / 80.0 * 100, False) | curses.A_BOLD)])
        mt, ma = d.get("mem", (1, 1))
        rows.append(barrow("RAM", 100.0 * (mt - ma) / max(1, mt), "%s/%s" % (fmt_bytes(mt - ma), fmt_bytes(mt))))
        bat = d.get("bat") or {}
        if bat.get("pct") is not None:
            tail = {"charging": "Mengisi", "discharging": "Dipakai", "full": "Penuh",
                    "not charging": "Tdk mengisi"}.get((bat.get("status") or "").lower(), bat.get("status") or "")
            if bat.get("w"):
                tail += " %.1fW" % bat["w"]
            rows.append(barrow("Baterai", bat["pct"], tail, inv=True))
        dt, du = d.get("disk", (1, 0))
        rows.append(barrow("Disk", 100.0 * du / max(1, dt), "%s/%s" % (fmt_bytes(du), fmt_bytes(dt))))
        ld = d.get("load", (0, 0, 0))
        rows.append([("Load     ", dim), ("%.2f %.2f %.2f" % ld, c["wh"]),
                     ("   Aktif " + fmt_dur(d.get("uptime", 0)), dim)])
        return rows

    def rows_lte(self, app, d, inner):
        c = app.c
        dim = c["dim"]
        rows = []
        cache = request_cached_data(app, "_lte_cache", fetch_lte_data)
        if cache is None:
            return [[("Modem    ", dim), ("membaca status...", dim)]]
        _, rc, out = cache
        if rc == 0:
            for key in ("state:", "access tech:", "signal quality:", "power state:", "manufacturer:", "model:"):
                for l in out.splitlines():
                    if key in l:
                        rows.append([(key.replace(":", "").ljust(9), dim), (l.split(":", 1)[-1].strip(), c["wh"])])
            # operator name dari mmcli 3GPP (cached)
            for l in out.splitlines():
                if "operator name" in l.lower():
                    rows.append([("Operator ", dim), (l.split(":", 1)[-1].strip(), c["acc"])])
                elif "operator id" in l.lower():
                    rows.append([("Op ID    ", dim), (l.split(":", 1)[-1].strip(), c["dim"])])
                elif "registration:" in l.lower():
                    rows.append([("Reg      ", dim), (l.split(":", 1)[-1].strip(), c["acc"])])
                elif "packet service state" in l.lower():
                    rows.append([("Pkt state", dim), (l.split(":", 1)[-1].strip(), c["dim"])])
            for l in out.splitlines():
                if "equipment id" in l.lower():
                    rows.append([("IMEI     ", dim), (l.split(":", 1)[-1].strip(), c["wh"])])
        else:
            message = (out.splitlines() or ["tidak ditemukan"])[0]
            rows.append([("Modem    ", dim), (message[:max(1, inner - 10)], c["bad"])])
        return rows or [[("Modem    ", dim), ("n/a", c["dim"])]]

    def rows_gps(self, app, d, inner):
        c = app.c
        dim = c["dim"]
        if not GPS_ENABLED:
            return [[("GPS      ", dim), ("dinonaktifkan (.env)", dim)]]
        rows = []
        cache = request_cached_data(app, "_gps_cache", lambda: fetch_modem_gps(app))
        if cache is None:
            return [[("GPS      ", dim), ("mengambil data...", dim)]]
        _, rc2, out2 = app._gps_cache
        # Parser yang sama dengan perekam GPS: cek checksum, hemisfer, dan kualitas fix
        # (GGA dengan fix 0 berisi koordinat basi, jangan ditampilkan).
        parsed = parse_gps_nmea(out2) if rc2 == 0 else None
        if parsed:
            fix = str(parsed["fix"])
            alt, sats, hdop, speed = (parsed["altitude_m"], parsed["satellites"],
                                      parsed["hdop"], parsed["speed_kmh"])
            rows.append([("Lat      ", dim), ("%.6f" % parsed["latitude"], c["wh"])])
            rows.append([("Lon      ", dim), ("%.6f" % parsed["longitude"], c["wh"])])
            rows.append([("Alt      ", dim), ("%.0f m" % alt if alt is not None else "n/a", c["wh"])])
            rows.append([("Satelit  ", dim), (str(sats) if sats is not None else "n/a", c["wh"])])
            rows.append([("HDOP     ", dim), ("%.1f" % hdop if hdop is not None else "n/a", c["wh"])])
            rows.append([("Fix      ", dim), ({"1": "GPS", "2": "DGPS", "3": "PPS", "4": "RTK",
                                               "5": "FRTK", "6": "est"}.get(fix, fix), c["good"])])
            if speed is not None:
                rows.append([("Speed    ", dim), ("%.1f km/h" % speed, c["wh"])])
            if hdop:
                rows.append([("Akurasi  ", dim), ("~%.0f m" % (hdop * 5), c["wh"])])
            rows.append([("Mode     ", dim), ("3D" if alt else "2D", c["wh"])])
        else:
            # fallback: tampilkan raw
            if rc2 == 0:
                for l in (out2 or "").splitlines():
                    if l.strip() and not l.strip().startswith("-"):
                        rows.append([("GPS      ", dim), (l.strip()[:inner - 10], c["wh"])])
            else:
                rows.append([("GPS      ", dim), ((out2 or "tidak tersedia")[:inner - 10], c["warn"])])
        return rows or [[("GPS      ", dim), ("n/a", c["dim"])]]

    # -- tab: klien ----------------------------------------------------------------
    def cl(self, app, d, y0, y1, w):
        c, S, cfg = app.c, app.sym, app.cfg
        cl = d.get("clients") or []
        app.put(y0, 1, "Klien terhubung: ", c["dim"])
        app.put(y0, 18, "%d / %d" % (len(cl), cfg["max_clients"]), c["acc_b"])
        y = y0 + 2
        if not cl:
            msg = ["Belum ada klien." if app.hs.state == "on" else "Hotspot sedang mati.",
                   "Sambungkan perangkat ke WiFi:  %s" % cfg["ssid"] if app.hs.state == "on"
                   else "Nyalakan: tahan POWER, atau Menu > Hotspot."]
            for i, m in enumerate(msg):
                app.put(y + i, 2, m, c["dim"])
            return
        for k, x in enumerate(cl):
            if y + 2 > y1:
                app.put(y1 - 1, 1, "... +%d klien lagi" % (len(cl) - k), c["dim"])
                break
            name = x["name"] or "(tanpa nama)"
            sig = x["sig"]
            sc = c["dim"] if sig is None else (c["good"] if sig > -60 else c["warn"] if sig > -75 else c["bad"])
            app.put(y, 1, S["on"], sc)
            app.put(y, 3, name[:max(4, w - 22)], c["wh_b"])
            app.put(y, max(3 + len(name) + 2, w - 17), x["ip"], c["acc"])
            sub = "%s  %s  %s%s %s%s  %s" % (x["mac"], ("%d dBm" % sig) if sig is not None else "- dBm",
                                             S["dnl"], fmt_bytes(x["tx"]), S["upl"], fmt_bytes(x["rx"]),
                                             fmt_dur(x["t"]))
            app.put(y + 1, 3, sub[:w - 4], c["dim"])
            y += 3

    # -- tab: trafik ---------------------------------------------------------------
    def tr(self, app, d, y0, y1, w):
        c, S = app.c, app.sym
        hd, hu = d.get("hd") or [], d.get("hu") or []
        H = max(2, min(8, (y1 - y0 - 7) // 2))
        cw = w - 4
        y = y0
        for name, hist, col, cur in (("Ke klien (download)", hd, c["acc"], d.get("down", 0)),
                                     ("Dari klien (upload)", hu, c["good"], d.get("up", 0))):
            peak = max([1] + hist)
            app.put(y, 1, "%s %s" % (S["dnl"] if "Ke" in name else S["upl"], name), c["wh_b"])
            app.put(y, w - 30 if w > 60 else 28, ("sekarang %s" % fmt_rate(cur))[:29], c["acc_b"])
            app.put(y + 1, 1, ("puncak %s (%d dtk terakhir)" % (fmt_rate(peak), len(hist) * app.cfg["refresh"]))[:w - 2], c["dim"])
            app.chart(y + 2, 2, cw, H, hist, max(peak, 10240), col)
            y += H + 3
        app.put(y, 1, "Total sesi:  %s %s   %s %s" % (S["dnl"], fmt_bytes(d.get("tot_down", 0)),
                                                       S["upl"], fmt_bytes(d.get("tot_up", 0))), c["wh"])

    # -- tab: log ------------------------------------------------------------------
    def lg(self, app, d, y0, y1, w):
        lines = list(app.logbuf)[-(y1 - y0):]
        for i, ln in enumerate(lines):
            col = app.c["bad"] if "ERR" in ln else app.c["warn"] if "PERINGATAN" in ln else app.c["wh"]
            app.put(y0 + i, 1, ln[:w - 2], col)
        if not lines:
            app.put(y0, 1, "(log kosong)", app.c["dim"])


# ----------------------------------------------------------------------------
# Aksi-aksi
# ----------------------------------------------------------------------------
def confirm(app, text, on_yes):
    app.push(MenuScreen(text, lambda a: [
        Item("Batal", lambda a: a.pop()),
        Item("YA, lanjutkan", lambda a: (a.pop(), on_yes()), danger=True),
    ]))


def chooser(app, title, options, current, on_pick, on_back=None):
    def build(a):
        return [Item(lbl, (lambda a, v=val: (a.pop(), on_pick(v))), value=(app.sym["on"] if val == current else ""))
                for lbl, val in options]
    sc = MenuScreen(title, build, on_back=on_back)
    for i, (_, val) in enumerate(options):
        if val == current:
            sc.sel = i
    return sc


def set_cfg(app, key, val, note=True):
    app.cfg[key] = val
    app.cfg.save()
    if note and app.hs.state == "on":
        app.toast("Restart hotspot untuk menerapkan", "warn", 4)


def start_hotspot(app):
    app.job("Menyalakan hotspot", app.hs.start,
            then=lambda r: app.toast("Hotspot aktif: %s" % app.cfg["ssid"], "good"))


def stop_hotspot(app):
    app.job("Mematikan hotspot", app.hs.stop,
            then=lambda r: app.toast("Hotspot dimatikan", "info"))


def restart_hotspot(app):
    def fn():
        app.hs.stop()
        app.hs.start()
    app.job("Restart hotspot", fn, then=lambda r: app.toast("Hotspot di-restart", "good"))


def toggle_hotspot(app):
    st = app.hs.state
    if st == "on":
        confirm(app, "Matikan hotspot? Klien akan terputus.", lambda: stop_hotspot(app))
    elif st in ("off", "error"):
        confirm(app, "Nyalakan hotspot '%s'?" % app.cfg["ssid"], lambda: start_hotspot(app))
    else:
        app.toast("Sedang proses...", "warn")


def _has_control(t):
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in t)


def val_ssid(t):
    # Batas hostapd dalam byte UTF-8; baris baru akan merusak hostapd.conf.
    if _has_control(t):
        return "SSID tidak boleh berisi karakter kontrol"
    return None if 1 <= len(t.encode("utf-8")) <= 32 else "SSID harus 1-32 byte"


def val_psk(t):
    if _has_control(t) or any(ord(ch) > 126 for ch in t):
        return "Sandi WPA2 hanya boleh karakter ASCII yang terlihat"
    return None if t == "" or 8 <= len(t) <= 63 else "Sandi WPA2: 8-63 karakter (kosong = terbuka)"


def val_cc(t):
    return None if re.match(r"^[A-Za-z]{2}$", t) else "Kode negara: 2 huruf, mis. ID"


def edit(app, title, key, validate, maxlen=63, note="", transform=None):
    def done(v):
        set_cfg(app, key, transform(v) if transform else v)
    app.push(EditScreen(title, str(app.cfg[key]), done, validate, maxlen, note))


def toggle(app, key, note=True):
    set_cfg(app, key, not app.cfg[key], note)


def toggle_captive(app):
    # Aturan firewall & proses portal dipasang saat start; terapkan langsung jika hotspot hidup.
    if app.busy or app.hs.state in ("starting", "stopping"):
        # Jangan ubah konfigurasi jika restart tidak bisa dijalankan sekarang:
        # konfigurasi dan aturan firewall yang aktif akan tidak sinkron.
        app.toast("Tunggu proses yang berjalan selesai, lalu coba lagi", "warn")
        return
    toggle(app, "captive_portal", note=False)
    if app.hs.state == "on":
        restart_hotspot(app)


def choose_cpu_profile(app):
    profiles = [
        ("Eco — batas frekuensi ±60%", "eco"),
        ("Balanced — pulihkan konfigurasi awal", "balanced"),
        ("Performance — governor performa", "performance"),
    ]
    app.push(chooser(app, "Profil CPU", profiles, app.cfg["cpu_profile"],
                     lambda profile: app.request_cpu_profile(profile, persist=True)))


def client_action(app, mac, what, from_menu=True):

    def fn():
        if app.demo:
            time.sleep(0.5)
            return
        if what == "block":
            if mac not in app.cfg["blocked"]:
                app.cfg["blocked"].append(mac)
                app.cfg.save()
            app.hs.cli("deny_acl ADD_MAC %s" % mac)
        elif what == "unblock":
            app.cfg["blocked"] = [m for m in app.cfg["blocked"] if m != mac]
            app.cfg.save()
            app.hs.cli("deny_acl DEL_MAC %s" % mac)
            return
        rc, out = app.hs.cli("deauthenticate %s" % mac)
        if rc != 0:
            raise RuntimeError(out[-80:] or "hostapd_cli gagal")
    labels = {"kick": "Memutuskan klien", "block": "Memblokir klien", "unblock": "Membuka blokir"}
    if app.demo and what in ("block", "unblock"):
        lst = app.cfg["blocked"]
        if what == "block" and mac not in lst:
            lst.append(mac)
        if what == "unblock" and mac in lst:
            lst.remove(mac)
    app.job(labels[what], fn, then=lambda r: app.toast("Selesai: %s" % labels[what].lower(), "good"))
    if from_menu:
        app.pop_to_root_menu()


def show_password(app):
    def lines(a):
        c = a.cfg
        return ["", "  SSID    : %s" % c["ssid"],
                "  Sandi   : %s" % (c["psk"] or "(terbuka, tanpa sandi)"),
                "  Keamanan: %s" % ("WPA2-PSK (CCMP)" if c["psk"] else "OPEN"),
                "", "  Ubah di Menu > Pengaturan Hotspot."]
    app.push(TextView("Kredensial WiFi", lines))


def wifi_qr_payload(c):
    """Teks QR standar "WIFI:" (dipindai kamera HP untuk langsung bergabung)."""
    def esc(s):
        return re.sub(r'([\\;,:"])', r"\\\1", s)
    return "WIFI:T:%s;S:%s;%sH:%s;;" % ("WPA" if c["psk"] else "nopass", esc(c["ssid"]),
                                        ("P:%s;" % esc(c["psk"])) if c["psk"] else "",
                                        "true" if c["hidden"] else "false")


def show_qr(app):
    c = app.cfg
    payload = wifi_qr_payload(c)

    def lines(a):
        if not which("qrencode"):
            return ["", "  qrencode belum terpasang.", "  Pasang:  apk add libqrencode-tools"]
        rc, out = sh(["qrencode", "-t", "ASCII" if c["ascii"] else "UTF8", "-m", "1", payload])
        return ["  Scan dengan kamera HP untuk bergabung:", ""] + out.splitlines() if rc == 0 else ["  qrencode gagal: " + out[-60:]]
    require_deps(app, "qr", lambda: app.push(TextView("Kode QR WiFi", lines)))


def show_conn(app):
    def lines(a):
        d = a.stats.d or {}
        hs, c = a.hs, a.cfg
        up = d.get("upif")
        try:
            net = hs.net()
            rng = "%s - %s" % (net.network_address + 10, net.network_address + min(net.num_addresses - 2, 110))
            gw = hs.gw()
        except Exception:
            rng, gw = "?", "?"
        return ["", "  Interface AP : %s%s" % (d.get("ap") or "-",
                                             ("  (virtual di %s)" % hs.phy_iface()) if c["virtual_ap"] else ""),
                "  Gateway      : %s" % gw, "  Rentang DHCP : %s" % rng,
                "  DNS klien    : %s" % ", ".join(c["dns"]),
                "  Upstream     : %s  %s" % (up or "-", (d.get("ips") or {}).get(up, "")),
                "  Mode upstream: %s" % ("otomatis" if c["upstream"] == "auto" else "manual"),
                "  Radio AP     : %s" % (("%s GHz CH %s" % hs.eff) if hs.eff else "-"),
                "  NAT          : %s" % ("aktif" if c["nat"] else "mati (hanya LAN lokal)"),
                "  Diblokir     : %d perangkat" % len(c["blocked"])]
    app.push(TextView("Info Koneksi", lines))


def show_ifaces(app):
    def lines(a):
        d = a.stats.d or {}
        cn = net_counters()
        out = ["  %-12s %-8s %-6s %-18s %s" % ("IFACE", "STATUS", "TYPE", "IP", "RX / TX")]
        names = list_ifaces() if not a.demo else ["wlan0", "usb0", "wwan0"]
        wifis = set(wifi_ifaces()) if not a.demo else {"wlan0"}
        for n in names:
            st = rd("/sys/class/net/%s/operstate" % n, "up")
            rx, tx = cn.get(n, (0, 0))
            kind = "Wi-Fi" if n in wifis else ""
            out.append("  %-12s %-8s %-6s %-18s %s / %s" % (n, st, kind, (d.get("ips") or {}).get(n, "-"), fmt_bytes(rx), fmt_bytes(tx)))
        return out
    app.push(TextView("Interface Jaringan", lines))


def ping_test(app):
    def fn():
        if app.demo:
            time.sleep(1.5)
            return "PING 1.1.1.1: 4 paket, 0% loss\nrtt min/avg/max = 19.2/24.8/33.1 ms (demo)"
        rc, out = sh("ping -c 4 -W 2 1.1.1.1", timeout=15)
        return out
    app.job("Tes ping", fn, then=lambda r: app.push(TextView("Hasil Ping", ["", ] + ["  " + l for l in r.splitlines()])))

def refresh_wifi(app):
    def fn():
        if app.demo:
            time.sleep(0.8)
            return
        if which("rfkill"):
            sh(["rfkill", "unblock", "wifi"], timeout=3)
        phy = app.hs.wait_for_phy(timeout=2)
        if not phy:
            raise RuntimeError("interface Wi-Fi tidak ditemukan. %s" % app.hs.wifi_diagnostics())
        if which("nmcli"):
            rc, out = sh(["nmcli", "dev", "wifi", "rescan", "ifname", phy], timeout=10)
            if rc == 0:
                return
            app.log("nmcli rescan gagal (%s), mencoba iw" % out[-80:])
        if which("iw"):
            rc, out = sh(["iw", "dev", phy, "scan"], timeout=12)
            if rc == 0:
                return
            raise RuntimeError("scan %s gagal: %s" % (phy, out[-100:]))
        raise RuntimeError("nmcli/iw belum terpasang untuk scan Wi-Fi")
    app.job("Scan ulang Wi-Fi", fn, then=lambda r: app.toast("Wi-Fi di-refresh", "good"))


def toggle_wifi_bssid_lock(app):
    enabled = not app.cfg["wifi_lock_bssid"]

    def apply():
        if not app.demo:
            if not which("nmcli"):
                raise RuntimeError("mengubah kunci BSSID memerlukan NetworkManager/nmcli")
            phy = app.hs.phy_iface()
            if phy:
                rc, link = sh(["iw", "dev", phy, "link"], timeout=4)
                bssid = re.search(r"Connected to\s+([0-9a-fA-F:]{17})", link)
                if bssid:
                    uuid_rc, uuid = sh(["nmcli", "-g", "GENERAL.CON-UUID", "device", "show", phy], timeout=5)
                    if uuid_rc or not re.fullmatch(r"[0-9a-fA-F-]{36}", uuid.strip()):
                        raise RuntimeError("profil Wi-Fi aktif tidak ditemukan")
                    value = bssid.group(1).lower() if enabled else ""
                    rc, output = sh(["nmcli", "connection", "modify", "uuid", uuid.strip(),
                                     "802-11-wireless.bssid", value], timeout=8)
                    if rc:
                        raise RuntimeError(output[-100:] or "gagal mengubah kunci BSSID")
                elif enabled and "Not connected." not in link:
                    raise RuntimeError("BSSID aktif tidak dapat dibaca; pengaturan tidak diubah")
        app.cfg["wifi_lock_bssid"] = enabled
        app.cfg.save()

    app.job("Mengubah kunci BSSID", apply,
            then=lambda _: app.toast("Kunci BSSID %s" % ("aktif" if enabled else "dilepas"), "good"))


def smart_wifi_choice(networks, traffic_rate):
    if not networks:
        return None, None
    strongest = max(networks, key=lambda record: (record[2], record[0].lower()))
    current = next((record for record in networks if record[4]), None)
    if current and traffic_rate >= 128 * 1024:
        return current, "traffic aktif"
    if current and current[2] >= strongest[2] - 15:
        return current, "sinyal masih dalam ambang stabil"
    return strongest, None


def connect_wifi(app):
    resume_hotspot = app.hs.state == "on"
    stats = app.stats.d or {}
    traffic_at_start = float(stats.get("down") or 0) + float(stats.get("up") or 0)

    def restore_hotspot():
        if resume_hotspot and app.hs.state == "off":
            app.job("Menyalakan kembali hotspot", app.hs.start,
                    then=lambda _: app.toast("Hotspot kembali aktif", "good"))

    def scan():
        if app.demo:
            return "wlan0", [("Demo-WiFi", "WPA2", 87, "02:00:00:00:00:01", True),
                            ("Guest", "--", 42, "02:00:00:00:00:02", False)]
        if not which("nmcli"):
            raise RuntimeError("Wizard Wi-Fi memerlukan NetworkManager/nmcli")
        if which("rfkill"):
            sh(["rfkill", "unblock", "wifi"], timeout=3)
        phy = app.hs.wait_for_phy(timeout=2)
        if not phy:
            raise RuntimeError("interface Wi-Fi tidak ditemukan. %s" % app.hs.wifi_diagnostics())
        sh(["nmcli", "dev", "wifi", "rescan", "ifname", phy], timeout=15)
        rc, out = sh(["nmcli", "-t", "--escape", "yes", "-f", "IN-USE,SSID,SIGNAL,SECURITY,BSSID",
                      "dev", "wifi", "list", "ifname", phy, "--rescan", "no"], timeout=15)
        if rc:
            raise RuntimeError(out[-120:] or "gagal memindai jaringan Wi-Fi")
        by_ssid = {}
        for line in out.splitlines():
            fields = split_nmcli_row(line)
            if len(fields) < 5 or not fields[1]:
                continue
            try:
                signal_pct = int(fields[2])
            except ValueError:
                signal_pct = 0
            record = (fields[1], fields[3] or "--", signal_pct, fields[4], fields[0] == "*")
            previous = by_ssid.get(fields[1])
            if (previous is None or (record[4] and not previous[4])
                    or (record[4] == previous[4] and signal_pct > previous[2])):
                by_ssid[fields[1]] = record
        return phy, sorted(by_ssid.values(), key=lambda row: (-row[2], row[0].lower()))

    def connect_selected(phy, ssid, security, password="", hidden=False, bssid=""):
        target_bssid = bssid

        def fn():
            try:
                if app.demo:
                    time.sleep(0.5)
                else:
                    # --ask: sandi dibaca dari stdin, tidak muncul di daftar proses (ps).
                    cmd = ["nmcli"] + (["--ask"] if password else []) + ["dev", "wifi", "connect", ssid]
                    cmd += ["ifname", phy]
                    if hidden:
                        cmd += ["hidden", "yes"]
                    if target_bssid:
                        cmd += ["bssid", target_bssid]
                    rc, out = sh(cmd, timeout=35, inp=(password + "\n") if password else None)
                    if rc:
                        raise RuntimeError(out[-120:] or "gagal menyambungkan Wi-Fi")
                    uuid_rc, uuid = sh(["nmcli", "-g", "GENERAL.CON-UUID", "device", "show", phy], timeout=5)
                    if uuid_rc or not re.fullmatch(r"[0-9a-fA-F-]{36}", uuid.strip()):
                        raise RuntimeError("Wi-Fi tersambung, tetapi profil NetworkManager tidak ditemukan")
                    profile_args = ["nmcli", "connection", "modify", "uuid", uuid.strip(),
                                    "connection.autoconnect", "yes", "connection.autoconnect-priority", "100",
                                    "ipv4.route-metric", "100", "ipv6.route-metric", "100"]
                    if app.cfg["wifi_lock_bssid"]:
                        _, link = sh(["iw", "dev", phy, "link"], timeout=4)
                        active_bssid = re.search(r"Connected to\s+([0-9a-fA-F:]{17})", link)
                        if active_bssid:
                            profile_args += ["802-11-wireless.bssid", active_bssid.group(1).lower()]
                        else:
                            app.log("PERINGATAN: Wi-Fi tersambung, tetapi BSSID aktif tidak dapat dikunci")
                    else:
                        profile_args += ["802-11-wireless.bssid", ""]
                    rc, out = sh(profile_args, timeout=8)
                    if rc:
                        raise RuntimeError("Wi-Fi tersambung, gagal menyimpan auto-connect: %s" % out[-100:])
                    app.cfg["upstream"] = "auto"
                    app.cfg.save()
                if resume_hotspot:
                    app.hs.start()
            except Exception:
                if resume_hotspot and app.hs.state == "off":
                    app.hs.start()
                raise

        app.job("Menyambungkan Wi-Fi", fn,
                then=lambda _: app.toast("Wi-Fi %s tersimpan; upstream otomatis aktif" % ssid, "good", 5))

    def choose_network(result):
        phy, networks = result
        options = []
        if networks:
            options.append(("Smart pilih: tahan koneksi sehat / sinyal terbaik", "__auto_best__"))
        for record in networks:
            ssid, security, signal_pct, _, in_use = record
            label = "%s  %d%%  %s%s" % (
                ssid, signal_pct, security, "  [terhubung]" if in_use else "")
            options.append((label, record))
        options += [("Jaringan tersembunyi / masukkan SSID", "__hidden__"), ("Batal", "__cancel__")]

        def keep_current(record, reason):
            ssid = record[0]
            app.cfg["upstream"] = "auto"
            app.cfg.save()
            app.log("Smart Wi-Fi mempertahankan %s (%s)" % (ssid, reason))
            if resume_hotspot and app.hs.state == "off":
                app.job("Melanjutkan hotspot", app.hs.start,
                        then=lambda _: app.toast("Upstream %s dipertahankan; hotspot aktif" % ssid, "good", 5))
            else:
                app.toast("Upstream %s dipertahankan" % ssid, "good", 5)

        def selected(value):
            if value == "__cancel__":
                restore_hotspot()
            elif value == "__hidden__":
                app.push(EditScreen("SSID Wi-Fi", "", lambda ssid: choose_security(phy, ssid, "WPA2", True),
                                    lambda text: None if 1 <= len(text.encode("utf-8")) <= 32 else "SSID harus 1-32 byte",
                                    32, on_cancel=restore_hotspot))
            elif value == "__auto_best__":
                choice, reason = smart_wifi_choice(networks, traffic_at_start)
                if reason:
                    keep_current(choice, reason)
                else:
                    choose_security(phy, choice[0], choice[1], bssid=choice[3])
            else:
                choose_security(phy, value[0], value[1], bssid=value[3])

        if not networks:
            app.toast("Tidak ada jaringan terdeteksi; pilih SSID tersembunyi", "warn", 5)
        app.push(chooser(app, "Pilih upstream Wi-Fi", options, None, selected,
                         on_back=restore_hotspot))

    def choose_security(phy, ssid, security, hidden=False, bssid=""):
        if not ssid:
            app.toast("SSID tidak boleh kosong", "warn")
            return
        if security in ("", "--", "OPEN"):
            connect_selected(phy, ssid, security, hidden=hidden, bssid=bssid)
            return
        app.push(EditScreen("Sandi Wi-Fi: %s" % ssid, "",
                            lambda password: connect_selected(phy, ssid, security, password, hidden, bssid),
                            lambda text: None if not text or 8 <= len(text) <= 63 else "Sandi WPA harus 8-63 karakter",
                            63, "Sandi disimpan di profil NetworkManager. Profil diatur auto-connect.",
                            on_cancel=restore_hotspot))

    def start_scan():
        def scan_and_restore():
            try:
                return scan()
            except Exception:
                if resume_hotspot and app.hs.state == "off":
                    app.hs.start()
                raise

        app.job("Memindai jaringan Wi-Fi", scan_and_restore, then=choose_network)

    if resume_hotspot:
        confirm(app, "Wi-Fi satu radio: scan perlu menjeda hotspot dan memutus klien. Lanjutkan?",
                lambda: app.job("Menjeda hotspot", app.hs.stop, then=lambda _: start_scan()))
    else:
        start_scan()


def configure_lte_backup(app):
    def list_profiles():
        if not which("nmcli"):
            raise RuntimeError("Profil LTE otomatis memerlukan NetworkManager/nmcli")
        rc, output = sh(["nmcli", "-t", "--escape", "yes", "-f", "UUID,NAME,TYPE",
                         "connection", "show"], timeout=8)
        if rc:
            raise RuntimeError(output[-120:] or "gagal membaca profil NetworkManager")
        profiles = []
        for line in output.splitlines():
            fields = split_nmcli_row(line)
            if len(fields) >= 3 and fields[2] in ("gsm", "cdma"):
                profiles.append((fields[0], fields[1], fields[2]))
        return profiles

    def activate_profile(uuid, name):
        def fn():
            rc, output = sh(["nmcli", "connection", "modify", "uuid", uuid,
                             "connection.autoconnect", "no", "connection.autoconnect-priority", "10",
                             "ipv4.route-metric", "700", "ipv6.route-metric", "700"], timeout=8)
            if rc:
                raise RuntimeError(output[-120:] or "gagal mengatur profil LTE")
            app.cfg["lte_profile"] = uuid
            app.cfg.save()

        app.job("Mengatur profil LTE backup", fn,
                then=lambda _: app.toast("LTE aktif otomatis saat Wi-Fi upstream terputus: %s" % name, "good", 6))

    def create_profile(apn):
        def fn():
            rc, output = sh(["nmcli", "connection", "add", "type", "gsm", "ifname", "*",
                             "con-name", "POCO-TUI LTE", "gsm.apn", apn], timeout=15)
            if rc:
                raise RuntimeError(output[-120:] or "gagal membuat profil LTE")
            match = re.search(r"\(([0-9a-fA-F-]{36})\)", output)
            if not match:
                raise RuntimeError("NetworkManager membuat profil, tetapi UUID tidak ditemukan")
            uuid = match.group(1)
            rc, output = sh(["nmcli", "connection", "modify", "uuid", uuid,
                             "connection.autoconnect", "no", "connection.autoconnect-priority", "10",
                             "ipv4.route-metric", "700", "ipv6.route-metric", "700"], timeout=8)
            if rc:
                raise RuntimeError("Profil dibuat, tetapi pengaturan backup gagal: %s" % output[-100:])
            app.cfg["lte_profile"] = uuid
            app.cfg.save()

        app.job("Membuat profil LTE backup", fn,
                then=lambda _: app.toast("Profil LTE tersimpan; modem akan aktif saat Wi-Fi upstream terputus", "good", 6))

    def show_profiles(profiles):
        options = [("%s (%s)" % (name, kind), uuid) for uuid, name, kind in profiles]
        options.append(("Buat profil LTE baru (masukkan APN)", "__create__"))

        def selected(value):
            if value == "__create__":
                app.push(EditScreen("APN operator", APN, create_profile,
                                    lambda text: None if 1 <= len(text) <= 100 else "APN harus 1-100 karakter",
                                    100, "APN dari .env (dapat diedit); cek nilai tepat ke operator seluler."))
            else:
                name = next((name for uuid, name, _ in profiles if uuid == value), value)
                activate_profile(value, name)

        app.push(chooser(app, "Pilih profil LTE backup", options, app.cfg["lte_profile"], selected))

    app.job("Membaca profil LTE", list_profiles, then=show_profiles)


class LogScreen(TextView):
    SRC = ["Aplikasi", "hostapd", "dnsmasq", "dmesg"]

    def __init__(self):
        super().__init__("Log", self.fetch, follow=True, ok_label="Sumber lain", on_ok=self.next_src)
        self.src = 0

    def next_src(self, app):
        self.src = (self.src + 1) % len(self.SRC)
        self.stick = True
        self.title = "Log: %s" % self.SRC[self.src]

    def fetch(self, app):
        if self.src == 0:
            return list(app.logbuf) or ["(kosong)"]
        if self.src == 3:
            rc, out = sh("dmesg | tail -n 120", timeout=3)
            return out.splitlines() or ["(kosong)"]
        name = "hostapd" if self.src == 1 else "dnsmasq"
        t = rd("%s/%s.log" % (RUN, name))
        return t.splitlines()[-200:] if t else ["(belum ada log %s)" % name]


def device_info(app):
    def lines(a):
        u = os.uname()
        model = rd("/proc/device-tree/model").strip("\x00") or "(tidak diketahui)"
        d = a.stats.d or {}
        mt = (d.get("mem") or (0, 0))[0]
        btn = a.buttons.devices if a.buttons else []
        wifis = wifi_ifaces()
        rfkill = sh(["rfkill", "list", "wifi"], timeout=3)[1] if which("rfkill") else "rfkill tidak terpasang"
        rfkill_state = ", ".join(line.strip() for line in rfkill.splitlines()
                                 if "blocked:" in line.lower()) or (rfkill.splitlines()[0] if rfkill else "tidak ada output")
        return ["", "  Model   : %s" % model, "  Kernel  : %s %s" % (u.sysname, u.release),
                "  Arsitek.: %s" % u.machine, "  RAM     : %s" % fmt_bytes(mt),
                "  Python  : %s" % sys.version.split()[0],
                "  Wi-Fi   : %s" % (", ".join(wifis) if wifis else "tidak terdeteksi"),
                "  rfkill  : %s" % rfkill_state[:70],
                "  Tombol  : %s" % ("; ".join(btn) if btn else "tidak terdeteksi (pakai keyboard)"),
                "  Config  : %s" % a.cfg.path, "  Runtime : %s" % RUN]
    app.push(TextView("Info Perangkat", lines))


HELP = [
    "",
    "  PETA TOMBOL",
    "    VOL+    naik / sebelumnya",
    "    VOL-    turun / berikutnya",
    "    POWER   tekan singkat = pilih / OK",
    "            tahan 0,7 dtk  = kembali",
    "",
    "  DASBOR",
    "    VOL+/-       ganti tab",
    "    POWER        buka menu",
    "    POWER tahan  nyalakan / matikan hotspot",
    "",
    "  MENGETIK (SSID / sandi)",
    "    VOL+/-       putar karakter (tahan = cepat)",
    "    POWER        ketik karakter terpilih",
    "    POWER tahan  hapus 1 karakter",
    "    Putar ke [SIMPAN] lalu tekan POWER",
    "",
    "  Layar mati otomatis menghemat baterai;",
    "  tombol apa pun menyalakan layar kembali.",
    "  Keyboard (SSH): panah/jk, Enter, Esc/q.",
]


def ids_running(name):
    # -x: nama proses persis (pgrep -f akan cocok dengan dirinya sendiri / `tail -f /var/log/snort`).
    return sh(["pgrep", "-x", name], timeout=2)[0] == 0


def ids_start(app, name, args):
    # Popen terlepas dengan output ke DEVNULL: tidak memblokir UI dan tidak mati karena SIGPIPE.
    try:
        subprocess.Popen([name] + args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        app.toast("%s dijalankan" % name, "good")
    except OSError as error:
        app.toast("Gagal menjalankan %s: %s" % (name, error), "bad", 8)


def tail_lines(path, count=50, max_bytes=65536):
    """Baca hanya bagian akhir file (log IDS bisa berukuran GB)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = data.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]   # baris pertama kemungkinan terpotong
    return lines[-count:]


def snort_menu(app):
    def find_cfg():
        for p in ("/etc/snort/snort.lua", "/etc/snort/snort.conf"):
            if os.path.exists(p):
                return p
        return None

    def find_log():
        for p in ("/var/log/snort/alert_fast.txt", "/var/log/snort/alert", "/var/log/snort/alert.log"):
            if os.path.exists(p):
                return p
        return "/var/log/snort/alert"

    def build(a):
        bin_path = which("snort")
        running = False
        if bin_path:
            running = ids_running("snort")
        cfg = find_cfg()
        items = [
            Item("Binary", lambda a: None, value=lambda a: bin_path or "tidak ditemukan"),
            Item("Status", lambda a: None, value=lambda a: "berjalan" if running else "mati"),
            Item("Config", lambda a: None, value=lambda a: cfg or "tidak ditemukan"),
        ]
        if not bin_path:
            items.append(Item("Pasang snort", lambda a: require_deps(a, "snort", lambda: None), value=""))
        if bin_path and cfg:
            if running:
                items.append(Item("Hentikan snort", lambda a: sh(["pkill", "-x", "snort"]), value=""))
            else:
                iface = app.hs.ap or app.hs.ap_iface() or "eth0"
                args = ["-c", cfg, "-i", iface, "-A", "alert_fast", "-l", "/var/log/snort"]
                items.append(Item("Jalankan snort", lambda a: ids_start(a, "snort", args), value=""))
            items.append(Item("Lihat log", lambda a: a.push(TextView("Snort log", tail_lines(find_log()) or ["(kosong)"])), value=""))
        return items
    return MenuScreen("Snort", build)


def suricata_menu(app):
    def find_cfg():
        for p in ("/etc/suricata/suricata.yaml", "/etc/suricata/suricata.yml"):
            if os.path.exists(p):
                return p
        return None

    def find_log():
        for p in ("/var/log/suricata/fast.log", "/var/log/suricata/eve.json", "/var/log/suricata/suricata.log"):
            if os.path.exists(p):
                return p
        return "/var/log/suricata/fast.log"

    def build(a):
        bin_path = which("suricata")
        running = False
        if bin_path:
            running = ids_running("suricata")
        cfg = find_cfg()
        items = [
            Item("Binary", lambda a: None, value=lambda a: bin_path or "tidak ditemukan"),
            Item("Status", lambda a: None, value=lambda a: "berjalan" if running else "mati"),
            Item("Config", lambda a: None, value=lambda a: cfg or "tidak ditemukan"),
        ]
        if not bin_path:
            items.append(Item("Pasang suricata", lambda a: require_deps(a, "suricata", lambda: None), value=""))
        if bin_path and cfg:
            if running:
                items.append(Item("Hentikan suricata", lambda a: sh(["pkill", "-x", "suricata"]), value=""))
            else:
                iface = app.hs.ap or app.hs.ap_iface() or "eth0"
                args = ["-c", cfg, "-i", iface, "-l", "/var/log/suricata", "-D"]
                items.append(Item("Jalankan suricata", lambda a: ids_start(a, "suricata", args), value=""))
            items.append(Item("Lihat log", lambda a: a.push(TextView("Suricata log", tail_lines(find_log()) or ["(kosong)"])), value=""))
        return items
    return MenuScreen("Suricata", build)

# ----------------------------------------------------------------------------
# Inbox SMS (ModemManager)
# ----------------------------------------------------------------------------
SMS_KEY_RE = re.compile(r"^\s*([a-z0-9][\w.\-\[\]]*)\s*:\s?(.*)$")


def parse_mmcli_kv(output):
    """Parse `mmcli -K`. Baris tanpa `kunci :` adalah lanjutan nilai sebelumnya (teks SMS multi-baris)."""
    data, last = {}, None
    for line in (output or "").splitlines():
        match = SMS_KEY_RE.match(line)
        if match and "." in match.group(1):
            last = match.group(1)
            value = match.group(2).strip()
            data[last] = "" if value == "--" else value
        elif last:
            data[last] += "\n" + line.strip()
    return data


def sms_list_paths():
    rc, out = sh(["mmcli", "-m", "any", "--messaging-list-sms", "-K"], timeout=8)
    if rc:
        raise RuntimeError(out[-160:] or "ModemManager tidak menjawab")
    return [value for key, value in parse_mmcli_kv(out).items()
            if key.startswith("modem.messaging.sms.value") and value.startswith("/")]


def sms_read(path):
    rc, out = sh(["mmcli", "-s", path, "-K"], timeout=6)
    if rc:
        return None
    kv = parse_mmcli_kv(out)
    return {
        "path": path,
        "id": path.rsplit("/", 1)[-1],
        "number": kv.get("sms.content.number") or "(tanpa nomor)",
        "text": kv.get("sms.content.text") or "",
        "timestamp": kv.get("sms.properties.timestamp") or "",
        "state": kv.get("sms.properties.state") or "",
        "type": kv.get("sms.properties.pdu-type") or "",
    }


DEMO_SMS = [
    {"path": "/demo/SMS/2", "id": "2", "number": "TELKOMSEL", "state": "received", "type": "deliver",
     "timestamp": "2026-11-30T09:12:00+07:00", "text": "Sisa kuota internet Anda 1,2 GB berlaku s.d. 05/12."},
    {"path": "/demo/SMS/1", "id": "1", "number": "+6281234567890", "state": "received", "type": "deliver",
     "timestamp": "2026-11-29T20:45:10+07:00", "text": "Hotspot sudah nyala? Aku mau sambung laptop."},
]


def fetch_sms_inbox(app):
    """Dipanggil di thread latar (request_cached_data): mmcli bisa lambat."""
    if app.demo:
        return 0, [m for m in DEMO_SMS if m["id"] not in getattr(app, "_sms_demo_deleted", set())]
    messages = [m for m in (sms_read(path) for path in sms_list_paths()) if m]
    # Inbox: hanya pesan masuk; urut terbaru dulu (timestamp ISO 8601 bisa diurutkan sebagai teks).
    messages = [m for m in messages if m["type"] != "submit" and m["state"] != "sent"]
    messages.sort(key=lambda m: (m["timestamp"], int(m["id"]) if m["id"].isdigit() else 0), reverse=True)
    return 0, messages


def sms_key(message):
    return "%s|%s|%s" % (message["number"], message["timestamp"], message["text"][:40])


def sms_seen_path(app):
    # Di samping config.json (bukan /run): status "sudah dibaca" bertahan setelah reboot.
    return os.path.join(os.path.dirname(app.cfg.path), "sms_seen.json")


SMS_SEEN_LOCK = threading.Lock()       # TUI (thread utama) dan dashboard (thread koneksi)


def _sms_seen_times(app):
    """{kunci: waktu ditandai}. Format lama (list) dibaca dengan waktu 0."""
    if not hasattr(app, "_sms_seen_times"):
        try:
            with open(sms_seen_path(app)) as f:
                data = json.load(f)
            app._sms_seen_times = ({k: float(v) for k, v in data.items()} if isinstance(data, dict)
                                   else {k: 0.0 for k in data})
        except (OSError, ValueError, TypeError, AttributeError):
            app._sms_seen_times = {}
    return app._sms_seen_times


def sms_seen(app):
    with SMS_SEEN_LOCK:
        return set(_sms_seen_times(app))       # salinan: aman diiterasi thread lain


def sms_mark_seen(app, message):
    with SMS_SEEN_LOCK:
        times = _sms_seen_times(app)
        if sms_key(message) in times:
            return
        times[sms_key(message)] = time.time()
        # Simpan 500 yang terbaru ditandai (bukan urut nomor pengirim).
        newest = dict(sorted(times.items(), key=lambda kv: kv[1])[-500:])
        app._sms_seen_times = newest
        try:
            os.makedirs(os.path.dirname(sms_seen_path(app)), exist_ok=True)
            write_private(sms_seen_path(app), json.dumps(newest))
        except OSError:
            pass


def sms_unread_count(app):
    cache = request_cached_data(app, "_sms_cache", lambda: fetch_sms_inbox(app), max_age=60)
    if not cache or cache[1] != 0:
        return None
    seen = sms_seen(app)
    return sum(1 for m in cache[2] if sms_key(m) not in seen)


def sms_time(timestamp):
    # "2026-11-30T09:12:00+07:00" -> "30/11 09:12"
    match = re.match(r"\d{4}-(\d{2})-(\d{2})T(\d{2}:\d{2})", timestamp or "")
    return "%s/%s %s" % (match.group(2), match.group(1), match.group(3)) if match else (timestamp or "")[:16]


def sms_view(app, message):
    sms_mark_seen(app, message)
    width = max(20, app.size()[1] - 4)
    lines = ["Dari  : %s" % message["number"], "Waktu : %s" % sms_time(message["timestamp"]), ""]
    for paragraph in (message["text"] or "(pesan kosong)").splitlines() or [""]:
        lines += textwrap.wrap(paragraph, width) or [""]

    def delete(a):
        def fn():
            if a.demo:
                a._sms_demo_deleted = getattr(a, "_sms_demo_deleted", set()) | {message["id"]}
                return
            rc, out = sh(["mmcli", "-m", "any", "--messaging-delete-sms=%s" % message["path"]], timeout=8)
            if rc:
                raise RuntimeError(out[-120:] or "gagal menghapus SMS")

        def done(_):
            invalidate_cache(a, "_sms_cache")      # muat ulang daftar
            a.toast("SMS dihapus", "good")

        a.pop()                          # tutup tampilan pesan
        a.job("Menghapus SMS", fn, then=done)

    def actions(a):
        a.push(MenuScreen("SMS dari %s" % message["number"][:20], lambda a: [
            Item("Balas", lambda a: (a.pop(), sms_compose(a, message["number"]))),
            Item("Hapus dari modem", lambda a: (a.pop(), confirm(a, "Hapus SMS ini dari modem?",
                                                                 lambda: delete(a))), danger=True),
        ]))

    app.push(TextView("SMS", lines, ok_label="Balas/Hapus", on_ok=actions))


def sms_history_path():
    return smsutil.history_path(RUN)


def sms_send(app, number, text):
    """Kirim SMS (dipanggil di thread job atau thread koneksi); dicatat di riwayat terkirim."""
    number, text = smsutil.normalize_number(number), smsutil.clean_text(text)
    try:
        if app.demo:
            time.sleep(1)
        else:
            smsutil.send(number, text)
    except smsutil.SMSError as error:
        smsutil.record(sms_history_path(), number, text, False, str(error))
        raise
    smsutil.record(sms_history_path(), number, text, True)
    app.log("SMS terkirim ke %s (%d karakter)" % (number, len(text)))
    return number


def sms_compose(app, number=""):
    def got_number(value):
        try:
            value = smsutil.normalize_number(value)
        except smsutil.SMSError as error:
            app.toast(str(error), "bad", 5)
            return
        app.push(EditScreen("SMS ke %s" % value, "", lambda text: send(value, text), None, 300,
                            "Tulis pesan (maks. 300 karakter dari TUI)"))

    def send(value, text):
        try:
            text = smsutil.clean_text(text)
        except smsutil.SMSError as error:
            app.toast(str(error), "bad", 5)
            return
        confirm(app, "Kirim SMS ke %s (%d karakter, %d SMS)?" % (value, len(text), smsutil.segments(text)),
                lambda: app.job("Mengirim SMS", lambda: sms_send(app, value, text),
                                then=lambda n: app.toast("SMS terkirim ke %s" % n, "good", 5)))

    if number and smsutil.NUMBER_RE.match(re.sub(r"[\s\-().]", "", number)):
        got_number(number)
    else:
        app.push(EditScreen("Nomor tujuan", "", got_number, None, 20, "Contoh: 0812xxxxxxx atau +62812xxxxxxx"))


def sms_menu(app):
    def build(a):
        cache = request_cached_data(a, "_sms_cache", lambda: fetch_sms_inbox(a), max_age=15)
        items = [Item("Tulis SMS baru", lambda a: sms_compose(a), value="",
                      desc="Kirim SMS lewat modem LTE"),
                 Item("Terkirim", lambda a: a.push(TextView("SMS terkirim", [
                     "%s %s %s: %s" % ("OK " if h["ok"] else "ERR", h["time"][5:16].replace("T", " "),
                                       h["number"], " ".join(h["text"].split())[:60])
                     for h in smsutil.load_history(sms_history_path())] or ["(belum ada)"])), value=""),
                 Item("Muat ulang", lambda a: invalidate_cache(a, "_sms_cache"), value="")]
        if cache is None:
            return items + [Item("Membaca SMS dari modem...", lambda a: None, enabled=False)]
        if cache[1] != 0:
            return items + [Item("Gagal membaca SMS", lambda a: None, enabled=False),
                            Item(str(cache[2])[:60], lambda a: None, enabled=False)]
        messages = cache[2]
        if not messages:
            return items + [Item("(inbox kosong)", lambda a: None, enabled=False)]
        seen = sms_seen(a)
        for message in messages:
            new = sms_key(message) not in seen
            preview = " ".join(message["text"].split())[:28]
            items.append(Item(("* " if new else "  ") + message["number"][:18],
                              lambda a, m=message: sms_view(a, m),
                              value="%s %s" % (sms_time(message["timestamp"]), preview)))
        return items
    return MenuScreen("Inbox SMS", build)


def lte_menu(app):
    def lte_info(a):
        cache = request_cached_data(a, "_lte_cache", fetch_lte_data)
        if cache is None:
            return ["Membaca status modem..."]
        _, rc, out = cache
        if rc != 0:
            return ["Status modem gagal:", out] if out else ["Modem tidak ditemukan"]
        lines = []
        for key in ("state:", "access tech:", "signal quality:", "power state:", "model:", "manufacturer:"):
            for l in out.splitlines():
                if key in l:
                    lines.append(l.strip())
        return lines or ["(tidak ada info)"]

    def build(a):
        items = [Item("LTE status", lambda a: a.push(TextView("LTE", lte_info)), value=lambda a: "info")]
        return items
    return MenuScreen("LTE", build)


def gps_menu(app):
    def gps_info(a):
        if not GPS_ENABLED:
            return ["GPS dinonaktifkan oleh GPS_ENABLED di .env"]
        cache = request_cached_data(a, "_gps_menu_cache", lambda: fetch_gps_menu(a))
        if cache is None:
            lines = ["Mengambil data GPS..."]
        else:
            _, rc, output = cache
            if rc == 0:
                lines = output.splitlines()[:10] or ["(tidak ada data GPS)"]
            else:
                lines = ["GPS tidak tersedia", output] if output else ["GPS tidak tersedia"]
        recorder = getattr(a, "gps_recorder", None)
        if recorder:
            lines += ["", "Penyimpanan Redis: %s" % recorder.state]
            if recorder.last_saved:
                lines.append("Terakhir disimpan: %s" % time.strftime("%H:%M:%S", time.localtime(recorder.last_saved)))
        elif not REDIS_URL:
            lines += ["", "Penyimpanan Redis: dinonaktifkan (.env)"]
        return lines

    def build(a):
        items = [
            Item("GPS", lambda a: a.push(TextView("GPS", gps_info)), value=lambda a: "info"),
            Item("Peta terminal (lintasan lokal)", lambda a: a.push(TerminalMapScreen()),
                 value=lambda a: "aktif" if GPS_ENABLED else "GPS OFF"),
        ]
        return items
    return MenuScreen("GPS", build)

def dashboard_menu(app):
    pid_path = os.path.join("/tmp", "pocotui-web-dashboard-%d.pid" % os.getuid())
    port = os.environ.get("DASHBOARD_PORT", "7890")
    host = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
    systemd_unit = "/etc/systemd/system/pocotui-dashboard.service"
    openrc_service = "/etc/init.d/pocotui-dashboard"

    def service_manager():
        if os.path.isfile(systemd_unit) and which("systemctl"):
            return "systemctl"
        if os.path.isfile(openrc_service) and which("rc-service"):
            return "rc-service"
        return None

    def dashboard_pid():
        try:
            pid = int(rd(pid_path))
            command_line = rd("/proc/%d/cmdline" % pid)
            if "dashboard_streamlit.py" in command_line:
                return pid
        except (OSError, ValueError):
            pass
        try:
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                command_line = rd("/proc/%s/cmdline" % entry)
                if "streamlit" in command_line and "dashboard_streamlit.py" in command_line:
                    return int(entry)
        except OSError:
            pass
        return None

    def start(a):
        if dashboard_pid():
            a.toast("Web dashboard sudah berjalan", "info")
            return
        try:
            address = ipaddress.ip_address(host)
            local_only = address.is_loopback
        except ValueError:
            local_only = host.lower() == "localhost"
        if not local_only and not (
                os.environ.get("DASHBOARD_PASSWORD")
                and os.environ.get("DASHBOARD_TLS_CERT")
                and os.environ.get("DASHBOARD_TLS_KEY")):
            a.toast("Akses jaringan memerlukan password dan sertifikat TLS di .env", "bad", 8)
            return
        manager = service_manager()
        if manager:
            service = ["systemctl", "start", "pocotui-dashboard.service"] if manager == "systemctl" else [
                "rc-service", "pocotui-dashboard", "start"]

            def start_service():
                rc, output = sh(service, timeout=15)
                if rc:
                    raise RuntimeError(output.strip() or "gagal menjalankan service dashboard")

            a.job("Menyalakan service web dashboard", start_service,
                  then=lambda _: a.toast("Dashboard aktif di port %s" % port, "good"))
            return
        if not which("streamlit"):
            require_deps(a, "dashboard", lambda: start(a) if which("streamlit") else None)
            return
        script = script_path("pocotui_dashboard.py")
        log_path = os.path.join(RUN, "dashboard.log")

        def launch():
            log_file = open(log_path, "a", encoding="utf-8")
            env = os.environ.copy()
            env["POCOTUI_CONFIG"] = a.cfg.path
            try:
                process = subprocess.Popen(
                    [sys.executable, script],
                    stdin=subprocess.DEVNULL, stdout=log_file, stderr=subprocess.STDOUT,
                    start_new_session=True, close_fds=True, env=env,
                    cwd=os.path.dirname(script))
            finally:
                log_file.close()
            time.sleep(0.3)
            if process.poll() is not None:
                raise RuntimeError("dashboard gagal start; periksa %s" % log_path)
            write_private(pid_path, str(process.pid), mode=0o644)

        a.job("Menyalakan web dashboard", launch,
              then=lambda _: a.toast("Dashboard aktif di port %s" % port, "good"))

    def stop(a):
        pid = dashboard_pid()
        if not pid:
            a.toast("Proses dashboard tidak ditemukan", "warn")
            return
        manager = service_manager()
        if manager:
            service = ["systemctl", "stop", "pocotui-dashboard.service"] if manager == "systemctl" else [
                "rc-service", "pocotui-dashboard", "stop"]

            def stop_service():
                rc, output = sh(service, timeout=15)
                if rc:
                    raise RuntimeError(output.strip() or "gagal menghentikan service dashboard")

            a.job("Menghentikan service web dashboard", stop_service,
                  then=lambda _: a.toast("Dashboard dihentikan", "good"))
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            a.toast("Dashboard sudah berhenti", "warn")
        except PermissionError as error:
            a.toast("Tidak bisa menghentikan dashboard: %s" % error, "bad", 6)
        else:
            try:
                os.remove(pid_path)
            except FileNotFoundError:
                pass
            a.toast("Dashboard dihentikan", "good")

    def build(a):
        running = bool(dashboard_pid())
        address = host if host in ("127.0.0.1", "::1", "localhost") else "<IP-perangkat>"
        items = [
            Item("Status", lambda a: None, value=lambda a: "berjalan" if running else "mati"),
            Item("Port", lambda a: None, value=lambda a: port),
        ]
        if running:
            items.append(Item("Hentikan dashboard", stop, value=""))
        else:
            items.append(Item("Jalankan dashboard", start, value=""))
        scheme = "https" if os.environ.get("DASHBOARD_TLS_CERT") else "http"
        items.append(Item("Alamat", lambda a: None, value=lambda a: "%s://%s:%s" % (scheme, address, port)))
        items.append(Item("Info akses", lambda a: a.push(TextView(
            "Akses web dashboard",
            ["", "  Bind: %s" % host, "  Port: %s" % port,
             "  Akses jaringan memakai HTTPS + password dashboard.",
             "  Self-signed certificate mungkin perlu dipercaya pada klien.",
             "  Log: %s" % os.path.join(RUN, "dashboard.log")]))))
        return items
    return MenuScreen("Web Dashboard", build)


def camera_credentials(app):
    """User/password webcam: pengaturan TUI (config.json) menimpa .env."""
    user = app.cfg["camera_user"] or os.environ.get("CAMERA_USER", "").strip() or "camera"
    password = app.cfg["camera_password"] or os.environ.get("CAMERA_PASSWORD", "")
    return user, password


def val_camera_user(t):
    if not t:
        return None                       # kosong = kembali ke .env / "camera"
    if ":" in t or not re.fullmatch(r"[A-Za-z0-9._@-]{1,32}", t):
        return "Username 1-32 karakter: huruf, angka, . _ @ - (tanpa ':')"
    return None


def val_camera_password(t):
    if not t:
        return None                       # kosong = kembali ke .env
    if len(t) < 8 or any(ord(ch) < 33 or ord(ch) > 126 for ch in t):
        return "Password minimal 8 karakter ASCII tanpa spasi"
    return None


def camera_backend_ready():
    """Kamera bisa jalan lewat ffmpeg (V4L2) atau GStreamer (libcamera); salah satu cukup."""
    return bool(which("ffmpeg") or which("gst-launch-1.0"))


def camera_pid_path():
    return os.path.join(RUN, "camera.pid")


def camera_pid():
    pid_path = camera_pid_path()
    try:
        pid = int(rd(pid_path))
        command_line = rd("/proc/%d/cmdline" % pid)
        return pid if "camera_stream.py" in command_line else None
    except (OSError, ValueError):
        return None

def camera_start(a):
    pid_path = camera_pid_path()
    host = os.environ.get("CAMERA_HOST", "127.0.0.1")
    port = os.environ.get("CAMERA_PORT", "8090")
    if camera_pid():
        a.toast("Camera stream sudah berjalan", "info")
        return
    try:
        address = ipaddress.ip_address(host)
        local_only = address.is_loopback
    except ValueError:
        local_only = host.lower() == "localhost"
    if not local_only and not (
            camera_credentials(a)[1]
            and os.environ.get("CAMERA_TLS_CERT")
            and os.environ.get("CAMERA_TLS_KEY")):
        a.toast("Akses kamera jaringan perlu password (menu ini) dan TLS di .env", "bad", 8)
        return
    if not camera_backend_ready():
        require_deps(a, "camera", lambda: camera_start(a) if camera_backend_ready() else None)
        return
    script = script_path("camera_stream.py")

    def launch():
        env = os.environ.copy()
        env["CAMERA_PID_FILE"] = pid_path
        env["CAMERA_USER"], env["CAMERA_PASSWORD"] = camera_credentials(a)
        c = a.cfg
        if c["camera_backend"] != "auto":
            env["CAMERA_BACKEND"] = c["camera_backend"]
        width, height = c["camera_resolution"].split("x")
        env.update(CAMERA_ROTATE=str(c["camera_rotate"]), CAMERA_HFLIP="1" if c["camera_hflip"] else "0",
                   CAMERA_WIDTH=width, CAMERA_HEIGHT=height, CAMERA_BRIGHTNESS=str(c["camera_brightness"]),
                   CAMERA_CONTRAST=str(c["camera_contrast"]), CAMERA_SATURATION=str(c["camera_saturation"]),
                   CAMERA_FPS=str(c["camera_fps"]), CAMERA_QUALITY=str(CAMERA_QUALITY.get(c["camera_quality"], 8)),
                   CAMERA_MOTION="1" if c["cctv_motion"] else "0", CCTV_SENSITIVITY=c["cctv_sensitivity"],
                   CCTV_NOTIFY="1" if c["cctv_notify"] else "0")
        if c["camera_name"]:
            env["CAMERA_LIBCAMERA_NAME"] = c["camera_name"]
        with open(os.path.join(RUN, "camera.log"), "a", encoding="utf-8") as log_file:
            process = subprocess.Popen(
                [sys.executable, script], stdin=subprocess.DEVNULL,
                stdout=log_file, stderr=subprocess.STDOUT,
                start_new_session=True, close_fds=True, env=env,
                cwd=os.path.dirname(script))
        time.sleep(0.3)
        if process.poll() is not None:
            raise RuntimeError("camera server gagal start; periksa %s" % os.path.join(RUN, "camera.log"))

    a.job("Menyalakan camera stream", launch,
          then=lambda _: a.toast("Camera stream aktif di port %s" % port, "good"))

def camera_stop(a):
    pid = camera_pid()
    if not pid:
        a.toast("Proses camera stream tidak ditemukan", "warn")
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        a.toast("Camera stream sudah berhenti", "warn")
    except PermissionError as error:
        a.toast("Tidak bisa menghentikan camera stream: %s" % error, "bad", 6)
    else:
        a.toast("Camera stream dihentikan", "good")



def camera_menu(app):
    pid_path = os.path.join(RUN, "camera.pid")
    host = os.environ.get("CAMERA_HOST", "127.0.0.1")
    port = os.environ.get("CAMERA_PORT", "8090")

    start, stop = camera_start, camera_stop

    def apply_credentials(a):
        # Server yang sedang jalan memakai kredensial lama: mulai ulang agar langsung berlaku.
        if camera_pid():
            stop(a)
            for _ in range(30):              # tunggu proses lama benar-benar berhenti
                if not camera_pid():
                    break
                time.sleep(0.1)
            start(a)
        else:
            a.toast("Kredensial webcam disimpan", "good")

    def set_credential(a, key, title, validate, note):
        def done(value):
            a.cfg[key] = value
            a.cfg.save()
            apply_credentials(a)
        current = a.cfg[key] if key == "camera_user" else ""
        a.push(EditScreen(title, current, done, validate, 32 if key == "camera_user" else 63, note))

    def password_label(a):
        if a.cfg["camera_password"]:
            return "diatur (TUI)"
        return "dari .env" if os.environ.get("CAMERA_PASSWORD") else "BELUM ADA"

    def build(a):
        running = bool(camera_pid())
        display_host = host if host in ("127.0.0.1", "::1", "localhost") else "<IP-perangkat>"
        scheme = "https" if os.environ.get("CAMERA_TLS_CERT") else "http"
        items = [
            Item("Status server", lambda a: None, value=lambda a: "berjalan" if running else "mati"),
            Item("Device V4L2", lambda a: None, value=lambda a: os.environ.get("CAMERA_DEVICE", "/dev/video0")),
            Item("Port", lambda a: None, value=lambda a: port),
        ]
        if running:
            items.append(Item("Hentikan camera stream", stop, value=""))
        else:
            items.append(Item("Jalankan camera stream", start, value=""))
        def set_camera(key, label, options):
            a.push(chooser(a, label, options, a.cfg[key],
                           lambda v: (set_cfg(a, key, v, note=False), camera_restart_later(a))))
        items.append(Item("Rotasi", lambda a: set_camera("camera_rotate", "Rotasi gambar", [
            ("0° (landscape)", 0), ("90° (portrait)", 90), ("180°", 180), ("270° (portrait)", 270)]),
            value=lambda a: "%d°" % a.cfg["camera_rotate"]))
        items.append(Item("Resolusi", lambda a: set_camera("camera_resolution", "Resolusi",
                                                           [(r, r) for r in CAMERA_RESOLUTIONS]),
                          value=lambda a: a.cfg["camera_resolution"]))
        items.append(Item("Backend", lambda a: set_camera("camera_backend", "Backend kamera", [
            ("Otomatis (libcamera lalu V4L2)", "auto"), ("libcamera (kamera HP)", "libcamera"),
            ("V4L2 / ffmpeg (webcam UVC)", "v4l2")]), value=lambda a: a.cfg["camera_backend"],
            desc="Gambar magenta bergaris = data RAW tanpa ISP: pakai libcamera"))
        items.append(Item("Alamat viewer", lambda a: None,
                          value=lambda a: "%s://%s:%s" % (scheme, display_host, port)))
        items.append(Item("Username viewer", lambda a: set_credential(
            a, "camera_user", "Username webcam", val_camera_user, "Kosong = pakai .env / 'camera'"),
            value=lambda a: camera_credentials(a)[0]))
        items.append(Item("Password viewer", lambda a: set_credential(
            a, "camera_password", "Password webcam", val_camera_password,
            "Min. 8 karakter. Kosong = pakai CAMERA_PASSWORD di .env"),
            value=password_label))
        if a.cfg["camera_password"] or a.cfg["camera_user"]:
            items.append(Item("Hapus kredensial TUI (pakai .env)", lambda a: confirm(
                a, "Kembali ke user/password dari .env?",
                lambda: (a.cfg.__setitem__("camera_user", ""), a.cfg.__setitem__("camera_password", ""),
                         a.cfg.save(), apply_credentials(a))), value=""))
        items.append(Item("Info kamera", lambda a: a.push(TextView(
            "Webcam / CCTV portabel",
            ["", "  Video MJPEG on-demand; tidak merekam otomatis.",
             "  Viewer: %s://%s:%s/" % (scheme, display_host, port),
             "  Banyak viewer sekaligus; kamera mati saat tidak ditonton.",
             "  Kamera memakai baterai dan dapat menjadi panas.",
             "  Kamera V4L2 dan ffmpeg harus tersedia.",
             "  Login viewer: username %s + password." % camera_credentials(a)[0],
             "  Akses non-localhost wajib password + HTTPS.",
             "  Log: %s" % os.path.join(RUN, "camera.log")]))))
        return items

    return MenuScreen("Webcam / CCTV", build)


# ----------------------------------------------------------------------------
# Update program
# ----------------------------------------------------------------------------
UPDATE_LOG = "/var/log/pocotui-update.log"


def find_updater():
    """Perintah auto-update yang dipasang `install.sh --auto-update` (None bila belum)."""
    path = which("pocotui-update")
    if path:
        return [path]
    if os.path.isfile("/opt/pocotui/update.sh"):
        return ["/opt/pocotui/update.sh"]
    return None


def auto_update_run(app):
    """Pemeriksaan berkala: pasang update bila ada; TUI restart sendiri lewat penanda restart.
    update.sh memakai flock, jadi aman bila timer/cron sistem juga berjalan."""
    updater = find_updater()
    if not updater:
        return
    app.auto_update_running = True

    def run():
        try:
            rc, out = sh_group(updater, timeout=1600)
            if rc:
                app.log("auto-update gagal: %s" % (out.splitlines()[-1][-120:] if out else rc))
            elif "update selesai" in out:
                app.log("auto-update: versi baru terpasang; TUI akan dimulai ulang")
                app.post(lambda: request_update_restart(app))
                app.notifier.notify("update", "✅ Versi baru terpasang; program dimulai ulang.",
                                    app.cfg["notify_telegram"])
        finally:
            app.auto_update_running = False
    threading.Thread(target=run, daemon=True).start()


def restart_flag_path():
    return os.path.join(RUN, "restart-requested")


def request_update_restart(app):
    """Tandai bahwa versi baru terpasang; TUI memulai ulang dirinya begitu tidak sibuk."""
    if app.demo:
        return                               # update palsu di mode demo: jangan restart
    try:
        write_private(restart_flag_path(), str(int(time.time())))
    except OSError:
        pass


def check_update_restart(app):
    """Dipanggil dari tick: update OTA (update.sh/menu/web) menulis penanda restart-requested."""
    now = time.monotonic()
    if now - getattr(app, "_restart_check_at", 0) < 2:
        return
    app._restart_check_at = now
    if not os.path.exists(restart_flag_path()):
        return
    blocker = restart_blocker(app)
    if blocker:
        if not getattr(app, "_restart_wait_logged", False):
            app._restart_wait_logged = True
            app.log("versi baru terpasang; mulai ulang TUI menunggu (%s)" % blocker)
        return
    try:
        os.unlink(restart_flag_path())
    except OSError:
        return
    app.log("versi baru terpasang; TUI dimulai ulang otomatis")
    app.restart_requested = True
    app.running = False


def update_menu(app):
    state = {"result": None}

    def run_updater(a, args, label, timeout):
        updater = find_updater()

        def fn():
            if a.demo:
                time.sleep(1)
                return "(demo) Sudah versi terbaru." if args else "(demo) update selesai"
            rc, out = sh_group(updater + args, timeout=timeout)
            if rc == 124:
                raise RuntimeError("update melebihi batas waktu; lihat %s" % UPDATE_LOG)
            if rc:
                raise RuntimeError(out.splitlines()[-1][-120:] if out else "update gagal")
            return out or "(tidak ada keluaran)"

        def done(out):
            state["result"] = out
            a.push(TextView(label, out.splitlines() or ["(kosong)"]))
            if "update selesai" in out:
                request_update_restart(a)
                a.toast("Update terpasang; TUI dimulai ulang otomatis ke versi baru", "good", 8)

        a.job(label, fn, then=done)

    def restart(a):
        blocker = restart_blocker(a)
        if blocker:
            a.toast("Belum bisa mulai ulang: %s" % blocker, "warn", 5)
            return
        a.restart_requested = True       # main() menjalankan ulang TUI setelah curses ditutup
        a.running = False

    def log_lines(a):
        if a.demo:
            return ["(demo) belum ada riwayat update"]
        return tail_lines(UPDATE_LOG, 80) or ["(belum ada riwayat update di %s)" % UPDATE_LOG]

    def last_update(a):
        for line in reversed(log_lines(a)):
            if "update selesai" in line:
                return line[:16]
        return "-"

    def build(a):
        if not find_updater() and not a.demo:
            return [
                Item("Auto-update belum dipasang", lambda a: None, enabled=False),
                Item("Cara mengaktifkan", lambda a: a.push(TextView("Update POCO-TUI", [
                    "", "  Dari folder clone Git POCO-TUI jalankan:",
                    "", "    sudo ./install.sh --auto-update", "",
                    "  Setelah itu menu ini bisa mengecek dan",
                    "  memasang update, dan perangkat memeriksa",
                    "  update otomatis tiap jam."]))),
                Item("Versi terpasang", lambda a: None, value=VERSION),
            ]
        items = [
            Item("Update otomatis berkala", lambda a: toggle(a, "auto_update", note=False),
                 value="ON (tiap jam)" if a.cfg["auto_update"] else "mati",
                 desc="Cek & pasang update tiap jam, lalu program dimulai ulang"),
            Item("Cek update", lambda a: run_updater(a, ["--check"], "Cek update", 240)),
            Item("Update sekarang", lambda a: confirm(
                a, "Pasang update sekarang? (hotspot tetap jalan)",
                lambda: run_updater(a, [], "Update POCO-TUI", 1600))),
            Item("Hentikan update yang macet", lambda a: confirm(
                a, "Hentikan proses update yang sedang berjalan/macet?",
                lambda: a.job("Menghentikan update", updater_unstick,
                              then=lambda n: a.toast("Update dihentikan (%d proses)" % n if n else
                                                     "Tidak ada update berjalan", "good", 5))),
                 desc="Bila muncul 'update lain sedang berjalan' terus-menerus"),
        ]
        if state["result"] and "update selesai" in state["result"]:
            items.append(Item("Mulai ulang TUI (pakai versi baru)", restart, value=""))
        items += [
            Item("Riwayat update", lambda a: a.push(TextView("Riwayat update", log_lines, follow=True))),
            Item("Update terakhir", lambda a: None, value=last_update),
            Item("Versi terpasang", lambda a: None, value=VERSION),
        ]
        return items

    return MenuScreen("Update POCO-TUI", build)


# ----------------------------------------------------------------------------
# Dependensi fitur: dipasang otomatis (dengan konfirmasi) saat fitur dipakai
# ----------------------------------------------------------------------------
# cmds: tiap grup cukup salah satu perintah tersedia. apk/apt: nama paket. pip: paket Python.
DEPENDENCIES = {
    "kiosk": {"label": "mode kiosk", "size": "bisa ratusan MB",
              "cmds": [["sway"], ["chromium", "chromium-browser", "firefox", "firefox-esr"],
                       ["seatd", "seatd-launch"], ["wvkbd-mobintl", "wvkbd-deskintl", "wvkbd"]],
              "apk": ["sway", "wvkbd-mobintl", "chromium", "font-noto", "seatd", "ttyd"],
              "apt": ["sway", "wvkbd", "chromium", "fonts-noto-core", "seatd", "ttyd"]},
    "dashboard": {"label": "web dashboard (Streamlit)", "size": "puluhan MB",
                  "cmds": [["streamlit"]], "apk": ["py3-pip"], "apt": ["python3-pip"],
                  "pip": ["streamlit"]},
    "camera": {"label": "webcam", "cmds": [["ffmpeg"], ["gst-launch-1.0"]],
               "apk": ["ffmpeg", "gstreamer-tools", "gst-plugins-base", "gst-plugins-good", "libcamera-gstreamer",
                       "libcamera-tools", "py3-pillow"],
               "apt": ["ffmpeg", "gstreamer1.0-tools", "gstreamer1.0-plugins-base", "gstreamer1.0-plugins-good",
                       "gstreamer1.0-libcamera", "libcamera-tools", "python3-pil"]},
    "qr": {"label": "kode QR", "cmds": [["qrencode"]], "apk": ["libqrencode-tools"], "apt": ["qrencode"]},
    "snort": {"label": "Snort", "cmds": [["snort"]], "apk": ["snort"], "apt": ["snort"]},
    "suricata": {"label": "Suricata", "cmds": [["suricata"]], "apk": ["suricata"], "apt": ["suricata"]},
    "tc": {"label": "batas kecepatan", "cmds": [["tc"]], "apk": ["iproute2-tc"], "apt": ["iproute2"]},
    "podman": {"label": "server & NAS (podman)", "size": "puluhan MB", "cmds": [["podman", "docker"]],
               "apk": ["podman"], "apt": ["podman"]},
    "tailscale": {"label": "akses jarak jauh (Tailscale)", "cmds": [["tailscale"]],
                  "apk": ["tailscale"], "apt": ["tailscale"]},
}


def missing_deps(name):
    return [group for group in DEPENDENCIES[name]["cmds"] if not any(which(cmd) for cmd in group)]


def package_manager():
    if which("apk"):
        return "apk"
    if which("apt-get"):
        return "apt"
    return None


def install_deps(name):
    """Pasang paket sebuah fitur. Dijalankan di thread job (bisa lama)."""
    dep, manager = DEPENDENCIES[name], package_manager()
    if os.geteuid() != 0:
        raise RuntimeError("butuh root untuk memasang paket")
    if not manager:
        raise RuntimeError("manajer paket tidak dikenal; pasang manual: %s"
                           % " ".join(dep.get("apk", [])))
    if manager == "apk":
        rc, out = sh(["apk", "add", "--no-cache"] + dep["apk"], timeout=900)
    else:
        sh(["apt-get", "update", "-qq"], timeout=300)
        rc, out = sh(["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "-qq"]
                     + dep["apt"], timeout=900)
    if rc:
        raise RuntimeError("gagal memasang paket: %s" % (out.splitlines()[-1][-100:] if out else rc))
    if dep.get("pip"):
        pip = [sys.executable, "-m", "pip", "install", "--prefer-binary"]
        rc, out = sh(pip + ["--break-system-packages"] + dep["pip"], timeout=1800)
        if rc and "no such option" in out:          # pip < 23.0.1 belum mengenal opsi ini
            rc, out = sh(pip + dep["pip"], timeout=1800)
        if rc:
            raise RuntimeError("gagal memasang %s lewat pip: %s"
                               % (" ".join(dep["pip"]), out.splitlines()[-1][-100:] if out else rc))
    left = missing_deps(name)
    if left:
        raise RuntimeError("masih kurang: %s" % ", ".join("/".join(g) for g in left))


def require_deps(app, name, then):
    """Jalankan then() bila dependensi lengkap; jika belum, tawarkan pemasangan otomatis."""
    if app.demo or not missing_deps(name):
        then()
        return
    dep = DEPENDENCIES[name]
    packages = dep.get("apk" if package_manager() != "apt" else "apt", []) + dep.get("pip", [])
    size = (", %s" % dep["size"]) if dep.get("size") else ""
    if dep.get("pip") and package_manager() == "apk":
        # musl: sebagian dependensi Streamlit (pyarrow) tidak punya wheel siap pakai.
        size += "; di postmarketOS bisa sangat lama/gagal"

    def go():
        app.job("Memasang paket %s" % dep["label"], lambda: install_deps(name),
                then=lambda _: (app.toast("Paket %s terpasang" % dep["label"], "good"), then()))
    confirm(app, "Pasang %s untuk %s? (butuh internet%s)" % (" ".join(packages), dep["label"], size), go)


def settings_menu(app):
    return MenuScreen("Pengaturan", lambda a: [
        Item("Hotspot / WiFi", lambda a: a.push(wifi_menu(a))),
        Item("Tampilan & daya", lambda a: a.push(display_menu(a))),
    ])


# ----------------------------------------------------------------------------
# USB installer disk (usb_installer.py)
# ----------------------------------------------------------------------------
USB_MODE_LABEL = {"disk": "USB disk (ISO hybrid, UEFI)", "cdrom": "CD-ROM"}


def usb_module():
    import usb_installer
    return usb_installer


def usb_status(app):
    if app.demo:
        return getattr(app, "_demo_usb", {"active": False})
    try:
        return usb_module().Gadget().status()
    except OSError as error:
        return {"active": False, "error": str(error)}


def usb_tracked(app, fn):
    """Catat hasil operasi USB agar dashboard tahu sukses/gagal (job async)."""
    def wrapped():
        try:
            return fn()
        except Exception as error:  # noqa
            app._usb_last = {"ok": False, "error": str(error)}
            raise
    return wrapped


def usb_attach(app, path, mode, then=None):
    def fn():
        if app.demo:
            time.sleep(0.5)
            app._demo_usb = {"active": True, "file": path, "mode": mode, "gadget": "demo"}
            return app._demo_usb
        return usb_module().Gadget().attach(path, mode)

    def done(status):
        app.log("USB installer aktif: %s (%s)" % (os.path.basename(status.get("file", "")), mode))
        app.toast("USB installer aktif: colokkan HP ke PC", "good", 6)
        app._usb_last = {"ok": True, "message": "ISO dipasang; colokkan HP ke PC lalu boot dari USB."}
        if then:
            then(status)
    app.job("Memasang ISO ke USB", usb_tracked(app, fn), then=done)


def usb_detach(app, then=None):
    def fn():
        if app.demo:
            app._demo_usb = {"active": False}
            return app._demo_usb
        return usb_module().Gadget().detach()

    def done(status):
        app.log("USB installer dilepas")
        app.toast("USB installer dilepas", "good")
        app._usb_last = {"ok": True, "message": "ISO dilepas dari USB."}
        if then:
            then(status)
    app.job("Melepas USB installer", usb_tracked(app, fn), then=done)


def usb_images(app):
    if app.demo:
        return [{"path": "/var/lib/pocotui/iso/debian-12-amd64-netinst.iso", "name": "debian-12-amd64-netinst.iso",
                 "size": 658505728, "mtime": 0},
                {"path": "/var/lib/pocotui/iso/ubuntu-24.04-desktop-amd64.iso",
                 "name": "ubuntu-24.04-desktop-amd64.iso", "size": 6114656256, "mtime": 0}]
    return usb_module().list_images()


def usb_menu(app):
    def pick_image(a):
        images = usb_images(a)
        if not images:
            a.push(TextView("USB installer", [
                "", "  Belum ada file ISO.", "",
                "  Salin file .iso ke salah satu folder:"] + [
                "    " + d for d in (usb_module().ISO_DIRS_DEFAULT if not os.environ.get("ISO_DIR")
                                     else [os.environ["ISO_DIR"]])] + [
                "", "  mis. dari PC:  scp file.iso root@<IP-HP>:/var/lib/pocotui/iso/"]))
            return
        options = [("%s (%s)" % (i["name"], usb_module().human_size(i["size"])), i["path"]) for i in images]
        a.push(chooser(a, "Pilih ISO", options, None, lambda path: pick_mode(a, path)))

    def pick_mode(a, path):
        a.push(chooser(a, "Tampil di PC sebagai", [
            ("USB disk: ISO hybrid modern (Ubuntu, Fedora, Debian), UEFI", "disk"),
            ("CD-ROM: ISO klasik / installer lama", "cdrom")], None,
            lambda mode: usb_attach(a, path, mode, then=lambda _: a.pop_to_root_menu())))

    def build(a):
        status = usb_status(a)
        items = [Item("Status", lambda a: None, value=lambda a: (
            "AKTIF %s" % USB_MODE_LABEL.get(status.get("mode"), "") if status.get("active") else "mati"))]
        if status.get("active"):
            items.append(Item("ISO", lambda a: None, value=os.path.basename(status.get("file", ""))))
            items.append(Item("Ganti ISO", pick_image))
            items.append(Item("Lepas dari USB", lambda a: confirm(
                a, "Lepas ISO? (pastikan PC tidak sedang membacanya)", lambda: usb_detach(a)), danger=True))
        else:
            items.append(Item("Pilih ISO & aktifkan", pick_image))
        if status.get("error"):
            items.append(Item("Error", lambda a: None, value=status["error"][:40]))
        items.append(Item("Bantuan", lambda a: a.push(TextView("USB installer disk", [
            "", "  HP tampil di PC sebagai flashdisk/CD berisi ISO.",
            "  Colokkan kabel USB, lalu boot PC dari USB.", "",
            "  USB disk: untuk ISO hybrid modern & UEFI.",
            "  CD-ROM : untuk ISO klasik (El Torito).", "",
            "  ISO hanya-baca; PC tidak bisa mengubahnya.",
            "  Jaringan USB (SSH lewat kabel) putus sebentar",
            "  saat ISO dipasang/dilepas.",
            "  Folder ISO: /var/lib/pocotui/iso (ubah: ISO_DIR)"]))))
        return items
    return MenuScreen("USB installer (ISO)", build)


# ----------------------------------------------------------------------------
# Keyboard & mouse USB (usb_hid.py)
# ----------------------------------------------------------------------------
def hid_module():
    import usb_hid
    return usb_hid


def hid_status(app):
    if app.demo:
        return getattr(app, "_demo_hid", {"active": False})
    try:
        return hid_module().HID().status()
    except OSError as error:
        return {"active": False, "error": str(error)}


def hid_toggle(app, enable):
    def fn():
        if app.demo:
            app._demo_hid = {"active": enable, "bound": enable}
            return app._demo_hid
        hid = hid_module().HID()
        return hid.enable() if enable else hid.disable()

    def done(_):
        app.log("keyboard & mouse USB %s" % ("aktif" if enable else "dimatikan"))
        app.toast("Keyboard & mouse USB %s" % ("aktif: colokkan ke PC" if enable else "dimatikan"), "good", 5)
    app.job("%s keyboard & mouse USB" % ("Mengaktifkan" if enable else "Mematikan"), fn, then=done)


def hid_send(app, kind, **args):
    """Kirim input ke PC. Dipakai TUI (lewat job) dan kanal kontrol (thread koneksi)."""
    if app.demo:
        app.log("(demo) HID %s %s" % (kind, args))
        return
    hid = hid_module().HID()
    if kind == "type":
        hid.type_text(args["text"])
    elif kind == "key":
        hid.key(args["combo"])
    elif kind == "mouse":
        hid.mouse(dx=args.get("dx", 0), dy=args.get("dy", 0), wheel=args.get("wheel", 0))
    elif kind == "click":
        hid.click(args.get("button", "left"), double=bool(args.get("double")))
    else:
        raise ValueError("jenis input tidak dikenal")


HID_QUICK_KEYS = [("Enter", "enter"), ("Esc", "esc"), ("Tab", "tab"), ("Spasi", "space"),
                  ("Ctrl+Alt+Del", "ctrl+alt+del"), ("Alt+Tab", "alt+tab"), ("Win/Super", "win"),
                  ("Atas", "up"), ("Bawah", "down"), ("Kiri", "left"), ("Kanan", "right"),
                  ("F2 (BIOS)", "f2"), ("F12 (menu boot)", "f12"), ("Del (BIOS)", "del")]


def hid_menu(app):
    def send_key(a, combo):
        a.job("Mengirim %s" % combo, lambda: hid_send(a, "key", combo=combo),
              then=lambda _: a.toast("Terkirim: %s" % combo, "good", 2))

    def type_text(a):
        a.push(EditScreen("Ketik ke PC", "", lambda text: a.job(
            "Mengetik ke PC", lambda: hid_send(a, "type", text=text),
            then=lambda _: a.toast("Teks terkirim", "good", 2)), None, 200,
            "Teks dikirim sebagai ketikan keyboard (tata letak US)"))

    def build(a):
        status = hid_status(a)
        items = [Item("Status", lambda a: None, value=lambda a: "AKTIF" if status.get("active") else "mati")]
        if not status.get("active"):
            items.append(Item("Aktifkan keyboard & mouse", lambda a: hid_toggle(a, True),
                              desc="HP tampil di PC sebagai keyboard + mouse USB"))
        else:
            items.append(Item("Ketik teks ke PC", type_text, desc="Ketik dengan tombol HP, kirim sebagai ketikan"))
            items.append(Section("Tombol cepat"))
            for label, combo in HID_QUICK_KEYS:
                items.append(Item(label, lambda a, c=combo: send_key(a, c)))
            items.append(Section("Lainnya"))
            items.append(Item("Matikan keyboard & mouse", lambda a: hid_toggle(a, False), danger=True))
        items.append(Item("Bantuan", lambda a: a.push(TextView("Keyboard & mouse USB", [
            "", "  HP tampil di PC sebagai keyboard & mouse USB",
            "  standar (berfungsi juga di BIOS/UEFI).", "",
            "  Kendali lengkap (teks, tombol, mouse):",
            "  dashboard web > Pengaturan > Keyboard & mouse",
            "  atau bot Telegram: /type, /key, /mouse.", "",
            "  Jaringan USB (SSH lewat kabel) putus sebentar",
            "  saat diaktifkan/dimatikan."]))))
        return items
    return MenuScreen("Keyboard & mouse USB", build)


def services_menu(app):
    return MenuScreen("Monitoring & layanan", lambda a: [
        Item("Snort", lambda a: a.push(snort_menu(a))),
        Item("Suricata", lambda a: a.push(suricata_menu(a))),
        Item("LTE", lambda a: a.push(lte_menu(a))),
        Item("Inbox SMS", lambda a: a.push(sms_menu(a))),
        Item("GPS", lambda a: a.push(gps_menu(a))),
        Item("Web dashboard", lambda a: a.push(dashboard_menu(a))),
        Item("Webcam / CCTV", lambda a: a.push(camera_menu(a))),
        Item("USB installer (ISO)", lambda a: a.push(usb_menu(a))),
        Item("Keyboard & mouse USB", lambda a: a.push(hid_menu(a))),
    ])


def sms_value(app):
    unread = sms_unread_count(app)
    return "%d baru" % unread if unread else ""


# ----------------------------------------------------------------------------
# Multi-guna: smart router, server & NAS, monitoring & akses jarak jauh
# ----------------------------------------------------------------------------
def multiguna_tick(app):
    """Tiap 30 dtk (thread latar): pemakaian data, batas kecepatan, notifikasi."""
    try:
        data = app.stats.d or {}
        upif = app.hs.active_upstream or data.get("upif")
        counters = net_counters().get(upif) if upif else None
        app.usage.update(upif if counters else None, *(counters or (0, 0)))
        clients = [c for c in (data.get("clients") or []) if isinstance(c, dict)]
        if app.hs.state == "on" and app.hs.ap and not app.demo:
            try:
                applied = app.limiter.sync(app.hs.ap, app.cfg["speed_limits"], clients)
                if applied is not None and applied:
                    app.log("batas kecepatan diterapkan: %d klien" % len(applied))
            except RuntimeError as error:
                app.log("ERR batas kecepatan: %s" % error)
        if not app.demo:
            try:
                app.charge_status = app.charger.apply(app.cfg["charge_limit"], (data.get("bat") or {}).get("pct"))
            except OSError as error:
                app.charge_status = "gagal: %s" % error
        mg_notifications(app, data, clients)
        sms_notifications(app)
    except Exception as error:  # noqa
        app.log("ERR multi-guna: %s" % error)
    finally:
        app.mg_running = False


def mg_notifications(app, data, clients):
    enabled = app.cfg["notify_telegram"] and not app.demo
    notify = app.notifier.notify
    # Baterai lemah sudah diperingatkan bot Telegram (self_check): tidak diduplikasi di sini.
    if app.hs.state == "error":
        notify("hotspot", "⚠️ Hotspot error: %s" % (app.hs.error or "?"), enabled)
    macs = {c.get("mac").lower() for c in clients if c.get("mac")}
    known = set(app.cfg["known_macs"])
    if not known and macs and app.hs.state == "on":
        # Pertama kali: perangkat yang sudah tersambung dianggap milik sendiri.
        app.post(lambda m=sorted(macs): set_cfg(app, "known_macs", m, note=False))
        known = set(macs)
    if app.mg_seen is None or app.hs.state != "on":
        app.mg_seen = macs                     # awal/hotspot mati: jangan banjiri notifikasi
    else:
        for client in clients:
            mac = (client.get("mac") or "").lower()
            if not mac or mac in app.mg_seen:
                continue
            label = "%s (%s, %s)" % (client.get("name") or "tanpa nama", client.get("ip") or "-", mac)
            if mac not in known and app.cfg["alert_unknown"]:
                notify("unknown-" + mac, "🚨 Perangkat ASING terhubung: %s" % label, enabled, markup={
                    "inline_keyboard": [[{"text": "✅ Izinkan", "callback_data": "dev:allow:" + mac},
                                         {"text": "⛔ Blokir", "callback_data": "dev:block:" + mac}]]})
            else:
                notify("client-" + mac, "📱 Perangkat terhubung: %s" % label, enabled)
        app.mg_seen |= macs
    quota = app.cfg["data_quota_gb"]
    if quota:
        used = sum(app.usage.summary()["month"])
        month = time.strftime("%Y-%m")
        for pct in (100, 80):
            if used >= quota * pct / 100.0 * 1024 ** 3:
                if notify("quota%d-%s" % (pct, month), "📊 Pemakaian data bulan ini %s (%d%% dari kuota %d GB)."
                          % (mg.human_bytes(used), used * 100 // (quota * 1024 ** 3), quota), enabled):
                    app.notifier.sent["quota%d-%s" % (pct, month)] = float("inf")  # sekali per bulan
                break


def sms_pin(app):
    return app.cfg["sms_pin"] or os.environ.get("SMS_COMMAND_PIN", "").strip()


def sms_command_status(app):
    d = app.stats.d or {}
    bat = d.get("bat") or {}
    lte = ""
    try:
        _key, rc, out = fetch_lte_data()
        for line in out.splitlines() if not rc else []:
            if "signal quality" in line:
                lte = " Sinyal %s." % line.split(":", 1)[1].strip().split(" ")[0]
    except Exception:  # noqa
        pass
    return "POCO: hotspot %s, %d klien, baterai %s%% (%s), upstream %s.%s" % (
        {"on": "AKTIF", "off": "mati"}.get(app.hs.state, app.hs.state), len(d.get("clients") or []),
        bat.get("pct", "?"), bat.get("status", "?"), app.hs.active_upstream or d.get("upif") or "-", lte)


def sms_last_location(app):
    recorder = getattr(app, "gps_recorder", None)
    track = list(getattr(recorder, "track", []) or [])
    if not track:
        return "POCO: belum ada posisi GPS."
    p = track[-1]
    return "POCO: lokasi %.6f,%.6f (%s) https://www.openstreetmap.org/?mlat=%.6f&mlon=%.6f#map=17/%.6f/%.6f" % (
        p["latitude"], p["longitude"], p.get("timestamp", "")[:16], p["latitude"], p["longitude"],
        p["latitude"], p["longitude"])


def sms_run_command(app, message, command):
    """Jalankan perintah SMS dan balas ke pengirim. Dipanggil dari thread multi-guna."""
    app.log("perintah SMS %s dari %s" % (command, message["number"]))
    if command == "STATUS":
        reply = sms_command_status(app)
    elif command == "HOTSPOT ON":
        app.post(lambda: start_hotspot(app) if app.hs.state != "on" else None)
        reply = "POCO: menyalakan hotspot %s." % app.cfg["ssid"]
    elif command == "HOTSPOT OFF":
        app.post(lambda: stop_hotspot(app) if app.hs.state == "on" else None)
        reply = "POCO: mematikan hotspot."
    elif command == "LOKASI":
        reply = sms_last_location(app)
    elif command == "REBOOT":
        reply = "POCO: reboot dalam 10 detik."
        threading.Timer(10, lambda: sh(["sh", "-c", "sync; reboot"])).start()
    else:
        reply = "POCO perintah: " + ", ".join(devicecare.SMS_COMMANDS) + ". Format: POCO <PIN> <PERINTAH>"
    try:
        smsutil.send(message["number"], reply)
        smsutil.record(sms_history_path(), message["number"], reply, True)
    except smsutil.SMSError as error:
        app.log("ERR balasan SMS: %s" % error)
    # SMS perintah berisi PIN: hapus dari modem.
    sh(["mmcli", "-m", "any", "--messaging-delete-sms=%s" % message["path"]], timeout=8)
    app.notifier.notify("smscmd-" + sms_key(message), "📲 Perintah SMS %s dari %s dijalankan." % (
        command, message["number"]), app.cfg["notify_telegram"])


def sms_notifications(app):
    """Perintah lewat SMS + teruskan SMS masuk yang baru ke Telegram (sekali per pesan)."""
    commands = app.cfg["sms_commands"] and sms_pin(app)
    if app.demo or not (app.cfg["notify_telegram"] or commands) \
            or time.monotonic() < getattr(app, "_sms_notify_next", 0):
        return
    app._sms_notify_next = time.monotonic() + (20 if commands else 60)
    try:
        _rc, messages = fetch_sms_inbox(app)
    except Exception:  # noqa
        return
    keys = {sms_key(m) for m in messages}
    known = getattr(app, "_sms_notified", None)
    if known is None:                      # pertama kali: jangan kirim ulang SMS lama
        app._sms_notified = keys
        return
    owners = devicecare.owner_numbers(app.cfg["sms_owner"] or os.environ.get("SMS_OWNER", ""))
    for message in reversed(messages):
        if sms_key(message) in known:
            continue
        command = devicecare.parse_sms_command(message["text"], sms_pin(app)) if commands else None
        if command and (not owners or any(devicecare.same_number(message["number"], o) for o in owners)):
            sms_run_command(app, message, command)
        elif app.cfg["notify_telegram"]:
            app.notifier.notify("sms-" + sms_key(message), "✉️ SMS dari %s:\n%s" % (
                message["number"], message["text"][:1500]), True)
    app._sms_notified = known | keys


def mg_host(app):
    return app.hs.gw() if app.hs.state == "on" else "IP-HP"


def mg_apps(app, fresh=False):
    """Status container dari cache (podman lambat); disegarkan di latar."""
    states, error, at = app.mg_apps
    if fresh or time.monotonic() - at > 15:
        def refresh():
            app.mg_apps = mg.apps_status() + (time.monotonic(),)
        if fresh:
            refresh()
            states, error, _ = app.mg_apps
        else:
            app.mg_apps = (states, error, time.monotonic())
            threading.Thread(target=refresh, daemon=True).start()
    return states, error


def mg_adblock_update(app, then=None):
    def fn():
        if app.demo:
            time.sleep(1)
            return 123456
        return mg.adblock_update()

    def done(count):
        app.log("daftar blokir iklan: %d domain" % count)
        app.toast("Daftar blokir: %d domain" % count, "good", 5)
        if then:
            then(count)
    app.job("Mengunduh daftar blokir iklan", fn, then=done)


def mg_set_adblock(app, enable):
    def apply(_=None):
        set_cfg(app, "adblock", enable, note=False)
        if app.hs.state == "on":
            restart_hotspot(app)               # dnsmasq memuat daftar saat start
    if enable and not mg.adblock_status()["ready"] and not app.demo:
        mg_adblock_update(app, then=apply)
    else:
        apply()


def mg_app_action(app, key, action):
    labels = {"install": "Memasang", "start": "Menjalankan", "stop": "Menghentikan", "remove": "Menghapus"}

    def fn():
        if app.demo:
            time.sleep(1)
            return True
        return mg.app_action(key, action)

    def done(_):
        mg_apps(app, fresh=not app.demo)
        app.toast("%s: %s selesai" % (mg.CATALOG[key]["name"], action), "good", 4)
    app.job("%s %s" % (labels[action], mg.CATALOG[key]["name"]), fn, then=done)


def mg_set_limit(app, mac, kbit):
    limits = dict(app.cfg["speed_limits"])
    if kbit:
        limits[mac] = kbit
    else:
        limits.pop(mac, None)
    set_cfg(app, "speed_limits", limits, note=False)
    app.limiter.applied = None
    app.mg_next = 0                            # terapkan di tick berikutnya


def usage_lines(app):
    summary = app.usage.summary()
    quota = app.cfg["data_quota_gb"]
    month = sum(summary["month"])
    lines = ["", "  Hari ini   ↓ %s  ↑ %s" % tuple(mg.human_bytes(v) for v in summary["today"]),
             "  Bulan ini  ↓ %s  ↑ %s" % tuple(mg.human_bytes(v) for v in summary["month"])]
    if quota:
        lines.append("  Kuota      %s / %d GB (%d%%)" % (mg.human_bytes(month), quota,
                                                     month * 100 // (quota * 1024 ** 3)))
    lines += ["", "  14 hari terakhir:"]
    peak = max([rx + tx for _, rx, tx in summary["days"]] or [1]) or 1
    for day, rx, tx in reversed(summary["days"]):
        bar = "█" * max(1, int((rx + tx) * 16 / peak)) if rx + tx else ""
        lines.append("  %s %-16s %s" % (day[5:], bar, mg.human_bytes(rx + tx)))
    lines += ["", "  Dihitung dari interface upstream (LTE/WiFi)."]
    return lines


def limits_menu(app):
    def pick(a, client):
        mac = client["mac"]
        current = a.cfg["speed_limits"].get(mac, 0)
        a.push(chooser(a, "Batas %s" % (client.get("name") or mac),
                       [(mg.limit_label(k), k) for k in mg.LIMIT_CHOICES], current,
                       lambda k: mg_set_limit(a, mac, k)))

    def build(a):
        clients = [c for c in ((a.stats.d or {}).get("clients") or []) if isinstance(c, dict) and c.get("mac")]
        items = [Item("%s" % (c.get("name") or c.get("ip") or c["mac"]), lambda a, c=c: pick(a, c),
                      value=mg.limit_label(a.cfg["speed_limits"].get(c["mac"], 0)),
                      desc="%s · %s" % (c.get("ip") or "", c["mac"])) for c in clients]
        known = {c["mac"] for c in clients}
        for mac, kbit in sorted(a.cfg["speed_limits"].items()):
            if mac not in known:
                items.append(Item(mac, lambda a, m=mac: mg_set_limit(a, m, 0), value=mg.limit_label(kbit),
                                  desc="Tidak terhubung · tekan untuk hapus batas"))
        if not items:
            items.append(Item("Belum ada klien terhubung", lambda a: None))
        return items
    return MenuScreen("Batas kecepatan klien", build)


def app_menu(app, key):
    spec = mg.CATALOG[key]

    def build(a):
        state = mg_apps(a)[0].get(key, "none")
        info = mg.app_info(key, mg_host(a))
        items = [Item("Status", lambda a: None, value={"running": "BERJALAN", "stopped": "berhenti",
                                                       "none": "belum dipasang"}[state]),
                 Item("Alamat", lambda a: None, value=info["url"])]
        if state == "none":
            items.append(Item("Pasang & jalankan", lambda a: mg_app_action(a, key, "install"),
                              desc="Unduh image (butuh internet, bisa beberapa menit)"))
        else:
            if state == "running":
                items.append(Item("Hentikan", lambda a: mg_app_action(a, key, "stop")))
            else:
                items.append(Item("Jalankan", lambda a: mg_app_action(a, key, "start")))
            items.append(Item("Perbarui (unduh ulang image)", lambda a: mg_app_action(a, key, "install")))
            items.append(Item("Hapus app (data tetap)", lambda a: confirm(
                a, "Hapus %s? Data & folder bersama tetap ada" % spec["name"],
                lambda: mg_app_action(a, key, "remove")), danger=True))
        items.append(Item("Info", lambda a: a.push(TextView(spec["name"], [
            "", "  " + spec["desc"], "", "  Buka: " + info["url"]] +
            (["", "  " + info["note"]] if info["note"] else []) +
            ["", "  Folder bersama: " + mg.SHARE_DIR,
             "  Data app: %s/%s" % (mg.APPS_DIR, key)]))))
        return items
    return MenuScreen(spec["name"], build)


def tailscale_menu(app):
    def connect(a, exit_node=False):
        def done(result):
            if result.get("auth_url"):
                a.push(TextView("Login Tailscale", [
                    "", "  Buka alamat ini di HP/PC lain untuk login:", "",
                    "  " + result["auth_url"], "",
                    "  Setelah login, Poco F1 bisa diakses dari mana saja",
                    "  lewat IP Tailscale (SSH, dashboard, app server)."]))
            else:
                a.toast("Tailscale terhubung: %s" % (result.get("ip") or ""), "good", 5)
        a.job("Menghubungkan Tailscale", lambda: mg.tailscale_up(exit_node), then=done)

    def build(a):
        st = mg.tailscale_status() if not a.demo else {"installed": False}
        if not st.get("installed"):
            return [Item("Tailscale belum terpasang", lambda a: a.push(TextView("Tailscale", [
                "", "  Akses jarak jauh tanpa port forward (jalan",
                "  walau LTE di belakang CGNAT operator).", "",
                "  Pasang:  apk add tailscale",
                "           rc-update add tailscale; rc-service tailscale start",
                "  Lalu kembali ke menu ini dan pilih Hubungkan."])))]
        items = [Item("Status", lambda a: None, value="TERHUBUNG" if st.get("running") else (st.get("state") or "mati")),
                 Item("IP Tailscale", lambda a: None, value=st.get("ip") or "-")]
        if st.get("running"):
            items.append(Item("Jadikan exit node (internet lewat HP ini)", lambda a: connect(a, True),
                              value="ON" if st.get("exit_node") else ""))
            items.append(Item("Putuskan", lambda a: a.job("Memutus Tailscale", mg.tailscale_down), danger=True))
        else:
            items.append(Item("Hubungkan", lambda a: connect(a)))
        return items
    return MenuScreen("Akses jarak jauh", build)


def tailscale_service():
    """Pastikan daemon tailscaled jalan (baru dipasang lewat menu)."""
    if which("rc-service"):
        sh("rc-update add tailscale default; rc-service tailscale start", timeout=20)
    elif which("systemctl"):
        sh("systemctl enable --now tailscaled", timeout=20)


# ----------------------------------------------------------------------------
# Paket sistem (apk/apt)
# ----------------------------------------------------------------------------
PKG_LABELS = {"install": "Memasang", "remove": "Menghapus", "upgrade": "Upgrade semua paket",
              "refresh": "Memperbarui indeks paket"}


def pkg_action(app, op, name=None, then=None):
    """Jalankan operasi paket sebagai job; hasil dicatat untuk dashboard (app._pkg_last)."""
    def fn():
        try:
            if app.demo:
                time.sleep(1)
                return "(demo) %s %s selesai" % (op, name or "")
            if op == "install":
                return pkgmgr.install(name)
            if op == "remove":
                return pkgmgr.remove(name)
            if op == "upgrade":
                return pkgmgr.upgrade_all()
            return pkgmgr.refresh() or "indeks paket diperbarui"
        except Exception as error:  # noqa
            app._pkg_last = {"ok": False, "op": op, "name": name, "error": str(error)}
            raise

    def done(out):
        app._pkg_last = {"ok": True, "op": op, "name": name, "output": out}
        app.log("paket: %s %s selesai" % (op, name or ""))
        app.toast("%s%s selesai" % (PKG_LABELS[op], " " + name if name else ""), "good", 5)
        if then:
            then(out)
    app._pkg_last = {"ok": None, "op": op, "name": name}
    app.job("%s%s" % (PKG_LABELS[op], " " + name if name else ""), fn, then=done)


def pkg_menu(app):
    def search(a):
        def found(query):
            try:
                results = pkgmgr.search(query) if not a.demo else [
                    {"name": "htop", "desc": "(demo) process viewer", "installed": False}]
            except pkgmgr.PackageError as error:
                a.toast(str(error), "bad", 6)
                return
            if not results:
                a.toast("Tidak ada paket untuk '%s'" % query, "warn")
                return
            a.push(MenuScreen("Hasil: %s" % query, lambda a: [
                Item(r["name"], lambda a, n=r["name"], i=r["installed"]: confirm(
                    a, ("Hapus %s?" if i else "Pasang %s? (butuh internet)") % n,
                    lambda: pkg_action(a, "remove" if i else "install", n)),
                     value="terpasang" if r["installed"] else "", desc=r["desc"][:90])
                for r in results]))
        a.push(EditScreen("Cari paket", "", found, None, 50, "Huruf kecil, mis. htop, nano, vim"))

    def installed(a):
        names = pkgmgr.explicit() if not a.demo else ["htop", "nano"]
        a.push(MenuScreen("Dipasang manual (%d)" % len(names), lambda a: [
            Item(n, lambda a, n=n: confirm(a, "Hapus paket %s?" % n, lambda: pkg_action(a, "remove", n)),
                 desc="Tekan untuk menghapus") for n in names] or [Item("(kosong)", lambda a: None)]))

    def build(a):
        return [
            Item("Manajer paket", lambda a: None, value=pkgmgr.manager() or "tidak ada"),
            Item("Cari & pasang paket", search),
            Item("Paket dipasang manual", installed, desc="Lihat & hapus paket yang dipasang sendiri"),
            Item("Perbarui indeks paket", lambda a: pkg_action(a, "refresh")),
            Item("Upgrade semua paket", lambda a: confirm(
                a, "Upgrade semua paket sistem? (bisa lama, butuh internet)", lambda: pkg_action(a, "upgrade")),
                 desc="apk upgrade / apt-get upgrade"),
        ]
    return MenuScreen("Paket sistem", build)


def control_device(app, request):
    """Perangkat dikenal (izinkan/lupakan) + status perawatan baterai."""
    action = request.get("action", "info")
    if action == "info":
        return {"ok": True, "known": list(app.cfg["known_macs"]), "charge_status": app.charge_status,
                "charge_supported": app.charger.supported() or app.demo,
                "charge_method": app.charger.method, "health": devicecare.battery_health(),
                "sms_pin_set": bool(sms_pin(app)), "sms_pin_env": bool(os.environ.get("SMS_COMMAND_PIN")),
                "sms_commands": list(devicecare.SMS_COMMANDS)}
    mac = str(request.get("mac", "")).lower()
    if not MAC_RE.match(mac):
        return {"ok": False, "error": "MAC tidak valid"}
    known = [m for m in app.cfg["known_macs"] if m != mac]
    if action == "allow":
        known.append(mac)
    elif action != "forget":
        return {"ok": False, "error": "aksi tidak dikenal"}
    set_cfg(app, "known_macs", sorted(known), note=False)
    app.log("perangkat %s %s" % (mac, "diizinkan" if action == "allow" else "dilupakan"))
    return {"ok": True}


def cctv_apply(app, enabled):
    """Mode CCTV butuh server kamera berjalan terus: nyalakan bila mati, mulai ulang bila menyala."""
    if camera_pid():
        camera_restart_later(app)
    elif enabled:
        app.post(lambda: camera_start(app))


def list_cameras():
    """Kamera libcamera: [(id, label)] dari `cam -l` (libcamera-tools)."""
    if not which("cam"):
        return []
    rc, out = sh(["cam", "-l"], timeout=15)
    cams = []
    for line in out.splitlines():
        m = re.match(r"\s*\d+:\s*(.*?)\s*\((.+)\)\s*$", line)
        if m:
            cams.append((m.group(2), m.group(1) or m.group(2)))
    return cams


def camera_restart_later(app):
    """Kredensial berubah: server kamera yang berjalan dimulai ulang sekali (kredensial dibaca saat start)."""
    if getattr(app, "_camera_restart_pending", False) or not camera_pid():
        return
    app._camera_restart_pending = True

    def stop_then_start():
        # Di thread latar (bukan thread utama TUI): tunggu server lama benar-benar berhenti.
        pid = camera_pid()
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        for _ in range(100):
            if not camera_pid():
                break
            time.sleep(0.1)
        if camera_pid():
            try:
                os.kill(camera_pid(), signal.SIGKILL)
            except (OSError, TypeError):
                pass
            time.sleep(0.5)
        app.post(start)

    def start():
        if app.busy:                       # tunggu job lain selesai
            threading.Timer(2, lambda: app.post(start)).start()
            return
        app._camera_restart_pending = False
        camera_start(app)
        app.log("pengaturan webcam diperbarui; camera stream dimulai ulang")
    threading.Thread(target=stop_then_start, daemon=True).start()


def control_camera(app, request):
    """Kiosk/dashboard: status & nyala/mati server kamera. Kredensial hanya lewat socket root."""
    action = request.get("action", "status")
    if action == "start":
        if camera_pid():
            return {"ok": True}
        if not camera_backend_ready() and not app.demo:
            return {"ok": False, "error": "ffmpeg atau GStreamer (libcamera) belum terpasang"}
        if app.busy:
            return {"ok": False, "error": "sedang sibuk: %s" % app.busy}
        camera_start(app)
        return {"ok": True}
    if action == "stop":
        if camera_pid():
            camera_stop(app)
        return {"ok": True}
    if action == "log":
        return {"ok": True, "lines": tail_lines(os.path.join(RUN, "camera.log"), 25)}
    user, password = camera_credentials(app)
    device = os.environ.get("CAMERA_DEVICE", "/dev/video0")
    if action == "install_libcamera":
        if app.busy:
            return {"ok": False, "error": "sedang sibuk: %s" % app.busy}
        app.post(lambda: app.job("Memasang libcamera", lambda: install_deps("camera"),
                                 then=lambda _: (camera_restart_later(app), app.toast("libcamera terpasang", "good"))))
        return {"ok": True}
    if action == "events":
        import cctv
        return {"ok": True, "events": cctv.events(limit=int(request.get("limit", 24) or 24))}
    if action == "clear_events":
        import cctv
        shutil.rmtree(cctv.CCTV_DIR, ignore_errors=True)
        return {"ok": True}
    if action == "settings":
        return {"ok": True, "settings": {k: app.cfg[k] for k in (
            "camera_backend", "camera_rotate", "camera_hflip", "camera_resolution", "camera_brightness",
            "camera_contrast", "camera_saturation", "camera_name", "camera_fps", "camera_quality",
            "cctv_motion", "cctv_sensitivity", "cctv_notify")}, "resolutions": CAMERA_RESOLUTIONS,
            "cameras": list_cameras() if not app.demo else [("/demo/back", "Kamera belakang (demo)"),
                                                             ("/demo/front", "Kamera depan (demo)")],
            "pillow": __import__("cctv").pillow() is not None,
            "libcamera": app.demo or (bool(which("gst-inspect-1.0")) and sh(
                ["gst-inspect-1.0", "libcamerasrc"], timeout=10)[0] == 0)}
    return {"ok": True, "running": bool(camera_pid()), "port": int(os.environ.get("CAMERA_PORT", "8090")),
            "tls": bool(os.environ.get("CAMERA_TLS_CERT")), "user": user, "password": password,
            "device": device, "device_exists": os.path.exists(device), "busy": app.busy}


def control_pkg(app, request):
    """Dashboard: cari/pasang/hapus paket (thread koneksi; operasi panjang lewat job)."""
    action = request.get("action", "info")
    try:
        if action == "info":
            if app.demo:
                return {"ok": True, "manager": pkgmgr.manager() or "demo", "explicit": ["htop", "nano"],
                        "upgradable": [], "last": getattr(app, "_pkg_last", None), "busy": app.busy}
            return {"ok": True, "manager": pkgmgr.manager(), "explicit": pkgmgr.explicit(),
                    "upgradable": pkgmgr.upgradable() if request.get("upgradable") else None,
                    "last": getattr(app, "_pkg_last", None), "busy": app.busy}
        if action == "search":
            if app.demo:
                return {"ok": True, "results": [{"name": "htop", "version": "3.3", "desc": "(demo) process viewer",
                                                 "installed": False}]}
            return {"ok": True, "results": pkgmgr.search(request.get("query"))}
        if action in ("install", "remove", "upgrade", "refresh"):
            name = None
            if action in ("install", "remove"):
                name = pkgmgr.validate(request.get("name"), removing=action == "remove")
            if app.busy:
                return {"ok": False, "error": "sedang sibuk: %s" % app.busy}
            app._pkg_last = {"ok": None, "op": action, "name": name}
            app.post(lambda: pkg_action(app, action, name))
            return {"ok": True}
    except pkgmgr.PackageError as error:
        return {"ok": False, "error": str(error)}
    return {"ok": False, "error": "aksi tidak dikenal"}


def battery_lines(app):
    h = devicecare.battery_health() if not app.demo else {
        "pct": 83, "status": "Charging", "health": "Good", "cycles": 412, "temp_c": 31.5, "capacity_pct": 87.2}
    if not h:
        return ["", "  Baterai tidak terbaca."]

    def val(key, fmt="%s"):
        return fmt % h[key] if h.get(key) is not None else "-"
    return ["", "  Isi        " + val("pct", "%s%%") + "  (" + val("status") + ")",
            "  Kondisi    " + val("health"),
            "  Kapasitas  " + val("capacity_pct", "%s%% dari desain"),
            "  Siklus     " + val("cycles"),
            "  Suhu       " + val("temp_c", "%.1f °C"), "",
            "  Batas isi  " + ("%d%%" % app.cfg["charge_limit"] if app.cfg["charge_limit"] else "mati"),
            "  Kontrol    " + (app.charger.method or "tidak didukung kernel"),
            "  Status     " + app.charge_status]


def known_menu(app):
    def build(a):
        known = a.cfg["known_macs"]
        names = {c.get("mac", "").lower(): c.get("name") for c in (a.stats.d or {}).get("clients") or []}
        items = [Item(mac, lambda a, m=mac: confirm(a, "Lupakan %s? (akan dianggap asing lagi)" % m,
                                                    lambda: set_cfg(a, "known_macs", [x for x in a.cfg["known_macs"]
                                                                                      if x != m], note=False)),
                      value=names.get(mac) or "", desc="Tekan untuk melupakan") for mac in known]
        connected = [m for m in names if m and m not in known]
        for mac in connected:
            items.append(Item("+ " + mac, lambda a, m=mac: set_cfg(a, "known_macs", sorted(a.cfg["known_macs"] + [m]),
                                                                    note=False),
                              value=names.get(mac) or "", desc="Tersambung, belum dikenal: tekan untuk izinkan"))
        return items or [Item("(belum ada)", lambda a: None)]
    return MenuScreen("Perangkat dikenal", build)


def sms_command_menu(app):
    def set_pin(a):
        a.push(EditScreen("PIN perintah SMS", "", lambda v: set_cfg(a, "sms_pin", v, note=False),
                          lambda t: None if re.fullmatch(r"[0-9]{4,8}", t or "") else "PIN 4-8 angka", 8,
                          "4-8 angka; dipakai: POCO <PIN> STATUS"))

    def set_owner(a):
        a.push(EditScreen("Nomor pemilik", a.cfg["sms_owner"], lambda v: set_cfg(a, "sms_owner", v, note=False),
                          None, 60, "Pisahkan dengan koma. Kosong = semua nomor (tetap butuh PIN)"))

    def build(a):
        return [
            Item("Perintah SMS", lambda a: toggle(a, "sms_commands", note=False),
                 value="ON" if a.cfg["sms_commands"] else "mati"),
            Item("PIN", set_pin, value="diatur" if sms_pin(a) else "BELUM ADA"),
            Item("Nomor pemilik", set_owner, value=(a.cfg["sms_owner"] or os.environ.get("SMS_OWNER", "")
                                                    or "semua")[:24]),
            Item("Cara pakai", lambda a: a.push(TextView("Perintah lewat SMS", [
                "", "  Kirim SMS ke nomor SIM di HP ini:", "",
                "    POCO <PIN> <PERINTAH>", "", "  Perintah:"] +
                ["    %-11s %s" % (k, v) for k, v in devicecare.SMS_COMMANDS.items()] +
                ["", "  Balasan dikirim lewat SMS; SMS perintah dihapus",
                 "  dari modem karena berisi PIN. Pakai pulsa SIM."]))),
        ]
    return MenuScreen("Perintah lewat SMS", build)


def multiguna_menu(app):
    def build(a):
        ad = mg.adblock_status()
        states, error = mg_apps(a)
        items = [
            Section("Smart router"),
            Item("Blokir iklan (DNS)", lambda a: mg_set_adblock(a, not a.cfg["adblock"]),
                 value="ON · %d domain" % ad["domains"] if a.cfg["adblock"] else "mati",
                 desc="Iklan & pelacak diblokir untuk semua klien hotspot"),
            Item("Perbarui daftar blokir", lambda a: mg_adblock_update(a),
                 desc="Unduh daftar terbaru (StevenBlack hosts)"),
            Item("Batas kecepatan klien", lambda a: require_deps(a, "tc", lambda: a.push(limits_menu(a))),
                 value="%d klien" % len(a.cfg["speed_limits"]) if a.cfg["speed_limits"] else "",
                 desc="Batasi unduh/unggah per perangkat"),
            Section("Server & NAS"),
        ]
        for key, spec in mg.CATALOG.items():
            items.append(Item(spec["name"], lambda a, k=key: require_deps(a, "podman", lambda: a.push(app_menu(a, k))),
                              value={"running": "BERJALAN", "stopped": "berhenti"}.get(states.get(key), ""),
                              desc=spec["desc"]))
        if error:
            items.append(Item("Container", lambda a: None, value=error.splitlines()[-1][:38],
                              desc=error.splitlines()[-1][:90]))
        items += [
            Section("Monitoring & remote"),
            Item("Pemakaian data", lambda a: a.push(TextView("Pemakaian data", usage_lines(a)))),
            Item("Kuota bulanan", lambda a: a.push(chooser(
                a, "Kuota data per bulan", [("tanpa kuota" if q == 0 else "%d GB" % q, q) for q in QUOTA_CHOICES],
                a.cfg["data_quota_gb"], lambda q: set_cfg(a, "data_quota_gb", q, note=False))),
                value="%d GB" % a.cfg["data_quota_gb"] if a.cfg["data_quota_gb"] else "-",
                desc="Notifikasi saat 80% dan 100% terpakai"),
            Item("Notifikasi Telegram", lambda a: toggle(a, "notify_telegram", note=False),
                 value="ON" if a.cfg["notify_telegram"] else "mati",
                 desc="Baterai lemah, hotspot error, perangkat baru, kuota"),
            Section("Perawatan & keamanan"),
            Item("Batas pengisian baterai", lambda a: a.push(chooser(
                a, "Batas pengisian", [("Isi penuh (mati)" if v == 0 else "%d%% (disarankan 80%%)" % v
                                        if v == 80 else "%d%%" % v, v) for v in devicecare.LIMIT_CHOICES],
                a.cfg["charge_limit"], lambda v: set_cfg(a, "charge_limit", v, note=False))),
                value=lambda a: ("%d%% · " % a.cfg["charge_limit"] if a.cfg["charge_limit"] else "")
                + (a.charge_status if a.charger.supported() or a.demo else "tidak didukung"),
                desc="Baterai awet untuk HP yang dicolok terus"),
            Item("Kesehatan baterai", lambda a: a.push(TextView("Kesehatan baterai", battery_lines(a)))),
            Item("Notifikasi perangkat asing", lambda a: toggle(a, "alert_unknown", note=False),
                 value=lambda a: "ON · %d dikenal" % len(a.cfg["known_macs"]) if a.cfg["alert_unknown"] else "mati",
                 desc="Telegram + tombol Izinkan/Blokir untuk MAC baru"),
            Item("Perangkat dikenal", lambda a: a.push(known_menu(a))),
            Item("Perintah lewat SMS", lambda a: a.push(sms_command_menu(a)),
                 value=lambda a: "ON" if a.cfg["sms_commands"] and sms_pin(a) else "mati",
                 desc="Kendalikan HP lewat SMS: POCO <PIN> STATUS"),
            Item("Akses jarak jauh (Tailscale)",
                 lambda a: require_deps(a, "tailscale", lambda: (a.demo or tailscale_service(), a.push(tailscale_menu(a)))),
                 desc="Akses HP & app server dari mana saja"),
        ]
        return items
    return MenuScreen("Multi-guna", build)


def control_mg(app, request):
    """Dashboard: status & aksi fitur multi-guna (berjalan di thread koneksi)."""
    action = request.get("action", "status")
    if action == "status":
        states, error = mg_apps(app, fresh=not app.demo)
        host = mg_host(app)
        apps = [dict(mg.app_info(k, host), state=states.get(k, "none")) for k in mg.CATALOG]
        ad = mg.adblock_status()
        ad["enabled"] = app.cfg["adblock"]
        return {"ok": True, "adblock": ad, "apps": apps, "apps_error": error,
                "usage": app.usage.summary(), "quota_gb": app.cfg["data_quota_gb"],
                "notify": app.cfg["notify_telegram"],
                "limits": dict(app.cfg["speed_limits"]), "limit_choices": mg.LIMIT_CHOICES,
                "tailscale": mg.tailscale_status() if not app.demo else {"installed": False}}
    if action == "limit":
        mac = str(request.get("mac", "")).lower()
        kbit = request.get("kbit")
        if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", mac) or kbit not in mg.LIMIT_CHOICES:
            return {"ok": False, "error": "MAC atau batas tidak valid"}
        app.post(lambda: mg_set_limit(app, mac, kbit))
        return {"ok": True}
    if action == "tailscale_up":
        try:
            return dict(mg.tailscale_up(bool(request.get("exit_node"))), ok=True)
        except RuntimeError as error:
            return {"ok": False, "error": str(error)}
    if action == "tailscale_down":
        try:
            mg.tailscale_down()
            return {"ok": True}
        except RuntimeError as error:
            return {"ok": False, "error": str(error)}
    if app.busy:
        return {"ok": False, "error": "sedang sibuk: %s" % app.busy}
    if action == "adblock":
        app.post(lambda: mg_set_adblock(app, bool(request.get("enable"))))
        return {"ok": True}
    if action == "adblock_update":
        app.post(lambda: mg_adblock_update(app))
        return {"ok": True}
    if action == "app":
        key, op = request.get("key"), request.get("op")
        if key not in mg.CATALOG or op not in ("install", "start", "stop", "remove"):
            return {"ok": False, "error": "app/aksi tidak dikenal"}
        app.post(lambda: mg_app_action(app, key, op))
        return {"ok": True}
    return {"ok": False, "error": "aksi tidak dikenal"}


def main_menu(app):
    def build(a):
        n = len((a.stats.d or {}).get("clients") or [])
        return [
            Section("Hotspot & klien"),
            Item("Hotspot", lambda a: a.push(hotspot_menu(a)),
                 value=lambda a: {"on": "AKTIF", "off": "mati", "error": "ERROR"}.get(a.hs.state, "..."),
                 desc="Nyala/mati, sandi, kode QR WiFi"),
            Item("Klien", lambda a: a.push(clients_menu(a)), value=lambda a: "%d terhubung" % n,
                 desc="Perangkat terhubung: putuskan atau blokir"),
            Item("Jaringan", lambda a: a.push(network_menu(a)),
                 desc="Upstream WiFi/LTE, DNS, subnet, NAT"),
            Section("Perangkat"),
            Item("Inbox SMS", lambda a: a.push(sms_menu(a)), value=sms_value,
                 desc="Baca dan hapus SMS di modem"),
            Item("USB installer (ISO)", lambda a: a.push(usb_menu(a)),
                 value=lambda a: "AKTIF" if usb_status(a).get("active") else "",
                 desc="HP sebagai flashdisk/CD berisi ISO untuk PC"),
            Item("Keyboard & mouse USB", lambda a: a.push(hid_menu(a)),
                 value=lambda a: "AKTIF" if hid_status(a).get("active") else "",
                 desc="HP sebagai keyboard/mouse untuk PC (juga di BIOS)"),
            Item("Multi-guna", lambda a: a.push(multiguna_menu(a)),
                 desc="Blokir iklan, batas kecepatan, server/NAS, kuota, remote"),
            Item("Monitoring & layanan", lambda a: a.push(services_menu(a)),
                 desc="LTE, GPS, webcam, dashboard web, Snort/Suricata"),
            Section("Sistem"),
            Item("Pengaturan", lambda a: a.push(settings_menu(a)),
                 desc="WiFi/AP, tampilan, daya"),
            Item("Paket sistem", lambda a: a.push(pkg_menu(a)),
                 desc="Cari, pasang, hapus, upgrade paket (apk/apt)"),
            Item("Update POCO-TUI", lambda a: a.push(update_menu(a)),
                 desc="Cek dan pasang versi baru"),
            Item("Sistem", lambda a: a.push(system_menu(a)),
                 desc="Mode kiosk, otomasi baterai, reboot, keluar"),
            Item("Log", lambda a: a.push(LogScreen()), desc="Catatan aktivitas dan error"),
            Item("Sumber konfigurasi", lambda a: a.push(TextView("Sumber konfigurasi", config_source_lines(a))),
                 desc="File .env & config.json mana yang dipakai"),
            Item("Bantuan / peta tombol", lambda a: a.push(TextView("Bantuan", HELP)),
                 desc="Fungsi tombol VOL+/VOL-/POWER"),
        ]
    return MenuScreen("Menu Utama", build)


def hotspot_menu(app):
    def build(a):
        on = a.hs.state == "on"
        busy = a.hs.state in ("starting", "stopping")
        return [
            Item("Matikan hotspot" if on else "Nyalakan hotspot", toggle_hotspot, enabled=not busy,
                 danger=on, value=lambda a: {"on": "AKTIF", "off": "mati", "error": "ERROR"}.get(a.hs.state, "...")),
            Item("Restart hotspot", lambda a: restart_hotspot(a), enabled=on),
            Item("Tampilkan kredensial", show_password),
            Item("Kode QR WiFi", show_qr),
            Item("Info koneksi", show_conn),
        ]
    return MenuScreen("Hotspot", build)


def clients_menu(app):
    def build(a):
        cl = (a.stats.d or {}).get("clients") or []
        items = []
        for x in cl:
            items.append(Item(x["name"] or x["ip"], (lambda a, x=x: a.push(client_menu(a, x))),
                              value="%s%s" % (x["ip"], ("  %ddBm" % x["sig"]) if x["sig"] is not None else "")))
        if not cl:
            items.append(Item("(belum ada klien)", None, enabled=False))
        items.append(Item("Daftar blokir", lambda a: a.push(blocked_menu(a)), value="%d" % len(a.cfg["blocked"])))
        return items
    return MenuScreen("Klien", build)


def client_menu(app, x):
    mac = x["mac"]
    return MenuScreen(x["name"] or x["ip"], lambda a: [
        Item("Detail", lambda a: a.push(TextView("Detail Klien", [
            "", "  Nama   : %s" % (x["name"] or "-"), "  IP     : %s" % x["ip"], "  MAC    : %s" % mac,
            "  Sinyal : %s" % (("%d dBm" % x["sig"]) if x["sig"] is not None else "-"),
            "  Unduh  : %s" % fmt_bytes(x["tx"]), "  Unggah : %s" % fmt_bytes(x["rx"]),
            "  Durasi : %s" % fmt_dur(x["t"])]))),
        Item("Putuskan (kick)", lambda a: client_action(a, mac, "kick")),
        Item("Blokir perangkat", lambda a: confirm(a, "Blokir %s?" % mac, lambda: client_action(a, mac, "block")), danger=True),
    ])


def blocked_menu(app):
    def build(a):
        items = [Item(m, (lambda a, m=m: confirm(a, "Buka blokir %s?" % m, lambda: client_action(a, m, "unblock"))))
                 for m in a.cfg["blocked"]]
        return items or [Item("(daftar kosong)", None, enabled=False)]
    return MenuScreen("Daftar Blokir", build)


DNS_PRESETS = [("Cloudflare 1.1.1.1", ["1.1.1.1", "1.0.0.1"]), ("Google 8.8.8.8", ["8.8.8.8", "8.8.4.4"]),
               ("Quad9 9.9.9.9", ["9.9.9.9", "149.112.112.112"]),
               ("AdGuard (blokir iklan)", ["94.140.14.14", "94.140.15.15"])]
TOP_MARGINS = [0, 1, 2, 4, 6, 8, 12]
SUBNETS = ["192.168.50.0/24", "10.42.0.0/24", "172.20.0.0/24", "192.168.100.0/24",
           "10.200.0.0/24", "172.31.0.0/24", "192.168.200.0/24", "10.240.0.0/24"]


def switch_upstream(app):
    ap = app.hs.ap or app.hs.ap_iface()
    devices = []
    for name in list_ifaces():
        if name == ap or name.startswith(("docker", "veth", "br-", "virbr", "tun", "tap")):
            continue
        if rd("/sys/class/net/%s/operstate" % name) not in ("up", "unknown"):
            continue
        rc, out = sh(["ip", "-4", "-o", "addr", "show", "dev", name], timeout=2)
        if rc == 0 and re.search(r"\binet\s+\d", out):
            devices.append(name)
    if not devices:
        app.toast("Tidak ada interface upstream aktif dengan alamat IPv4", "bad", 4)
        return
    options = ["auto"] + devices
    cur = app.cfg["upstream"]
    if cur == "auto":
        cur = app.hs.upstream_iface(ap) or "auto"
    if cur not in options:
        cur = "auto"
    new = options[(options.index(cur) + 1) % len(options)]
    app.cfg["upstream"] = new
    app.cfg.save()
    app.log("upstream switch: %s -> %s" % (cur, new))
    if app.hs.state == "on":
        restart_hotspot(app)
    else:
        app.toast("Upstream: %s (aktifkan hotspot untuk menerapkan)" % new, "info", 4)

def network_menu(app):
    def pick_dns(a):
        cur = tuple(a.cfg["dns"])
        opts = [(n, tuple(v)) for n, v in DNS_PRESETS]
        a.push(chooser(a, "DNS untuk klien", opts, cur, lambda v: set_cfg(a, "dns", list(v))))

    def pick_up(a):
        opts = [("auto (ikuti rute kernel/LTE)", "auto")] + [(n, n) for n in upstream_candidates(a)]
        def pick(v):
            changed = v != a.cfg["upstream"]
            later = bool(changed and a.hs.state == "on" and a.busy)
            set_cfg(a, "upstream", v, note=later)     # sibuk: tampilkan petunjuk "perlu restart"
            # Aturan forward firewall dipasang per upstream saat start: terapkan langsung.
            if changed and a.hs.state == "on" and not later:
                restart_hotspot(a)
        a.push(chooser(a, "Interface upstream", opts, a.cfg["upstream"], pick))

    def pick_sub(a):
        a.push(chooser(a, "Subnet hotspot", [(s, s) for s in SUBNETS], a.cfg["subnet"], lambda v: set_cfg(a, "subnet", v)))

    return MenuScreen("Jaringan", lambda a: [
        Item("Interface upstream", pick_up, value=lambda a: a.cfg["upstream"]),
        Item("Bagikan internet (NAT)", lambda a: toggle(a, "nat"), value=lambda a: "ON" if a.cfg["nat"] else "OFF"),
        Item("Pindah upstream berikutnya", lambda a: switch_upstream(a), value=lambda a: a.cfg["upstream"]),
        Item("DNS klien", pick_dns, value=lambda a: a.cfg["dns"][0]),
        Item("Subnet hotspot", pick_sub, value=lambda a: a.cfg["subnet"]),
        Item("Tes ping internet", ping_test),
        Item("Scan ulang Wi-Fi", refresh_wifi),
        Item("Tambah upstream Wi-Fi (wizard)", connect_wifi),
        Item("Atur LTE sebagai backup", configure_lte_backup),
        Item("Daftar interface", show_ifaces),
    ])


def wifi_menu(app):
    def pick_band(a):
        def pick(v):
            set_cfg(a, "band", v)
            set_cfg(a, "channel", 36 if v == "5" else 6, note=False)
        a.push(chooser(a, "Band", [("2.4 GHz (jangkauan luas)", "2.4"), ("5 GHz (lebih cepat)", "5")], a.cfg["band"], pick))

    def pick_ch(a):
        chans = [36, 40, 44, 48, 149, 153, 157, 161] if a.cfg["band"] == "5" else list(range(1, 14))
        a.push(chooser(a, "Channel", [("Channel %d" % c, c) for c in chans], a.cfg["channel"], lambda v: set_cfg(a, "channel", v)))

    def pick_max(a):
        a.push(chooser(a, "Maks. klien", [("%d klien" % n, n) for n in (1, 2, 4, 8, 16, 32)], a.cfg["max_clients"], lambda v: set_cfg(a, "max_clients", v)))

    def pick_wlan(a):
        opts = [("auto", "auto")] + [(n, n) for n in (["wlan0"] if a.demo else wifi_ifaces())]
        a.push(chooser(a, "Interface WiFi", opts, a.cfg["wlan"], lambda v: set_cfg(a, "wlan", v)))

    return MenuScreen("Pengaturan Hotspot", lambda a: [
        Item("SSID (nama WiFi)", lambda a: edit(a, "Ubah SSID", "ssid", val_ssid, 32), value=lambda a: a.cfg["ssid"]),
        Item("Kata sandi", lambda a: edit(a, "Ubah Kata Sandi", "psk", val_psk, 63, "WPA2: 8-63 karakter. Kosong = WiFi terbuka."),
             value=lambda a: "*" * min(10, len(a.cfg["psk"])) if a.cfg["psk"] else "(terbuka)"),
        Item("Band", pick_band, value=lambda a: a.cfg["band"] + " GHz"),
        Item("Channel", pick_ch, value=lambda a: str(a.cfg["channel"])),
        Item("Sembunyikan SSID", lambda a: toggle(a, "hidden"), value=lambda a: "ON" if a.cfg["hidden"] else "OFF"),
        Item("Maks. klien", pick_max, value=lambda a: str(a.cfg["max_clients"])),
        Item("Kode negara", lambda a: edit(a, "Kode Negara", "country", val_cc, 2, "2 huruf, mis. ID", lambda v: v.upper()), value=lambda a: a.cfg["country"]),
        Item("Mode AP", lambda a: toggle(a, "virtual_ap"),
             value=lambda a: "virtual %s" % a.cfg["ap_name"] if a.cfg["virtual_ap"] else "wlan0 langsung"),
        Item("Kunci BSSID upstream WiFi", toggle_wifi_bssid_lock,
             value=lambda a: "ON" if a.cfg["wifi_lock_bssid"] else "OFF"),
        Item("Captive portal (login klien)", toggle_captive,
             value=lambda a: "ON" if a.cfg["captive_portal"] else "OFF"),
        Item("Interface WiFi induk", pick_wlan, value=lambda a: a.cfg["wlan"]),
        Item("Terapkan (restart hotspot)", lambda a: restart_hotspot(a), enabled=a.hs.state == "on"),
    ])


def display_menu(app):
    def pick_br(a):
        def pick(v):
            set_cfg(a, "brightness", v, note=False)
            a.display.set_pct(v)
        a.push(chooser(a, "Kecerahan", [("%d%%" % p, p) for p in (5, 10, 20, 40, 60, 80, 100)], a.cfg["brightness"], pick))

    def pick_to(a):
        opts = [("Tidak pernah", 0), ("15 detik", 15), ("30 detik", 30), ("1 menit", 60), ("2 menit", 120), ("5 menit", 300)]
        a.push(chooser(a, "Layar mati otomatis", opts, a.cfg["screen_timeout"], lambda v: set_cfg(a, "screen_timeout", v, False)))

    def pick_theme(a):
        a.push(chooser(a, "Tema warna", [(t, t) for t in THEMES], a.cfg["theme"], lambda v: (set_cfg(a, "theme", v, False), a.init_colors())))

    def pick_ref(a):
        a.push(chooser(a, "Interval data", [("1 detik", 1), ("2 detik", 2), ("5 detik", 5)], a.cfg["refresh"], lambda v: set_cfg(a, "refresh", v, False)))

    def pick_margin(a):
        a.push(chooser(a, "Margin atas", [("%d baris" % n, n) for n in TOP_MARGINS],
                       a.cfg["top_margin"], lambda v: set_cfg(a, "top_margin", v, False)))

    def tog_ascii(a):
        set_cfg(a, "ascii", not a.cfg["ascii"], False)
        a.set_symbols()

    def tmo(a):
        a.pop()
        a.blank_screen()

    def audio_value(a):
        st = getattr(a, "_audio_status", None)
        if not st:
            return "..."
        if not st.get("ok"):
            return "tidak ada"
        return "BISU" if st.get("muted") else "%s%%" % st.get("volume")

    def refresh_audio(a):
        def run():
            a._audio_status = audioctl.status() if not a.demo else {"ok": True, "volume": 60, "muted": False,
                                                                     "backend": "demo"}
        threading.Thread(target=run, daemon=True).start()

    def pick_volume(a):
        def apply(value):
            def fn():
                if a.demo:
                    return {"ok": True, "volume": value if value >= 0 else 60, "muted": value < 0}
                return audioctl.set_volume(mute=True) if value < 0 else audioctl.set_volume(value)

            def done(st):
                a._audio_status = st
                if not st.get("ok"):
                    a.toast(st.get("error", "gagal"), "bad", 6)
            a.job("Mengatur volume", fn, then=done)
        a.push(chooser(a, "Volume", [("Bisu", -1)] + [("%d%%" % v, v) for v in range(0, 101, 10)],
                       None, apply))

    refresh_audio(app)
    return MenuScreen("Tampilan & Daya", lambda a: [
        Item("Volume", pick_volume, value=audio_value, desc="Speaker/headset (PipeWire/PulseAudio/ALSA)"),
        Item("Kecerahan", pick_br, value=lambda a: "%d%%" % a.cfg["brightness"]),
        Item("Layar mati otomatis", pick_to, value=lambda a: "off" if not a.cfg["screen_timeout"] else "%ds" % a.cfg["screen_timeout"]),
        Item("Profil CPU", choose_cpu_profile, value=lambda a: a.cfg["cpu_profile"].upper()),
        Item("Matikan layar sekarang", tmo),
        Item("Tema warna", pick_theme, value=lambda a: a.cfg["theme"]),
        Item("Karakter", tog_ascii, value=lambda a: "ASCII" if a.cfg["ascii"] else "Unicode"),
        Item("Interval data", pick_ref, value=lambda a: "%ds" % a.cfg["refresh"]),
        Item("Margin atas", pick_margin, value=lambda a: "%d baris" % a.cfg["top_margin"]),
    ])


def system_menu(app):
    def pick_idle_timeout(a):
        options = [("Tidak pernah", 0), ("30 menit tanpa klien", 1800)]
        a.push(chooser(a, "Hotspot idle", options, a.cfg["idle_hotspot_timeout"],
                       lambda value: set_cfg(a, "idle_hotspot_timeout", value, False)))

    def power(cmd, label):
        def go():
            if app.demo:
                app.toast("(demo) %s" % label, "info")
            else:
                sh(["sh", "-c", "sync; " + cmd])
        return go

    def quit_all(a):
        a.stop_on_exit = True
        a.running = False

    def quit_keep(a):
        a.running = False

    def kiosk(a):
        if a.demo:
            a.toast("(demo) mode kiosk tidak dijalankan", "info")
            return

        def go():
            a.start_kiosk()               # TUI tetap jalan di belakang (kanal kontrol untuk dashboard)

        def ready():
            try:
                import kiosk as kiosk_mod
                missing = kiosk_mod.missing_requirements()
            except Exception as error:  # noqa
                missing = [str(error)]
            if missing:
                a.toast("Kiosk butuh: %s" % ", ".join(missing), "bad", 8)
                return
            confirm(a, "Dashboard layar penuh? VOL+ keyboard, tahan POWER 3 dtk = kembali", go)

        # Paket kiosk lalu Streamlit dipasang otomatis (dengan konfirmasi) bila belum ada.
        require_deps(a, "kiosk", lambda: require_deps(a, "dashboard", ready))

    def reset(a):
        a.cfg.reset()
        a.init_colors()
        a.set_symbols()
        a.toast("Konfigurasi di-reset (sandi baru dibuat)", "warn", 5)
        a.pop()

    return MenuScreen("Sistem", lambda a: [
        Item("Hotspot otomatis saat start", lambda a: toggle(a, "autostart", False), value=lambda a: "ON" if a.cfg["autostart"] else "OFF"),
        Item("Matikan AP tanpa klien", pick_idle_timeout,
             value=lambda a: "OFF" if not a.cfg["idle_hotspot_timeout"] else "30 menit"),
        Item("Shutdown baterai <=15%", lambda a: toggle(a, "low_battery_shutdown", False),
             value=lambda a: "ON" if a.cfg["low_battery_shutdown"] else "OFF"),
        Item("Eco otomatis saat baterai <=20%", lambda a: toggle(a, "auto_eco_battery", False),
             value=lambda a: "ON" if a.cfg["auto_eco_battery"] else "OFF"),
        Item("Info perangkat", device_info),
        Item("Update POCO-TUI", lambda a: a.push(update_menu(a))),
        Item("Mode kiosk (dashboard layar penuh)", kiosk),
        Item("Keluar TUI (hotspot tetap jalan)", quit_keep),
        Item("Matikan hotspot lalu keluar", lambda a: confirm(a, "Matikan hotspot & keluar?", lambda: quit_all(a))),
        Item("Reboot", lambda a: confirm(a, "Reboot perangkat?", power("reboot", "reboot")), danger=True),
        Item("Matikan perangkat", lambda a: confirm(a, "Matikan perangkat?", power("poweroff", "poweroff")), danger=True),
        Item("Reset konfigurasi", lambda a: confirm(a, "Reset semua pengaturan?", lambda: reset(a)), danger=True),
    ])


# ----------------------------------------------------------------------------
# Aplikasi
# ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------
# Kanal kontrol lokal: dashboard web mengubah pengaturan lewat TUI
# ----------------------------------------------------------------------------
# Hotspot dikelola proses TUI; dashboard tidak boleh menulis config.json sendiri (TUI akan
# menimpanya). Dashboard mengirim perintah JSON lewat unix socket root-only, TUI memvalidasi
# dengan aturan yang sama seperti menu lalu menerapkannya di thread utama.
CHANNELS = {"2.4": list(range(1, 14)), "5": [36, 40, 44, 48, 149, 153, 157, 161]}
CONTROL_MAX_REQUEST = 65536


def control_socket_path():
    return os.path.join(RUN, "control.sock")


def _choice(options):
    def check(value):
        # Tipe harus sama persis: True == 1 dan 6.0 == 6 di Python, tapi tidak boleh lolos.
        if any(type(value) is type(option) and value == option for option in options or ()):
            return value, None
        return None, "pilihan tidak valid"
    return check


def _web_links(value):
    """[[nama, url], ...]: maks 24, nama 1-24 karakter, url http(s) tanpa spasi/kutip."""
    if not isinstance(value, list) or len(value) > 24:
        return None, "maksimal 24 pintasan"
    clean = []
    for item in value:
        if not (isinstance(item, (list, tuple)) and len(item) == 2 and all(isinstance(x, str) for x in item)):
            return None, "format pintasan tidak valid"
        name, url = item[0].strip(), item[1].strip()
        if not 1 <= len(name) <= 24 or any(ch in name for ch in "<>\"'"):
            return None, "nama pintasan 1-24 karakter (tanpa < > \" ')"
        if not re.fullmatch(r"https?://[^\s\"'<>]{3,300}", url):
            return None, "URL harus diawali http:// atau https://"
        clean.append([name, url])
    return clean, None


def _boolean(value):
    return (value, None) if isinstance(value, bool) else (None, "harus true/false")


def _text(validator, transform=None):
    def check(value):
        if not isinstance(value, str):
            return None, "harus teks"
        value = transform(value) if transform else value
        error = validator(value)
        return (None, error) if error else (value, None)
    return check


UPSTREAM_EXCLUDED = ("docker", "veth", "br-", "virbr", "tun", "tap")


def upstream_candidates(app):
    """Interface yang boleh jadi upstream: sama untuk menu TUI, dashboard web, dan validasinya."""
    # phy_iface() menjalankan `iw dev` (bisa lambat); fungsi ini dipanggil dari thread utama TUI
    # untuk tiap status dashboard, jadi hasilnya di-cache sebentar.
    cached = getattr(app, "_phy_cache", None)
    if cached and time.monotonic() - cached[0] < 30:
        phy = cached[1]
    else:
        phy = app.hs.phy_iface()
        app._phy_cache = (time.monotonic(), phy)
    ap = app.hs.ap or (app.cfg["ap_name"] if app.cfg["virtual_ap"] else phy)
    blocked = {ap, app.cfg["ap_name"]}
    if not app.cfg["virtual_ap"]:
        blocked.add(phy)                          # AP langsung di wlan: radio itu sendiri bukan upstream
    return [n for n in list_ifaces() if n not in blocked and not n.startswith(UPSTREAM_EXCLUDED)]


def _upstream_validator(app):
    def check(value):
        if value == "auto" or (isinstance(value, str) and value in upstream_candidates(app)):
            return value, None
        return None, "interface tidak boleh dipakai sebagai upstream"
    return check


def _dns(value):
    for _name, servers in DNS_PRESETS:
        if list(value or []) == servers:
            return list(servers), None
    return None, "preset DNS tidak dikenal"


# kunci: (validator, butuh restart hotspot, fungsi terapkan opsional)
CONTROL_SETTINGS = {
    "ssid": (_text(lambda t: val_ssid(t)), True, None),
    "psk": (_text(lambda t: val_psk(t)), True, None),
    "band": (_choice(["2.4", "5"]), True, None),
    "channel": (_choice(CHANNELS["2.4"] + CHANNELS["5"]), True, None),
    "hidden": (_boolean, True, None),
    "max_clients": (_choice([1, 2, 4, 8, 16, 32]), True, None),
    "country": (_text(lambda t: val_cc(t), lambda t: t.upper()), True, None),
    "virtual_ap": (_boolean, True, None),
    "captive_portal": (_boolean, True, None),
    "dns": (_dns, True, None),
    "subnet": (_choice(SUBNETS), True, None),
    "nat": (_boolean, True, None),
    "upstream": (None, True, None),            # validator butuh app: lihat control_set
    "autostart": (_boolean, False, None),
    "idle_hotspot_timeout": (_choice([0, 1800]), False, None),
    "low_battery_shutdown": (_boolean, False, None),
    "auto_eco_battery": (_boolean, False, None),
    "cpu_profile": (_choice(["eco", "balanced", "performance"]), False,
                    lambda app, v: app.request_cpu_profile(v, persist=True)),
    "brightness": (_choice([5, 10, 20, 40, 60, 80, 100]), False,
                   lambda app, v: app.display.set_pct(v)),
    "screen_timeout": (_choice([0, 15, 30, 60, 120, 300]), False, None),
    "top_margin": (_choice([0, 1, 2, 4, 6, 8, 12]), False, None),
    "theme": (_choice(None), False, lambda app, v: app.init_colors()),   # diisi setelah THEMES
    "camera_user": (_text(lambda t: val_camera_user(t)), False, lambda app, v: camera_restart_later(app)),
    "camera_password": (_text(lambda t: val_camera_password(t)), False, lambda app, v: camera_restart_later(app)),
    "adblock": (_boolean, True, None),
    "data_quota_gb": (_choice(QUOTA_CHOICES), False, None),
    "notify_telegram": (_boolean, False, None),
    "auto_update": (_boolean, False, None),
    "charge_limit": (_choice(devicecare.LIMIT_CHOICES), False, None),
    "camera_backend": (_choice(["auto", "libcamera", "v4l2"]), False, lambda app, v: camera_restart_later(app)),
    "camera_rotate": (_choice([0, 90, 180, 270]), False, lambda app, v: camera_restart_later(app)),
    "camera_hflip": (_boolean, False, lambda app, v: camera_restart_later(app)),
    "camera_resolution": (_choice(CAMERA_RESOLUTIONS), False, lambda app, v: camera_restart_later(app)),
    "camera_brightness": (_choice(list(range(-100, 101, 10))), False, lambda app, v: camera_restart_later(app)),
    "camera_contrast": (_choice(CAMERA_LEVELS), False, lambda app, v: camera_restart_later(app)),
    "camera_saturation": (_choice(CAMERA_LEVELS), False, lambda app, v: camera_restart_later(app)),
    "camera_name": (_text(lambda t: None if re.fullmatch(r"[\w/@.,:\-]{0,120}", t or "") else "id kamera tidak valid"),
                    False, lambda app, v: camera_restart_later(app)),
    "camera_fps": (_choice([3, 5, 8, 10, 15]), False, lambda app, v: camera_restart_later(app)),
    "camera_quality": (_choice(list(CAMERA_QUALITY)), False, lambda app, v: camera_restart_later(app)),
    "cctv_motion": (_boolean, False, lambda app, v: cctv_apply(app, v)),
    "cctv_sensitivity": (_choice(["rendah", "sedang", "tinggi"]), False, lambda app, v: camera_restart_later(app)),
    "cctv_notify": (_boolean, False, lambda app, v: camera_restart_later(app)),
    "web_links": (_web_links, False, None),
    "bot_report_time": (_text(lambda t: None if not t or re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t)
                              else "format HH:MM (mis. 07:00)"), False, None),
    "sms_commands": (_boolean, False, None),
    "sms_pin": (_text(lambda t: None if not t or re.fullmatch(r"[0-9]{4,8}", t) else "PIN 4-8 angka"), False, None),
    "sms_owner": (_text(lambda t: None if not t or re.fullmatch(r"[0-9+ ,]{6,80}", t) else "nomor tidak valid"),
                  False, None),
    "alert_unknown": (_boolean, False, None),
}
SECRET_SETTINGS = ("psk", "camera_password", "sms_pin")


def device_summary(app):
    """Ringkasan dari data Stats TUI (sumber yang sama dengan layar HP)."""
    d = app.stats.d or {}
    bat = d.get("bat") or {}
    return {"battery": bat.get("pct"), "charging": bool(d.get("charger")),
            "upstream": app.hs.active_upstream or d.get("upif"),
            "rate_down": d.get("down"), "rate_up": d.get("up")}


def control_status(app):
    cfg = app.cfg
    config = {k: cfg[k] for k in CONTROL_SETTINGS if k not in SECRET_SETTINGS}
    config["psk_set"] = bool(cfg["psk"])
    config["camera_password_set"] = bool(cfg["camera_password"])
    clients = (app.stats.d or {}).get("clients") or []
    return {
        "ok": True, "version": VERSION, "demo": app.demo,
        "hotspot": {"state": app.hs.state, "error": app.hs.error, "ap": app.hs.ap,
                    "upstream": app.hs.active_upstream},
        "busy": app.busy,
        "device": device_summary(app),
        "config": config,
        "blocked": list(cfg["blocked"]),
        "clients": [{k: c.get(k) for k in ("mac", "ip", "name", "sig", "t")}
                    for c in clients if isinstance(c, dict)],
        "options": {
            "channels": CHANNELS, "quota": QUOTA_CHOICES, "max_clients": [1, 2, 4, 8, 16, 32], "subnets": SUBNETS,
            "dns": [{"name": n, "servers": v} for n, v in DNS_PRESETS],
            "upstream": ["auto"] + upstream_candidates(app),
            "themes": list(THEMES), "brightness": [5, 10, 20, 40, 60, 80, 100],
            "screen_timeout": [0, 15, 30, 60, 120, 300], "idle_hotspot_timeout": [0, 1800],
            "top_margin": TOP_MARGINS,
            "cpu_profile": ["eco", "balanced", "performance"],
        },
    }


def control_set(app, values):
    if not isinstance(values, dict) or not values:
        return {"ok": False, "error": "tidak ada pengaturan"}
    clean, errors = {}, {}
    for key, value in values.items():
        if key not in CONTROL_SETTINGS:
            errors[key] = "tidak dikenal"
            continue
        validator = CONTROL_SETTINGS[key][0] or _upstream_validator(app)
        value, error = validator(value)
        if error:
            errors[key] = error
        else:
            clean[key] = value
    band = clean.get("band", app.cfg["band"])
    if "channel" in clean or "band" in clean:
        channel = clean.get("channel", app.cfg["channel"])
        if channel not in CHANNELS[band]:
            if "channel" in clean:
                errors["channel"] = "channel %s tidak ada di band %s GHz" % (channel, band)
            else:
                clean["channel"] = CHANNELS[band][0] if band == "5" else 6
    if errors:
        return {"ok": False, "errors": errors}
    restart = False
    for key, value in clean.items():
        if app.cfg[key] == value:
            continue
        app.cfg[key] = value
        _validator, needs_restart, apply = CONTROL_SETTINGS[key]
        restart = restart or needs_restart
        if apply:
            apply(app, value)
    app.cfg.save()
    if clean:
        app.log("dashboard web mengubah: %s" % ", ".join(
            k if k not in SECRET_SETTINGS else k + " (rahasia)" for k in sorted(clean)))
    return {"ok": True, "restart_needed": restart and app.hs.state == "on"}


def control_hotspot(app, action):
    if app.busy:
        return {"ok": False, "error": "sedang sibuk: %s" % app.busy}
    if action == "start" and app.hs.state in ("off", "error"):
        start_hotspot(app)
    elif action == "stop" and app.hs.state in ("on", "error"):
        stop_hotspot(app)
    elif action == "restart" and app.hs.state == "on":
        restart_hotspot(app)
    else:
        return {"ok": False, "error": "aksi %s tidak bisa dilakukan saat hotspot %s" % (action, app.hs.state)}
    return {"ok": True}


def control_client(app, mac, action):
    if not isinstance(mac, str) or not MAC_RE.match(mac):
        return {"ok": False, "error": "MAC tidak valid"}
    if action not in ("kick", "block", "unblock"):
        return {"ok": False, "error": "aksi tidak dikenal"}
    if app.busy:
        return {"ok": False, "error": "sedang sibuk: %s" % app.busy}
    client_action(app, mac.lower(), action, from_menu=False)
    return {"ok": True}


SMS_PATH_RE = re.compile(r"^/org/freedesktop/ModemManager1/SMS/\d+$")


def control_log(app, request):
    try:
        count = max(1, min(int(request.get("lines", 200)), 1000))
    except (TypeError, ValueError):
        count = 200
    return {"ok": True, "lines": list(app.logbuf)[-count:]}


def control_lte(app):
    if app.demo:
        out = "state: connected\naccess tech: lte\nsignal quality: 71% (recent)\noperator name: DEMO"
        rc = 0
    else:
        rc, out = fetch_lte_data()
    if rc:
        return {"ok": True, "available": False, "error": out[-200:] or "modem tidak ditemukan"}
    keys = ("state:", "access tech:", "signal quality:", "operator name:", "power state:", "model:",
            "manufacturer:", "registration:")
    info = {}
    for line in out.splitlines():
        field = line.rsplit("|", 1)[-1].strip()
        for key in keys:
            if field.lower().startswith(key) and key[:-1] not in info:
                info[key[:-1]] = field.split(":", 1)[1].strip()
    return {"ok": True, "available": True, "info": info}


def control_sms(app, request):
    action = request.get("action", "list")
    if action == "send":
        try:
            number = sms_send(app, request.get("number"), request.get("text"))
        except smsutil.SMSError as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "number": number}
    if action == "sent":
        return {"ok": True, "sent": smsutil.load_history(sms_history_path())[:30]}
    if action == "list":
        rc, messages = fetch_sms_inbox(app)
        invalidate_cache(app, "_sms_cache")
        app._sms_cache = (time.monotonic(), rc, messages)
        seen = sms_seen(app)
        return {"ok": True, "messages": [dict(m, unread=sms_key(m) not in seen) for m in messages]}
    path = request.get("path", "")
    cache = getattr(app, "_sms_cache", None)
    messages = cache[2] if cache and cache[1] == 0 and isinstance(cache[2], list) else []
    message = next((m for m in messages if m.get("path") == path), None)
    if not message or not (app.demo or SMS_PATH_RE.match(path)):
        return {"ok": False, "error": "SMS tidak ditemukan; muat ulang daftar"}
    if action == "read":
        sms_mark_seen(app, message)
        return {"ok": True}
    if action == "delete":
        if app.demo:
            app._sms_demo_deleted = getattr(app, "_sms_demo_deleted", set()) | {message["id"]}
        else:
            rc, out = sh(["mmcli", "-m", "any", "--messaging-delete-sms=%s" % path], timeout=8)
            if rc:
                return {"ok": False, "error": out[-160:] or "gagal menghapus SMS"}
        invalidate_cache(app, "_sms_cache")
        app.log("dashboard web menghapus SMS dari %s" % message["number"])
        return {"ok": True}
    return {"ok": False, "error": "aksi SMS tidak dikenal"}


def control_update_check(app):
    if app.demo:
        return {"ok": True, "installed": True, "output": "(demo) Sudah versi terbaru."}
    updater = find_updater()
    if not updater:
        return {"ok": True, "installed": False,
                "output": "Auto-update belum dipasang. Jalankan: sudo ./install.sh --auto-update"}
    rc, out = sh_group(updater + ["--check"], timeout=240)
    return {"ok": rc == 0, "installed": True, "output": out or "(tidak ada keluaran)",
            "error": None if rc == 0 else (out.splitlines()[-1] if out else "cek update gagal")}


def control_update_info(app):
    lines = ["(demo) belum ada riwayat update"] if app.demo else (
        tail_lines(UPDATE_LOG, 80) or ["(belum ada riwayat update)"])
    return {"ok": True, "version": VERSION, "installed": bool(app.demo or find_updater()),
            "log": lines, "last": getattr(app, "_web_update_result", None)}


def control_update_run(app):
    if app.busy:
        return {"ok": False, "error": "sedang sibuk: %s" % app.busy}
    updater = find_updater()
    if not updater and not app.demo:
        return {"ok": False, "error": "auto-update belum dipasang (sudo ./install.sh --auto-update)"}

    def fn():
        try:
            if app.demo:
                time.sleep(2)
                return "(demo) update selesai"
            rc, out = sh_group(updater, timeout=1600)
            if rc:
                raise RuntimeError(out.splitlines()[-1][-160:] if out else "update gagal")
            return out or "(tidak ada keluaran)"
        except Exception as error:
            # App.job hanya memanggil then() bila sukses: catat kegagalan agar web tidak menunggu terus.
            app._web_update_result = {"ok": False, "output": "", "error": str(error)}
            raise

    def done(out):
        app._web_update_result = {"ok": True, "output": out, "installed": "update selesai" in out}
        if "update selesai" in out:
            request_update_restart(app)

    app._web_update_result = {"ok": None, "output": "Update berjalan..."}
    app.log("dashboard web menjalankan update")
    app.job("Update POCO-TUI (web)", fn, then=done)
    return {"ok": True}


HID_ACTIVE_LOCK = threading.Lock()


def restart_blocker(app):
    """Alasan TUI tidak boleh dimulai ulang sekarang (exec mematikan thread job di tengah jalan)."""
    if app.busy:
        return "sedang sibuk: %s" % app.busy
    if getattr(app, "kiosk_proc", None):
        return "mode kiosk sedang tampil"
    if getattr(app, "hid_active", 0):
        return "sedang mengirim input keyboard/mouse"
    if app.hs.state in ("starting", "stopping"):
        return "hotspot sedang %s" % ("menyala" if app.hs.state == "starting" else "dimatikan")
    return None


def control_restart_tui(app):
    blocker = restart_blocker(app)
    if blocker:
        return {"ok": False, "error": blocker}
    app.log("dashboard web memulai ulang TUI")
    app.restart_requested = True
    app.running = False
    return {"ok": True}


def control_power(app, action, confirm):
    commands = {"reboot": "reboot", "poweroff": "poweroff"}
    if action not in commands:
        return {"ok": False, "error": "aksi daya tidak dikenal"}
    if confirm is not True:
        return {"ok": False, "error": "butuh konfirmasi"}
    app.log("dashboard web meminta %s" % action)
    if app.demo:
        app.toast("(demo) %s dari web" % action, "info")
        return {"ok": True}

    def later():
        time.sleep(2)                      # balasan sempat terkirim ke browser
        sh(["sh", "-c", "sync; " + commands[action]])
    threading.Thread(target=later, daemon=True).start()
    return {"ok": True}


# Dijalankan di thread koneksi (bukan thread utama) karena bisa lambat: mmcli, git fetch.
CONTROL_BACKGROUND = {"log", "lte", "sms", "update_check", "update_info", "hid", "mg", "pkg", "audio",
                      "update_unstick"}


def control_usb(app, request):
    action = request.get("action", "status")
    if action == "status":
        try:
            images = usb_images(app)
        except OSError as error:
            images, error_text = [], str(error)
        else:
            error_text = None
        return {"ok": True, "status": usb_status(app), "images": images, "error": error_text,
                "busy": app.busy, "last": getattr(app, "_usb_last", None)}
    if app.busy:
        return {"ok": False, "error": "sedang sibuk: %s" % app.busy}
    if action == "attach":
        path, mode = request.get("path"), request.get("mode")
        if mode not in ("disk", "cdrom"):
            return {"ok": False, "error": "mode tidak dikenal"}
        if not app.demo:
            try:
                usb_module().validate_image(path)
            except Exception as error:  # noqa
                return {"ok": False, "error": str(error)}
        app._usb_last = {"ok": None}
        usb_attach(app, path, mode)
        app.log("dashboard web memasang ISO %s" % os.path.basename(str(path)))
        return {"ok": True}
    if action == "detach":
        app._usb_last = {"ok": None}
        usb_detach(app)
        return {"ok": True}
    return {"ok": False, "error": "aksi USB tidak dikenal"}


def control_hid(app, request):
    action = request.get("action", "status")
    if action == "status":
        return {"ok": True, "status": hid_status(app)}
    if action in ("enable", "disable"):
        return {"ok": False, "error": "gunakan perintah hid_toggle"}
    if app.busy:
        return {"ok": False, "error": "sedang sibuk: %s" % app.busy}
    with HID_ACTIVE_LOCK:
        app.hid_active = getattr(app, "hid_active", 0) + 1
    try:
        if action == "type":
            hid_send(app, "type", text=str(request.get("text", "")))
        elif action == "key":
            hid_send(app, "key", combo=str(request.get("combo", "")))
        elif action == "mouse":
            hid_send(app, "mouse", dx=int(request.get("dx", 0)), dy=int(request.get("dy", 0)),
                     wheel=int(request.get("wheel", 0)))
        elif action == "click":
            hid_send(app, "click", button=str(request.get("button", "left")),
                     double=bool(request.get("double")))
        else:
            return {"ok": False, "error": "aksi tidak dikenal"}
    except (ValueError, TypeError, OSError, RuntimeError) as error:
        return {"ok": False, "error": str(error)}
    finally:
        with HID_ACTIVE_LOCK:
            app.hid_active -= 1
    return {"ok": True}


def control_dispatch(app, request):
    cmd = request.get("cmd")
    if cmd == "audio":
        if request.get("outputs") or request.get("output"):
            if app.demo:
                demo = getattr(app, "_demo_output", "port:demo:speaker")
                if request.get("output"):
                    demo = app._demo_output = request["output"]
                return {"ok": True, "outputs": [
                    {"id": "port:demo:speaker", "label": "🔊 Speaker — Speaker", "active": demo.endswith("speaker")},
                    {"id": "port:demo:headphones", "label": "🎧 Headphone — Headphones",
                     "active": demo.endswith("headphones")},
                    {"id": "port:demo:earpiece", "label": "📞 Earpiece — Earpiece", "active": demo.endswith("earpiece")}]}
            if request.get("output"):
                result = audioctl.set_output(request["output"])
                return result if not result.get("ok") else dict(result, ok=True)
            return {"ok": True, "outputs": audioctl.outputs()}
        if app.demo:
            st = getattr(app, "_demo_audio", {"ok": True, "volume": 60, "muted": False, "backend": "demo"})
            if request.get("volume") is not None:
                st = dict(st, volume=max(0, min(100, int(request["volume"]))), muted=False)
            if request.get("delta") is not None:
                st = dict(st, volume=max(0, min(100, st["volume"] + int(request["delta"]))), muted=False)
            if request.get("mute") is not None:
                st = dict(st, muted=bool(request["mute"]))
            app._demo_audio = st
            return st
        try:
            if request.get("volume") is None and request.get("delta") is None and request.get("mute") is None:
                return audioctl.status()
            return audioctl.set_volume(request.get("volume"), request.get("delta"), request.get("mute"))
        except (TypeError, ValueError) as error:
            return {"ok": False, "error": str(error)}
    if cmd == "gps":
        recorder = getattr(app, "gps_recorder", None)
        track = list(getattr(recorder, "track", []) or [])
        if app.demo and not track:
            track = [{"latitude": -6.2088, "longitude": 106.8456, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S")}]
        return {"ok": True, "point": track[-1] if track else None,
                "error": None if track else "belum ada fix GPS"}
    if cmd == "config_sources":
        return dict(config_sources(app), ok=True)
    if cmd == "ping":                  # watchdog: dijawab thread utama = TUI tidak hang
        return {"ok": True, "busy": app.busy}
    if cmd == "mg":
        return control_mg(app, request)
    if cmd == "pkg":
        return control_pkg(app, request)
    if cmd == "camera":
        return control_camera(app, request)
    if cmd == "device":
        return control_device(app, request)
    if cmd == "hid":
        return control_hid(app, request)
    if cmd == "hid_toggle":
        if app.busy:
            return {"ok": False, "error": "sedang sibuk: %s" % app.busy}
        hid_toggle(app, bool(request.get("enable")))
        return {"ok": True}
    if cmd == "usb":
        return control_usb(app, request)
    if cmd == "wifi_join":
        # Untuk QR "gabung WiFi" di mode kiosk (dashboard sudah login; socket hanya root).
        c = app.cfg
        return {"ok": True, "ssid": c["ssid"], "psk": c["psk"] or "", "hidden": c["hidden"],
                "payload": wifi_qr_payload(c)}
    if cmd == "log":
        return control_log(app, request)
    if cmd == "lte":
        return control_lte(app)
    if cmd == "sms":
        return control_sms(app, request)
    if cmd == "update_check":
        return control_update_check(app)
    if cmd == "update_info":
        return control_update_info(app)
    if cmd == "update_unstick":
        if app.demo:
            return {"ok": True, "killed": 0}
        return {"ok": True, "killed": updater_unstick()}
    if cmd == "update_run":
        return control_update_run(app)
    if cmd == "restart_tui":
        return control_restart_tui(app)
    if cmd == "power":
        return control_power(app, request.get("action"), request.get("confirm"))
    if cmd == "status":
        return control_status(app)
    if cmd == "set":
        return control_set(app, request.get("values"))
    if cmd == "hotspot":
        return control_hotspot(app, request.get("action"))
    if cmd == "client":
        return control_client(app, request.get("mac"), request.get("action"))
    return {"ok": False, "error": "perintah tidak dikenal"}


class ControlServer(threading.Thread):
    """Unix socket root-only; tiap permintaan dijalankan di thread utama TUI lewat antrean."""

    def __init__(self, app):
        super().__init__(daemon=True, name="control")
        self.app = app
        self.path = control_socket_path()
        self.sock = None
        self.inode = None

    def owned_by_other(self):
        """True bila TUI lain masih melayani socket ini (jangan direbut)."""
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(1)
        try:
            probe.connect(self.path)
            return True
        except OSError:
            return False                            # tidak ada / basi: aman diganti
        finally:
            probe.close()

    def run(self):
        try:
            if self.owned_by_other():
                self.app.log("kanal kontrol dashboard dipakai TUI lain; instance ini tidak melayani web")
                return
            try:
                os.unlink(self.path)
            except FileNotFoundError:
                pass
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            # Tanpa os.umask (berlaku untuk seluruh proses, termasuk thread lain): bind lalu chmod.
            # Sebelum chmod, mode bawaan tidak memberi izin tulis ke akun lain, jadi tidak bisa connect.
            sock.bind(self.path)
            os.chmod(self.path, 0o600)
            self.inode = os.stat(self.path).st_ino
            sock.listen(4)
            self.sock = sock
        except OSError as error:
            self.app.log("ERR kanal kontrol dashboard: %s" % error)
            return
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def handle(self, conn):
        with conn:
            conn.settimeout(5)
            try:
                data = b""
                while not data.endswith(b"\n") and len(data) < CONTROL_MAX_REQUEST:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                request = json.loads(data.decode("utf-8"))
                if not isinstance(request, dict):
                    raise ValueError("permintaan harus object JSON")
            except (OSError, ValueError) as error:
                self.reply(conn, {"ok": False, "error": "permintaan tidak valid: %s" % error})
                return
            if request.get("cmd") in CONTROL_BACKGROUND:
                try:
                    reply = control_dispatch(self.app, request)
                except Exception as error:  # noqa
                    reply = {"ok": False, "error": str(error)}
                self.reply(conn, reply)
                return
            done, box = threading.Event(), {}

            lock = threading.Lock()

            def run_on_main():
                with lock:
                    if box.get("cancelled"):         # dashboard sudah diberi tahu gagal: jangan jalan lagi
                        return
                    box["started"] = True
                try:
                    box["reply"] = control_dispatch(self.app, request)
                except Exception as error:  # noqa
                    box["reply"] = {"ok": False, "error": str(error)}
                done.set()

            self.app.q.put(run_on_main)
            if not done.wait(10):
                with lock:
                    started = box.get("started")
                    if not started:
                        box["cancelled"] = True
                if started:
                    done.wait(30)                    # sudah berjalan: tunggu hasil sebenarnya
                if not done.is_set():
                    box["reply"] = {"ok": False, "error": (
                        "TUI masih memproses permintaan; cek lagi sebentar lagi" if started
                        else "TUI tidak merespons; permintaan dibatalkan")}
            self.reply(conn, box["reply"])

    @staticmethod
    def reply(conn, payload):
        try:
            conn.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        except OSError:
            pass

    def close(self):
        if not self.sock:
            return                                  # tidak pernah melayani: jangan sentuh socket TUI lain
        try:
            self.sock.close()
        except OSError:
            pass
        try:
            if os.stat(self.path).st_ino == self.inode:     # hanya hapus socket milik sendiri
                os.unlink(self.path)
        except OSError:
            pass


THEMES = {  # nama: (idx 256-warna, warna 8-warna)
    "cyan": (45, curses.COLOR_CYAN), "green": (41, curses.COLOR_GREEN),
    "amber": (214, curses.COLOR_YELLOW), "magenta": (171, curses.COLOR_MAGENTA),
    "blue": (39, curses.COLOR_BLUE),
}
CONTROL_SETTINGS["theme"] = (_choice(list(THEMES)), False, lambda app, v: app.init_colors())

SYM_U = dict(tl="┌", tr="┐", bl="└", br="┘", h="─", v="│", full="█", empty="░",
             spark=" ▁▂▃▄▅▆▇█", on="●", off="○", wait="◌", bad="✖", up="▲", dn="▼",
             sel="▸", dnl="↓", upl="↑", deg="°", mask="•", logo="◉")
SYM_A = dict(tl="+", tr="+", bl="+", br="+", h="-", v="|", full="#", empty=".",
             spark=" .:-=+*#@", on="*", off="o", wait="~", bad="x", up="^", dn="v",
             sel=">", dnl="v", upl="^", deg=" ", mask="*", logo="#")


class App:
    def __init__(self, args):
        self.args = args
        self.demo = args.demo
        self.cfg = Config(args.config)
        if args.ascii:
            self.cfg["ascii"] = True
        self.q = queue.Queue()
        self.stack = []
        self.toast_msg = None
        self.busy = None
        self.running = True
        self.stop_on_exit = False
        self.kiosk_requested = False
        self.kiosk_proc = None
        self.restart_requested = False
        self.limiter = mg.SpeedLimiter()
        usage_file = mg.USAGE_FILE if os.geteuid() == 0 and not self.demo else os.path.join(RUN, "usage.json")
        self.usage = mg.UsageMeter(usage_file)
        self.notifier = mg.Notifier()
        self.mg_running = False
        self.mg_next = 0.0
        self.mg_seen = None
        self.mg_apps = ({}, None, 0.0)
        self.charger = devicecare.ChargeLimiter()
        self.charge_status = "-"
        self.auto_update_next = time.monotonic() + 600      # pertama 10 menit setelah mulai
        self.auto_update_running = False
        self.logbuf = collections.deque(maxlen=300)
        self.display = Display(self.demo)
        self.hs = Hotspot(self)
        self.stats = Stats(self)
        self.upstream_monitor = UpstreamMonitor(self)
        self.gps_recorder = GPSRecorder(self) if GPS_ENABLED and not self.demo else None
        self.buttons = None
        self.last_input = time.time()
        self.battery_low_since = None
        self.battery_shutdown_deadline = None
        self.battery_shutdown_started = False
        self.battery_last_notice = None
        self.idle_hotspot_since = None
        self.idle_stop_pending = False
        self.idle_stop_logged = False
        self.idle_stop_attempted = False
        cpu_state_path = os.path.join(RUN, "cpu-policy-original.json")
        self.cpu_profile_applied = ("balanced" if self.cfg["cpu_profile"] == "balanced"
                                    and not os.path.isfile(cpu_state_path) else None)
        self.cpu_profile_pending = None
        self.cpu_profile_retry_after = 0.0
        self.scr = None
        self.set_symbols()

    # -- dasar -----------------------------------------------------------------------
    def log(self, msg):
        self.logbuf.append(time.strftime("%H:%M:%S ") + msg)

    def set_symbols(self):
        self.sym = SYM_A if self.cfg["ascii"] else SYM_U

    def margin(self):
        """Baris kosong di atas layar; dikurangi pada terminal pendek (sisakan >= 10 baris)."""
        h = self.scr.getmaxyx()[0]
        return max(0, min(self.cfg["top_margin"], h - 10))

    def size(self):
        # Ukuran logis (tanpa margin atas): semua layar menggambar dalam ruang ini,
        # sehingga footer/toast/menu tidak terdorong ke luar layar.
        h, w = self.scr.getmaxyx()
        return max(1, h - self.margin()), w

    def push(self, s):
        self.stack.append(s)

    def pop(self):
        if len(self.stack) > 1:
            self.stack.pop()

    def pop_to_root_menu(self):
        while len(self.stack) > 2:
            self.stack.pop()

    def toast(self, msg, kind="info", secs=3.0):
        self.toast_msg = (msg, kind, time.time() + secs)

    def post(self, fn):
        self.q.put(fn)

    def job(self, label, fn, then=None):
        if self.busy:
            self.toast("Sedang sibuk: %s" % self.busy, "warn")
            return
        self.busy = label

        def run():
            err, res = None, None
            try:
                res = fn()
            except Exception as e:  # noqa
                err = e
                self.log("ERR %s: %s" % (label, e))

            def fin():
                self.busy = None
                if err:
                    self.toast("Gagal: %s" % err, "bad", 7)
                elif then:
                    then(res)
                else:
                    self.toast("Selesai: %s" % label, "good")
            self.post(fin)
        threading.Thread(target=run, daemon=True).start()

    def request_cpu_profile(self, profile, persist=False, reason=""):
        if self.cpu_profile_pending or self.busy:
            if persist:
                self.toast("CPU belum bisa diubah: %s" % (self.busy or "perubahan sedang berjalan"), "warn")
            return
        if not persist and time.monotonic() < self.cpu_profile_retry_after:
            return
        if profile == self.cpu_profile_applied:
            if persist and self.cfg["cpu_profile"] != profile:
                self.cfg["cpu_profile"] = profile
                self.cfg.save()
            return
        self.cpu_profile_pending = profile

        def apply():
            try:
                policies = apply_cpu_profile(profile)
                if persist:
                    self.cfg["cpu_profile"] = profile
                    self.cfg.save()
                return policies
            except Exception:
                self.cpu_profile_pending = None
                self.cpu_profile_retry_after = time.monotonic() + 300
                raise

        def completed(policies):
            self.cpu_profile_applied = profile
            self.cpu_profile_pending = None
            self.cpu_profile_retry_after = 0.0
            maxima = [policy["max_mhz"] for policy in policies if policy.get("max_mhz")]
            detail = " · max %s MHz" % max(maxima) if maxima else ""
            message = "Profil CPU %s aktif%s" % (profile.upper(), detail)
            self.log(message + ((" (%s)" % reason) if reason else ""))
            self.toast(message, "good", 5)

        self.job("Mengubah profil CPU ke %s" % profile.upper(), apply, then=completed)

    def blank_screen(self):
        self.display.blank(True, self.cfg["brightness"])
        self.scr.erase()
        self.scr.refresh()

    def wake(self):
        self.last_input = time.time()
        self.display.blanked = False
        try:
            self.display.blank(False, self.cfg["brightness"])
            self.display.set_pct(self.cfg["brightness"])
        except Exception:
            pass
        # Kernel/console blanking (consoleblank/VT powersave) can blank deeper
        # than backlight; re-enable output on wake.
        try:
            sh("setterm -term linux -blank 0 -powersave off", timeout=2)
        except Exception:
            pass
        try:
            wr("/sys/class/graphics/fb0/blank", 0)
        except Exception:
            pass
        try:
            self.scr.erase()
            self.scr.refresh()
        except Exception:
            pass

    # -- warna -------------------------------------------------------------------------
    def init_colors(self):
        curses.start_color()
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        rich = curses.COLORS >= 256
        acc = THEMES.get(self.cfg["theme"], THEMES["cyan"])[0 if rich else 1]
        g, y, r = (41, 220, 203) if rich else (curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_RED)
        dim = 245 if rich else curses.COLOR_WHITE
        bg = -1
        for i, (f, b) in enumerate([(acc, bg), (g, bg), (y, bg), (r, bg), (dim, bg),
                                    (curses.COLOR_BLACK, acc), (curses.COLOR_WHITE, bg)], 1):
            try:
                curses.init_pair(i, f, b)
            except curses.error:
                pass
        B = curses.A_BOLD
        self.c = dict(
            acc=curses.color_pair(1), acc_b=curses.color_pair(1) | B,
            good=curses.color_pair(2), good_b=curses.color_pair(2) | B,
            warn=curses.color_pair(3), warn_b=curses.color_pair(3) | B,
            bad=curses.color_pair(4), bad_b=curses.color_pair(4) | B,
            dim=curses.color_pair(5) | (0 if rich else curses.A_DIM),
            hl=curses.color_pair(6) | B, wh=curses.color_pair(7), wh_b=curses.color_pair(7) | B,
        )

    def level_color(self, pct, inv=False):
        if inv:
            return self.c["good"] if pct > 50 else self.c["warn"] if pct > 20 else self.c["bad"]
        return self.c["good"] if pct < 60 else self.c["warn"] if pct < 85 else self.c["bad"]

    # -- primitif gambar ----------------------------------------------------------------
    def put(self, y, x, s, attr=0):
        h, w = self.scr.getmaxyx()
        y += self.margin()
        if y < 0 or y >= h or x >= w or not s:
            return
        if x < 0:
            s, x = s[-x:], 0
        s = s[:max(0, w - x)]
        if y == h - 1 and x + len(s) >= w:
            s = s[:w - x - 1]
        try:
            self.scr.addstr(y, x, s, attr)
        except curses.error:
            pass

    def box(self, y, x, h, w, title="", attr=None):
        if h < 2 or w < 4:
            return
        S = self.sym
        a = attr or self.c["dim"]
        self.put(y, x, S["tl"] + S["h"] * (w - 2) + S["tr"], a)
        for i in range(1, h - 1):
            self.put(y + i, x, S["v"], a)
            self.put(y + i, x + w - 1, S["v"], a)
        self.put(y + h - 1, x, S["bl"] + S["h"] * (w - 2) + S["br"], a)
        if title:
            self.put(y, x + 2, " %s " % title, self.c["acc_b"])

    def bar(self, y, x, w, pct, col):
        pct = max(0.0, min(100.0, pct))
        n = int(round(w * pct / 100.0))
        self.put(y, x, self.sym["full"] * n, col)
        self.put(y, x + n, self.sym["empty"] * (w - n), self.c["dim"])

    def spark_str(self, vals, w, vmax):
        sp = self.sym["spark"]
        vals = list(vals)[-w:]
        out = []
        for v in vals:
            idx = int(v / float(vmax) * (len(sp) - 1)) if vmax else 0
            if v > 0 and idx == 0:
                idx = 1
            out.append(sp[min(len(sp) - 1, idx)])
        return "".join(out).rjust(w)

    def chart(self, y, x, w, H, vals, vmax, col):
        vals = ([0.0] * w + list(vals))[-w:]
        S = self.sym
        blocks = [" ", "▁", "▂", "▃", "▄", "▅", "▆", "▇", "█"] if S is SYM_U else [" ", ".", ".", ":", ":", "=", "=", "#", "#"]
        for r in range(H):                    # r=0 baris paling atas
            line = []
            level = (H - 1 - r) * 8
            for v in vals:
                e = int(round(v / float(vmax) * H * 8)) if vmax else 0
                line.append(blocks[max(0, min(8, e - level))])
            self.put(y + r, x, "".join(line), col)

    def draw_row(self, y, x, segs, maxw):
        cx = x
        for sg in segs:
            if cx >= x + maxw:
                break
            if sg[0] == "@bar":
                _, pct, bw, col = sg
                self.bar(y, cx, min(bw, x + maxw - cx), pct, col)
                cx += bw
            elif sg[0] == "@spark":
                _, vals, wd, vmax, col = sg
                self.put(y, cx, self.spark_str(vals, wd, vmax), col)
                cx += wd
            else:
                t, a = sg
                self.put(y, cx, t[:max(0, x + maxw - cx)], a)
                cx += len(t)

    def panel(self, y, x, w, title, rows, maxh):
        """Gambar panel berbingkai; kembalikan tinggi yang dipakai."""
        h = min(len(rows) + 2, maxh)
        if h < 3:
            return maxh
        self.box(y, x, h, w, title)
        for i, segs in enumerate(rows[:h - 2]):
            self.draw_row(y + 1 + i, x + 2, segs, w - 4)
        return h

    def header(self, left, right=""):
        h, w = self.size()
        a = self.c["hl"]
        self.put(0, 0, " " * w, a)
        self.put(0, 0, left, a)
        if right:
            self.put(0, max(len(left) + 1, w - len(right)), right[:max(0, w - len(left) - 1)], a)

    def tabbar(self, y, tabs, active):
        h, w = self.size()
        self.put(y, 0, " " * w, self.c["dim"])
        if sum(len(t) + 3 for t in tabs) + 1 <= w:
            x = 1
            for i, t in enumerate(tabs):
                lbl = " %s " % t
                self.put(y, x, lbl, self.c["hl"] if i == active else self.c["dim"])
                x += len(lbl) + 1
            return
        # Layar sempit (portrait): tab aktif di tengah, tetangga bila muat, posisi i/n.
        center = " %s " % tabs[active]
        pos = " %d/%d" % (active + 1, len(tabs))
        left = "< %s" % tabs[active - 1]
        right = "%s >" % tabs[(active + 1) % len(tabs)]
        x = max(1, (w - len(center)) // 2)
        if x - len(left) - 1 >= 1:
            self.put(y, x - len(left) - 1, left, self.c["dim"])
        self.put(y, x, center, self.c["hl"])
        if x + len(center) + len(pos) + 1 < w:
            self.put(y, w - len(pos) - 1, pos, self.c["acc"])
            if x + len(center) + 1 + len(right) < w - len(pos) - 1:
                self.put(y, x + len(center) + 1, right, self.c["dim"])

    def status_chips(self, chips):
        """Header kanan: chip status berurutan prioritas; yang tidak muat dibuang dari belakang."""
        h, w = self.size()
        room = w - 14
        text = ""
        for chip in chips:
            if not chip:
                continue
            candidate = (text + "  " + chip) if text else chip
            if len(candidate) > room:
                break
            text = candidate
        return text + " "

    def footer(self, hints):
        h, w = self.size()
        # baris toast / sibuk
        y = h - 2
        self.put(y, 0, " " * w, 0)
        if self.busy:
            sp = "|/-\\"[int(time.time() * 8) % 4]
            self.put(y, 1, "%s %s..." % (sp, self.busy), self.c["warn_b"])
        elif self.toast_msg:
            msg, kind, exp = self.toast_msg
            col = {"good": "good_b", "bad": "bad_b", "warn": "warn_b"}.get(kind, "acc_b")
            self.put(y, 1, msg[:w - 2], self.c[col])
        # baris tombol: label dipendekkan bertahap agar semua petunjuk muat di layar sempit
        self.put(h - 1, 0, " " * (w - 1), self.c["dim"])
        short_keys = {"VOL+": "+", "VOL-": "-", "PWR": "P", "PWR tahan": "P~", "VOL+/-": "+/-"}
        variants = [
            hints,
            [(k, lbl.split()[0]) for k, lbl in hints],
            [(short_keys.get(k, k), lbl.split()[0]) for k, lbl in hints],
        ]
        chosen = variants[-1]
        for variant in variants:
            if sum(len(k) + len(lbl) + 3 for k, lbl in variant) <= w - 1:
                chosen = variant
                break
        x = 1
        for k, lbl in chosen:
            if x >= w - 2:
                break
            self.put(h - 1, x, k, self.c["acc_b"])
            x += len(k) + 1
            self.put(h - 1, x, lbl, self.c["dim"])
            x += len(lbl) + 2

    # -- loop utama -----------------------------------------------------------------------
    def dispatch(self, ev):
        self.last_input = time.time()
        if self.display.blanked:
            self.wake()
            return
        try:
            self.stack[-1].key(self, ev)
        except Exception:
            pass

    def start_kiosk(self):
        """Jalankan kiosk.py sebagai proses anak. TUI tidak ditutup: dashboard butuh kanal
        kontrolnya, dan hotspot/otomasi tetap diawasi. Tombol fisik diserahkan ke kiosk."""
        if self.buttons:
            self.buttons.stop_flag = True
            self.buttons.join(1.5)
            self.buttons = None
        try:
            curses.endwin()
        except curses.error:
            pass
        self.log("masuk mode kiosk")
        self.kiosk_proc = subprocess.Popen([sys.executable, script_path("kiosk.py")])

    def finish_kiosk(self):
        self.kiosk_proc = None
        self.log("kembali dari mode kiosk")
        self.buttons = Buttons(self.q, grab=not self.args.no_grab)
        self.buttons.start()
        self.last_input = time.time()
        try:
            self.scr.clear()
            curses.curs_set(0)
        except curses.error:
            pass
        # cage/sway bisa mengubah font konsol: pasang lagi font besar seperti pocotui-tty.
        for font in ("/usr/share/consolefonts/ter-132n.psf.gz", "/usr/share/consolefonts/ter-v32n.psf.gz"):
            if os.path.isfile(font) and shutil.which("setfont"):
                sh(["setfont", font], timeout=3)
                break

    def tick(self):
        now = time.time()
        if (self.cfg["auto_update"] and not self.demo and not self.auto_update_running
                and time.monotonic() >= self.auto_update_next):
            self.auto_update_next = time.monotonic() + 3600
            auto_update_run(self)
        if time.monotonic() >= self.mg_next and not self.mg_running:
            self.mg_next = time.monotonic() + 30
            self.mg_running = True
            threading.Thread(target=multiguna_tick, args=(self,), daemon=True).start()
        if self.kiosk_proc:
            self.last_input = now                 # jangan matikan layar saat kiosk tampil
        if self.toast_msg and now > self.toast_msg[2]:
            self.toast_msg = None
        to = self.cfg["screen_timeout"]
        if (to and not self.display.blanked and now - self.last_input > to
                and not self.busy and self.battery_low_since is None):
            self.blank_screen()
        if (self.hs.state == "on" and not self.demo and self.cfg["captive_portal"] and not self.busy
                and not self.hs.pid("captive") and now - getattr(self, "_captive_restart_at", 0) > 30):
            # Portal mati sementara firewall tetap mengalihkan port 80: klien tidak bisa login sama sekali.
            self._captive_restart_at = now
            self.log("captive portal berhenti; menjalankan ulang")
            try:
                self.hs.start_captive_portal()
            except Exception as error:  # noqa
                self.log("ERR captive portal: %s" % error)
                self.toast("Captive portal gagal dijalankan ulang", "bad", 6)
        if self.hs.state == "on" and not self.demo and not (self.hs.pid("hostapd") and self.hs.pid("dnsmasq")):
            self.hs.state, self.hs.error = "error", "proses hostapd/dnsmasq berhenti"
            self.log("ERR hostapd/dnsmasq berhenti tiba-tiba")
            self.toast("Hotspot berhenti tiba-tiba!", "bad", 8)
            self.wake()
        self.update_safety_automations()
        check_update_restart(self)
        self.update_cpu_power_profile()

    def update_cpu_power_profile(self):
        data = self.stats.d or {}
        sample_time = data.get("ts")
        fresh = (isinstance(sample_time, (int, float))
                 and 0 <= time.time() - sample_time <= max(15, self.cfg["refresh"] * 4))
        battery = data.get("bat") or {}
        eco = (self.cfg["auto_eco_battery"] and fresh
               and isinstance(battery.get("pct"), (int, float))
               and battery["pct"] <= 20
               and str(battery.get("status", "")).strip().lower() == "discharging"
               and not data.get("charger", False))
        desired = "eco" if eco else self.cfg["cpu_profile"]
        if desired != self.cpu_profile_applied and self.cpu_profile_pending is None and not self.busy:
            reason = "baterai <=20% dan discharging" if eco else "kondisi baterai normal"
            self.request_cpu_profile(desired, reason=reason)

    def update_safety_automations(self):
        if self.demo:
            return
        monotonic_now = time.monotonic()
        data = self.stats.d or {}
        sample_time = data.get("ts")
        sample_fresh = (isinstance(sample_time, (int, float))
                        and 0 <= time.time() - sample_time <= max(15, self.cfg["refresh"] * 4))

        battery = data.get("bat") or {}
        low_battery = (
            self.cfg["low_battery_shutdown"] and sample_fresh
            and isinstance(battery.get("pct"), (int, float))
            and battery["pct"] <= 15
            and str(battery.get("status", "")).strip().lower() == "discharging"
            and not data.get("charger", False)
        )
        if low_battery:
            if self.battery_low_since is None:
                self.battery_low_since = monotonic_now
                self.log("baterai <=15% saat discharging; shutdown dibatalkan bila charger terpasang")
                self.toast("Baterai <=15%; sambungkan charger untuk mencegah shutdown otomatis", "warn", 35)
                if getattr(getattr(self, "display", None), "blanked", False):
                    self.wake()
            elif (self.battery_shutdown_deadline is None
                  and monotonic_now - self.battery_low_since >= 30):
                self.battery_shutdown_deadline = monotonic_now + 30
                self.battery_last_notice = None
                self.log("shutdown baterai dijadwalkan dalam 30 detik")
            if self.battery_shutdown_deadline is not None:
                remaining = max(0, int(self.battery_shutdown_deadline - monotonic_now + 0.999))
                notice_bucket = remaining // 10
                if notice_bucket != self.battery_last_notice:
                    self.battery_last_notice = notice_bucket
                    self.toast("Shutdown baterai dalam %d dtk; sambungkan charger untuk membatalkan"
                               % remaining, "bad", 11)
                if remaining == 0 and not self.battery_shutdown_started and not self.busy:
                    self.battery_shutdown_started = True

                    def poweroff():
                        if os.geteuid() != 0:
                            raise RuntimeError("shutdown otomatis memerlukan hak root")
                        if self.hs.state == "on":
                            self.hs.stop()
                        command = which("poweroff")
                        args = [command] if command else ([which("shutdown"), "-h", "now"] if which("shutdown") else None)
                        if not args:
                            raise RuntimeError("perintah poweroff/shutdown tidak ditemukan")
                        rc, output = sh(args, timeout=15)
                        if rc:
                            raise RuntimeError(output or "perintah shutdown gagal")

                    def attempt():
                        try:
                            poweroff()
                        except Exception:
                            # Coba lagi 60 detik kemudian (bila baterai masih rendah), bukan menyerah.
                            def retry():
                                self.battery_shutdown_started = False
                                self.battery_shutdown_deadline = time.monotonic() + 60
                                self.battery_last_notice = None
                            self.post(retry)
                            raise

                    self.log("shutdown perangkat dimulai karena baterai <=15%")
                    self.job("Shutdown baterai rendah", attempt,
                             then=lambda _: setattr(self, "running", False))
        else:
            if self.battery_low_since is not None or self.battery_shutdown_deadline is not None:
                self.log("shutdown baterai dibatalkan: kondisi baterai aman/charger terpasang")
                if self.battery_shutdown_deadline is not None:
                    self.toast("Shutdown baterai dibatalkan", "good", 5)
            self.battery_low_since = None
            self.battery_shutdown_deadline = None
            self.battery_shutdown_started = False
            self.battery_last_notice = None

        idle_timeout = self.cfg["idle_hotspot_timeout"]
        clients_valid = (
            sample_fresh and data.get("clients_valid") is True
            and self.hs.state == "on"
        )
        if not idle_timeout or self.hs.state != "on":
            self.idle_hotspot_since = None
            self.idle_stop_pending = False
            self.idle_stop_logged = False
            self.idle_stop_attempted = False
        elif clients_valid:
            if data.get("clients"):
                self.idle_hotspot_since = None
                self.idle_stop_logged = False
                self.idle_stop_attempted = False
            else:
                if self.idle_hotspot_since is None:
                    self.idle_hotspot_since = monotonic_now
                    self.log("hotspot idle: mulai hitung 30 menit tanpa klien")
                elif (monotonic_now - self.idle_hotspot_since >= idle_timeout
                      and not self.idle_stop_pending and not self.idle_stop_attempted):
                    if not self.idle_stop_logged:
                        self.log("hotspot idle 30 menit; mematikan AP")
                        self.idle_stop_logged = True
                    if not self.busy:
                        self.idle_stop_pending = True
                        self.idle_stop_attempted = True

                        def stop_idle_hotspot():
                            try:
                                return self.hs.stop()
                            finally:
                                self.idle_stop_pending = False

                        self.job("Mematikan hotspot idle", stop_idle_hotspot,
                                 then=lambda _: self.toast("Hotspot dimatikan setelah 30 menit tanpa klien", "info", 6))
        else:
            # Missing/stale client samples cannot be treated as an empty AP.
            self.idle_hotspot_since = None
            self.idle_stop_logged = False

    def run(self, scr):
        self.scr = scr
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        scr.keypad(True)
        scr.timeout(60)
        self.init_colors()
        self.display.set_pct(self.cfg["brightness"])
        # Disable kernel console blanking/powersave so display can be woken.
        try:
            sh("setterm -term linux -blank 0 -powersave off", timeout=2)
        except Exception:
            pass
        try:
            wr("/sys/class/graphics/fb0/blank", 0)
        except Exception:
            pass
        self.stack = [DashScreen()]
        self.buttons = Buttons(self.q, grab=not self.args.no_grab)
        self.buttons.start()
        self.stats.start()
        self.upstream_monitor.start()
        if self.gps_recorder:
            self.gps_recorder.start()
        self.control = ControlServer(self)
        self.control.start()
        try:
            write_private(os.path.join(RUN, "tui.pid"), str(os.getpid()))   # untuk watchdog
        except OSError:
            pass
        # Proses ini sudah menjalankan kode terpasang terbaru: penanda restart lama tidak berlaku.
        try:
            os.unlink(restart_flag_path())
        except OSError:
            pass
        self.log("%s v%s mulai%s" % ("POCO-TUI", VERSION, " (mode demo)" if self.demo else ""))
        if self.demo:
            self.log("Mode demo: tidak ada perubahan pada sistem")
        elif self.buttons and not find_key_devices():
            self.log("Tombol evdev tidak ditemukan - pakai keyboard")
        if self.cfg["autostart"] and self.hs.state == "off":
            start_hotspot(self)
        if self.cfg["cctv_motion"] and not self.demo and not camera_pid():
            self.post(lambda: camera_start(self))      # mode CCTV bertahan setelah reboot
        if (self.cfg["cpu_profile"] != "balanced"
                or os.path.isfile(os.path.join(RUN, "cpu-policy-original.json"))):
            self.request_cpu_profile(self.cfg["cpu_profile"], reason="profil tersimpan")
        keymap = {curses.KEY_UP: "up", ord("k"): "up", curses.KEY_DOWN: "down", ord("j"): "down",
                  10: "ok", 13: "ok", curses.KEY_ENTER: "ok", ord(" "): "ok", ord("l"): "ok",
                  27: "back", curses.KEY_BACKSPACE: "back", 127: "back", ord("q"): "back",
                  curses.KEY_LEFT: "back", ord("h"): "back"}
        while self.running:
            try:
                while True:
                    ev = self.q.get_nowait()
                    if callable(ev):
                        ev()
                    elif not self.kiosk_proc:
                        self.dispatch(ev)
            except queue.Empty:
                pass
            if self.kiosk_proc:
                # Mode kiosk: layar milik browser; TUI hanya melayani kanal kontrol & otomasi.
                self.tick()
                if self.kiosk_proc.poll() is not None:
                    self.finish_kiosk()
                else:
                    time.sleep(0.1)
                continue
            ch = scr.getch()
            self.tick()
            if ch != -1 and self.display.blanked:
                self.last_input = time.time()
                self.wake()
                continue
            if ch in keymap:
                self.dispatch(keymap[ch])
            if self.display.blanked:
                continue
            try:
                scr.erase()
                self.stack[-1].draw(self)
            except Exception as e:  # jangan sampai crash karena gambar
                self.log("ERR draw: %s" % e)
                self.put(0, 0, "draw error: %s" % e, self.c["bad"])
            scr.refresh()

    def draw_podman(self, scr):
        h, w = self.size()
        scr.erase()
        self.put(0, 0, "PODMAN INFO", self.c["acc_b"])
        out = self.sh("podman ps -a 2>&1 || docker ps -a 2>&1") if hasattr(self, "sh") else None
        if out is None:
            import subprocess
            r = subprocess.run("podman ps -a 2>&1 || docker ps -a 2>&1", shell=True, capture_output=True, text=True)
            out = (r.stdout or "") + (r.stderr or "")
        for i, line in enumerate((out or "(no output)").splitlines()[:h - 2]):
            self.put(2 + i, 2, line[:w - 4], self.c["dim"])
        scr.refresh()

    def shutdown(self):
        self.charger.release()
        try:
            self.usage.save()
        except Exception:  # noqa
            pass
        proc = getattr(self, "kiosk_proc", None)
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if getattr(self, "control", None):
            self.control.close()
        self.upstream_monitor.stop_event.set()
        if self.upstream_monitor.is_alive():
            self.upstream_monitor.join(1.0)
        if self.gps_recorder:
            self.gps_recorder.stop_event.set()
            if self.gps_recorder.is_alive():
                self.gps_recorder.join(4.0)
        if self.buttons:
            self.buttons.stop_flag = True
            self.buttons.join(1.0)
        if self.display.blanked:
            self.display.blank(False, self.cfg["brightness"])
        self.cfg.save()
        if self.stop_on_exit:
            # Tunggu start/stop yang sedang berjalan selesai, lalu bersihkan juga
            # hotspot yang gagal setengah jalan (state error).
            # stop() memakai lock hotspot, jadi menunggu start yang sedang berjalan selesai.
            if self.hs.state in ("on", "error", "starting", "stopping"):
                self.hs.stop()


def main():
    global RUN
    ap = argparse.ArgumentParser(description="POCO-TUI: dashboard + mini hotspot gateway (3 tombol)")
    ap.add_argument("--demo", action="store_true", help="mode simulasi, tidak mengubah sistem")
    ap.add_argument("--config", help="path file konfigurasi")
    ap.add_argument("--no-grab", action="store_true", help="jangan ambil alih tombol (EVIOCGRAB)")
    ap.add_argument("--ascii", action="store_true", help="paksa karakter ASCII")
    ap.add_argument("--version", action="version", version="POCO-TUI " + VERSION)
    args = ap.parse_args()

    if not args.config:
        args.config = ("/etc/pocotui/config.json" if os.geteuid() == 0 and not args.demo
                       else os.path.expanduser("~/.config/pocotui/config.json"))
    if args.demo or not os.access("/run", os.W_OK):
        RUN = "/tmp/pocotui-%d" % os.getuid()
        ensure_private_dir(RUN)          # /tmp bisa ditulis siapa saja: cek pemilik & symlink
    else:
        os.makedirs(RUN, exist_ok=True)  # /run hanya root; dnsmasq (nobody) perlu menulis di sini

    for loc in ("", "C.UTF-8", "en_US.UTF-8"):
        try:
            locale.setlocale(locale.LC_ALL, loc)
            break
        except locale.Error:
            continue
    if "utf" not in (locale.getpreferredencoding(False) or "").lower().replace("-", ""):
        args.ascii = True
    os.environ.setdefault("ESCDELAY", "25")
    os.environ.setdefault("TERM", "linux")

    app = App(args)
    signal.signal(signal.SIGTERM, lambda *a: setattr(app, "running", False))
    try:
        curses.wrapper(app.run)
    except KeyboardInterrupt:
        pass
    finally:
        app.shutdown()
    if app.restart_requested and not app.kiosk_requested:
        # Jalankan ulang TUI (mis. setelah update); hotspot tetap berjalan dan diadopsi lagi.
        os.execv(sys.executable, [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:])
    if app.kiosk_requested:
        # Ganti proses ini dengan kiosk di terminal yang sama; kiosk kembali ke TUI saat
        # POWER ditahan. Hotspot tetap berjalan dan diadopsi lagi oleh TUI.
        os.environ["POCOTUI_ARGV"] = json.dumps([os.path.abspath(sys.argv[0])] + sys.argv[1:])
        script = script_path("kiosk.py")
        try:
            os.execv(sys.executable, [sys.executable, script])
        except OSError as error:
            # Gagal pindah ke kiosk (mis. kiosk.py belum terpasang): kembali ke TUI.
            print("Mode kiosk gagal (%s): %s; kembali ke TUI." % (script, error), file=sys.stderr)
            os.environ.pop("POCOTUI_ARGV", None)
            time.sleep(2)
            os.execv(sys.executable, [sys.executable] + [os.path.abspath(sys.argv[0])] + sys.argv[1:])
    if app.hs.state == "on" and not app.stop_on_exit:
        print("POCO-TUI selesai. Hotspot masih berjalan (jalankan lagi untuk mengontrol).")


if __name__ == "__main__":
    main()
