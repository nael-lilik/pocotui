#!/usr/bin/env python3
"""On-demand V4L2 MJPEG camera stream for POCO-TUI."""

import base64
import hmac
import http.server
import ipaddress
import json
import os
import select
import shutil
import signal
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

import pocotui


pocotui.load_project_env()
CAPTURE_LOCK = threading.Lock()


class FrameHub:
    """Satu proses tangkap gambar dibagikan ke semua viewer (dashboard, browser, Telegram sekaligus).
    Kamera dinyalakan saat ada viewer pertama dan dimatikan 5 detik setelah viewer terakhir pergi."""

    def __init__(self):
        self.cond = threading.Condition()
        self.frame = None
        self.seq = 0
        self.error = None
        self.viewers = 0
        self.thread = None
        self.config = None
        self.stopping = False

    def join(self):
        """Daftar sebagai viewer; mengembalikan seq saat ini (tunggu frame setelahnya)."""
        with self.cond:
            self.viewers += 1
            # Sesi yang sedang mematikan kamera (idle) tidak akan menghasilkan frame lagi: mulai sesi baru
            # (menunggu CAPTURE_LOCK sampai sesi lama selesai).
            if not self.thread or not self.thread.is_alive() or self.stopping:
                self.error, self.frame, self.stopping = None, None, False
                self.thread = threading.Thread(target=self.capture, daemon=True)
                self.thread.start()
            return self.seq

    def leave(self):
        with self.cond:
            self.viewers = max(0, self.viewers - 1)

    def wait(self, after_seq, timeout):
        """Frame yang lebih baru dari after_seq: (frame, galat)."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while self.seq <= after_seq and not self.error:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or (self.thread and not self.thread.is_alive() and self.seq <= after_seq):
                    break
                self.cond.wait(min(remaining, 1.0))
            if self.seq > after_seq and self.frame:
                return self.frame, None
            return None, self.error or "tidak ada frame dari kamera"

    def current(self):
        with self.cond:
            return self.seq

    def capture(self):
        with CAPTURE_LOCK:
            process, buffer, frame, error = open_capture(self.config)
            idle_since = None
            try:
                while frame:
                    with self.cond:
                        self.frame, self.seq = frame, self.seq + 1
                        self.cond.notify_all()
                        viewers = self.viewers
                    if viewers:
                        idle_since = None
                    elif idle_since is None:
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since > 5:
                        with self.cond:
                            if self.viewers:
                                idle_since = None    # viewer baru datang tepat waktu: lanjutkan
                                frame = read_jpeg_frame(process, buffer, 10)
                                continue
                            self.stopping = True
                        break                         # tidak ada yang menonton: matikan kamera
                    frame = read_jpeg_frame(process, buffer, 10)
                if not frame and not error and process and process.poll() is not None:
                    error = "proses kamera berhenti"
            finally:
                stop_capture(process)
                with self.cond:
                    self.error = error if error else (None if self.seq else "tidak ada frame dari kamera")
                    self.frame = None
                    self.cond.notify_all()


HUB = FrameHub()
BOUNDARY = "pocotui-frame"


def env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def camera_config():
    try:
        width = int(os.environ.get("CAMERA_WIDTH", "640"))
        height = int(os.environ.get("CAMERA_HEIGHT", "480"))
        fps = int(os.environ.get("CAMERA_FPS", "8"))
        quality = int(os.environ.get("CAMERA_QUALITY", "8"))
    except ValueError as error:
        raise ValueError("konfigurasi ukuran, FPS, atau kualitas kamera harus berupa angka") from error
    if not 160 <= width <= 1920 or not 120 <= height <= 1080:
        raise ValueError("resolusi kamera harus antara 160x120 dan 1920x1080")
    if not 1 <= fps <= 15:
        raise ValueError("CAMERA_FPS harus antara 1-15 untuk membatasi beban perangkat")
    if not 2 <= quality <= 31:
        raise ValueError("CAMERA_QUALITY harus antara 2-31")
    return {
        "host": os.environ.get("CAMERA_HOST", "127.0.0.1"),
        "port": int(os.environ.get("CAMERA_PORT", "8090")),
        "device": os.environ.get("CAMERA_DEVICE", "/dev/video0"),
        "input_format": os.environ.get("CAMERA_INPUT_FORMAT", "").strip(),
        # auto: coba V4L2 (ffmpeg) lalu libcamera (GStreamer); kamera HP (Qualcomm CAMSS, mis. Poco F1)
        # biasanya hanya jalan lewat libcamera.
        "backend": os.environ.get("CAMERA_BACKEND", "auto").strip().lower() or "auto",
        "camera_name": os.environ.get("CAMERA_LIBCAMERA_NAME", "").strip(),
        # Penyesuaian gambar (dari TUI/dashboard): rotasi 0/90/180/270, cermin, kecerahan -100..100,
        # kontras & saturasi dalam persen (100 = normal).
        "rotate": env_int("CAMERA_ROTATE", 0) % 360,
        "hflip": os.environ.get("CAMERA_HFLIP", "0").strip() in ("1", "true", "yes", "on"),
        "brightness": max(-100, min(100, env_int("CAMERA_BRIGHTNESS", 0))),
        "contrast": max(0, min(200, env_int("CAMERA_CONTRAST", 100))),
        "saturation": max(0, min(200, env_int("CAMERA_SATURATION", 100))),
        "width": width,
        "height": height,
        "fps": fps,
        "quality": quality,
        "user": os.environ.get("CAMERA_USER", "").strip() or "camera",
        "password": os.environ.get("CAMERA_PASSWORD", ""),
        "cert": os.environ.get("CAMERA_TLS_CERT", ""),
        "key": os.environ.get("CAMERA_TLS_KEY", ""),
    }


def ffmpeg_command(config):
    executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("ffmpeg tidak ditemukan")
    if not os.path.exists(config["device"]):
        raise RuntimeError("device kamera tidak ditemukan: %s" % config["device"])
    args = [
        executable, "-nostdin", "-hide_banner", "-loglevel", "error",
        "-f", "v4l2", "-framerate", str(config["fps"]),
    ]
    if config["input_format"]:
        args.extend(["-input_format", config["input_format"]])
    args.extend([
        "-video_size", "%dx%d" % (config["width"], config["height"]),
        "-i", config["device"],
        "-an", "-vf", ffmpeg_filters(config),
        "-q:v", str(config["quality"]), "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
    ])
    return args


def ffmpeg_filters(config):
    filters = ["scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2"
               % (config["width"], config["height"], config["width"], config["height"])]
    if config.get("brightness") or config.get("contrast", 100) != 100 or config.get("saturation", 100) != 100:
        filters.append("eq=brightness=%.2f:contrast=%.2f:saturation=%.2f" % (
            config["brightness"] / 100.0, config["contrast"] / 100.0, config["saturation"] / 100.0))
    if config.get("hflip"):
        filters.append("hflip")
    filters += {90: ["transpose=1"], 180: ["hflip", "vflip"], 270: ["transpose=2"]}.get(config.get("rotate"), [])
    return ",".join(filters)


def gst_adjust(config):
    """Elemen GStreamer untuk warna, cermin, dan rotasi."""
    elements = []
    if config.get("brightness") or config.get("contrast", 100) != 100 or config.get("saturation", 100) != 100:
        elements += ["!", "videobalance", "brightness=%.2f" % (config["brightness"] / 100.0),
                     "contrast=%.2f" % (config["contrast"] / 100.0),
                     "saturation=%.2f" % (config["saturation"] / 100.0)]
    if config.get("hflip"):
        elements += ["!", "videoflip", "method=horizontal-flip"]
    method = {90: "clockwise", 180: "rotate-180", 270: "counterclockwise"}.get(config.get("rotate"))
    if method:
        elements += ["!", "videoflip", "method=%s" % method]
    return elements


def gst_command_any_size(config):
    """Cadangan bila sensor/ISP tidak bisa memberi ukuran yang diminta: ambil ukuran bawaan lalu skala."""
    return gst_command(config, fixed_source=False)


def gst_command(config, fixed_source=True):
    """libcamera lewat GStreamer: JPEG berurutan ke stdout (dibaca seperti keluaran ffmpeg)."""
    gst = shutil.which("gst-launch-1.0")
    if not gst:
        raise RuntimeError("gst-launch-1.0 tidak ditemukan (apk add gstreamer-tools)")
    source = ["libcamerasrc"]
    if config.get("camera_name"):
        source.append("camera-name=%s" % config["camera_name"])
    quality = max(10, min(95, 100 - config["quality"] * 3))
    size = "width=%d,height=%d" % (config["width"], config["height"])
    head = ["!", "video/x-raw," + size, "!", "videoconvert"] if fixed_source else \
        ["!", "videoconvert", "!", "videoscale", "!", "video/x-raw," + size]
    return [gst, "-q"] + source + head + gst_adjust(config) + [
        "!", "videorate", "!", "video/x-raw,framerate=%d/1" % config["fps"],
        "!", "jpegenc", "quality=%d" % quality, "!", "fdsink", "fd=1"]


def libcamera_available():
    if not shutil.which("gst-inspect-1.0"):
        return False
    try:
        return subprocess.run(["gst-inspect-1.0", "libcamerasrc"], capture_output=True,
                              timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


BACKENDS = {"libcamera": gst_command, "libcamera-scale": gst_command_any_size, "v4l2": ffmpeg_command}
WORKING_BACKEND = []                 # backend yang terakhir berhasil (dipakai duluan)


def backend_order(config):
    if config["backend"] == "libcamera":
        return ["libcamera", "libcamera-scale"]
    if config["backend"] in BACKENDS:
        return [config["backend"]]
    # libcamera dulu: kamera HP (sensor RAW/Bayer) lewat V4L2 langsung menghasilkan gambar magenta
    # bergaris karena tidak ada ISP; libcamera (Soft ISP) mengolah warnanya. V4L2 untuk webcam UVC biasa.
    order = ["libcamera", "libcamera-scale", "v4l2"]
    if WORKING_BACKEND:
        order.remove(WORKING_BACKEND[0])
        order.insert(0, WORKING_BACKEND[0])
    return order


def open_capture(config, timeout=8):
    """(proses, buffer, frame pertama, galat) dari backend pertama yang menghasilkan gambar."""
    errors = []
    for name in backend_order(config):
        if name.startswith("libcamera") and not libcamera_available():
            if name == "libcamera-scale":
                continue
            errors.append("libcamera: plugin libcamerasrc tidak ada (apk add libcamera-gstreamer)")
            continue
        errlog = tempfile.TemporaryFile()     # bukan PIPE: pipe penuh bisa membekukan ffmpeg saat streaming
        try:
            process = subprocess.Popen(BACKENDS[name](config), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=errlog, close_fds=True,
                                       start_new_session=True)
        except (OSError, RuntimeError) as error:
            errors.append("%s: %s" % (name, error))
            continue
        buffer = bytearray()
        frame = read_jpeg_frame(process, buffer, timeout if name == "v4l2" else timeout + 4)
        if frame:
            if WORKING_BACKEND[:1] != [name]:
                WORKING_BACKEND[:] = [name]
                sys.stderr.write("Camera backend: %s\n" % name)
            return process, buffer, frame, None
        stop_capture(process)
        errlog.seek(0)
        lines = errlog.read()[-2000:].decode("utf-8", "replace").strip().splitlines()
        detail = lines[-1] if lines else ""
        errlog.close()
        errors.append("%s: %s" % (name, detail or "tidak ada frame"))
    message = "; ".join(errors) or "tidak ada backend kamera"
    sys.stderr.write("Camera capture failed: %s\n" % message)
    return None, None, None, message


def read_jpeg_frame(process, buffer, timeout):
    deadline = time.monotonic() + timeout
    fd = process.stdout.fileno()
    while time.monotonic() < deadline:
        start = buffer.find(b"\xff\xd8")
        if start >= 0:
            end = buffer.find(b"\xff\xd9", start + 2)
            if end >= 0:
                frame = bytes(buffer[start:end + 2])
                del buffer[:end + 2]
                return frame
            if start:
                del buffer[:start]
        else:
            buffer.clear()
        if process.poll() is not None:
            return None
        ready, _, _ = select.select([fd], [], [], min(0.5, max(0, deadline - time.monotonic())))
        if ready:
            chunk = os.read(fd, 65536)
            if not chunk:
                return None
            buffer.extend(chunk)
    return None


def stop_capture(process):
    if process and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
    if process and process.stdout:
        process.stdout.close()


class CameraServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def handler_for(config):
    HUB.config = config
    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = 30
        server_version = "POCO-TUI-Camera"

        def log_message(self, fmt, *args):
            sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), fmt % args))

        def authorized(self):
            password = config["password"]
            if not password:
                return True
            try:
                scheme, encoded = self.headers.get("Authorization", "").split(" ", 1)
                user, supplied = base64.b64decode(encoded, validate=True).decode().split(":", 1)
            except (ValueError, UnicodeDecodeError):
                scheme, user, supplied = "", "", ""
            if (scheme.lower() == "basic" and hmac.compare_digest(user.encode(), config["user"].encode())
                    and hmac.compare_digest(supplied.encode(), password.encode())):
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="POCO-TUI Camera", charset="UTF-8"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return False

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/health":
                self.send_json({"ok": True})
                return
            if path not in ("/", "/stream.mjpg", "/snapshot.jpg"):
                self.send_error(404)
                return
            if not self.authorized():
                return
            if path == "/":
                self.send_html()
            elif path == "/snapshot.jpg":
                self.send_snapshot()
            else:
                self.send_stream()

        def send_json(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def send_html(self):
            title = "POCO-TUI Portable Camera"
            body = (
                "<!doctype html><html lang='id'><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>%s</title><style>body{margin:0;padding:16px;background:#07111c;"
                "color:#e6f0f7;font:16px system-ui}main{max-width:1000px;margin:auto}"
                "img{display:block;width:100%%;height:auto;border-radius:12px;background:#0c1926}"
                "a{color:#51e0d0}</style><main><h1>%s</h1><p>Live MJPEG · %dx%d · %d FPS</p>"
                "<img src='/stream.mjpg' alt='Live camera stream'>"
                "<p><a href='/snapshot.jpg'>Ambil snapshot</a> · "
                "Stream hanya aktif selama ada viewer; tidak merekam video ke disk.</p></main></html>"
            ) % (title, title, config["width"], config["height"], config["fps"])
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def send_snapshot(self):
            start = HUB.join()
            try:
                frame, error = HUB.wait(start, 25)
            finally:
                HUB.leave()
            if not frame:
                self.send_error(503, ("Kamera gagal: %s" % error)[:300])
                return
            try:
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(frame)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(frame)
            except (BrokenPipeError, ConnectionResetError):
                return

        def send_stream(self):
            start = HUB.join()
            try:
                frame, error = HUB.wait(start, 25)
                if not frame:
                    self.send_error(503, ("Kamera gagal: %s" % error)[:300])
                    return
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=%s" % BOUNDARY)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                seq = HUB.seq
                while frame:
                    self.wfile.write(
                        ("--%s\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                         % (BOUNDARY, len(frame))).encode() + frame + b"\r\n"
                    )
                    self.wfile.flush()
                    frame, _error = HUB.wait(seq, 10)
                    seq = HUB.seq
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            finally:
                HUB.leave()

    return Handler



def start_cctv():
    """Mode CCTV: kamera tetap menyala dan setiap gerakan difoto, disimpan, dan (opsional) dikirim ke Telegram."""
    import cctv
    notify = None
    if os.environ.get("CCTV_NOTIFY", "1").strip() in ("1", "true", "yes", "on"):
        def notify(frame, score):
            try:
                import multiguna
                multiguna.telegram_photo(frame, "🚨 CCTV: gerakan terdeteksi (%d%%) %s" % (
                    score * 100, time.strftime("%d-%m %H:%M:%S")))
            except Exception as error:  # noqa
                sys.stderr.write("CCTV notify: %s\n" % error)
    watcher = cctv.CCTVWatcher(HUB, os.environ.get("CCTV_SENSITIVITY", "sedang"),
                               cooldown=int(os.environ.get("CCTV_COOLDOWN", "60") or 60), notify=notify)
    threading.Thread(target=watcher.run, daemon=True).start()


def write_pid_file(path):
    """Tulis PID tanpa mengikuti symlink (aman untuk path di direktori bersama)."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "w", encoding="ascii") as pid:
        pid.write(str(os.getpid()))

