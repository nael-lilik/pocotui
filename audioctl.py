#!/usr/bin/env python3
"""Pengaturan volume speaker/headset: PipeWire (wpctl), PulseAudio (pactl), atau ALSA (amixer).

POCO-TUI berjalan sebagai root, sedangkan PipeWire/PulseAudio biasanya milik sesi pengguna; karena itu
perintah dijalankan juga sebagai pemilik /run/user/<uid> yang punya socket audio. Bila tidak ada server
audio, kontrol mixer ALSA langsung dipakai (Master/Speaker/Headphone/PCM, atau kontrol volume pertama).
"""

import glob
import os
import pwd
import re
import shutil
import subprocess

ALSA_PREFERRED = ("Master", "Speaker", "Headphone", "PCM", "Speakers", "Playback")
STEP = 5


def run(cmd, env=None, timeout=5):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, str(error)


def user_sessions():
    """[(uid, runtime_dir)] dengan socket PipeWire/PulseAudio, root dulu."""
    sessions = []
    for runtime in sorted(glob.glob("/run/user/*")):
        uid = os.path.basename(runtime)
        if uid.isdigit() and (os.path.exists(os.path.join(runtime, "pipewire-0"))
                              or os.path.exists(os.path.join(runtime, "pulse", "native"))):
            sessions.append((int(uid), runtime))
    sessions.sort(key=lambda s: s[0] != os.getuid())
    return sessions


def as_user(cmd, uid, runtime):
    env = dict(os.environ, XDG_RUNTIME_DIR=runtime, PULSE_RUNTIME_PATH=os.path.join(runtime, "pulse"))
    if uid == os.getuid():
        return cmd, env
    try:
        name = pwd.getpwuid(uid).pw_name
    except KeyError:
        return None, None
    runner = shutil.which("runuser") or shutil.which("su")
    if not runner:
        return None, None
    if os.path.basename(runner) == "runuser":
        return [runner, "-u", name, "--", "env", "XDG_RUNTIME_DIR=" + runtime] + cmd, env
    return [runner, name, "-s", "/bin/sh", "-c",
            "XDG_RUNTIME_DIR=%s %s" % (runtime, " ".join(cmd))], env


class WpctlBackend:
    name = "PipeWire"

    def __init__(self, uid, runtime):
        self.uid, self.runtime = uid, runtime

    def _run(self, args):
        cmd, env = as_user(["wpctl"] + args, self.uid, self.runtime)
        return run(cmd, env) if cmd else (1, "tidak bisa berpindah user")

    def get(self):
        rc, out = self._run(["get-volume", "@DEFAULT_AUDIO_SINK@"])
        m = re.search(r"Volume:\s*([\d.]+)", out)
        if rc or not m:
            return None
        return {"volume": int(round(float(m.group(1)) * 100)), "muted": "MUTED" in out}

    def set(self, pct):
        return self._run(["set-volume", "@DEFAULT_AUDIO_SINK@", "%d%%" % pct])[0] == 0

    def mute(self, state):
        return self._run(["set-mute", "@DEFAULT_AUDIO_SINK@", "1" if state else "0"])[0] == 0


class PactlBackend(WpctlBackend):
    name = "PulseAudio"

    def _run(self, args):
        cmd, env = as_user(["pactl"] + args, self.uid, self.runtime)
        return run(cmd, env) if cmd else (1, "tidak bisa berpindah user")

    def get(self):
        rc, vol = self._run(["get-sink-volume", "@DEFAULT_SINK@"])
        rc2, mute = self._run(["get-sink-mute", "@DEFAULT_SINK@"])
        m = re.search(r"(\d+)%", vol)
        if rc or not m:
            return None
        return {"volume": int(m.group(1)), "muted": "yes" in mute.lower()}

    def set(self, pct):
        return self._run(["set-sink-volume", "@DEFAULT_SINK@", "%d%%" % pct])[0] == 0

    def mute(self, state):
        return self._run(["set-sink-mute", "@DEFAULT_SINK@", "1" if state else "0"])[0] == 0


