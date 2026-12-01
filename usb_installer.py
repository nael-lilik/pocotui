#!/usr/bin/env python3
"""USB installer disk: HP tampil sebagai CD-ROM / flashdisk berisi file ISO di PC.

Memakai Linux USB gadget (configfs) fungsi `mass_storage`:

- mode "cdrom": `cdrom=1`, seperti DriveDroid; cocok untuk ISO klasik (El Torito).
- mode "disk": flashdisk read-only; cocok untuk ISO "hybrid" modern (Ubuntu, Fedora, Debian,
  dsb.) dan boot UEFI.

Bila sudah ada gadget aktif (mis. jaringan USB postmarketOS), fungsi mass_storage ditambahkan ke
gadget itu (jaringan USB terputus sebentar saat gadget di-bind ulang). Bila belum ada, POCO-TUI
membuat gadget sendiri. Semua path sysfs bisa diarahkan ke direktori lain (`root`) untuk pengujian.
"""

import glob
import os
import subprocess
import time

FUNCTION = "mass_storage.pocotui"
OWN_GADGET = "pocotui"
ISO_DIRS_DEFAULT = ("/var/lib/pocotui/iso", "/root/iso", "/home/*/iso")
MODES = ("disk", "cdrom")


class USBError(RuntimeError):
    pass


def iso_dirs():
    configured = os.environ.get("ISO_DIR", "").strip()
    patterns = [configured] if configured else list(ISO_DIRS_DEFAULT)
    dirs = []
    for pattern in patterns:
        for path in sorted(glob.glob(pattern)):
            real = os.path.realpath(path)
            if os.path.isdir(real) and real not in dirs:
                dirs.append(real)
    return dirs


def list_images():
    """File .iso/.img di folder ISO, terbaru dulu."""
    images = []
    for base in iso_dirs():
        for name in sorted(os.listdir(base)):
            path = os.path.join(base, name)
            if not name.lower().endswith((".iso", ".img")) or not os.path.isfile(path):
                continue
            try:
                validate_image(path)                # symlink yang keluar folder tidak ditampilkan
            except USBError:
                continue
            st = os.stat(path)
            images.append({"path": path, "name": name, "size": st.st_size, "mtime": st.st_mtime})
    images.sort(key=lambda image: image["mtime"], reverse=True)
    return images


def validate_image(path):
    """Hanya file biasa di dalam folder ISO (realpath: symlink tidak bisa keluar dari folder)."""
    if not isinstance(path, str) or not path:
        raise USBError("file ISO tidak dipilih")
    real = os.path.realpath(path)
    allowed = iso_dirs()
    if not any(real.startswith(base.rstrip("/") + "/") for base in allowed):
        raise USBError("file harus berada di folder ISO (%s)" % (", ".join(allowed) or "belum ada"))
    if not os.path.isfile(real):
        raise USBError("file ISO tidak ditemukan")
    return real


