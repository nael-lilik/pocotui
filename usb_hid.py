#!/usr/bin/env python3
"""HP sebagai keyboard & mouse USB (HID gadget, configfs).

Keyboard dan mouse memakai "boot protocol" standar sehingga dikenali semua PC tanpa driver,
termasuk di BIOS/UEFI. Laporan HID ditulis ke /dev/hidgN; perangkat itu muncul setelah gadget
terikat ke controller USB. Tata letak keyboard: US (QWERTY), sama dengan default kebanyakan PC.
"""

import fcntl
import os
import select
import threading
import time

import usb_installer

KBD_FUNCTION = "hid.pocotui_kbd"
MOUSE_FUNCTION = "hid.pocotui_mouse"

# Deskriptor laporan keyboard boot standar (8 byte: modifier, reserved, 6 tombol).
KBD_REPORT_DESC = bytes([
    0x05, 0x01, 0x09, 0x06, 0xa1, 0x01, 0x05, 0x07, 0x19, 0xe0, 0x29, 0xe7, 0x15, 0x00,
    0x25, 0x01, 0x75, 0x01, 0x95, 0x08, 0x81, 0x02, 0x95, 0x01, 0x75, 0x08, 0x81, 0x03,
    0x95, 0x05, 0x75, 0x01, 0x05, 0x08, 0x19, 0x01, 0x29, 0x05, 0x91, 0x02, 0x95, 0x01,
    0x75, 0x03, 0x91, 0x03, 0x95, 0x06, 0x75, 0x08, 0x15, 0x00, 0x25, 0x65, 0x05, 0x07,
    0x19, 0x00, 0x29, 0x65, 0x81, 0x00, 0xc0,
])
# Mouse relatif: 3 tombol, X, Y, roda (4 byte).
MOUSE_REPORT_DESC = bytes([
    0x05, 0x01, 0x09, 0x02, 0xa1, 0x01, 0x09, 0x01, 0xa1, 0x00, 0x05, 0x09, 0x19, 0x01,
    0x29, 0x03, 0x15, 0x00, 0x25, 0x01, 0x95, 0x03, 0x75, 0x01, 0x81, 0x02, 0x95, 0x01,
    0x75, 0x05, 0x81, 0x03, 0x05, 0x01, 0x09, 0x30, 0x09, 0x31, 0x09, 0x38, 0x15, 0x81,
    0x25, 0x7f, 0x75, 0x08, 0x95, 0x03, 0x81, 0x06, 0xc0, 0xc0,
])

MOD = {"ctrl": 0x01, "shift": 0x02, "alt": 0x04, "win": 0x08, "gui": 0x08, "super": 0x08,
       "rctrl": 0x10, "rshift": 0x20, "altgr": 0x40, "ralt": 0x40}
KEYS = {
    "enter": 0x28, "esc": 0x29, "escape": 0x29, "backspace": 0x2a, "tab": 0x2b, "space": 0x2c,
    "capslock": 0x39, "printscreen": 0x46, "scrolllock": 0x47, "pause": 0x48, "insert": 0x49,
    "home": 0x4a, "pageup": 0x4b, "delete": 0x4c, "del": 0x4c, "end": 0x4d, "pagedown": 0x4e,
    "right": 0x4f, "left": 0x50, "down": 0x51, "up": 0x52, "menu": 0x65,
}
KEYS.update({"f%d" % n: 0x3a + n - 1 for n in range(1, 13)})
KEYS.update({chr(ord("a") + i): 0x04 + i for i in range(26)})
KEYS.update({str(n): 0x1e + n - 1 for n in range(1, 10)})
KEYS["0"] = 0x27
# Karakter tercetak (tata letak US): karakter -> (modifier, kode tombol)
CHARS = {" ": (0, 0x2c), "\n": (0, 0x28), "\t": (0, 0x2b)}
for i in range(26):
    CHARS[chr(ord("a") + i)] = (0, 0x04 + i)
    CHARS[chr(ord("A") + i)] = (MOD["shift"], 0x04 + i)