def main():
    config = camera_config()
    if not 1 <= config["port"] <= 65535:
        raise ValueError("CAMERA_PORT harus berada pada rentang 1-65535")
    try:
        remote = not ipaddress.ip_address(config["host"]).is_loopback
    except ValueError:
        remote = config["host"].lower() != "localhost"
    if remote and (not config["password"] or not config["cert"] or not config["key"]):
        raise ValueError("bind kamera non-localhost memerlukan CAMERA_PASSWORD dan sertifikat TLS")
    if bool(config["cert"]) != bool(config["key"]):
        raise ValueError("CAMERA_TLS_CERT dan CAMERA_TLS_KEY harus diatur bersama")

    server = CameraServer((config["host"], config["port"]), handler_for(config))
    if config["cert"]:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(config["cert"], config["key"])
        # Handshake ditunda ke thread pekerja (bukan di accept()) agar satu klien diam
        # tidak membekukan seluruh server.
        server.socket = tls.wrap_socket(server.socket, server_side=True,
                                        do_handshake_on_connect=False)
    pid_path = os.environ.get(
        "CAMERA_PID_FILE",
        os.path.join(tempfile.gettempdir(), "pocotui-camera-%d.pid" % os.getuid()),
    )
    os.makedirs(os.path.dirname(pid_path), exist_ok=True)
    write_pid_file(pid_path)
    if os.environ.get("CAMERA_MOTION", "0").strip() in ("1", "true", "yes", "on"):
        start_cctv()

    def stop_server(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop_server)
    signal.signal(signal.SIGINT, stop_server)
    print("POCO-TUI camera listening on %s:%d" % (config["host"], config["port"]), flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        try:
            if open(pid_path, encoding="ascii").read().strip() == str(os.getpid()):
                os.remove(pid_path)
        except OSError:
            pass


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print("POCO-TUI camera: %s" % error, file=sys.stderr)
        sys.exit(1)