class Gadget:
    def __init__(self, root="/sys/kernel/config/usb_gadget", udc_root="/sys/class/udc"):
        self.root = root
        self.udc_root = udc_root

    # -- helper sysfs ------------------------------------------------------------------
    @staticmethod
    def read(path, default=""):
        try:
            with open(path) as f:
                return f.read().strip()
        except OSError:
            return default

    @staticmethod
    def write(path, value):
        with open(path, "w") as f:
            f.write(value)

    def available(self):
        if not os.path.isdir(self.root):
            # configfs/libcomposite belum dimuat: coba sekali.
            subprocess.run(["modprobe", "libcomposite"], capture_output=True)
            if not os.path.isdir("/sys/kernel/config"):
                subprocess.run(["mount", "-t", "configfs", "none", "/sys/kernel/config"], capture_output=True)
        return os.path.isdir(self.root) and bool(self.udcs())

    def udcs(self):
        return sorted(os.listdir(self.udc_root)) if os.path.isdir(self.udc_root) else []

    def gadgets(self):
        return sorted(p for p in glob.glob(os.path.join(self.root, "*")) if os.path.isdir(p))

    def active_gadget(self):
        """Gadget yang sedang terikat ke controller USB (UDC), mis. jaringan USB postmarketOS."""
        for gadget in self.gadgets():
            if self.read(os.path.join(gadget, "UDC")):
                return gadget
        return None

    def gadget_with(self, function):
        """Gadget yang memuat fungsi tertentu (gadget sistem atau gadget milik POCO-TUI)."""
        for gadget in self.gadgets():
            if os.path.isdir(os.path.join(gadget, "functions", function)):
                return gadget
        return None

    def our_gadget(self):
        return self.gadget_with(FUNCTION)

    # -- fungsi gadget umum (dipakai mass storage dan HID keyboard/mouse) -----------------------
    def add_functions(self, functions):
        """functions: {nama: configure(path_fungsi)}. Ditambahkan ke gadget aktif, atau gadget
        POCO-TUI dibuat bila belum ada. Satu kali rebind untuk semua fungsi."""
        if not self.available():
            raise USBError("USB gadget (configfs) tidak tersedia di kernel ini")
        gadget = self.active_gadget() or self.gadget_with(next(iter(functions))) or self.create_own_gadget()

        def add():
            config = self.first_config(gadget)
            for name, configure in functions.items():
                path = os.path.join(gadget, "functions", name)
                os.makedirs(path, exist_ok=True)
                configure(path)
                link = os.path.join(config, name)
                if not os.path.lexists(link):
                    os.symlink(path, link)

        self.rebind(gadget, add)
        return gadget

    def remove_functions(self, names, before_remove=None):
        """Lepas fungsi dari gadget; gadget POCO-TUI dihapus bila tidak tersisa fungsi lain."""
        gadget = next((g for g in map(self.gadget_with, names) if g), None)
        if not gadget:
            return

        def remove():
            for name in names:
                path = os.path.join(gadget, "functions", name)
                if not os.path.isdir(path):
                    continue
                if before_remove:
                    before_remove(path)
                for link in glob.glob(os.path.join(gadget, "configs", "*", name)):
                    os.unlink(link)
                self.remove_dir(path)

        own = os.path.basename(gadget) == OWN_GADGET
        remaining = lambda: [f for f in os.listdir(os.path.join(gadget, "functions"))]  # noqa: E731
        self.rebind(gadget, remove)
        if own and not remaining():
            # Gadget buatan kita tanpa fungsi lain: lepas dan bersihkan.
            if self.read(os.path.join(gadget, "UDC")):
                self.write(os.path.join(gadget, "UDC"), "")
            for path in (os.path.join(gadget, "configs", "c.1", "strings", "0x409"),
                         os.path.join(gadget, "configs", "c.1"),
                         os.path.join(gadget, "strings", "0x409"), gadget):
                try:
                    os.rmdir(path)
                except OSError:
                    pass

    def first_config(self, gadget):
        configs = sorted(glob.glob(os.path.join(gadget, "configs", "*")))
        if configs:
            return configs[0]
        config = os.path.join(gadget, "configs", "c.1")
        os.makedirs(os.path.join(config, "strings", "0x409"), exist_ok=True)
        self.write(os.path.join(config, "strings", "0x409", "configuration"), "POCO-TUI")
        self.write(os.path.join(config, "MaxPower"), "250")
        return config

    def create_own_gadget(self):
        gadget = os.path.join(self.root, OWN_GADGET)
        os.makedirs(os.path.join(gadget, "strings", "0x409"), exist_ok=True)
        self.write(os.path.join(gadget, "idVendor"), "0x1d6b")      # Linux Foundation
        self.write(os.path.join(gadget, "idProduct"), "0x0104")     # Multifunction Composite Gadget
        self.write(os.path.join(gadget, "bcdUSB"), "0x0200")
        strings = os.path.join(gadget, "strings", "0x409")
        self.write(os.path.join(strings, "manufacturer"), "POCO-TUI")
        self.write(os.path.join(strings, "product"), "POCO-TUI USB")
        self.write(os.path.join(strings, "serialnumber"), "pocotui0001")
        self.first_config(gadget)
        return gadget

    def rebind(self, gadget, change):
        """Lepas gadget dari UDC, jalankan `change`, ikat lagi (wajib saat mengubah fungsi)."""
        udc_file = os.path.join(gadget, "UDC")
        udc = self.read(udc_file) or (self.udcs() or [""])[0]
        if self.read(udc_file):
            self.write(udc_file, "")
            time.sleep(0.3)
        try:
            change()
        finally:
            # Kernel menolak bind gadget yang konfigurasinya tanpa fungsi (EINVAL).
            if udc and self.linked_functions(gadget):
                self.write(udc_file, udc)

    @staticmethod
    def linked_functions(gadget):
        return [p for p in glob.glob(os.path.join(gadget, "configs", "*", "*"))
                if os.path.islink(p)]

    def remove_dir(self, path):
        # configfs: rmdir pada direktori fungsi sudah cukup (lun.0 grup bawaan). Di luar configfs
        # (pengujian dengan direktori biasa) hapus isinya juga.
        try:
            os.rmdir(path)
        except OSError:
            if not self.root.startswith("/sys/"):
                import shutil
                shutil.rmtree(path, ignore_errors=True)
            else:
                raise

    # -- operasi -------------------------------------------------------------------------
    def status(self):
        gadget = self.our_gadget()
        if not gadget:
            return {"active": False}
        lun = os.path.join(gadget, "functions", FUNCTION, "lun.0")
        image = self.read(os.path.join(lun, "file"))
        return {
            "active": bool(image),
            "file": image,
            "mode": "cdrom" if self.read(os.path.join(lun, "cdrom")) == "1" else "disk",
            "gadget": os.path.basename(gadget),
            "bound": bool(self.read(os.path.join(gadget, "UDC"))),
        }

    def attach(self, image, mode):
        if mode not in MODES:
            raise USBError("mode tidak dikenal")
        image = validate_image(image)
        if not self.available():
            raise USBError("USB gadget (configfs) tidak tersedia di kernel ini")
        gadget = self.our_gadget()
        if gadget:
            lun = os.path.join(gadget, "functions", FUNCTION, "lun.0")
            if self.read(os.path.join(lun, "cdrom")) == ("1" if mode == "cdrom" else "0"):
                # Mode sama: cukup ganti media seperti mengganti CD (tanpa memutus USB).
                if os.path.exists(os.path.join(lun, "forced_eject")):
                    self.write(os.path.join(lun, "forced_eject"), "1")
                self.write(os.path.join(lun, "file"), image)
                return self.status()
            self.detach()

        def configure(function):
            lun = os.path.join(function, "lun.0")
            os.makedirs(lun, exist_ok=True)        # configfs membuat lun.0 sendiri; aman bila sudah ada
            self.write(os.path.join(function, "stall"), "1")
            self.write(os.path.join(lun, "removable"), "1")
            self.write(os.path.join(lun, "ro"), "1")              # image tidak pernah ditulis PC
            self.write(os.path.join(lun, "cdrom"), "1" if mode == "cdrom" else "0")
            self.write(os.path.join(lun, "nofua"), "1")
            self.write(os.path.join(lun, "file"), image)

        self.add_functions({FUNCTION: configure})
        return self.status()

    def detach(self):
        def eject(function):
            try:
                self.write(os.path.join(function, "lun.0", "file"), "")
            except OSError:
                pass
        self.remove_functions([FUNCTION], before_remove=eject)
        return {"active": False}


def human_size(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return "%.1f %s" % (size, unit) if unit != "B" else "%d B" % size
        size /= 1024.0