for digit, shifted, code in zip("1234567890", "!@#$%^&*()", range(0x1e, 0x28)):
    CHARS[digit] = (0, code)
    CHARS[shifted] = (MOD["shift"], code)
for plain, shifted, code in (("-", "_", 0x2d), ("=", "+", 0x2e), ("[", "{", 0x2f), ("]", "}", 0x30),
                             ("\\", "|", 0x31), (";", ":", 0x33), ("'", '"', 0x34), ("`", "~", 0x35),
                             (",", "<", 0x36), (".", ">", 0x37), ("/", "?", 0x38)):
    CHARS[plain] = (0, code)
    CHARS[shifted] = (MOD["shift"], code)

MAX_TEXT = 2000
MAX_MOVE = 4000                 # batas gerak mouse per perintah (piksel relatif)
_LOCK = threading.Lock()        # TUI/dashboard (thread) — antar-proses memakai flock di bawah
LOCK_FILE = os.environ.get("POCOTUI_HID_LOCK", "/run/pocotui-hid.lock")


class _Session:
    """Satu penulis HID pada satu waktu (thread + proses lain seperti bot Telegram)."""
    def __enter__(self):
        _LOCK.acquire()
        self.fd = None
        try:
            self.fd = os.open(LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX)
        except OSError:
            if self.fd is not None:
                os.close(self.fd)
            self.fd = None
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
        _LOCK.release()


class HIDError(RuntimeError):
    pass


def kbd_report(modifier=0, keys=()):
    keys = list(keys)[:6]
    return bytes([modifier, 0] + keys + [0] * (6 - len(keys)))


def mouse_report(buttons=0, dx=0, dy=0, wheel=0):
    def s8(value):
        return max(-127, min(127, int(value))) & 0xff
    return bytes([buttons & 0x07, s8(dx), s8(dy), s8(wheel)])


def parse_combo(combo):
    """'ctrl+alt+del' -> (modifier, [kode]). Nama tak dikenal -> HIDError."""
    modifier, keys = 0, []
    for part in str(combo).lower().replace(" ", "").split("+"):
        if not part:
            continue
        if part in MOD:
            modifier |= MOD[part]
        elif part in KEYS:
            keys.append(KEYS[part])
        else:
            raise HIDError("tombol tidak dikenal: %s" % part)
    if not keys and not modifier:
        raise HIDError("tombol kosong")
    return modifier, keys