class AlsaBackend:
    name = "ALSA"

    def __init__(self, card=None):
        self.card = card
        self.control = None

    def _args(self):
        return ["-c", str(self.card)] if self.card is not None else []

    def controls(self):
        rc, out = run(["amixer"] + self._args() + ["scontrols"])
        return re.findall(r"Simple mixer control '([^']+)',\d+", out) if not rc else []

    def pick(self):
        if self.control:
            return self.control
        forced = os.environ.get("ALSA_CONTROL", "").strip()   # mis. ALSA_CONTROL="Speaker" di .env
        if forced and self._read(forced):
            self.control = forced
            return forced
        names = self.controls()
        for preferred in ALSA_PREFERRED:
            for name in names:
                if name.lower() == preferred.lower() and self._read(name):
                    self.control = name
                    return name
        for name in names:
            if self._read(name):
                self.control = name
                return name
        return None

    def _read(self, name):
        rc, out = run(["amixer"] + self._args() + ["sget", name])
        m = re.search(r"\[(\d+)%\]", out)
        if rc or not m or ("pvolume" not in out and "volume" not in out):
            return None
        return {"volume": int(m.group(1)), "muted": "[off]" in out}

    def get(self):
        name = self.pick()
        return self._read(name) if name else None

    def set(self, pct):
        name = self.pick()
        return bool(name) and run(["amixer", "-q"] + self._args() + ["sset", name, "%d%%" % pct])[0] == 0

    def mute(self, state):
        name = self.pick()
        return bool(name) and run(["amixer", "-q"] + self._args() + ["sset", name,
                                                                      "mute" if state else "unmute"])[0] == 0


def backend():
    """Backend pertama yang bisa membaca volume."""
    for uid, runtime in user_sessions():
        for cls, tool in ((WpctlBackend, "wpctl"), (PactlBackend, "pactl")):
            if shutil.which(tool):
                b = cls(uid, runtime)
                if b.get():
                    return b
    if shutil.which("amixer"):
        card = os.environ.get("ALSA_CARD", "").strip() or None
        b = AlsaBackend(card)
        if b.get():
            return b
    return None


# ============================================================ pilihan output (speaker/headphone/...)
PORT_LABELS = (("speaker", "🔊 Speaker"), ("headphone", "🎧 Headphone"), ("headset", "🎧 Headset"),
               ("earpiece", "📞 Earpiece"), ("handset", "📞 Earpiece"), ("hdmi", "🖥️ HDMI"),
               ("bluez", "🎧 Bluetooth"), ("bluetooth", "🎧 Bluetooth"), ("usb", "🔌 USB"))


def label_for(text):
    lower = (text or "").lower()
    for key, label in PORT_LABELS:
        if key in lower:
            return label
    return "🔈 " + (text or "Output")


def _pactl_session():
    for uid, runtime in user_sessions():
        if shutil.which("pactl"):
            cmd, env = as_user(["pactl", "info"], uid, runtime)
            if cmd and run(cmd, env)[0] == 0:
                return uid, runtime
    return None


def _pactl(session, args, timeout=5):
    cmd, env = as_user(["pactl"] + args, *session)
    return run(cmd, env, timeout) if cmd else (1, "tidak bisa berpindah user")


def parse_pactl_sinks(text):
    """`pactl list sinks` -> [{name, desc, ports:[{name, desc, available}], active_port}]."""
    sinks, cur, in_ports = [], None, False
    for raw in text.splitlines():
        line = raw.strip()
        if raw.startswith("Sink #"):
            cur = {"name": "", "desc": "", "ports": [], "active_port": ""}
            sinks.append(cur)
            in_ports = False
        elif cur is None:
            continue
        elif line.startswith("Name:"):
            cur["name"] = line.split(":", 1)[1].strip()
        elif line.startswith("Description:"):
            cur["desc"] = line.split(":", 1)[1].strip()
        elif line.startswith("Ports:"):
            in_ports = True
        elif line.startswith("Active Port:"):
            cur["active_port"] = line.split(":", 1)[1].strip()
            in_ports = False
        elif in_ports and ":" in line and raw.startswith("\t\t"):
            name, rest = line.split(":", 1)
            desc = rest.split("(", 1)[0].strip()
            available = "not available" not in rest
            cur["ports"].append({"name": name.strip(), "desc": desc, "available": available})
        elif line and not raw.startswith("\t\t"):
            in_ports = False
    return sinks


