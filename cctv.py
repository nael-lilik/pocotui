#!/usr/bin/env python3
"""CCTV: deteksi gerakan dari frame kamera, simpan foto kejadian, kirim ke Telegram, galeri.

Deteksi: frame JPEG diperkecil ke 64x48 abu-abu (Pillow) lalu dibandingkan dengan latar yang
diperbarui perlahan; gerakan bila cukup banyak piksel berubah. Foto disimpan di
/var/lib/pocotui/cctv/YYYY-MM-DD/HHMMSS.jpg, dibatasi umur dan ukuran total.
"""

import io
import os
import re
import shutil
import threading
import time

CCTV_DIR = os.environ.get("CCTV_DIR", "").strip() or "/var/lib/pocotui/cctv"
SENSITIVITY = {"rendah": (40, 0.08), "sedang": (28, 0.04), "tinggi": (18, 0.02)}   # (beda piksel, porsi area)
NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}/\d{6}\.jpg$")


def pillow():
    try:
        from PIL import Image
        return Image
    except ImportError:
        return None


class MotionDetector:
    def __init__(self, sensitivity="sedang"):
        self.pixel_delta, self.area = SENSITIVITY.get(sensitivity, SENSITIVITY["sedang"])
        self.background = None
        self.Image = pillow()

    def available(self):
        return self.Image is not None

    def score(self, jpeg):
        """Porsi area yang berubah (0..1), atau None bila frame tidak terbaca."""
        try:
            image = self.Image.open(io.BytesIO(jpeg))
            image.draft("L", (128, 96))                # dekode JPEG skala kecil: hemat CPU
            pixels = list(image.convert("L").resize((64, 48)).getdata())
        except Exception:  # noqa
            return None
        if self.background is None:
            self.background = [float(p) for p in pixels]
            return 0.0
        changed = sum(1 for p, b in zip(pixels, self.background) if abs(p - b) > self.pixel_delta)
        # Latar menyesuaikan perlahan (perubahan cahaya bertahap tidak dianggap gerakan).
        self.background = [b * 0.9 + p * 0.1 for p, b in zip(pixels, self.background)]
        return changed / float(len(pixels))

    def motion(self, jpeg):
        score = self.score(jpeg)
        return score is not None and score >= self.area, score


def save_event(jpeg, base=CCTV_DIR, now=None):
    now = now or time.localtime()
    folder = os.path.join(base, time.strftime("%Y-%m-%d", now))
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, time.strftime("%H%M%S", now) + ".jpg")
    with open(path, "wb") as f:
        f.write(jpeg)
    return path


def prune(base=CCTV_DIR, keep_days=7, max_mb=500):
    """Hapus folder hari yang lebih tua dari keep_days, lalu file terlama bila melebihi max_mb."""
    if not os.path.isdir(base):
        return
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - keep_days * 86400))
    for day in os.listdir(base):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and day < cutoff:
            shutil.rmtree(os.path.join(base, day), ignore_errors=True)
    files = sorted(events(base, limit=100000), key=lambda e: e["time"])
    total = sum(e["size"] for e in files)
    for event in files:
        if total <= max_mb * 1024 * 1024:
            break
        try:
            os.remove(event["path"])
            total -= event["size"]
        except OSError:
            pass


def events(base=CCTV_DIR, limit=60):
    """Foto kejadian terbaru dulu: [{path, rel, time, size}]."""
    out = []
    if not os.path.isdir(base):
        return out
    for day in sorted(os.listdir(base), reverse=True):
        folder = os.path.join(base, day)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder), reverse=True):
            if not re.fullmatch(r"\d{6}\.jpg", name):
                continue
            path = os.path.join(folder, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            out.append({"path": path, "rel": "%s/%s" % (day, name), "size": st.st_size,
                        "time": "%s %s:%s:%s" % (day, name[0:2], name[2:4], name[4:6])})
            if len(out) >= limit:
                return out
    return out


class CCTVWatcher:
    """Berjalan di proses server kamera sebagai 'viewer' permanen bila mode CCTV aktif."""

    def __init__(self, hub, sensitivity="sedang", cooldown=60, notify=None, base=CCTV_DIR):
        self.hub, self.cooldown, self.notify, self.base = hub, cooldown, notify, base
        self.detector = MotionDetector(sensitivity)
        self.last_event = 0.0
        self.stop = False

    def run(self):
        if not self.detector.available():
            print("CCTV: Pillow tidak ada (apk add py3-pillow); deteksi gerakan nonaktif", flush=True)
            return
        print("CCTV: deteksi gerakan aktif", flush=True)
        self.hub.join()
        seq, checked = 0, 0.0
        try:
            while not self.stop:
                frame, _error = self.hub.wait(seq, 15)
                if not frame:
                    time.sleep(5)              # kamera gagal: coba lagi (hub menyalakan ulang)
                    self.hub.leave()
                    self.hub.join()
                    continue
                seq = self.hub.seq
                if time.monotonic() - checked < 0.5:   # cukup 2 cek per detik
                    continue
                checked = time.monotonic()
                moved, score = self.detector.motion(frame)
                if moved and time.monotonic() - self.last_event >= self.cooldown:
                    self.last_event = time.monotonic()
                    path = save_event(frame, self.base)
                    print("CCTV: gerakan %.0f%% -> %s" % (score * 100, path), flush=True)
                    prune(self.base)
                    if self.notify:
                        threading.Thread(target=self.notify, args=(frame, score), daemon=True).start()
        finally:
            self.hub.leave()