class HID:
    def __init__(self, gadget=None, dev_root="/dev"):
        self.gadget = gadget or usb_installer.Gadget()
        self.dev_root = dev_root

    # -- aktif/nonaktif ------------------------------------------------------------------
    def status(self):
        kbd = self.gadget.gadget_with(KBD_FUNCTION)
        return {"active": bool(kbd), "keyboard": self.device(KBD_FUNCTION),
                "mouse": self.device(MOUSE_FUNCTION),
                "bound": bool(kbd and self.gadget.read(os.path.join(kbd, "UDC")))}

    def enable(self):
        def keyboard(path):
            self.gadget.write(os.path.join(path, "protocol"), "1")
            self.gadget.write(os.path.join(path, "subclass"), "1")
            self.gadget.write(os.path.join(path, "report_length"), "8")
            with open(os.path.join(path, "report_desc"), "wb") as f:
                f.write(KBD_REPORT_DESC)

        def mouse(path):
            self.gadget.write(os.path.join(path, "protocol"), "2")
            self.gadget.write(os.path.join(path, "subclass"), "1")
            self.gadget.write(os.path.join(path, "report_length"), "4")
            with open(os.path.join(path, "report_desc"), "wb") as f:
                f.write(MOUSE_REPORT_DESC)

        if not self.gadget.gadget_with(KBD_FUNCTION):
            self.gadget.add_functions({KBD_FUNCTION: keyboard, MOUSE_FUNCTION: mouse})
        return self.status()

    def disable(self):
        self.gadget.remove_functions([KBD_FUNCTION, MOUSE_FUNCTION])
        return self.status()

    def device(self, function):
        """/dev/hidgN milik fungsi: dari 'major:minor' di configfs, dicocokkan lewat /sys/dev/char."""
        gadget = self.gadget.gadget_with(function)
        if not gadget:
            return None
        devnum = self.gadget.read(os.path.join(gadget, "functions", function, "dev"))
        if not devnum:
            return None
        uevent = self.gadget.read("/sys/dev/char/%s/uevent" % devnum)
        for line in uevent.splitlines():
            if line.startswith("DEVNAME="):
                return os.path.join(self.dev_root, line.split("=", 1)[1])
        return None

    # -- kirim laporan -------------------------------------------------------------------
    def write(self, function, report):
        path = self.device(function)
        if not path:
            raise HIDError("keyboard/mouse USB belum aktif")
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        try:
            # Tanpa PC yang membaca laporan, tulisan bisa tertahan: jangan menggantung.
            _, ready, _ = select.select([], [fd], [], 1.0)
            if not ready:
                raise HIDError("PC tidak membaca input (kabel tersambung ke PC?)")
            os.write(fd, report)
        except BlockingIOError:
            raise HIDError("PC tidak membaca input (kabel tersambung ke PC?)")
        finally:
            os.close(fd)

    def press(self, modifier, keys, hold=0.02):
        self.write(KBD_FUNCTION, kbd_report(modifier, keys))
        time.sleep(hold)
        self.release()

    def release(self):
        """Lepas semua tombol; dicoba ulang agar tombol tidak tertahan (auto-repeat) di PC."""
        for attempt in range(5):
            try:
                self.write(KBD_FUNCTION, kbd_report())
                return
            except HIDError:
                if attempt == 4:
                    raise
                time.sleep(0.05)

    def key(self, combo):
        modifier, keys = parse_combo(combo)
        with _Session():
            self.press(modifier, keys)

    def type_text(self, text):
        if len(text) > MAX_TEXT:
            raise HIDError("teks terlalu panjang (maks %d karakter)" % MAX_TEXT)
        unknown = sorted({ch for ch in text if ch not in CHARS})
        if unknown:
            raise HIDError("karakter tidak didukung tata letak US: %s" % " ".join(unknown[:10]))
        with _Session():
            for ch in text:
                modifier, code = CHARS[ch]
                self.press(modifier, [code], hold=0.008)
                time.sleep(0.004)

    def mouse(self, dx=0, dy=0, wheel=0, buttons=0):
        """Gerak relatif; langkah besar dipecah menjadi beberapa laporan (maks ±127 per laporan)."""
        dx = max(-MAX_MOVE, min(MAX_MOVE, int(dx)))
        dy = max(-MAX_MOVE, min(MAX_MOVE, int(dy)))
        with _Session():
            self._move(dx, dy, wheel, buttons)

    def _move(self, dx, dy, wheel, buttons):
        while True:
            sx, sy = max(-127, min(127, dx)), max(-127, min(127, dy))
            self.write(MOUSE_FUNCTION, mouse_report(buttons, sx, sy, wheel))
            dx, dy, wheel = dx - sx, dy - sy, 0
            if not dx and not dy:
                break

    def click(self, button="left", double=False):
        mask = {"left": 1, "right": 2, "middle": 4}.get(button)
        if not mask:
            raise HIDError("tombol mouse tidak dikenal")
        with _Session():
            self._click(mask, double)

    def _click(self, mask, double):
        for _ in range(2 if double else 1):
            self.write(MOUSE_FUNCTION, mouse_report(mask))
            time.sleep(0.03)
            self.write(MOUSE_FUNCTION, mouse_report(0))
            time.sleep(0.05)