def outputs():
    """[{id, label, active}] — sink (perangkat) dan port (speaker/headphone/earpiece di satu kartu)."""
    session = _pactl_session()
    if session:
        rc, default = _pactl(session, ["get-default-sink"])
        rc2, text = _pactl(session, ["list", "sinks"])
        if not rc2:
            items = []
            for sink in parse_pactl_sinks(text):
                is_default = sink["name"] == default.strip()
                ports = [p for p in sink["ports"] if p["available"]] or sink["ports"]
                if len(ports) > 1:
                    for port in ports:
                        items.append({"id": "port:%s:%s" % (sink["name"], port["name"]),
                                      "label": "%s — %s" % (label_for(port["name"] + " " + port["desc"]),
                                                            port["desc"] or port["name"]),
                                      "active": is_default and port["name"] == sink["active_port"]})
                else:
                    items.append({"id": "sink:%s" % sink["name"],
                                  "label": "%s — %s" % (label_for(sink["name"] + " " + sink["desc"]), sink["desc"]),
                                  "active": is_default})
            return items
    for uid, runtime in user_sessions():          # PipeWire tanpa pactl: daftar sink dari wpctl status
        if shutil.which("wpctl"):
            cmd, env = as_user(["wpctl", "status"], uid, runtime)
            rc, text = run(cmd, env) if cmd else (1, "")
            if not rc:
                return parse_wpctl_sinks(text)
    return []


def parse_wpctl_sinks(text):
    items, in_sinks = [], False
    for line in text.splitlines():
        if "Sinks:" in line:
            in_sinks = True
            continue
        if in_sinks:
            m = re.search(r"(\*)?\s*(\d+)\.\s+(.+?)(?:\s+\[vol:.*)?$", line)
            if not m:
                if line.strip(" │├└─") == "" or ":" in line:
                    break
                continue
            items.append({"id": "wp:%s" % m.group(2), "label": "%s — %s" % (label_for(m.group(3)), m.group(3)),
                          "active": bool(m.group(1))})
    return items


def set_output(output_id):
    kind, _, rest = str(output_id or "").partition(":")
    # Port PipeWire seperti "[Out] Speaker": kurung & spasi aman (argumen list, tanpa shell).
    if not re.fullmatch(r"[\w.:@+\-\[\] ]{1,200}", rest or ""):
        return {"ok": False, "error": "output tidak valid"}
    if kind in ("sink", "port"):
        session = _pactl_session()
        if not session:
            return {"ok": False, "error": "pactl tidak tersedia"}
        sink, _, port = rest.partition(":") if kind == "port" else (rest, "", "")
        if _pactl(session, ["set-default-sink", sink])[0]:
            return {"ok": False, "error": "gagal memilih %s" % sink}
        if port and _pactl(session, ["set-sink-port", sink, port])[0]:
            return {"ok": False, "error": "gagal memilih port %s" % port}
    elif kind == "wp":
        for uid, runtime in user_sessions():
            cmd, env = as_user(["wpctl", "set-default", rest], uid, runtime)
            if cmd and run(cmd, env)[0] == 0:
                break
        else:
            return {"ok": False, "error": "gagal memilih output"}
    else:
        return {"ok": False, "error": "output tidak dikenal"}
    return dict(status(), outputs=outputs())


def status():
    b = backend()
    if not b:
        return {"ok": False, "error": "tidak ada kontrol audio (pasang alsa-utils / pipewire)"}
    state = b.get() or {}
    return {"ok": True, "backend": b.name + (" (%s)" % b.control if getattr(b, "control", None) else ""),
            "volume": state.get("volume"), "muted": state.get("muted", False)}


def set_volume(pct=None, delta=None, mute=None):
    b = backend()
    if not b:
        return {"ok": False, "error": "tidak ada kontrol audio (pasang alsa-utils / pipewire)"}
    if delta is not None:
        pct = (b.get() or {}).get("volume", 50) + int(delta)
    if pct is not None:
        pct = max(0, min(100, int(pct)))
        if not b.set(pct):
            return {"ok": False, "error": "gagal mengatur volume (%s)" % b.name}
        if mute is None and pct > 0:
            b.mute(False)
    if mute is not None and not b.mute(bool(mute)):
        return {"ok": False, "error": "gagal mute/unmute (%s)" % b.name}
    return status()
