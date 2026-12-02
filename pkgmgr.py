#!/usr/bin/env python3
"""Pengelola paket sistem untuk dashboard/kiosk/TUI: apk (postmarketOS/Alpine) atau apt (Debian).

Nama paket divalidasi ketat (tanpa opsi/argumen tambahan) dan paket inti sistem tidak bisa
dihapus dari sini, agar HP tidak kehilangan jaringan, SSH, atau boot.
"""

import re
import shutil
import subprocess

# Harus diakhiri huruf/angka: di apt, "paket-" berarti HAPUS dan "paket+" berarti pasang.
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+._-]{0,98}[a-z0-9]$|^[a-z0-9]$")
PROTECTED = {
    "python3", "hostapd", "dnsmasq", "iptables", "nftables", "iproute2", "iw", "openssh", "openssh-server",
    "dropbear", "apk-tools", "busybox", "musl", "alpine-base", "alpine-baselayout", "openrc", "sudo", "doas",
    "wpa_supplicant", "networkmanager", "modemmanager", "eudev", "udev", "systemd", "apt", "dpkg", "libc6",
    "bash", "coreutils", "ca-certificates", "git", "podman", "tailscale", "ttyd", "sway", "seatd", "chromium",
}
PROTECTED_PREFIXES = ("linux-", "postmarketos-", "device-", "firmware-", "soc-", "pmos-")
APK_VERSION_RE = re.compile(r"^(?P<name>.+?)-(?P<version>\d[^-]*-r\d+)$")


class PackageError(RuntimeError):
    pass


def run(cmd, timeout=120):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "DEBIAN_FRONTEND": "noninteractive",
                                "LANG": "C"})
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, "%s tidak ditemukan" % cmd[0]
    except subprocess.TimeoutExpired:
        return 124, "melebihi batas waktu"


def manager():
    if shutil.which("apk"):
        return "apk"
    if shutil.which("apt-get"):
        return "apt"
    return None


def validate(name, removing=False):
    name = str(name or "").strip().lower()
    if not NAME_RE.match(name):
        raise PackageError("nama paket tidak valid")
    if removing and (name in PROTECTED or name.startswith(PROTECTED_PREFIXES)):
        raise PackageError("%s adalah paket inti sistem/POCO-TUI; tidak dihapus dari sini" % name)
    return name


def split_apk(token):
    m = APK_VERSION_RE.match(token)
    return (m.group("name"), m.group("version")) if m else (token, "")


def parse_apk_search(text):
    """'nama-1.2-r0 - deskripsi' per baris."""
    out = []
    for line in text.splitlines():
        head, _, desc = line.partition(" - ")
        name, version = split_apk(head.strip())
        if name and NAME_RE.match(name):
            out.append({"name": name, "version": version, "desc": desc.strip()})
    return out


def parse_apt_search(text):
    out = []
    for line in text.splitlines():
        name, _, desc = line.partition(" - ")
        if NAME_RE.match(name.strip()):
            out.append({"name": name.strip(), "version": "", "desc": desc.strip()})
    return out


def search(query, limit=40, runner=run):
    query = str(query or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9+._-]{2,50}", query):
        raise PackageError("kata kunci 2-50 karakter: huruf kecil, angka, + . _ -")
    pm = manager()
    if pm == "apk":
        rc, out = runner(["apk", "search", "-v", "-d", query], timeout=60)
        results = parse_apk_search(out) if not rc else []
    elif pm == "apt":
        rc, out = runner(["apt-cache", "search", "--names-only", query], timeout=60)
        results = parse_apt_search(out) if not rc else []
    else:
        raise PackageError("manajer paket tidak dikenal")
    if rc:
        raise PackageError(out[-200:] or "pencarian gagal")
    installed = set(installed_names(runner))
    # Nama yang mengandung kata kunci dulu, lalu yang lain (cocok di deskripsi).
    results.sort(key=lambda r: (query not in r["name"], len(r["name"]), r["name"]))
    for r in results:
        r["installed"] = r["name"] in installed
    return results[:limit]


def installed_names(runner=run):
    pm = manager()
    if pm == "apk":
        rc, out = runner(["apk", "info"], timeout=60)
    elif pm == "apt":
        rc, out = runner(["dpkg-query", "-W", "-f", "${Package}\\n"], timeout=60)
    else:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()] if not rc else []


def explicit(runner=run):
    """Paket yang dipasang langsung (bukan dependensi): /etc/apk/world atau apt-mark showmanual."""
    pm = manager()
    if pm == "apk":
        try:
            with open("/etc/apk/world") as f:
                names = f.read().split()
        except OSError:
            names = []
        return sorted({re.split(r"[<>=~@]", n)[0] for n in names if n})
    if pm == "apt":
        rc, out = runner(["apt-mark", "showmanual"], timeout=60)
        return sorted(out.split()) if not rc else []
    return []


def upgradable(runner=run):
    pm = manager()
    if pm == "apk":
        rc, out = runner(["apk", "version", "-l", "<"], timeout=120)
        names = [split_apk(line.split()[0])[0] for line in out.splitlines()[1:] if line.strip()]
    elif pm == "apt":
        rc, out = runner(["apt", "list", "--upgradable"], timeout=120)
        names = [line.split("/")[0] for line in out.splitlines() if "/" in line and "[upgradable" in line]
    else:
        return []
    return names


def refresh(runner=run):
    pm = manager()
    rc, out = runner(["apk", "update"] if pm == "apk" else ["apt-get", "update", "-qq"], timeout=300)
    if rc:
        raise PackageError(out[-200:] or "gagal memperbarui indeks paket")
    return out


def install(name, runner=run):
    name = validate(name)
    pm = manager()
    cmd = ["apk", "add", "--no-cache", name] if pm == "apk" else \
        ["apt-get", "install", "-y", "-qq", "--no-remove", name]
    rc, out = runner(cmd, timeout=1800)
    if rc:
        raise PackageError(out[-300:] or "gagal memasang %s" % name)
    return "%s terpasang" % name


def remove(name, runner=run):
    name = validate(name, removing=True)
    pm = manager()
    if pm == "apt":
        # apt menghapus juga paket yang bergantung padanya: tolak bila lebih dari paket itu sendiri.
        rc, out = runner(["apt-get", "remove", "-s", name], timeout=120)
        removed = re.findall(r"^Remv (\S+)", out, re.M)
        extra = [p for p in removed if p != name]
        if extra:
            raise PackageError("menghapus %s juga menghapus: %s; dibatalkan" % (name, ", ".join(extra[:8])))
    cmd = ["apk", "del", name] if pm == "apk" else ["apt-get", "remove", "-y", "-qq", name]
    rc, out = runner(cmd, timeout=600)
    if rc:
        raise PackageError(out[-300:] or "gagal menghapus %s" % name)
    return "%s dihapus" % name


def upgrade_all(runner=run):
    pm = manager()
    if pm == "apk":
        refresh(runner)
        rc, out = runner(["apk", "upgrade"], timeout=3600)
    elif pm == "apt":
        refresh(runner)
        rc, out = runner(["apt-get", "upgrade", "-y", "-qq"], timeout=3600)
    else:
        raise PackageError("manajer paket tidak dikenal")
    if rc:
        raise PackageError(out[-300:] or "upgrade gagal")
    return out[-1500:] or "semua paket sudah terbaru"
