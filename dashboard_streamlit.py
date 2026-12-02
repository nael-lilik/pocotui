import fcntl
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request

import streamlit as st

from serve_dashboard import collect_status
import maptiles
import mediaplayer


st.set_page_config(
    page_title="POCO-TUI · Mobile Gateway",
    page_icon="📡",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown(
    """
    <style>
    :root { color-scheme: dark; }
    .stApp { background: radial-gradient(ellipse at 12% 0%, #12334a 0, transparent 38%), #07111c; }
    .block-container { max-width: 1540px; padding-top: 1.4rem; }
    h1, h2, h3 { letter-spacing: -.035em; }
    [data-testid="stMetric"] {
      padding: 14px 16px; border: 1px solid #1d3448; border-radius: 14px;
      background: linear-gradient(145deg, #102133, #0a1723);
    }
    [data-testid="stMetricLabel"] { color: #91a8ba; }
    [data-testid="stMetricValue"] { color: #e6f0f7; }
    div[data-baseweb="tab-list"] { gap: 8px; }
    button[data-baseweb="tab"] { border-radius: 10px 10px 0 0; }
    div[data-testid="stDataFrame"] { border: 1px solid #1d3448; border-radius: 12px; }
    .status-card { padding: 16px; border: 1px solid #1d3448; border-radius: 14px; background: #0c1926; }
    .muted { color: #91a8ba; font-size: .9rem; }
    </style>
    """,
    unsafe_allow_html=True,
)


def display(value, fallback="—"):
    if value is None or value == "":
        return fallback
    return str(value)


def bytes_label(value):
    amount = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024 or unit == "TB":
            return f"{amount:.1f} {unit}" if unit != "B" else f"{amount:.0f} B"
        amount /= 1024
    return "—"


def duration_label(value):
    seconds = max(0, int(value or 0))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes = seconds // 60
    return f"{days}h {hours}j" if days else f"{hours}j {minutes}m" if hours else f"{minutes}m"


def gps_map_html(points):
    valid = []
    for point in points:
        try:
            latitude, longitude = float(point["latitude"]), float(point["longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(latitude) and math.isfinite(longitude) and -90 <= latitude <= 90 and -180 <= longitude <= 180:
            valid.append((latitude, longitude))
    if not valid:
        return '<div class="muted">Belum ada posisi GPS valid tersimpan.</div>'

    lat0, lon0 = valid[-1]
    lon_scale = max(0.01, math.cos(math.radians(lat0)))
    projected = [((((lon - lon0 + 540) % 360) - 180) * lon_scale, -(lat - lat0))
                 for lat, lon in valid]
    min_x, max_x = min(p[0] for p in projected), max(p[0] for p in projected)
    min_y, max_y = min(p[1] for p in projected), max(p[1] for p in projected)
    width, height, pad = 800, 360, 42
    scale = min((width - 2 * pad) / max(1e-8, max_x - min_x),
                (height - 2 * pad) / max(1e-8, max_y - min_y))
    coords = [(width / 2 + (x - (min_x + max_x) / 2) * scale,
               height / 2 + (y - (min_y + max_y) / 2) * scale)
              for x, y in projected]
    lines = "".join(
        f'<line x1="{x}" y1="0" x2="{x}" y2="{height}"/><line x1="0" y1="{y}" x2="{width}" y2="{y}"/>'
        for i in range(1, 8)
        for x, y in [(i * width / 8, i * height / 8)]
    )
    path = " ".join(f"{x:.2f},{y:.2f}" for x, y in coords)
    dots = "".join(
        f'<circle cx="{x:.2f}" cy="{y:.2f}" r="3" class="track"/>'
        for i, (x, y) in enumerate(coords[:-1])
        if i % max(1, len(coords) // 30) == 0
    )
    current_x, current_y = coords[-1]
    return f"""
    <svg viewBox="0 0 {width} {height}" role="img" aria-label="Peta lintasan GPS lokal"
         style="width:100%;height:auto;min-height:260px;background:#08141f;border-radius:12px">
      <g class="grid">{lines}</g>
      {f'<polyline points="{path}" class="path"/>' if len(coords) > 1 else ""}
      {dots}<circle cx="{current_x:.2f}" cy="{current_y:.2f}" r="7" class="current"/>
      <style>
        .grid line{{stroke:#284157;stroke-width:1;opacity:.5}}
        .path{{fill:none;stroke:#51e0d0;stroke-width:3;stroke-linecap:round;stroke-linejoin:round}}
        .track{{fill:#63a8ff;stroke:#d4edff;stroke-width:1}}
        .current{{fill:#67e3a2;stroke:#e9fff4;stroke-width:3}}
      </style>
    </svg>
    """


def gps_points(gps):
    """Lintasan dari Redis; bila kosong pakai posisi terakhir."""
    track = list(gps.get("track") or [])
    if not track:
        location = (gps.get("latest") or {}).get("parsed_location") or {}
        if location.get("latitude") is not None and location.get("longitude") is not None:
            track = [location]
    return track


def render_gps_map(points, height=420, zoom=None):
    """Peta dengan tile OSM ter-cache lokal; jatuh ke peta SVG polos bila tile tidak tersedia."""
    svg, info = maptiles.render_svg(points, width=800, height=height, zoom=zoom, budget=3.0)
    if not svg:
        st.markdown(gps_map_html(points), unsafe_allow_html=True)
        return None
    st.markdown(svg, unsafe_allow_html=True)
    if info["missing"] == info["tiles"]:
        st.caption("Tile peta belum ada di cache dan tidak bisa diunduh (offline): tampil lintasan saja.")
    elif info["missing"]:
        st.caption("Memuat %d tile peta…" % info["missing"])
    return info


def render_dashboard():
    try:
        data = collect_status(os.environ.get("POCOTUI_CONFIG", "/etc/pocotui/config.json"))
    except Exception as error:
        st.error(f"Gagal mengambil status perangkat: {error}")
        return

    hotspot, system = data["hotspot"], data["system"]
    network, gps = data["network"], data["gps"]
    power, firewall = data["power"], data["firewall"]
    services = data["services"]
    battery = system["battery"]
    active_interface = network["active_interface"]

    st.title("📡 POCO-TUI Gateway")
    st.caption(
        f"{data['hostname']} · diperbarui {time.strftime('%H:%M:%S', time.localtime(data['timestamp']))}"
        " · refresh otomatis setiap 5 detik"
    )

    tabs = st.tabs([
        "Ringkasan", "Klien", "Jaringan & LTE", "GPS & Peta",
        "Sistem & Daya", "Keamanan", "Webcam / CCTV",
    ])

    with tabs[0]:
        state_col, client_col, route_col, power_col = st.columns(4)
        state_col.metric("Hotspot", "AKTIF" if hotspot["active"] else "MATI", hotspot["ssid"])
        client_col.metric("Klien", f"{hotspot['client_count']} / {hotspot['max_clients']}")
        route_col.metric("Upstream", display(active_interface))
        power_col.metric("Profil CPU", power["profile"].upper(),
                         "Eco otomatis" if power["automatic_eco"] and power["profile"] == "eco" else None)

        left, right = st.columns([1.3, 1])
        with left:
            st.subheader("Throughput upstream")
            counters = network["counters"].get(active_interface, {})
            now = data["timestamp"]
            previous = st.session_state.get("network_sample")
            samples = st.session_state.setdefault("traffic_history", [])
            if previous and previous["interface"] == active_interface and now > previous["time"]:
                elapsed = max(0.5, now - previous["time"])
                samples.append({
                    "Waktu": time.strftime("%H:%M:%S", time.localtime(now)),
                    "RX KB/s": max(0, counters.get("rx_bytes", 0) - previous["rx"]) / elapsed / 1024,
                    "TX KB/s": max(0, counters.get("tx_bytes", 0) - previous["tx"]) / elapsed / 1024,
                })
                del samples[:-40]
                st.session_state["network_sample"] = {
                    "interface": active_interface, "time": now,
                    "rx": counters.get("rx_bytes", 0), "tx": counters.get("tx_bytes", 0),
                }
                if len(samples) >= 2:
                    st.line_chart({
                        "RX KB/s": [sample["RX KB/s"] for sample in samples],
                        "TX KB/s": [sample["TX KB/s"] for sample in samples],
                    }, height=260)
            else:
                st.info("Grafik throughput memerlukan dua sampel; pengukuran sedang dikumpulkan.")
        with right:
            st.subheader("Status perangkat")
            st.metric("Baterai", f"{battery['percent']}%" if battery["percent"] is not None else "—",
                      battery["status"])
            st.metric("CPU", f"{system['cpu_percent']}%" if system["cpu_percent"] is not None else "—")
            st.metric("Memori", f"{system['memory_percent']}%" if system["memory_percent"] is not None else "—")
            st.metric("Temperatur", f"{system['temperature_c']} °C" if system["temperature_c"] is not None else "—")
        st.subheader("Peta lintasan GPS lokal")
        render_gps_map(gps_points(gps), height=360)
        if gps.get("track"):
            st.caption("Tile peta di-cache di HP (bisa dipakai offline). Koordinat bersifat sensitif.")

    with tabs[1]:
        st.subheader("Klien hotspot")
        clients = hotspot.get("clients", [])
        if clients:
            st.dataframe(
                [{
                    "Perangkat": client.get("hostname") or "Perangkat tanpa nama",
                    "IP": client.get("ip"),
                    "MAC": client.get("mac"),
                    "Sinyal": f"{client['signal']} dBm" if client.get("signal") is not None else "—",
                    "Durasi": duration_label(client.get("connected_time")),
                    "RX": bytes_label(client.get("rx_bytes")),
                    "TX": bytes_label(client.get("tx_bytes")),
                } for client in clients],
                width="stretch", hide_index=True,
            )
        else:
            st.info("Belum ada klien yang terhubung.")
        st.caption(f"Interface AP: {hotspot['ap_interface']} · Gateway: {hotspot['gateway']}")

    with tabs[2]:
        st.subheader("Interface dan routing")
        interface_col, routes_col = st.columns([1.2, 1])
        with interface_col:
            st.dataframe(
                [{
                    "Interface": item["name"], "Status": item["state"],
                    "IPv4": ", ".join(item["addresses"]) or "—",
                    "RX": bytes_label(network["counters"].get(item["name"], {}).get("rx_bytes")),
                    "TX": bytes_label(network["counters"].get(item["name"], {}).get("tx_bytes")),
                } for item in network["interfaces"]],
                width="stretch", hide_index=True,
            )
        with routes_col:
            st.markdown("**Default routes**")
            if network["default_routes"]:
                st.dataframe(network["default_routes"], width="stretch", hide_index=True)
            else:
                st.warning("Default route tidak ditemukan.")
        st.subheader("Modem / LTE")
        lte = data["lte"]
        if lte["available"]:
            lte_cols = st.columns(4)
            for col, label, key in zip(
                lte_cols, ("Status", "Operator", "Teknologi", "Sinyal"),
                ("state", "operator", "technology", "signal"),
            ):
                col.metric(label, display(lte.get(key)))
            with st.expander("Informasi modem lengkap"):
                st.code(lte.get("raw", ""), language="text")
        else:
            st.info("ModemManager tidak tersedia atau modem belum terbaca.")

    with tabs[3]:
        st.subheader("Lokasi dan lintasan GPS")
        latest = gps.get("latest") or {}
        location = latest.get("parsed_location") or {}
        gps_col, map_col = st.columns([1, 1.5])
        with gps_col:
            st.metric("Status Redis", "Tersambung" if gps["available"] else "Tidak tersedia")
            if location.get("latitude") is not None and location.get("longitude") is not None:
                st.metric(
                    "Koordinat",
                    f"{float(location['latitude']):.6f}, {float(location['longitude']):.6f}",
                )
            else:
                st.info("Belum ada fix GPS tersimpan.")
            st.write(f"Satellites: {display(location.get('satellites'))}")
            st.write(f"HDOP: {display(location.get('hdop'))}")
            st.write(f"Altitude: {display(location.get('altitude_m'))} m")
            st.write(f"Kecepatan: {display(location.get('speed_kmh'))} km/j")
            st.write(f"Waktu: {display(latest.get('timestamp'))}")
            st.caption(f"Jumlah titik track: {len(gps.get('track', []))}")
            if not gps["available"]:
                st.warning(gps.get("reason", "Redis tidak tersedia"))
        with map_col:
            render_gps_map(gps_points(gps))
        if latest:
            with st.expander("Data GPS mentah terakhir di Redis"):
                st.code(latest.get("raw_gps_data", json.dumps(latest, ensure_ascii=False, indent=2))[:12000])

    with tabs[4]:
        st.subheader("Sistem dan sumber daya")
        metrics = st.columns(4)
        metrics[0].metric("CPU", f"{system['cpu_percent']}%" if system["cpu_percent"] is not None else "—")
        metrics[1].metric("RAM", f"{system['memory_percent']}%" if system["memory_percent"] is not None else "—")
        metrics[2].metric("Baterai", f"{battery['percent']}%" if battery["percent"] is not None else "—", battery["status"])
        metrics[3].metric("Uptime", duration_label(system["uptime_seconds"]))
        metrics = st.columns(4)
        metrics[0].metric("Temperatur", f"{system['temperature_c']} °C" if system["temperature_c"] is not None else "—")
        metrics[1].metric("Load 1 / 5 / 15m", " / ".join(f"{value:.2f}" for value in system["load"]) or "—")
        metrics[2].metric("Disk", f"{system['disk_percent']}%" if system["disk_percent"] is not None else "—")
        metrics[3].metric("Profil CPU", power["profile"].upper())
        st.markdown("**CPU policies**")
        if power["policies"]:
            st.dataframe(
                [{
                    "Policy": policy["name"], "Cluster": policy["cluster"],
                    "CPU": policy["cpus"], "Sekarang": f"{policy['current_mhz']} MHz" if policy["current_mhz"] else "—",
                    "Batas": f"{policy['max_mhz']} MHz" if policy["max_mhz"] else "—",
                    "Governor": policy["governor"],
                } for policy in power["policies"]],
                width="stretch", hide_index=True,
            )
        else:
            st.info("Kernel tidak menyediakan policy cpufreq.")
        st.caption(system["platform"])

    with tabs[5]:
        st.subheader("Status layanan dan firewall")
        services_cols = st.columns(3)
        service_items = [
            ("Hotspot / hostapd", services["hostapd"]),
            ("DHCP / DNS", services["dnsmasq"]),
            ("IP forwarding", services["ip_forward"]),
            ("Redis", services["redis"]),
            ("Suricata", services["suricata"]),
            ("nftables", services["nftables"]),
        ]
        for index, (label, active) in enumerate(service_items):
            services_cols[index % len(services_cols)].metric(label, "AKTIF" if active else "MATI")
        st.markdown("**nftables**")
        if firewall["available"]:
            st.write(
                f"Ruleset terbaca · {firewall['tables']} tables · "
                f"{firewall['chains']} chains · {firewall['rules']} rules"
            )
            if firewall["base_chains"]:
                st.dataframe(firewall["base_chains"], width="stretch", hide_index=True)
            else:
                st.info("Ruleset terbaca, tetapi tidak ada base chain.")
        else:
            st.warning(f"Ruleset nftables tidak tersedia: {firewall.get('reason', 'unknown')}")
        st.caption("Dashboard hanya untuk observasi; perubahan jaringan tetap dilakukan dari POCO-TUI.")

    with tabs[6]:
        st.subheader("Webcam / CCTV portabel")
        camera_host = os.environ.get("CAMERA_HOST", "127.0.0.1")
        camera_device = os.environ.get("CAMERA_DEVICE", "/dev/video0")
        camera_width = os.environ.get("CAMERA_WIDTH", "640")
        camera_height = os.environ.get("CAMERA_HEIGHT", "480")
        camera_fps = os.environ.get("CAMERA_FPS", "8")
        try:
            camera_port = int(os.environ.get("CAMERA_PORT", "8090"))
            if not 1 <= camera_port <= 65535:
                raise ValueError
        except ValueError:
            st.error("CAMERA_PORT harus berupa angka antara 1-65535.")
            return
        local_camera = camera_host.lower() in ("127.0.0.1", "::1", "localhost")
        camera_url_host = (
            hotspot.get("gateway", "192.168.50.1")
            if camera_host in ("0.0.0.0", "::", "")
            else camera_host
        )
        try:
            if ipaddress.ip_address(camera_url_host).version == 6:
                camera_url_host = f"[{camera_url_host}]"
        except ValueError:
            pass
        camera_scheme = "https" if os.environ.get("CAMERA_TLS_CERT") else "http"
        camera_url = urllib.parse.urlunsplit((
            camera_scheme, f"{camera_url_host}:{camera_port}", "/", "", "",
        ))
        probe_host = (
            "127.0.0.1" if camera_host in ("0.0.0.0", "")
            else "::1" if camera_host == "::"
            else camera_host
        )
        try:
            if ipaddress.ip_address(probe_host).version == 6:
                probe_host = f"[{probe_host}]"
        except ValueError:
            pass
        health_url = urllib.parse.urlunsplit((
            camera_scheme, f"{probe_host}:{camera_port}", "/health", "", "",
        ))
        cert_path = os.environ.get("CAMERA_TLS_CERT", "")
        camera_probe_error = None
        try:
            tls_context = None
            if camera_scheme == "https":
                tls_context = ssl.create_default_context(cafile=cert_path or None)
                # Probe lokal ke 127.0.0.1: sertifikat tetap diverifikasi, tetapi nama host
                # di sertifikat (IP LAN / nama perangkat) tidak akan cocok dengan loopback.
                tls_context.check_hostname = False
            with urllib.request.urlopen(health_url, timeout=0.5, context=tls_context) as response:
                health = json.load(response)
                camera_running = response.status == 200 and isinstance(health, dict) and health.get("ok") is True
                if not camera_running:
                    camera_probe_error = "endpoint /health mengembalikan respons tidak valid"
        except (OSError, ValueError) as error:
            camera_running = False
            camera_probe_error = str(error)

        camera_cols = st.columns(4)
        camera_cols[0].metric("Camera server", "AKTIF" if camera_running else "TIDAK TERDETEKSI")
        camera_cols[1].metric("Device V4L2", camera_device)
        camera_cols[2].metric("Resolusi", f"{camera_width}×{camera_height}")
        camera_cols[3].metric("Batas frame rate", f"{camera_fps} FPS")
        if os.path.exists(camera_device):
            st.success("Node device tersedia; dukungan capture driver/media pipeline perlu diuji dengan viewer.")
        else:
            st.warning(f"Device kamera tidak ditemukan: {camera_device}")
        if camera_running and not local_camera:
            st.link_button("Buka live camera viewer", camera_url)
        elif camera_running:
            st.info("Lihat live dari mana saja: Pengaturan > Webcam (atau tab 📷 Kamera di kiosk, /foto di Telegram).")
        else:
            st.info("Server kamera tidak merespons health check; kamera tidak dipastikan sedang digunakan.")
            if camera_probe_error:
                st.caption(f"Detail health check: {camera_probe_error}")
        st.caption(
            "Stream MJPEG hanya aktif saat ada viewer; banyak viewer sekaligus, tanpa rekaman. "
            "Aktivitas kamera memakai baterai dan dapat menaikkan suhu."
        )
        st.caption("Remote viewer perlu password + HTTPS; percayai sertifikat perangkat pada klien.")


@st.fragment(run_every="5s")
def live_dashboard():
    render_dashboard()


# ------------------------------------------------------------------------- pengaturan
# Perubahan dikirim ke TUI lewat unix socket root-only; TUI memvalidasi dan menerapkannya.
CONTROL_SOCKET = os.path.join(os.environ.get("POCOTUI_RUN") or "/run/pocotui", "control.sock")
STATE_LABEL = {"on": "AKTIF", "off": "MATI", "starting": "MENYALA…", "stopping": "MEMATIKAN…",
               "error": "ERROR"}
CPU_LABEL = {"eco": "Eco (hemat baterai)", "balanced": "Balanced", "performance": "Performance"}
FIELD_LABEL = {
    "ssid": "SSID", "psk": "Kata sandi", "band": "Band", "channel": "Channel",
    "max_clients": "Maks. klien", "country": "Kode negara", "subnet": "Subnet", "dns": "DNS",
    "upstream": "Upstream", "camera_user": "Username webcam", "camera_password": "Password webcam",
}


def control(request, timeout=15):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(CONTROL_SOCKET)
            sock.sendall((json.dumps(request) + "\n").encode("utf-8"))
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        return json.loads(data.decode("utf-8"))
    except FileNotFoundError:
        return {"ok": False, "offline": True,
                "error": "POCO-TUI tidak berjalan (kanal kontrol %s tidak ada)" % CONTROL_SOCKET}
    except (OSError, ValueError) as error:
        return {"ok": False, "offline": True, "error": "tidak bisa menghubungi POCO-TUI: %s" % error}


def flash(kind, message):
    st.session_state["settings_flash"] = (kind, message)


def show_result(result, success):
    if result.get("ok"):
        flash("success", success)
        if result.get("restart_needed"):
            st.session_state["restart_needed"] = True
    elif result.get("errors"):
        flash("error", "Tidak disimpan: " + "; ".join(
            "%s: %s" % (FIELD_LABEL.get(k, k), v) for k, v in result["errors"].items()))
    else:
        flash("error", result.get("error") or "Gagal")


def submit(cfg, values, success="Pengaturan disimpan."):
    changed = {k: v for k, v in values.items() if cfg.get(k) != v}
    if not changed:
        flash("info", "Tidak ada perubahan.")
    else:
        show_result(control({"cmd": "set", "values": changed}), success)
    st.rerun()


def action(request, success):
    result = control(request)
    show_result(result, success)
    if result.get("ok") and request.get("cmd") == "hotspot":
        st.session_state.pop("restart_needed", None)
        time.sleep(1.5)                       # beri waktu hostapd/dnsmasq berpindah status
    st.rerun()


SETTINGS_SECTIONS = ["WiFi", "Jaringan", "Klien", "SMS & LTE", "Sistem & daya", "Webcam", "USB installer",
                     "Keyboard & mouse", "Multi-guna", "Paket", "Update", "Log"]


def render_pkg_tab(busy, prefix="pkg"):
    """Pengelola paket sistem (apk/apt): cari, pasang, hapus, upgrade."""
    info = control({"cmd": "pkg", "action": "info"}, timeout=40)
    if not info.get("ok"):
        st.warning(info.get("error", "Gagal membaca info paket"))
        return
    if not info.get("manager"):
        st.warning("Manajer paket (apk/apt) tidak ditemukan.")
        return
    last = info.get("last") or {}
    if last.get("ok") is None and last:
        st.info("⏳ %s %s… (%s)" % (last.get("op"), last.get("name") or "", info.get("busy") or "menunggu"))
        time.sleep(2)
        st.rerun()
    elif last.get("ok") is False:
        st.error("Gagal %s %s: %s" % (last.get("op"), last.get("name") or "", last.get("error", "")))
    elif last.get("ok"):
        st.success("Selesai: %s %s" % (last.get("op"), last.get("name") or ""))
        if last.get("op") == "upgrade" and last.get("output"):
            with st.expander("Keluaran upgrade"):
                st.code(last["output"], language=None)
    st.caption("Manajer paket: %s · paket inti sistem/POCO-TUI tidak bisa dihapus dari sini." % info["manager"])

    with st.form(prefix + "-search"):
        c1, c2 = st.columns([3, 1])
        query = c1.text_input("Cari paket", placeholder="mis. htop, nano, vim, nmap",
                              label_visibility="collapsed")
        if c2.form_submit_button("Cari", use_container_width=True) and query:
            st.session_state[prefix + "-results"] = control(
                {"cmd": "pkg", "action": "search", "query": query.strip().lower()}, timeout=90)
    result = st.session_state.get(prefix + "-results")
    if result:
        if not result.get("ok"):
            st.error(result.get("error", "pencarian gagal"))
        elif not result["results"]:
            st.caption("Tidak ada hasil.")
        for item in (result or {}).get("results", [])[:25]:
            c1, c2 = st.columns([3, 1])
            c1.markdown("**%s** %s  \n%s" % (item["name"], item.get("version", ""), item.get("desc", "")))
            if item["installed"]:
                if c2.button("Hapus", key="%s-rm-%s" % (prefix, item["name"]), disabled=busy,
                             use_container_width=True):
                    st.session_state.pop(prefix + "-results", None)
                    action({"cmd": "pkg", "action": "remove", "name": item["name"]}, "Menghapus %s…" % item["name"])
            elif c2.button("Pasang", key="%s-in-%s" % (prefix, item["name"]), type="primary", disabled=busy,
                           use_container_width=True):
                st.session_state.pop(prefix + "-results", None)
                action({"cmd": "pkg", "action": "install", "name": item["name"]}, "Memasang %s…" % item["name"])

    c1, c2, c3 = st.columns(3)
    if c1.button("Perbarui indeks", key=prefix + "-refresh", disabled=busy, use_container_width=True):
        action({"cmd": "pkg", "action": "refresh"}, "Memperbarui indeks paket…")
    if c2.button("Cek upgrade", key=prefix + "-check", use_container_width=True):
        st.session_state[prefix + "-upg"] = control({"cmd": "pkg", "action": "info", "upgradable": True}, timeout=150)
    if c3.button("Upgrade semua", key=prefix + "-upgrade", type="primary", disabled=busy, use_container_width=True):
        st.session_state[prefix + "-confirm"] = True
    if st.session_state.get(prefix + "-confirm"):
        st.warning("Upgrade semua paket sistem? Bisa lama dan butuh internet; jangan matikan HP.")
        d1, d2 = st.columns(2)
        if d1.button("Ya, upgrade", key=prefix + "-yes", type="primary", use_container_width=True):
            st.session_state.pop(prefix + "-confirm", None)
            action({"cmd": "pkg", "action": "upgrade"}, "Upgrade semua paket berjalan (bisa lama)…")
        if d2.button("Batal", key=prefix + "-no", use_container_width=True):
            st.session_state.pop(prefix + "-confirm", None)
            st.rerun()
    upg = st.session_state.get(prefix + "-upg")
    if upg and upg.get("ok"):
        names = upg.get("upgradable") or []
        st.caption("%d paket bisa di-upgrade%s" % (len(names), ": " + ", ".join(names[:30]) if names else ""))

    with st.expander("Paket dipasang manual (%d)" % len(info["explicit"])):
        st.write(", ".join(info["explicit"]) or "(kosong)")


def mg_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%d %s" % (n, unit) if unit == "B" else "%.1f %s" % (n, unit)
        n /= 1024.0


def mg_limit_label(kbit):
    return "tanpa batas" if not kbit else ("%g Mbps" % (kbit / 1024.0) if kbit >= 1024 else "%d kbps" % kbit)


def render_care_section(cfg, status):
    """Perawatan baterai, perangkat asing, perintah SMS."""
    info = control({"cmd": "device"})
    if not info.get("ok"):
        return
    st.markdown("#### 🔋 Perawatan & keamanan")
    h = info.get("health") or {}
    c1, c2, c3 = st.columns(3)
    c1.metric("Kapasitas baterai", "%s%%" % h["capacity_pct"] if h.get("capacity_pct") else "—",
              "%s siklus" % h["cycles"] if h.get("cycles") is not None else None, delta_color="off")
    c2.metric("Suhu baterai", "%.1f °C" % h["temp_c"] if h.get("temp_c") is not None else "—")
    c3.metric("Pengisian", info["charge_status"] if info["charge_supported"] else "tidak didukung kernel")
    limits = [0, 60, 70, 80, 85, 90]
    limit = st.radio("Batas pengisian (HP dicolok terus: 80% paling awet)", limits, horizontal=True,
                     index=limits.index(cfg.get("charge_limit", 0)) if cfg.get("charge_limit", 0) in limits else 0,
                     format_func=lambda v: "penuh" if not v else "%d%%" % v, disabled=not info["charge_supported"])
    if limit != cfg.get("charge_limit", 0):
        action({"cmd": "set", "values": {"charge_limit": limit}}, "Batas pengisian disimpan.")

    alert = st.toggle("Notifikasi perangkat asing ke Telegram (tombol Izinkan/Blokir)", cfg.get("alert_unknown", True))
    if alert != cfg.get("alert_unknown", True):
        action({"cmd": "set", "values": {"alert_unknown": alert}}, "Disimpan.")
    known = info["known"]
    names = {c.get("mac", "").lower(): c.get("name") or c.get("ip") for c in status.get("clients") or []}
    with st.expander("Perangkat dikenal (%d)" % len(known)):
        for mac in sorted(set(known) | set(names)):
            c1, c2 = st.columns([3, 1])
            c1.markdown("`%s` %s %s" % (mac, names.get(mac) or "", "" if mac in known else "· **ASING**"))
            if mac in known:
                if c2.button("Lupakan", key="forget-" + mac, use_container_width=True):
                    action({"cmd": "device", "action": "forget", "mac": mac}, "Perangkat dilupakan.")
            elif c2.button("Izinkan", key="allow-" + mac, type="primary", use_container_width=True):
                action({"cmd": "device", "action": "allow", "mac": mac}, "Perangkat diizinkan.")

    st.markdown("**Perintah lewat SMS** — kirim `POCO <PIN> STATUS` ke nomor SIM HP ini")
    c1, c2, c3 = st.columns([1, 1, 2])
    enabled = c1.toggle("Aktif", cfg.get("sms_commands", False), key="smscmd")
    if enabled != cfg.get("sms_commands", False):
        if enabled and not info["sms_pin_set"]:
            flash("error", "Atur PIN dulu.")
            st.rerun()
        action({"cmd": "set", "values": {"sms_commands": enabled}}, "Disimpan.")
    with st.form("sms-cmd"):
        pin = st.text_input("PIN baru (4-8 angka)%s" % (" — sudah diatur" if info["sms_pin_set"] else ""),
                            type="password", max_chars=8)
        owner = st.text_input("Nomor pemilik (koma; kosong = semua nomor + PIN)", cfg.get("sms_owner", ""))
        if st.form_submit_button("Simpan"):
            values = {"sms_owner": owner.strip()}
            if pin:
                values["sms_pin"] = pin.strip()
            submit(cfg, values)
    st.caption("Perintah: " + ", ".join(info["sms_commands"]) + ". Balasan lewat SMS (pulsa); SMS berisi PIN dihapus.")


def render_mg_tab(busy, status):
    """Smart router, server & NAS, monitoring & akses jarak jauh."""
    info = control({"cmd": "mg", "action": "status"}, timeout=40)
    if not info.get("ok"):
        st.warning(info.get("error", "Gagal membaca status multi-guna"))
        return
    cfg = status["config"]

    st.markdown("#### 🛡️ Smart router")
    ad = info["adblock"]
    c1, c2 = st.columns([3, 2])
    enable = c1.toggle("Blokir iklan & pelacak (DNS, semua klien hotspot)", ad["enabled"], disabled=busy)
    if enable != ad["enabled"]:
        action({"cmd": "mg", "action": "adblock", "enable": enable},
               "Blokir iklan %s (hotspot dimulai ulang)." % ("aktif" if enable else "mati"))
    if c2.button("Perbarui daftar blokir", disabled=busy, use_container_width=True):
        action({"cmd": "mg", "action": "adblock_update"}, "Daftar blokir sedang diunduh.")
    st.caption("%d domain diblokir%s" % (ad["domains"], " · diperbarui %s" % time.strftime(
        "%d %b %H:%M", time.localtime(ad["updated"])) if ad.get("updated") else ""))

    st.markdown("**Batas kecepatan per klien** (unduh & unggah)")
    clients = [c for c in status.get("clients") or [] if c.get("mac")]
    limits, choices = info["limits"], info["limit_choices"]
    if not clients and not limits:
        st.caption("Belum ada klien terhubung.")
    known = set()
    for client in clients:
        mac = client["mac"].lower()
        known.add(mac)
        current = limits.get(mac, 0)
        c1, c2 = st.columns([3, 2])
        c1.markdown("%s  \n`%s` %s" % (client.get("name") or "(tanpa nama)", mac, client.get("ip") or ""))
        pick = c2.selectbox("Batas", choices, index=choices.index(current) if current in choices else 0,
                            format_func=mg_limit_label, key="lim-" + mac, label_visibility="collapsed")
        if pick != current:
            action({"cmd": "mg", "action": "limit", "mac": mac, "kbit": pick}, "Batas kecepatan disimpan.")
    for mac, kbit in sorted(limits.items()):
        if mac not in known:
            c1, c2 = st.columns([3, 2])
            c1.markdown("`%s` (tidak terhubung) · %s" % (mac, mg_limit_label(kbit)))
            if c2.button("Hapus batas", key="unlim-" + mac, use_container_width=True):
                action({"cmd": "mg", "action": "limit", "mac": mac, "kbit": 0}, "Batas dihapus.")

    st.markdown("#### 🗄️ Server & NAS")
    if info.get("apps_error"):
        st.warning("Container: %s" % info["apps_error"])
    for item in info["apps"]:
        state = item["state"]
        badge = {"running": "🟢 berjalan", "stopped": "⚪ berhenti", "none": "· belum dipasang"}[state]
        with st.container(border=True):
            c1, c2 = st.columns([3, 2])
            c1.markdown("**%s** — %s  \n%s" % (item["name"], badge, item["desc"]))
            if state == "running":
                c1.markdown("Buka: `%s`" % item["url"])
            if item.get("note"):
                c1.caption(item["note"])
            key = item["key"]
            if state == "none":
                if c2.button("Pasang", key="app-i-" + key, type="primary", disabled=busy, use_container_width=True):
                    action({"cmd": "mg", "action": "app", "key": key, "op": "install"},
                           "Memasang %s (unduh image bisa beberapa menit)." % item["name"])
            else:
                op = "stop" if state == "running" else "start"
                if c2.button("Hentikan" if op == "stop" else "Jalankan", key="app-s-" + key, disabled=busy,
                             use_container_width=True):
                    action({"cmd": "mg", "action": "app", "key": key, "op": op}, "Perintah dikirim.")
                if c2.button("Hapus app (data tetap)", key="app-r-" + key, disabled=busy, use_container_width=True):
                    action({"cmd": "mg", "action": "app", "key": key, "op": "remove"}, "App dihapus; data tetap.")
    st.caption("Folder bersama untuk file share, Samba, Syncthing, dan media: /var/lib/pocotui/share")

    st.markdown("#### 📊 Pemakaian data & notifikasi")
    usage = info["usage"]
    c1, c2, c3 = st.columns(3)
    c1.metric("Hari ini", mg_bytes(sum(usage["today"])), "↓%s ↑%s" % tuple(mg_bytes(v) for v in usage["today"]),
              delta_color="off")
    month = sum(usage["month"])
    quota = info["quota_gb"]
    c2.metric("Bulan ini", mg_bytes(month), "%d%% dari %d GB" % (month * 100 // (quota * 1024 ** 3), quota)
              if quota else "tanpa kuota", delta_color="off")
    if usage["days"]:
        import pandas as pd
        frame = pd.DataFrame([{"Tanggal": d[5:], "Unduh (MB)": rx / 1048576, "Unggah (MB)": tx / 1048576}
                              for d, rx, tx in usage["days"]]).set_index("Tanggal")
        st.bar_chart(frame, stack=True, height=220)
    quotas = status["options"].get("quota") or [0, 5, 10, 20, 30, 50, 100, 200]
    c1, c2 = st.columns(2)
    q = c1.selectbox("Kuota bulanan", quotas, index=quotas.index(quota) if quota in quotas else 0,
                     format_func=lambda v: "tanpa kuota" if not v else "%d GB" % v)
    if q != quota:
        action({"cmd": "set", "values": {"data_quota_gb": q}}, "Kuota disimpan.")
    notify = c2.toggle("Notifikasi Telegram (baterai, error, perangkat baru, kuota, update)", info["notify"])
    if notify != info["notify"]:
        action({"cmd": "set", "values": {"notify_telegram": notify}}, "Disimpan.")

    render_care_section(cfg, status)

    st.markdown("#### 🌐 Akses jarak jauh (Tailscale)")
    ts = info["tailscale"]
    if not ts.get("installed"):
        st.info("Tailscale belum terpasang. Di perangkat: `apk add tailscale && rc-update add tailscale && "
                "rc-service tailscale start`. Bekerja walau LTE di belakang CGNAT (tanpa port forward).")
        return
    if ts.get("running"):
        st.success("Terhubung sebagai **%s** · IP `%s`" % (ts.get("name") or "-", ts.get("ip") or "-"))
        c1, c2 = st.columns(2)
        if c1.button("Jadikan exit node", disabled=ts.get("exit_node"), use_container_width=True):
            show_result(control({"cmd": "mg", "action": "tailscale_up", "exit_node": True}, timeout=40),
                        "Exit node diiklankan; setujui di admin console Tailscale.")
            st.rerun()
        if c2.button("Putuskan Tailscale", use_container_width=True):
            action({"cmd": "mg", "action": "tailscale_down"}, "Tailscale diputus.")
    else:
        if st.button("Hubungkan Tailscale", type="primary"):
            result = control({"cmd": "mg", "action": "tailscale_up"}, timeout=40)
            st.session_state["ts_result"] = result
        result = st.session_state.get("ts_result")
        if result:
            if result.get("auth_url"):
                st.info("Login di: %s" % result["auth_url"])
            elif not result.get("ok"):
                st.error(result.get("error", "gagal"))


def render_settings():
    st.title("⚙️ Pengaturan POCO-TUI")
    if not os.environ.get("DASHBOARD_PASSWORD"):
        st.warning("Mengubah pengaturan dari web butuh `DASHBOARD_PASSWORD` di `.env`, agar perangkat lain "
                   "(atau pengguna lokal) tidak bisa mengubah hotspot tanpa login. Atur password lalu "
                   "mulai ulang `pocotui-dashboard`.")
        return
    status = control({"cmd": "status"})
    if not status.get("ok"):
        st.error(status.get("error", "Gagal membaca status"))
        st.info("Pengaturan dari web diterapkan oleh POCO-TUI. Jalankan TUI (`sudo pocotui-tty` atau "
                "`--autostart`), lalu muat ulang halaman ini.")
        return

    if st.button("↻ Muat ulang status"):
        st.rerun()
    flashed = st.session_state.pop("settings_flash", None)
    if flashed:
        getattr(st, flashed[0])(flashed[1])

    cfg, opt, hs = status["config"], status["options"], status["hotspot"]
    if status.get("demo"):
        st.caption("TUI berjalan dalam mode demo: tidak ada perubahan pada sistem.")

    # -- hotspot -------------------------------------------------------------------
    st.subheader("Hotspot")
    cols = st.columns([2, 1, 1, 1])
    cols[0].metric("Status", STATE_LABEL.get(hs["state"], hs["state"]),
                   hs.get("error") or (hs.get("upstream") and "upstream %s" % hs["upstream"]) or None)
    busy = bool(status.get("busy")) or hs["state"] in ("starting", "stopping")
    if cols[1].button("Nyalakan", disabled=busy or hs["state"] == "on", use_container_width=True):
        action({"cmd": "hotspot", "action": "start"}, "Hotspot dinyalakan.")
    if cols[2].button("Matikan", disabled=busy or hs["state"] == "off", use_container_width=True):
        action({"cmd": "hotspot", "action": "stop"}, "Hotspot dimatikan.")
    if cols[3].button("Restart", disabled=busy or hs["state"] != "on", use_container_width=True):
        action({"cmd": "hotspot", "action": "restart"}, "Hotspot dimulai ulang.")
    if status.get("busy"):
        st.info("POCO-TUI sedang: %s" % status["busy"])
    if st.session_state.get("restart_needed") and hs["state"] == "on":
        st.warning("Sebagian perubahan baru berlaku setelah hotspot dimulai ulang.")
        if st.button("Terapkan sekarang (restart hotspot)", type="primary", disabled=busy):
            action({"cmd": "hotspot", "action": "restart"}, "Hotspot dimulai ulang dengan pengaturan baru.")

    # Pilihan bagian disimpan di session_state: tetap di bagian yang sama setelah tombol ditekan
    # (st.tabs kembali ke tab pertama setiap rerun), dan hanya bagian aktif yang dimuat.
    section = st.radio("Bagian", SETTINGS_SECTIONS, horizontal=True, key="settings_section",
                       label_visibility="collapsed")

    # -- WiFi ----------------------------------------------------------------------
    if section == SETTINGS_SECTIONS[0]:
        with st.form("wifi"):
            ssid = st.text_input("SSID (nama WiFi)", cfg["ssid"], max_chars=32)
            open_wifi = st.checkbox("WiFi terbuka (tanpa kata sandi)", value=not cfg["psk_set"])
            psk = st.text_input("Kata sandi baru", type="password", max_chars=63,
                                help="8-63 karakter. Kosongkan untuk tidak mengubah.")
            c1, c2 = st.columns(2)
            bands = ["2.4", "5"]
            band = c1.selectbox("Band", bands, index=bands.index(cfg["band"]),
                                format_func=lambda b: "%s GHz" % b)
            channels = opt["channels"][band]
            channel = c2.selectbox("Channel", channels,
                                   index=channels.index(cfg["channel"]) if cfg["channel"] in channels else 0,
                                   help="Daftar channel mengikuti band yang tersimpan; simpan band dulu bila diganti.")
            c3, c4 = st.columns(2)
            max_clients = c3.selectbox("Maks. klien", opt["max_clients"],
                                       index=opt["max_clients"].index(cfg["max_clients"])
                                       if cfg["max_clients"] in opt["max_clients"] else 0)
            country = c4.text_input("Kode negara", cfg["country"], max_chars=2)
            hidden = st.checkbox("Sembunyikan SSID", cfg["hidden"])
            virtual_ap = st.checkbox("AP di interface virtual (ap0); matikan untuk AP langsung di wlan0",
                                     cfg["virtual_ap"])
            captive = st.checkbox("Captive portal (klien login dulu)", cfg["captive_portal"])
            if st.form_submit_button("Simpan WiFi", type="primary"):
                values = {"ssid": ssid.strip(), "band": band, "channel": channel,
                          "max_clients": max_clients, "country": country.strip().upper(),
                          "hidden": hidden, "virtual_ap": virtual_ap, "captive_portal": captive}
                if band != cfg["band"] and channel not in opt["channels"][band]:
                    values.pop("channel")
                if open_wifi and psk:
                    flash("error", "Hapus centang \"WiFi terbuka\" untuk memakai kata sandi baru.")
                    st.rerun()
                if open_wifi and cfg["psk_set"]:
                    values["psk"] = ""
                elif psk:
                    values["psk"] = psk
                elif not open_wifi and not cfg["psk_set"]:
                    flash("error", "Isi kata sandi baru untuk menonaktifkan WiFi terbuka.")
                    st.rerun()
                submit(cfg, values)

    # -- Jaringan ------------------------------------------------------------------
    if section == SETTINGS_SECTIONS[1]:
        with st.form("network"):
            dns_names = [d["name"] for d in opt["dns"]]
            current_dns = next((d["name"] for d in opt["dns"] if d["servers"] == cfg["dns"]), dns_names[0])
            dns = st.selectbox("DNS untuk klien", dns_names, index=dns_names.index(current_dns))
            upstreams = opt["upstream"] if cfg["upstream"] in opt["upstream"] else opt["upstream"] + [cfg["upstream"]]
            upstream = st.selectbox("Interface upstream", upstreams, index=upstreams.index(cfg["upstream"]),
                                    help="auto: WiFi yang sehat, lalu LTE, lalu rute lain.")
            subnet = st.selectbox("Subnet hotspot", opt["subnets"],
                                  index=opt["subnets"].index(cfg["subnet"]) if cfg["subnet"] in opt["subnets"] else 0)
            nat = st.checkbox("Bagikan internet ke klien (NAT)", cfg["nat"])
            if st.form_submit_button("Simpan jaringan", type="primary"):
                servers = next(d["servers"] for d in opt["dns"] if d["name"] == dns)
                submit(cfg, {"dns": servers, "upstream": upstream, "subnet": subnet, "nat": nat})

    # -- Klien ---------------------------------------------------------------------
    if section == SETTINGS_SECTIONS[2]:
        clients = status["clients"]
        if not clients:
            st.info("Belum ada klien terhubung.")
        for client in clients:
            c1, c2, c3 = st.columns([4, 1, 1])
            c1.markdown("**%s** · %s · `%s`%s" % (
                client.get("name") or "(tanpa nama)", client.get("ip") or "—", client["mac"],
                " · %s dBm" % client["sig"] if client.get("sig") is not None else ""))
            if c2.button("Putuskan", key="kick-" + client["mac"], use_container_width=True):
                action({"cmd": "client", "mac": client["mac"], "action": "kick"}, "Klien diputuskan.")
            if c3.button("Blokir", key="block-" + client["mac"], use_container_width=True):
                action({"cmd": "client", "mac": client["mac"], "action": "block"}, "Klien diblokir.")
        st.markdown("**Daftar blokir**")
        if not status["blocked"]:
            st.caption("Kosong.")
        for mac in status["blocked"]:
            c1, c2 = st.columns([5, 1])
            c1.code(mac)
            if c2.button("Buka blokir", key="unblock-" + mac, use_container_width=True):
                action({"cmd": "client", "mac": mac, "action": "unblock"}, "Blokir dibuka.")

    # -- SMS & LTE -----------------------------------------------------------------
    if section == SETTINGS_SECTIONS[3]:
        render_modem_tab()

    # -- Sistem & daya -------------------------------------------------------------
    if section == SETTINGS_SECTIONS[4]:
        src = control({"cmd": "config_sources"})
        if src.get("ok"):
            with st.expander("🗂️ Sumber konfigurasi (.env vs config.json)"):
                st.markdown("- **config.json**: `%s`\n- **.env dipakai**: `%s`" % (src["config"], src["env"] or "tidak ada"))
                for path in src["env_ignored"]:
                    st.warning("File .env lain DIABAIKAN: `%s` (hanya satu .env yang dimuat; gabungkan isinya)." % path)
                if src["seeded"]:
                    st.caption("Nilai awal diambil dari .env: " + ", ".join(src["seeded"]))
                for rule in src["rules"]:
                    st.markdown("- " + rule)
        render_volume("set")
        with st.form("system"):
            cpu = st.selectbox("Profil CPU", opt["cpu_profile"], index=opt["cpu_profile"].index(cfg["cpu_profile"]),
                               format_func=lambda v: CPU_LABEL.get(v, v))
            auto_eco = st.checkbox("Eco otomatis saat baterai ≤20%", cfg["auto_eco_battery"])
            low_batt = st.checkbox("Shutdown aman saat baterai ≤15%", cfg["low_battery_shutdown"])
            idle = st.checkbox("Matikan AP setelah 30 menit tanpa klien", bool(cfg["idle_hotspot_timeout"]))
            autostart = st.checkbox("Nyalakan hotspot otomatis saat TUI start", cfg["autostart"])
            st.markdown("**Layar HP (TUI)**")
            c1, c2, c3 = st.columns(3)
            brightness = c1.selectbox("Kecerahan", opt["brightness"],
                                      index=opt["brightness"].index(cfg["brightness"])
                                      if cfg["brightness"] in opt["brightness"] else 0,
                                      format_func=lambda v: "%d%%" % v)
            timeout = c2.selectbox("Layar mati otomatis", opt["screen_timeout"],
                                   index=opt["screen_timeout"].index(cfg["screen_timeout"])
                                   if cfg["screen_timeout"] in opt["screen_timeout"] else 0,
                                   format_func=lambda v: "Tidak pernah" if not v else "%d detik" % v)
            margins = opt.get("top_margin") or [cfg.get("top_margin", 2)]
            top_margin = st.selectbox("Margin atas layar TUI", margins,
                                      index=margins.index(cfg["top_margin"]) if cfg.get("top_margin") in margins else 0,
                                      format_func=lambda v: "%d baris" % v,
                                      help="Baris kosong di atas TUI; naikkan bila bagian atas layar HP tertutup.")
            theme = c3.selectbox("Tema", opt["themes"],
                                 index=opt["themes"].index(cfg["theme"]) if cfg["theme"] in opt["themes"] else 0)
            if st.form_submit_button("Simpan sistem", type="primary"):
                submit(cfg, {"cpu_profile": cpu, "auto_eco_battery": auto_eco, "low_battery_shutdown": low_batt,
                             "idle_hotspot_timeout": 1800 if idle else 0, "autostart": autostart,
                             "brightness": brightness, "screen_timeout": timeout, "theme": theme,
                             "top_margin": top_margin})

        render_power_zone(busy)

    # -- Webcam --------------------------------------------------------------------
    if section == SETTINGS_SECTIONS[5]:
        st.markdown("**Live view** (lewat dashboard: aman dibuka dari jaringan/Tailscale, tanpa login kamera terpisah)")
        render_kiosk_camera()
        st.markdown("**Kredensial viewer langsung** (port kamera, opsional)")
        with st.form("camera"):
            user = st.text_input("Username viewer", cfg["camera_user"],
                                 help="Kosong = pakai CAMERA_USER di .env (default 'camera').")
            password = st.text_input("Password viewer baru", type="password",
                                     help="Min. 8 karakter. Kosongkan untuk tidak mengubah.")
            reset = st.checkbox("Hapus password dari web/TUI (kembali ke .env)", False,
                                disabled=not cfg["camera_password_set"])
            st.caption("Password saat ini: %s" % ("diatur dari TUI/web" if cfg["camera_password_set"] else "dari .env"))
            if st.form_submit_button("Simpan webcam", type="primary"):
                values = {"camera_user": user.strip()}
                if reset:
                    values["camera_password"] = ""
                elif password:
                    values["camera_password"] = password
                submit(cfg, values, "Kredensial webcam disimpan; camera stream dimulai ulang otomatis bila sedang berjalan.")

    # -- Update --------------------------------------------------------------------
    if section == "USB installer":
        render_usb_tab(busy)

    if section == "Keyboard & mouse":
        render_hid_tab(busy)

    if section == "Update":
        render_update_tab(busy)

    # -- Log -----------------------------------------------------------------------
    if section == "Log":
        render_log_tab()

    if section == "Multi-guna":
        render_mg_tab(busy, status)

    if section == "Paket":
        render_pkg_tab(busy)


def render_modem_tab():
    lte = control({"cmd": "lte"})
    st.markdown("**Modem LTE**")
    if not lte.get("ok") or not lte.get("available"):
        st.info("Modem tidak terdeteksi%s." % (": %s" % lte["error"] if lte.get("error") else ""))
    else:
        info = lte["info"]
        cols = st.columns(4)
        cols[0].metric("Status", info.get("state", "—"))
        cols[1].metric("Teknologi", info.get("access tech", "—"))
        cols[2].metric("Sinyal", info.get("signal quality", "—").split(" ")[0])
        cols[3].metric("Operator", info.get("operator name", "—"))
    render_sms_panel("sms")


def render_sms_compose(prefix, number=""):
    with st.form(prefix + "-compose", clear_on_submit=True):
        to = st.text_input("Nomor tujuan", placeholder="0812xxxxxxx atau +62812xxxxxxx",
                           key=prefix + "-to")
        text = st.text_area("Pesan", max_chars=900, height=110, key=prefix + "-text")
        if st.form_submit_button("✉️  Kirim SMS", type="primary", use_container_width=True):
            if not to.strip() or not text.strip():
                st.error("Isi nomor dan pesan.")
            else:
                with st.spinner("Mengirim lewat modem…"):
                    result = control({"cmd": "sms", "action": "send", "number": to, "text": text}, timeout=150)
                if result.get("ok"):
                    st.success("SMS terkirim ke %s." % result["number"])
                else:
                    st.error("Gagal: %s" % result.get("error", ""))


def render_sms_panel(prefix):
    """Inbox + tulis/balas + riwayat terkirim (dashboard & kiosk)."""
    if st.session_state.pop(prefix + "-goto-compose", False):
        st.session_state[prefix + "-tab"] = "✏️ Tulis"          # sebelum widget dibuat
    tab = st.radio("SMS", ["📥 Inbox", "✏️ Tulis", "📤 Terkirim"], horizontal=True, key=prefix + "-tab",
                   label_visibility="collapsed")
    if tab == "✏️ Tulis":
        reply = st.session_state.pop(prefix + "-reply", "")
        if reply:
            st.session_state[prefix + "-to"] = reply
        render_sms_compose(prefix)
        return
    if tab == "📤 Terkirim":
        sent = control({"cmd": "sms", "action": "sent"})
        for item in sent.get("sent") or []:
            st.markdown("%s **%s** · %s  \n%s" % ("✅" if item["ok"] else "❌", item["number"],
                                                    item["time"][:16].replace("T", " "), item["text"]))
            if item.get("error"):
                st.caption(item["error"])
        if not sent.get("sent"):
            st.caption("Belum ada SMS terkirim.")
        return
    sms = control({"cmd": "sms", "action": "list"}, timeout=40)
    if not sms.get("ok"):
        st.warning("Gagal membaca SMS: %s" % sms.get("error", ""))
        return
    messages = sms["messages"]
    if not messages:
        st.caption("Inbox kosong.")
    for message in messages:
        title = "%s%s · %s" % ("● " if message.get("unread") else "", message["number"],
                               message.get("timestamp", "")[:16].replace("T", " "))
        with st.expander(title):
            st.write(message.get("text") or "(pesan kosong)")
            c1, c2, c3 = st.columns(3)
            if message.get("unread") and c1.button("Sudah dibaca", key=prefix + "read-" + message["path"]):
                control({"cmd": "sms", "action": "read", "path": message["path"]})
                st.rerun()
            if c2.button("Balas", key=prefix + "reply-" + message["path"]):
                control({"cmd": "sms", "action": "read", "path": message["path"]})
                st.session_state[prefix + "-reply"] = message["number"]
                st.session_state[prefix + "-goto-compose"] = True
                st.rerun()
            if c3.button("Hapus", key=prefix + "del-" + message["path"]):
                show_result(control({"cmd": "sms", "action": "delete", "path": message["path"]}, timeout=20),
                            "SMS dihapus.")
                st.rerun()


def render_power_zone(busy):
    st.markdown("**Perangkat**")
    st.caption("Mulai ulang TUI memakai versi terpasang terbaru; hotspot tetap berjalan.")
    if st.button("Mulai ulang TUI", disabled=busy):
        action({"cmd": "restart_tui"}, "TUI dimulai ulang; muat ulang halaman dalam beberapa detik.")
    confirm = st.checkbox("Saya mengerti perangkat akan reboot/mati dan koneksi hotspot terputus")
    c1, c2 = st.columns(2)
    if c1.button("Reboot perangkat", disabled=not confirm, use_container_width=True):
        action({"cmd": "power", "action": "reboot", "confirm": True}, "Perangkat akan reboot.")
    if c2.button("Matikan perangkat", disabled=not confirm, use_container_width=True):
        action({"cmd": "power", "action": "poweroff", "confirm": True}, "Perangkat akan dimatikan.")


def render_update_tab(busy):
    info = control({"cmd": "update_info"})
    if not info.get("ok"):
        st.warning(info.get("error", "Gagal membaca info update"))
        return
    st.metric("Versi terpasang", info["version"])
    status = control({"cmd": "status"})
    cfg = status.get("config") or {}
    if status.get("ok") and "auto_update" in cfg:
        auto = st.toggle("Update otomatis berkala (cek tiap jam, pasang, lalu program dimulai ulang)",
                         cfg["auto_update"])
        if auto != cfg["auto_update"]:
            action({"cmd": "set", "values": {"auto_update": auto}}, "Pengaturan update otomatis disimpan.")
    if not info["installed"]:
        st.info("Auto-update belum dipasang. Di perangkat, dari folder clone Git: "
                "`sudo ./install.sh --auto-update`.")
        return
    c1, c2 = st.columns(2)
    if c1.button("Cek update", use_container_width=True):
        with st.spinner("Memeriksa GitHub..."):
            result = control({"cmd": "update_check"}, timeout=100)
        st.session_state["update_check"] = result
    if c2.button("Update sekarang", type="primary", disabled=busy, use_container_width=True):
        action({"cmd": "update_run"}, "Update berjalan di perangkat; hotspot tetap berjalan.")
    if st.button("Hentikan update yang macet", help="Bila update terus berkata 'update lain sedang berjalan'"):
        result = control({"cmd": "update_unstick"}, timeout=30)
        st.success("Update dihentikan (%d proses); coba Update sekarang lagi." % result.get("killed", 0)
                   if result.get("ok") else "Gagal: %s" % result.get("error", ""))
    checked = st.session_state.get("update_check")
    if checked:
        (st.code if checked.get("ok") else st.error)(checked.get("output") or checked.get("error"))
    last = info.get("last")
    if last:
        if last.get("ok") is None:
            st.info("Update sedang berjalan… tekan Muat ulang status untuk memperbarui.")
        elif last.get("ok") is False:
            st.error("Update terakhir dari web gagal: %s" % last.get("error", ""))
        else:
            if last.get("installed"):
                st.success("Update terakhir dari web selesai.")
            st.code(last.get("output", ""))
            if last.get("installed"):
                st.caption("Pakai versi baru: Sistem & daya > Mulai ulang TUI.")
    with st.expander("Riwayat update"):
        st.code("\n".join(info["log"][-60:]))


def human_size(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return "%.1f %s" % (size, unit)
        size /= 1024.0


def render_usb_tab(busy):
    st.markdown("HP tampil di PC sebagai **flashdisk/CD-ROM** berisi file ISO, untuk boot installer OS.")
    info = control({"cmd": "usb", "action": "status"})
    if not info.get("ok"):
        st.warning(info.get("error", "Gagal membaca status USB"))
        return
    status, images = info["status"], info["images"]
    last = info.get("last") or {}
    if last.get("ok") is None and "last" in info and last:
        st.info("⏳ Sedang memproses USB... (%s)" % (info.get("busy") or "menunggu"))
        time.sleep(1.5)
        st.rerun()
    elif last.get("ok") is False:
        st.error("Gagal: %s" % last.get("error", ""))
    if status.get("active"):
        st.success("AKTIF: %s sebagai %s" % (os.path.basename(status.get("file", "")),
                                             "CD-ROM" if status.get("mode") == "cdrom" else "USB disk"))
        if st.button("Lepas dari USB", disabled=busy):
            action({"cmd": "usb", "action": "detach"}, "Melepas ISO...")
    elif status.get("error"):
        st.warning("USB gadget: %s" % status["error"])
    if not images:
        st.info("Belum ada file ISO. Salin file .iso ke `/var/lib/pocotui/iso` di HP "
                "(mis. `scp file.iso root@<IP-HP>:/var/lib/pocotui/iso/`), atau atur `ISO_DIR`.")
        return
    with st.form("usb"):
        labels = ["%s (%s)" % (image["name"], human_size(image["size"])) for image in images]
        choice = st.selectbox("File ISO", range(len(images)), format_func=lambda i: labels[i])
        mode = st.radio("Tampil di PC sebagai", ["disk", "cdrom"], horizontal=True,
                        format_func=lambda m: "USB disk (ISO hybrid modern, UEFI)" if m == "disk"
                        else "CD-ROM (ISO klasik)")
        st.caption("ISO hanya-baca. Jaringan USB (SSH lewat kabel) putus sebentar saat ISO dipasang.")
        if st.form_submit_button("Aktifkan" if not status.get("active") else "Ganti ISO", type="primary",
                                 disabled=busy):
            action({"cmd": "usb", "action": "attach", "path": images[choice]["path"], "mode": mode},
                   "Memasang ISO...")


def hid_result(result, rerun=True):
    """Simpan error lalu render ulang agar pesan tampil untuk aksi ini, bukan aksi berikutnya."""
    ok = bool(result.get("ok"))
    if not ok:
        st.session_state["hid_error"] = result.get("error", "gagal")
    if rerun:
        st.rerun()
    return ok


def render_hid_tab(busy):
    st.markdown("HP tampil di PC sebagai **keyboard & mouse USB** standar (berfungsi juga di BIOS/UEFI).")
    info = control({"cmd": "hid", "action": "status"})
    if not info.get("ok"):
        st.warning(info.get("error", "Gagal membaca status keyboard & mouse"))
        return
    status = info.get("status") or {}
    if not status.get("active"):
        st.info("Keyboard & mouse USB belum aktif.")
        if st.button("Aktifkan keyboard & mouse", type="primary", disabled=busy):
            action({"cmd": "hid_toggle", "enable": True}, "Keyboard & mouse USB diaktifkan.")
        return
    error = st.session_state.pop("hid_error", None)
    if error:
        st.error(error)

    st.markdown("**Ketik teks**")
    with st.form("hid-type", clear_on_submit=True):
        text = st.text_area("Teks", height=90, label_visibility="collapsed",
                            placeholder="Teks dikirim sebagai ketikan (tata letak US)")
        enter = st.checkbox("Tekan Enter setelahnya")
        if st.form_submit_button("Kirim ketikan", type="primary") and text:
            ok = hid_result(control({"cmd": "hid", "action": "type", "text": text}, timeout=120), rerun=False)
            if ok and enter:
                hid_result(control({"cmd": "hid", "action": "key", "combo": "enter"}))
            st.rerun()

    st.markdown("**Tombol**")
    rows = [["esc", "tab", "enter", "backspace", "delete"],
            ["up", "down", "left", "right", "space"],
            ["ctrl+alt+del", "alt+tab", "alt+f4", "win", "ctrl+c"],
            ["f2", "f8", "f10", "f11", "f12"]]
    for r, row in enumerate(rows):
        cols = st.columns(len(row))
        for c, combo in enumerate(row):
            if cols[c].button(combo.upper().replace("+", " + "), key="hid-%d-%d" % (r, c), use_container_width=True):
                hid_result(control({"cmd": "hid", "action": "key", "combo": combo}))
    with st.form("hid-combo", clear_on_submit=True):
        c1, c2 = st.columns([3, 1])
        combo = c1.text_input("Kombinasi lain", placeholder="mis. ctrl+shift+esc, win+r, f5",
                              label_visibility="collapsed")
        if c2.form_submit_button("Kirim", use_container_width=True) and combo:
            hid_result(control({"cmd": "hid", "action": "key", "combo": combo}))

    st.markdown("**Mouse**")
    step = st.select_slider("Langkah", options=[5, 20, 60, 150, 400], value=60)
    moves = {(0, 1): ("↑", 0, -step), (1, 0): ("←", -step, 0), (1, 2): ("→", step, 0), (2, 1): ("↓", 0, step)}
    for row in range(3):
        cols = st.columns(3)
        for col in range(3):
            if (row, col) in moves:
                label, dx, dy = moves[(row, col)]
                if cols[col].button(label, key="hid-m-%d%d" % (row, col), use_container_width=True):
                    hid_result(control({"cmd": "hid", "action": "mouse", "dx": dx, "dy": dy}))
            elif (row, col) == (1, 1):
                if cols[col].button("Klik", key="hid-click", use_container_width=True):
                    hid_result(control({"cmd": "hid", "action": "click", "button": "left"}))
    c = st.columns(4)
    if c[0].button("Klik kanan", use_container_width=True):
        hid_result(control({"cmd": "hid", "action": "click", "button": "right"}))
    if c[1].button("Klik ganda", use_container_width=True):
        hid_result(control({"cmd": "hid", "action": "click", "button": "left", "double": True}))
    if c[2].button("Scroll ↑", use_container_width=True):
        hid_result(control({"cmd": "hid", "action": "mouse", "wheel": 3}))
    if c[3].button("Scroll ↓", use_container_width=True):
        hid_result(control({"cmd": "hid", "action": "mouse", "wheel": -3}))
    st.divider()
    if st.button("Matikan keyboard & mouse USB", disabled=busy):
        action({"cmd": "hid_toggle", "enable": False}, "Keyboard & mouse USB dimatikan.")


def render_log_tab():
    log = control({"cmd": "log", "lines": 300})
    if not log.get("ok"):
        st.warning(log.get("error", "Gagal membaca log"))
        return
    lines = log["lines"]
    keyword = st.text_input("Saring log", placeholder="mis. ERR, hotspot, upstream")
    if keyword:
        lines = [line for line in lines if keyword.lower() in line.lower()]
    st.code("\n".join(reversed(lines)) or "(kosong)", language=None)
    st.caption("Terbaru di atas · %d baris" % len(lines))



SESSION_SECONDS = 30 * 24 * 3600
# `or`: nilai kosong di .env (DASHBOARD_SESSION_FILE=) juga berarti pakai default.
SESSION_FILE = os.environ.get("DASHBOARD_SESSION_FILE") or os.path.join(
    os.path.expanduser("~"), ".pocotui_dashboard_sessions.json")


@st.cache_resource
def _memory_sessions():
    # Cadangan di memori, hanya dipakai bila file sesi tidak bisa ditulis. Bila file bisa
    # ditulis, file adalah satu-satunya sumber: sesi yang dicabut di file (dihapus manual,
    # "keluar dari semua perangkat" di proses lain) tidak dihidupkan lagi dari memori.
    return {"sessions": {}, "file_failed": False}


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _load_sessions():
    memory = _memory_sessions()
    if memory["file_failed"]:
        data = dict(memory["sessions"])
    else:
        try:
            with open(SESSION_FILE) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
    now = time.time()
    return {k: v for k, v in data.items() if isinstance(v, (int, float)) and v > now}


def _save_sessions(sessions):
    memory = _memory_sessions()
    memory["sessions"] = dict(sessions)
    tmp = "%s.%d.tmp" % (SESSION_FILE, os.getpid())
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(sessions, f)
        os.replace(tmp, SESSION_FILE)
        memory["file_failed"] = False
    except OSError:
        memory["file_failed"] = True


class _SessionLock:
    """Lock antar proses (kiosk.py juga menulis file sesi)."""

    def __enter__(self):
        try:
            self.f = open(SESSION_FILE + ".lock", "a")
            fcntl.flock(self.f, fcntl.LOCK_EX)
        except OSError:
            self.f = None
        return self

    def __exit__(self, *exc):
        if self.f:
            self.f.close()


def _new_session():
    token = secrets.token_urlsafe(32)
    with _SessionLock():
        sessions = _load_sessions()
        sessions[_hash(token)] = time.time() + SESSION_SECONDS
        _save_sessions(sessions)
    return token


def _valid_session(token):
    return bool(token) and _hash(token) in _load_sessions()


def _end_session(token):
    with _SessionLock():
        sessions = _load_sessions()
        if sessions.pop(_hash(token), None) is not None:
            _save_sessions(sessions)


LOGIN_MAX_FAILS = 5
LOGIN_WINDOW = 300
LOGIN_LOCK_SECONDS = 300


@st.cache_resource
def _login_guard():
    # Dibagi semua sesi browser dalam satu proses Streamlit.
    return {"fails": [], "locked_until": 0.0, "lock": threading.Lock()}


def _login_locked():
    guard = _login_guard()
    with guard["lock"]:
        return time.time() < guard["locked_until"]


def _login_failed():
    guard = _login_guard()
    now = time.time()
    with guard["lock"]:
        guard["fails"] = [t for t in guard["fails"] if now - t < LOGIN_WINDOW] + [now]
        if len(guard["fails"]) >= LOGIN_MAX_FAILS:
            guard["locked_until"] = now + LOGIN_LOCK_SECONDS
            guard["fails"] = []


def authenticated():
    password = os.environ.get("DASHBOARD_PASSWORD", "")
    if not password:
        return True
    # Cookie tidak tersedia di Streamlit, jadi token sesi dibawa di URL (?auth=).
    # Token acak, kedaluwarsa 30 hari, disimpan di server sebagai hash dan dicabut saat keluar.
    token = st.query_params.get("auth", "")
    if _valid_session(token):
        st.session_state["dashboard_authenticated"] = True
        return True
    if token:
        del st.query_params["auth"]
        st.session_state.pop("dashboard_authenticated", None)
    if st.session_state.get("dashboard_authenticated"):
        return True

    st.title("🔐 POCO-TUI Gateway")
    st.caption("Masukkan password dashboard untuk melanjutkan.")
    with st.form("dashboard-login"):
        supplied = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Masuk")
    if submitted and _login_locked():
        st.error("Terlalu banyak percobaan gagal. Coba lagi dalam beberapa menit.")
        return False
    if submitted:
        if hmac.compare_digest(supplied.encode(), password.encode()):
            st.session_state["dashboard_authenticated"] = True
            st.query_params["auth"] = _new_session()
            st.rerun()
        _login_failed()
        time.sleep(1)
        st.error("Password salah.")
    return False


def logout_button():
    if not os.environ.get("DASHBOARD_PASSWORD"):
        return
    cols = st.columns([1, 2, 6])
    logout = cols[0].button("Keluar")
    logout_all = cols[1].button("Keluar dari semua perangkat")
    if logout or logout_all:
        if logout_all:
            with _SessionLock():
                _save_sessions({})
        else:
            _end_session(st.query_params.get("auth", ""))
        st.query_params.clear()
        st.session_state.pop("dashboard_authenticated", None)
        st.rerun()


# ---------------------------------------------------------------------------- kiosk
# Tampilan untuk layar HP (mode kiosk): satu kolom, kartu & tombol besar untuk jari, QR gabung WiFi.
KIOSK_CSS = """
<style>
  .block-container { max-width: 720px; padding: 0.8rem 0.9rem 2rem; }
  header[data-testid="stHeader"], [data-testid="stToolbar"] { display: none; }
  .k-hero { border-radius: 18px; padding: 18px 20px; margin-bottom: 12px;
            background: linear-gradient(140deg, #0f2a3d, #0a1723); border: 1px solid #1d3448; }
  .k-hero.on { background: linear-gradient(140deg, #0f3d34, #0a231d); border-color: #1f6b56; }
  .k-hero .k-state { font-size: 2.1rem; font-weight: 800; letter-spacing: -.02em; color: #e6f0f7; }
  .k-hero .k-sub { color: #91a8ba; font-size: 1.05rem; margin-top: 2px; }
  .k-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 12px; }
  .k-card { border-radius: 14px; padding: 14px 16px; background: #0c1926; border: 1px solid #1d3448; }
  .k-card .k-label { color: #91a8ba; font-size: .85rem; text-transform: uppercase; letter-spacing: .06em; }
  .k-card .k-value { color: #e6f0f7; font-size: 1.6rem; font-weight: 700; margin-top: 4px;
                     white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .k-section { color: #91a8ba; font-size: .85rem; text-transform: uppercase; letter-spacing: .08em;
               margin: 18px 2px 8px; }
  .k-client { display: flex; justify-content: space-between; padding: 10px 14px; border-radius: 12px;
              background: #0c1926; border: 1px solid #1d3448; margin-bottom: 6px; color: #e6f0f7; }
  .k-client span { color: #91a8ba; }
  .k-qr { background: #ffffff; border-radius: 14px; padding: 12px; display: inline-block; }
  .k-qr svg { width: 220px; height: 220px; display: block; }
  [data-testid="stButton"] button, [data-testid="stFormSubmitButton"] button {
      min-height: 3.6rem; border-radius: 14px; }
  [data-testid="stButton"] button p, [data-testid="stFormSubmitButton"] button p {
      font-size: 1.2rem; font-weight: 600; }
  /* Navigasi kiosk: tombol tab besar untuk jari */
  div[data-testid="stRadio"] > div[role="radiogroup"] { gap: 6px; flex-wrap: wrap; }
  label[data-testid="stRadioOption"] { background: #0c1926; border: 1px solid #1d3448; border-radius: 12px;
      padding: 10px 14px; min-height: 3rem; margin: 0; align-items: center; }
  label[data-testid="stRadioOption"][data-selected="true"] { background: #12324a; border-color: #3b82c4; }
  label[data-testid="stRadioOption"] p { font-size: 1.05rem; font-weight: 600; color: #e6f0f7; }
  label[data-testid="stRadioOption"] > div > div:first-child { display: none; }   /* sembunyikan bulatan radio */
  [data-testid="stWidgetLabel"] p, [data-testid="stCheckbox"] label p { color: #c9d8e4; font-size: 1.05rem; }
  input, textarea { font-size: 1.15rem !important; }
  /* Kiosk: kolom tetap sejajar di layar HP (Streamlit menumpuk kolom di bawah 640px) */
  div[data-testid="stHorizontalBlock"] { flex-wrap: nowrap !important; gap: 8px !important; }
  div[data-testid="stHorizontalBlock"] > div[data-testid="stColumn"] { min-width: 0 !important; }
  .k-links { display:grid; grid-template-columns: repeat(4, 1fr); gap:10px; }
  .k-link { display:flex; flex-direction:column; align-items:center; gap:6px; padding:14px 4px;
            border-radius:14px; background:#0c1926; border:1px solid #1d3448; color:#e6f0f7 !important;
            text-decoration:none !important; font-size:.95rem; font-weight:600; text-align:center; }
  .k-link span { font-size:1.9rem; }
  .k-link:active { background:#12324a; }
  .k-chips { display:flex; flex-wrap:wrap; gap:10px; justify-content:center; margin-top:8px; }
  .k-chips span { background:#0c1926; border:1px solid #1d3448; border-radius:999px; padding:10px 18px;
                  font-size:1.35rem; color:#e6f0f7; }
</style>
"""


def kiosk_qr_svg(payload):
    """SVG QR via qrencode (sudah dipakai TUI). None bila tidak tersedia."""
    import shutil
    import subprocess
    if not shutil.which("qrencode"):
        return None
    try:
        out = subprocess.run(["qrencode", "-t", "SVG", "-m", "1", "-o", "-", payload],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    svg = out.stdout
    start = svg.find("<svg")
    return svg[start:] if out.returncode == 0 and start >= 0 else None


def kiosk_card(label, value):
    import html
    return ('<div class="k-card"><div class="k-label">%s</div><div class="k-value">%s</div></div>'
            % (html.escape(label), html.escape(str(value))))


@st.fragment(run_every="5s")
def render_kiosk_live():
    import html
    status = control({"cmd": "status"})
    try:
        data = collect_status(os.environ.get("POCOTUI_CONFIG", "/etc/pocotui/config.json"))
    except Exception:
        data = {}
    if not status.get("ok"):
        st.error(status.get("error", "POCO-TUI tidak berjalan"))
        return
    hs, cfg = status["hotspot"], status["config"]
    on = hs["state"] == "on"
    label = {"on": "Hotspot AKTIF", "off": "Hotspot MATI", "starting": "Menyalakan…",
             "stopping": "Mematikan…", "error": "Hotspot ERROR"}.get(hs["state"], hs["state"])
    sub = cfg["ssid"] + (" · lewat %s" % hs["upstream"] if on and hs.get("upstream") else "")
    if hs.get("error"):
        sub = hs["error"]
    st.markdown('<div class="k-hero %s"><div class="k-state">%s</div><div class="k-sub">%s</div></div>'
                % ("on" if on else "", html.escape(label), html.escape(sub)), unsafe_allow_html=True)

    busy = bool(status.get("busy")) or hs["state"] in ("starting", "stopping")
    can_act = bool(os.environ.get("DASHBOARD_PASSWORD"))
    if can_act:
        if on:
            if st.button("⏻  Matikan hotspot", disabled=busy, key="k-stop", use_container_width=True):
                control({"cmd": "hotspot", "action": "stop"})
                st.rerun()
        elif st.button("⏻  Nyalakan hotspot", type="primary", disabled=busy, key="k-start", use_container_width=True):
            control({"cmd": "hotspot", "action": "start"})
            st.rerun()
    if status.get("busy"):
        st.caption("Sedang: %s" % status["busy"])

    device = status.get("device") or {}
    lte = data.get("lte") or {}
    clients = status.get("clients") or []
    cards = [
        kiosk_card("Klien", len(clients) if on else "—"),
        kiosk_card("Baterai", "%s%%%s" % (device["battery"], " ⚡" if device.get("charging") else "")
                   if device.get("battery") is not None else "—"),
        kiosk_card("Upstream", device.get("upstream") or "—"),
        kiosk_card("Sinyal LTE", lte.get("signal", "—").split(" ")[0] if isinstance(lte, dict) else "—"),
    ]
    st.markdown('<div class="k-grid">%s</div>' % "".join(cards), unsafe_allow_html=True)

    if on and clients:
        st.markdown('<div class="k-section">Perangkat terhubung</div>', unsafe_allow_html=True)
        st.markdown("".join(
            '<div class="k-client">%s<span>%s</span></div>'
            % (html.escape(c.get("name") or "(tanpa nama)"), html.escape(c.get("ip") or ""))
            for c in clients[:8]), unsafe_allow_html=True)


KIOSK_PAGES = ["🏠 Beranda", "🕒 Jam", "✉️ SMS", "🎬 Media", "📷 Kamera", "🗺️ Peta", "📶 WiFi", "👥 Klien", "🔆 Layar & daya", "🔌 USB", "📦 Paket",
               "💻 Terminal"]


class CameraFeed:
    """Satu pembaca MJPEG di proses dashboard: kiosk (dan dashboard dari perangkat lain) melihat kamera
    tanpa login kamera terpisah. Berhenti sendiri bila tidak dilihat selama 15 detik (ffmpeg ikut berhenti).
    Setiap pembaca punya nomor generasi: pembaca lama (sandi/port berubah) berhenti dan tidak menimpa hasil."""

    def __init__(self):
        import threading
        self.lock = threading.Lock()
        self.frame = None
        self.error = None
        self.seen = 0.0
        self.thread = None
        self.frames = 0
        self.retry_at = 0.0
        self.key = None
        self.gen = 0

    def latest(self, info):
        self.seen = time.monotonic()
        key = (info.get("port"), info.get("tls"), info.get("user"), info.get("password"))
        with self.lock:
            alive = self.thread and self.thread.is_alive()
            if key != self.key:                    # kredensial/port berubah: sambung ulang segera
                self.key, self.retry_at = key, 0.0
                alive = False
            if not alive and time.monotonic() >= self.retry_at:
                import threading
                self.gen += 1                      # pembaca lama berhenti di putaran berikutnya
                self.error = None
                self.frame = None
                self.thread = threading.Thread(target=self.run, args=(dict(info), self.gen), daemon=True)
                self.thread.start()
        return self.frame, self.error

    def retry(self):
        self.retry_at = 0.0

    def run(self, info, gen):
        import base64
        import ssl as _ssl
        import urllib.request
        scheme = "https" if info.get("tls") else "http"
        request = urllib.request.Request("%s://127.0.0.1:%d/stream.mjpg" % (scheme, info["port"]))
        if info.get("password"):
            token = base64.b64encode(("%s:%s" % (info["user"], info["password"])).encode()).decode()
            request.add_header("Authorization", "Basic " + token)
        context = None
        if scheme == "https":                       # sertifikat self-signed, hanya loopback
            context = _ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = _ssl.CERT_NONE
        error_text = None
        try:
            # libcamera bisa butuh >10 dtk sampai frame pertama.
            with urllib.request.urlopen(request, timeout=35, context=context) as response:
                buffer = b""
                while time.monotonic() - self.seen < 15 and self.gen == gen:
                    chunk = response.read(16384)
                    if not chunk:
                        break
                    buffer += chunk
                    end = buffer.rfind(b"\xff\xd9")
                    start = buffer.rfind(b"\xff\xd8", 0, end) if end > 0 else -1
                    if start >= 0:
                        if self.gen == gen:
                            self.frame = buffer[start:end + 2]
                            self.frames += 1
                        buffer = buffer[end + 2:]
                    elif len(buffer) > 4 * 1024 * 1024:
                        buffer = b""
        except urllib.error.HTTPError as error:
            detail = error.read(400).decode("utf-8", "replace")
            import re as _re
            detail = " ".join(_re.sub(r"<[^>]+>", " ", detail).split())
            if error.code == 401:
                error_text = "login kamera ditolak (server kamera memakai sandi lama? matikan lalu nyalakan kamera)"
            else:
                m = _re.search(r"(Kamera gagal:.*?)(?:Error code explanation|$)", detail)
                error_text = (m.group(1) if m else "HTTP %s %s" % (error.code, detail[:200])).strip()
        except Exception as error:  # noqa
            error_text = "server kamera tidak menjawab: %s" % error
        if error_text and self.gen == gen:
            self.error = error_text
            self.frame = None
            self.retry_at = time.monotonic() + 15      # jangan hujani server dengan percobaan


@st.cache_resource
def camera_feed():
    return CameraFeed()


@st.fragment(run_every=0.4)
def render_camera_live(info):
    frame, error = camera_feed().latest(info)
    if error:
        st.error("Kamera: %s" % error)
        if st.button("↻ Coba lagi", key="cam-retry"):
            camera_feed().retry()
            st.rerun()
        if "libcamera" in error or "Broken pipe" in error:
            st.caption("Kamera HP (Poco F1) butuh libcamera: apk add libcamera-gstreamer gstreamer-tools "
                       "gst-plugins-good (dipasang otomatis saat update).")
        log = control({"cmd": "camera", "action": "log"})
        if log.get("lines"):
            with st.expander("Log kamera"):
                st.code("\n".join(log["lines"]), language=None)
    elif frame:
        st.image(frame, use_container_width=True)
        st.download_button("📸  Simpan foto", frame, file_name=time.strftime("kamera-%Y%m%d-%H%M%S.jpg"),
                           mime="image/jpeg", use_container_width=True, key="k-cam-save")
    else:
        st.info("⏳ Menyambungkan kamera…")


WEATHER_CODES = {0: ("☀️", "Cerah"), 1: ("🌤️", "Cerah berawan"), 2: ("⛅", "Berawan"), 3: ("☁️", "Mendung"),
                 45: ("🌫️", "Kabut"), 48: ("🌫️", "Kabut"), 51: ("🌦️", "Gerimis"), 53: ("🌦️", "Gerimis"),
                 55: ("🌦️", "Gerimis"), 61: ("🌧️", "Hujan ringan"), 63: ("🌧️", "Hujan"), 65: ("🌧️", "Hujan lebat"),
                 80: ("🌦️", "Hujan lokal"), 81: ("🌧️", "Hujan lokal"), 82: ("⛈️", "Hujan deras"),
                 95: ("⛈️", "Badai petir"), 96: ("⛈️", "Badai petir"), 99: ("⛈️", "Badai petir")}


@st.cache_data(ttl=900, show_spinner=False)
def weather(lat, lon):
    """Cuaca saat ini dari Open-Meteo (tanpa API key); cache 15 menit."""
    url = ("https://api.open-meteo.com/v1/forecast?latitude=%.3f&longitude=%.3f"
           "&current=temperature_2m,relative_humidity_2m,weather_code&timezone=auto" % (lat, lon))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "POCO-TUI/1.0"}),
                                    timeout=8) as response:
            current = json.load(response).get("current") or {}
        return {"temp": current.get("temperature_2m"), "hum": current.get("relative_humidity_2m"),
                "code": current.get("weather_code")}
    except Exception:  # noqa
        return None


def clock_location():
    """Lokasi cuaca: WEATHER_LAT/WEATHER_LON di .env, atau posisi GPS terakhir."""
    try:
        return float(os.environ["WEATHER_LAT"]), float(os.environ["WEATHER_LON"])
    except (KeyError, ValueError):
        pass
    try:
        gps = collect_status(os.environ.get("POCOTUI_CONFIG", "/etc/pocotui/config.json")).get("gps") or {}
        points = maptiles.valid_points(gps_points(gps))
        return points[-1] if points else None
    except Exception:  # noqa
        return None


@st.fragment(run_every="30s")
def render_clock_info():
    import html
    status = control({"cmd": "status"})
    device = status.get("device") or {}
    hs = (status.get("hotspot") or {}).get("state", "off")
    chips = []
    if device.get("battery") is not None:
        chips.append("🔋 %s%%%s" % (device["battery"], " ⚡" if device.get("charging") else ""))
    chips.append("📶 %s" % ("%d klien" % len(status.get("clients") or []) if hs == "on" else "hotspot mati"))
    location = clock_location()
    w = weather(round(location[0], 2), round(location[1], 2)) if location else None
    if w and w.get("temp") is not None:
        icon, label = WEATHER_CODES.get(w.get("code"), ("🌡️", ""))
        chips.insert(0, "%s %.0f°C %s" % (icon, w["temp"], label))
    st.markdown('<div class="k-chips">%s</div>' % "".join(
        '<span>%s</span>' % html.escape(c) for c in chips), unsafe_allow_html=True)


def render_kiosk_clock():
    """Jam meja: waktu besar (detik dari JavaScript, tanpa rerun), tanggal, cuaca, baterai, klien."""
    import streamlit.components.v1 as components
    components.html("""
<div style="text-align:center;font-family:system-ui,sans-serif;color:#e6f0f7;padding-top:6vh">
  <div id="h" style="font-size:min(30vw,190px);font-weight:800;letter-spacing:-.04em;line-height:1"></div>
  <div id="s" style="font-size:min(7vw,40px);color:#91a8ba;margin-top:4px"></div>
  <div id="d" style="font-size:min(6vw,30px);color:#c9d8e4;margin-top:18px"></div>
</div>
<script>
const days=['Minggu','Senin','Selasa','Rabu','Kamis','Jumat','Sabtu'];
const months=['Januari','Februari','Maret','April','Mei','Juni','Juli','Agustus','September','Oktober','November','Desember'];
function pad(n){return String(n).padStart(2,'0')}
function tick(){const t=new Date();
  document.getElementById('h').textContent=pad(t.getHours())+':'+pad(t.getMinutes());
  document.getElementById('s').textContent=pad(t.getSeconds());
  document.getElementById('d').textContent=days[t.getDay()]+', '+t.getDate()+' '+months[t.getMonth()]+' '+t.getFullYear();}
tick(); setInterval(tick,1000);
</script>""", height=420)
    render_clock_info()


@st.cache_resource
def media_server():
    return mediaplayer.MediaServer()


@st.cache_data(ttl=30, show_spinner=False)
def media_library():
    return mediaplayer.scan()


def script_json(value):
    """JSON aman di dalam <script>: nama file seperti 'a</script><img onerror=...>' tidak bisa keluar."""
    import json as _json
    return _json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def media_player_html(kind, urls, titles, autoplay=True):
    """Pemutar HTML5; musik: playlist berurutan (lanjut otomatis, tombol sebelumnya/berikutnya)."""
    import html as _html
    import json as _json
    if kind == "video":
        return ('<video src="%s" controls %s playsinline style="width:100%%;max-height:62vh;background:#000;'
                'border-radius:12px"></video>' % (_html.escape(urls[0]), "autoplay" if autoplay else ""))
    return """
<div style="font-family:sans-serif;color:#e6f0f7">
  <div id="t" style="font-size:1.15rem;font-weight:700;margin:4px 0 8px;white-space:nowrap;overflow:hidden;
       text-overflow:ellipsis"></div>
  <audio id="a" controls %s style="width:100%%"></audio>
  <div style="display:flex;gap:8px;margin-top:8px">
    <button id="p" style="flex:1;padding:14px;font-size:1.3rem;border-radius:12px;border:1px solid #1d3448;
      background:#0c1926;color:#e6f0f7">⏮</button>
    <button id="n" style="flex:1;padding:14px;font-size:1.3rem;border-radius:12px;border:1px solid #1d3448;
      background:#0c1926;color:#e6f0f7">⏭</button>
  </div>
  <div id="c" style="color:#91a8ba;margin-top:6px;font-size:.9rem"></div>
</div>
<script>
const U=%s, T=%s; let i=0; const a=document.getElementById('a');
function play(k){ i=(k+U.length)%%U.length; a.src=U[i]; document.getElementById('t').textContent=T[i];
  document.getElementById('c').textContent=(i+1)+' / '+U.length; a.play().catch(()=>{}); }
a.addEventListener('ended',()=>play(i+1));
document.getElementById('p').onclick=()=>play(i-1); document.getElementById('n').onclick=()=>play(i+1);
play(0);
</script>""" % ("autoplay" if autoplay else "", script_json(urls), script_json(titles))


def render_kiosk_media():
    import streamlit.components.v1 as components
    host = (st.context.headers.get("Host") or "").split(":")[0]
    local = host in ("127.0.0.1", "localhost")
    mode = st.radio("Jenis", ["🎬 Video", "🎵 Musik", "🖼️ Foto", "📻 Radio"], horizontal=True, key="k-media",
                    label_visibility="collapsed")
    render_volume("k-media")
    if mode == "📻 Radio":
        names = [n for n, _ in mediaplayer.RADIO_PRESETS] + ["URL lain…"]
        pick = st.radio("Stasiun", names, key="k-radio")
        url = dict(mediaplayer.RADIO_PRESETS).get(pick)
        if pick == "URL lain…":
            url = st.text_input("URL stream (http/https, mp3/aac/ogg)", key="k-radio-url").strip()
            if url and not re.match(r"^https?://[^\s\"'<>]+$", url):
                st.error("URL tidak valid")
                url = None
        if url:
            components.html(media_player_html("audio", [url], [pick if pick != "URL lain…" else url]), height=170)
        st.caption("Radio internet memakai kuota data.")
        return

    library = media_library()
    if not mediaplayer.media_dirs():
        st.info("Folder media belum ada. Salin file ke /var/lib/pocotui/share (lewat File share, Samba, "
                "Syncthing, atau scp), atau atur MEDIA_DIRS di .env.")
        return
    kind = {"🎬 Video": "video", "🎵 Musik": "audio", "🖼️ Foto": "image"}[mode]
    items = [i for i in library if i["kind"] == kind]
    query = st.text_input("Cari", key="k-media-q", placeholder="Cari judul atau folder…",
                          label_visibility="collapsed").strip().lower()
    if query:
        items = [i for i in items if query in i["rel"].lower()]
    if not items:
        st.info("Belum ada file %s di %s." % (mode.split(" ", 1)[1].lower(), ", ".join(mediaplayer.media_dirs())))
        return
    if kind == "image":
        index = st.session_state.get("k-photo", 0) % len(items)
        st.image(items[index]["path"], use_container_width=True, caption="%s (%d/%d)" % (
            items[index]["rel"], index + 1, len(items)))
        c1, c2 = st.columns(2)
        if c1.button("⬅️  Sebelumnya", key="k-photo-prev", use_container_width=True):
            st.session_state["k-photo"] = index - 1
            st.rerun()
        if c2.button("Berikutnya  ➡️", key="k-photo-next", use_container_width=True):
            st.session_state["k-photo"] = index + 1
            st.rerun()
        return
    if not local:
        st.info("Pemutaran langsung hanya di layar HP (kiosk). Dari perangkat lain buka Jellyfin atau File share "
                "(Multi-guna).")
        return
    server = media_server()
    if kind == "audio":
        shuffle = st.toggle("Acak", key="k-shuffle")
        playlist = list(items[:300])
        if shuffle:
            import random
            random.Random(st.session_state.setdefault("k-seed", secrets.randbits(32))).shuffle(playlist)
        start = st.selectbox("Mulai dari", range(len(playlist)), format_func=lambda i: playlist[i]["rel"],
                             key="k-song")
        ordered = playlist[start:] + playlist[:start]
        components.html(media_player_html("audio", [server.url(i["path"]) for i in ordered],
                                          [os.path.splitext(i["name"])[0] for i in ordered]), height=190)
        st.caption("%d lagu · lanjut otomatis ke lagu berikutnya" % len(playlist))
        return
    pick = st.selectbox("Video", range(len(items)), key="k-video", format_func=lambda i: "%s (%s)" % (
        items[i]["rel"], mediaplayer.human_size(items[i]["size"])))
    components.html(media_player_html("video", [server.url(items[pick]["path"])], [items[pick]["name"]]),
                    height=430)
    st.caption("Layar penuh: ketuk ⛶ di pemutar. Format terbaik: MP4 (H.264/AAC) atau WebM.")


@st.cache_resource
def map_prefetch_state():
    return {"running": False, "done": 0, "total": 0, "result": None}


def start_map_prefetch(lat, lon, radius):
    state = map_prefetch_state()
    if state["running"]:
        return

    def progress(done, total):
        state["done"], state["total"] = done, total

    def run():
        try:
            state["result"] = maptiles.prefetch(lat, lon, radius_km=radius, progress=progress)
        except Exception as error:  # noqa
            state["result"] = {"error": str(error)}
        finally:
            state["running"] = False
    state.update(running=True, done=0, total=0, result=None)
    threading.Thread(target=run, daemon=True).start()


@st.fragment(run_every="10s")
def render_kiosk_map_live(zoom):
    try:
        gps = collect_status(os.environ.get("POCOTUI_CONFIG", "/etc/pocotui/config.json")).get("gps") or {}
    except Exception:
        gps = {}
    points = gps_points(gps)
    if not points:
        st.info("Belum ada posisi GPS. Pastikan GPS aktif (TUI > Monitoring & layanan > GPS) dan HP melihat langit.")
        return None
    valid = maptiles.valid_points(points)
    if not valid:
        st.info("Data GPS belum valid (menunggu fix).")
        return None
    render_gps_map(points, height=520, zoom=zoom)
    last = valid[-1]
    st.caption("Posisi: %.6f, %.6f · %d titik lintasan" % (last[0], last[1], len(points)))
    return last


def render_kiosk_map():
    zoom = st.select_slider("Zoom", options=list(range(10, 19)), value=st.session_state.get("k-zoom", 16),
                            key="k-zoom")
    last = render_kiosk_map_live(zoom)
    st.markdown('<div class="k-section">Peta offline</div>', unsafe_allow_html=True)
    stats = maptiles.cache_stats()
    st.caption("%d tile tersimpan (%.1f MB) di %s" % (stats["tiles"], stats["bytes"] / 1048576, stats["dir"]))
    state = map_prefetch_state()
    if state["running"]:
        st.progress(state["done"] / max(1, state["total"]), text="Menyimpan peta %d/%d" % (state["done"], state["total"]))
        time.sleep(1.5)
        st.rerun()
    elif state["result"]:
        result = state["result"]
        if result.get("error"):
            st.error(result["error"])
        else:
            st.success("Peta tersimpan: %d tile%s" % (result["ok"], ", %d gagal (offline?)" % result["failed"]
                                                       if result["failed"] else ""))
    radius = st.radio("Radius", maptiles.RADIUS_CHOICES, index=1, horizontal=True, format_func=lambda r: "%d km" % r)
    zooms = maptiles.prefetch_zooms(radius)
    if last:
        st.caption("Zoom %d–%d, ±%d tile (perkiraan)%s" % (
            zooms.start, zooms.stop - 1, maptiles.estimate_tiles(last[0], radius),
            " — radius besar: detail sampai jalan utama" if radius > 10 else ""))
    c1, c2 = st.columns(2)
    if c1.button("⬇️  Simpan peta sekitar", disabled=state["running"] or not last, use_container_width=True,
                 type="primary"):
        start_map_prefetch(last[0], last[1], radius)
        st.rerun()
    if c2.button("🗑  Hapus cache peta", disabled=state["running"], use_container_width=True):
        maptiles.clear()
        state["result"] = None
        st.rerun()
    st.caption("Peta dari OpenStreetMap; tile yang pernah dilihat otomatis tersimpan untuk dipakai offline.")


def render_camera_adjust(prefix):
    """Rotasi, cermin, resolusi, backend, kecerahan/kontras/saturasi (kamera dimulai ulang otomatis)."""
    info = control({"cmd": "camera", "action": "settings"})
    if not info.get("ok"):
        return
    cur = info["settings"]
    if not info.get("libcamera") and cur["camera_backend"] != "v4l2":
        st.warning("Plugin libcamera belum terpasang: kamera HP memakai V4L2 mentah sehingga gambar magenta "
                   "bergaris. Pasang libcamera agar warna diproses (Soft ISP).")
        if st.button("Pasang libcamera sekarang", key=prefix + "-libcam", type="primary"):
            action({"cmd": "camera", "action": "install_libcamera"}, "Memasang libcamera (butuh internet)…")
    c1, c2 = st.columns(2)
    if c1.button("⟳  Putar 90°", key=prefix + "-rot", use_container_width=True):
        action({"cmd": "set", "values": {"camera_rotate": (cur["camera_rotate"] + 90) % 360}},
               "Rotasi %d°." % ((cur["camera_rotate"] + 90) % 360))
    if c2.button("⇋  Cermin", key=prefix + "-flip", use_container_width=True):
        action({"cmd": "set", "values": {"camera_hflip": not cur["camera_hflip"]}}, "Cermin diubah.")
    with st.expander("🎛️ Atur gambar (warna, resolusi, backend)"):
        with st.form(prefix + "-adjust"):
            rotate = st.radio("Rotasi", [0, 90, 180, 270], horizontal=True, index=[0, 90, 180, 270].index(cur["camera_rotate"]),
                              format_func=lambda r: "%d°%s" % (r, " portrait" if r in (90, 270) else ""))
            resolution = st.selectbox("Resolusi", info["resolutions"], index=info["resolutions"].index(cur["camera_resolution"])
                                      if cur["camera_resolution"] in info["resolutions"] else 1)
            backend = st.radio("Backend", ["auto", "libcamera", "v4l2"], horizontal=True,
                               index=["auto", "libcamera", "v4l2"].index(cur["camera_backend"]),
                               format_func={"auto": "Otomatis", "libcamera": "libcamera (kamera HP)",
                                            "v4l2": "V4L2 (webcam USB)"}.get,
                               help="Gambar magenta bergaris = data RAW sensor tanpa ISP: pilih libcamera.")
            cams = info.get("cameras") or []
            names = [""] + [c[0] for c in cams]
            labels = dict(cams)
            camera_name = st.selectbox("Kamera", names, index=names.index(cur["camera_name"]) if cur["camera_name"] in names else 0,
                                       format_func=lambda n: labels.get(n, n) if n else "Bawaan (kamera pertama)",
                                       help="Daftar dari `cam -l` (libcamera-tools); depan/belakang.")
            c3, c4 = st.columns(2)
            fps = c3.select_slider("FPS", [3, 5, 8, 10, 15], value=cur["camera_fps"])
            quality = c4.radio("Kualitas", ["tinggi", "sedang", "hemat"], horizontal=True,
                               index=["tinggi", "sedang", "hemat"].index(cur["camera_quality"]))
            brightness = st.slider("Kecerahan", -100, 100, cur["camera_brightness"], step=10)
            contrast = st.slider("Kontras (%)", 0, 200, cur["camera_contrast"], step=10)
            saturation = st.slider("Saturasi (%)", 0, 200, cur["camera_saturation"], step=10,
                                   help="Warna terlalu ungu/merah muda: turunkan saturasi")
            c1, c2 = st.columns(2)
            save = c1.form_submit_button("Terapkan", type="primary", use_container_width=True)
            reset = c2.form_submit_button("Reset warna", use_container_width=True)
            if save or reset:
                values = {"camera_rotate": rotate, "camera_resolution": resolution, "camera_backend": backend,
                          "camera_name": camera_name, "camera_fps": fps, "camera_quality": quality,
                          "camera_brightness": 0 if reset else brightness,
                          "camera_contrast": 100 if reset else contrast,
                          "camera_saturation": 100 if reset else saturation}
                submit(cur, values, "Pengaturan kamera diterapkan; kamera dimulai ulang.")


def render_cctv(prefix):
    """Mode CCTV (deteksi gerakan) + galeri foto kejadian."""
    import html
    info = control({"cmd": "camera", "action": "settings"})
    if not info.get("ok"):
        return
    cur = info["settings"]
    st.markdown("**🚨 Mode CCTV** — kamera tetap menyala; setiap gerakan difoto & disimpan")
    if not info.get("pillow"):
        st.caption("Butuh Pillow untuk deteksi gerakan (py3-pillow; ikut dipasang bersama libcamera).")
    c1, c2, c3 = st.columns(3)
    motion = c1.toggle("Deteksi gerakan", cur["cctv_motion"], key=prefix + "-motion")
    notify = c2.toggle("Kirim ke Telegram", cur["cctv_notify"], key=prefix + "-notify")
    sens = c3.select_slider("Sensitivitas", ["rendah", "sedang", "tinggi"], value=cur["cctv_sensitivity"],
                            key=prefix + "-sens")
    changed = {k: v for k, v in (("cctv_motion", motion), ("cctv_notify", notify), ("cctv_sensitivity", sens))
               if cur[k] != v}
    if changed:
        action({"cmd": "set", "values": changed}, "Pengaturan CCTV disimpan.")
    if motion:
        st.caption("Kamera menyala terus (lebih boros baterai, HP bisa hangat). Jeda antar foto 60 detik.")
    events = control({"cmd": "camera", "action": "events", "limit": 12}).get("events") or []
    with st.expander("🖼️ Rekaman gerakan (%d terbaru)" % len(events), expanded=False):
        if not events:
            st.caption("Belum ada rekaman.")
        cols = st.columns(3)
        for i, event in enumerate(events):
            with cols[i % 3]:
                try:
                    with open(event["path"], "rb") as f:
                        st.image(f.read(), caption=html.escape(event["time"]), use_container_width=True)
                except OSError:
                    pass
        if events and st.button("🗑 Hapus semua rekaman", key=prefix + "-clear"):
            action({"cmd": "camera", "action": "clear_events"}, "Rekaman dihapus.")


def render_kiosk_camera():
    info = control({"cmd": "camera"})
    if not info.get("ok"):
        st.error(info.get("error", "Gagal membaca status kamera"))
        return
    if not info["device_exists"]:
        st.caption("Catatan: %s tidak ada; kamera dicoba lewat libcamera (kamera HP) — atur CAMERA_DEVICE untuk "
                   "webcam V4L2." % info["device"])
    if not info["running"] and "camera" in str(info.get("busy") or "").lower():
        st.info("⏳ %s…" % info["busy"])
        time.sleep(2)
        st.rerun()
    if not info["running"]:
        st.info("Server kamera mati.")
        if st.button("📷  Nyalakan kamera", type="primary", key="k-cam-on", use_container_width=True):
            result = control({"cmd": "camera", "action": "start"})
            if not result.get("ok"):
                st.error(result.get("error", "gagal"))
            else:
                time.sleep(1.5)
                st.rerun()
        render_camera_adjust("cam")
        render_cctv("cctv")
        return
    render_camera_live(info)
    render_camera_adjust("cam")
    render_cctv("cctv")
    if st.button("⏹  Matikan kamera", key="k-cam-off", use_container_width=True):
        control({"cmd": "camera", "action": "stop"})
        time.sleep(1)
        st.rerun()
    st.caption("Bisa ditonton bersamaan dari dashboard, browser, dan Telegram. Kamera mati sendiri bila tidak ditonton.")
TERMINAL_PORT = 7681


def render_kiosk_terminal():
    """Terminal web (ttyd) yang dijalankan kiosk.py, hanya di 127.0.0.1 HP ini."""
    import socket as _socket
    host = (st.context.headers.get("Host") or "").split(":")[0]
    if host not in ("127.0.0.1", "localhost"):
        st.info("Terminal hanya tersedia di layar HP (mode kiosk). Dari perangkat lain gunakan SSH.")
        return
    try:
        with _socket.create_connection(("127.0.0.1", TERMINAL_PORT), timeout=1):
            pass
    except OSError:
        st.warning("Terminal belum berjalan. Pasang ttyd (apk add ttyd) lalu masuk ulang ke mode kiosk.")
        return
    st.caption("Login dengan user & sandi HP. Keyboard: VOL+ · root: pakai sudo/doas setelah login.")
    import streamlit.components.v1 as components
    components.iframe("http://127.0.0.1:%d/" % TERMINAL_PORT, height=640)


def kiosk_flash():
    flashed = st.session_state.pop("settings_flash", None)
    if flashed:
        getattr(st, flashed[0])(flashed[1])


def kiosk_set(values, success):
    """Simpan pengaturan lalu render ulang (pesan tampil di halaman yang sama)."""
    show_result(control({"cmd": "set", "values": values}), success)
    st.rerun()


def kiosk_restart_hint(status, busy):
    if st.session_state.get("restart_needed") and status["hotspot"]["state"] == "on":
        st.warning("Perubahan berlaku setelah hotspot dimulai ulang.")
        if st.button("↻  Terapkan sekarang", type="primary", disabled=busy, key="k-apply",
                     use_container_width=True):
            action({"cmd": "hotspot", "action": "restart"}, "Hotspot dimulai ulang dengan pengaturan baru.")


def render_kiosk_wifi(status, busy):
    cfg, opt = status["config"], status["options"]
    st.markdown('<div class="k-section">Jaringan WiFi</div>', unsafe_allow_html=True)
    with st.form("k-wifi"):
        ssid = st.text_input("Nama WiFi (SSID)", cfg["ssid"], max_chars=32)
        # Kiosk: sandi diketik dengan keyboard virtual, jadi ditampilkan agar salah ketik terlihat.
        psk = st.text_input("Kata sandi baru (kosongkan = tidak diubah)", max_chars=63)
        open_wifi = st.toggle("WiFi terbuka (tanpa kata sandi)", value=not cfg["psk_set"])
        band = st.radio("Band", ["2.4", "5"], index=["2.4", "5"].index(cfg["band"]), horizontal=True,
                        format_func=lambda b: "%s GHz" % b)
        max_clients = st.radio("Maks. klien", opt["max_clients"], horizontal=True,
                               index=opt["max_clients"].index(cfg["max_clients"])
                               if cfg["max_clients"] in opt["max_clients"] else 0)
        hidden = st.toggle("Sembunyikan SSID", cfg["hidden"])
        captive = st.toggle("Captive portal (klien login dulu)", cfg["captive_portal"])
        if st.form_submit_button("Simpan WiFi", type="primary", use_container_width=True):
            values = {"ssid": ssid.strip(), "band": band, "max_clients": max_clients,
                      "hidden": hidden, "captive_portal": captive}
            if open_wifi and psk:
                flash("error", "Matikan \"WiFi terbuka\" untuk memakai kata sandi baru.")
                st.rerun()
            if open_wifi and cfg["psk_set"]:
                values["psk"] = ""
            elif psk:
                values["psk"] = psk
            elif not open_wifi and not cfg["psk_set"]:
                flash("error", "Isi kata sandi baru untuk menutup WiFi terbuka.")
                st.rerun()
            changed = {k: v for k, v in values.items() if cfg.get(k) != v}
            if not changed:
                flash("info", "Tidak ada perubahan.")
                st.rerun()
            kiosk_set(changed, "WiFi disimpan.")
    hs = status["hotspot"]["state"]
    c1, c2 = st.columns(2)
    if c1.button("↻  Restart hotspot", disabled=busy or hs != "on", key="k-restart", use_container_width=True):
        action({"cmd": "hotspot", "action": "restart"}, "Hotspot dimulai ulang.")
    if hs == "on":
        if c2.button("⏻  Matikan", disabled=busy, key="k-off2", use_container_width=True):
            action({"cmd": "hotspot", "action": "stop"}, "Hotspot dimatikan.")
    elif c2.button("⏻  Nyalakan", type="primary", disabled=busy, key="k-on2", use_container_width=True):
        action({"cmd": "hotspot", "action": "start"}, "Hotspot dinyalakan.")


def render_kiosk_clients(status, busy):
    import html
    clients = status.get("clients") or []
    st.markdown('<div class="k-section">Perangkat terhubung (%d)</div>' % len(clients), unsafe_allow_html=True)
    if not clients:
        st.caption("Belum ada perangkat.")
    for client in clients:
        mac = client.get("mac") or ""
        st.markdown('<div class="k-client">%s<span>%s%s</span></div>' % (
            html.escape(client.get("name") or "(tanpa nama)"), html.escape(client.get("ip") or mac),
            html.escape(" · %s dBm" % client["sig"]) if client.get("sig") is not None else ""),
            unsafe_allow_html=True)
        c1, c2 = st.columns(2)
        if c1.button("Putuskan", key="k-kick-" + mac, disabled=busy, use_container_width=True):
            action({"cmd": "client", "mac": mac, "action": "kick"}, "Klien diputuskan.")
        if c2.button("Blokir", key="k-block-" + mac, disabled=busy, use_container_width=True):
            action({"cmd": "client", "mac": mac, "action": "block"}, "Klien diblokir.")
    blocked = status.get("blocked") or []
    if blocked:
        st.markdown('<div class="k-section">Diblokir (%d)</div>' % len(blocked), unsafe_allow_html=True)
        for mac in blocked:
            c1, c2 = st.columns([3, 2])
            c1.code(mac, language=None)
            if c2.button("Buka blokir", key="k-unblock-" + mac, use_container_width=True):
                action({"cmd": "client", "mac": mac, "action": "unblock"}, "Blokir dibuka.")


def render_volume(prefix):
    """Slider volume + bisu (PipeWire/PulseAudio/ALSA lewat TUI)."""
    audio = control({"cmd": "audio"})
    if audio.get("ok") and audio.get("volume") is None:
        audio = {"ok": False, "error": "volume tidak terbaca"}     # jangan paksa slider ke 0
    if not audio.get("ok"):
        st.caption("🔇 Volume: %s" % audio.get("error", "tidak tersedia"))
        return
    muted = audio.get("muted")
    volume_now = int(audio.get("volume") or 0)
    c1, c2, c3 = st.columns(3)
    if c1.button("🔉  −10", key=prefix + "-down", use_container_width=True):
        control({"cmd": "audio", "delta": -10})
        st.rerun()
    if c2.button("🔈 Bunyikan" if muted else "🔇 Bisu", key=prefix + "-mute", use_container_width=True,
                 type="primary" if muted else "secondary"):
        control({"cmd": "audio", "mute": not muted})
        st.rerun()
    if c3.button("🔊  +10", key=prefix + "-up", use_container_width=True):
        control({"cmd": "audio", "delta": 10})
        st.rerun()
    volume = st.slider("Volume %d%%%s" % (volume_now, " (bisu)" if muted else ""), 0, 100, volume_now, step=5,
                       key=prefix + "-vol-%s" % volume_now)
    if volume != volume_now:
        control({"cmd": "audio", "volume": volume})
        st.rerun()
    outs = control({"cmd": "audio", "outputs": True}, timeout=20).get("outputs") or []
    if len(outs) > 1:
        ids = [o["id"] for o in outs]
        labels = {o["id"]: o["label"] for o in outs}
        active = next((o["id"] for o in outs if o.get("active")), ids[0])
        pick = st.radio("Output suara", ids, index=ids.index(active), horizontal=True,
                        format_func=lambda i: labels.get(i, i), key=prefix + "-out-%s" % active)
        if pick != active:
            result = control({"cmd": "audio", "output": pick}, timeout=20)
            if not result.get("ok"):
                st.error(result.get("error", "gagal memilih output"))
            else:
                st.rerun()
    elif outs:
        st.caption("Output: %s" % outs[0]["label"])
    st.caption("Audio: %s" % audio.get("backend", "?"))


def render_kiosk_device(status, busy):
    cfg, opt = status["config"], status["options"]
    st.markdown('<div class="k-section">Suara</div>', unsafe_allow_html=True)
    render_volume("k-dev")
    st.markdown('<div class="k-section">Layar</div>', unsafe_allow_html=True)
    levels = opt["brightness"]
    current = min(levels, key=lambda v: abs(v - cfg["brightness"]))
    level = st.radio("Kecerahan (%)", levels, index=levels.index(current), horizontal=True)
    if level != current:
        kiosk_set({"brightness": level}, "Kecerahan %d%%." % level)
    timeouts = opt["screen_timeout"]
    timeout = st.radio("Layar mati setelah", timeouts, horizontal=True,
                       index=timeouts.index(cfg["screen_timeout"]) if cfg["screen_timeout"] in timeouts else 0,
                       format_func=lambda v: "tidak pernah" if not v else ("%d dtk" % v if v < 60 else "%d mnt" % (v // 60)))
    if timeout != cfg["screen_timeout"]:
        kiosk_set({"screen_timeout": timeout}, "Batas waktu layar disimpan.")
    st.caption("Saat kiosk tampil, layar tetap menyala.")

    st.markdown('<div class="k-section">Daya & performa</div>', unsafe_allow_html=True)
    profiles = opt["cpu_profile"]
    profile = st.radio("Profil CPU", profiles, horizontal=True,
                       index=profiles.index(cfg["cpu_profile"]) if cfg["cpu_profile"] in profiles else 1,
                       format_func=lambda p: {"eco": "Hemat", "balanced": "Seimbang", "performance": "Cepat"}.get(p, p))
    if profile != cfg["cpu_profile"]:
        kiosk_set({"cpu_profile": profile}, "Profil CPU diubah.")
    limits = [0, 60, 70, 80, 85, 90]
    charge = st.radio("Batas pengisian baterai", limits, horizontal=True,
                      index=limits.index(cfg.get("charge_limit", 0)) if cfg.get("charge_limit", 0) in limits else 0,
                      format_func=lambda v: "penuh" if not v else "%d%%" % v)
    if charge != cfg.get("charge_limit", 0):
        kiosk_set({"charge_limit": charge}, "Batas pengisian disimpan.")
    eco = st.toggle("Hemat otomatis saat baterai ≤ 20%", cfg["auto_eco_battery"])
    if eco != cfg["auto_eco_battery"]:
        kiosk_set({"auto_eco_battery": eco}, "Disimpan.")
    low = st.toggle("Matikan HP saat baterai kritis", cfg["low_battery_shutdown"])
    if low != cfg["low_battery_shutdown"]:
        kiosk_set({"low_battery_shutdown": low}, "Disimpan.")

    st.markdown('<div class="k-section">Perangkat</div>', unsafe_allow_html=True)
    # Dua langkah (bukan checkbox kecil): tekan sekali, lalu konfirmasi dengan tombol besar.
    pending = st.session_state.get("k-power")
    if pending:
        st.warning("Yakin %s HP? Hotspot dan kiosk akan terputus." %
                   ("me-reboot" if pending == "reboot" else "mematikan"))
        c1, c2 = st.columns(2)
        if c1.button("Ya, lanjutkan", type="primary", key="k-power-yes", use_container_width=True):
            st.session_state.pop("k-power", None)
            action({"cmd": "power", "action": pending, "confirm": True},
                   "Perangkat akan %s." % ("reboot" if pending == "reboot" else "dimatikan"))
        if c2.button("Batal", key="k-power-no", use_container_width=True):
            st.session_state.pop("k-power", None)
            st.rerun()
    else:
        c1, c2 = st.columns(2)
        if c1.button("⟳  Reboot", key="k-reboot", disabled=busy, use_container_width=True):
            st.session_state["k-power"] = "reboot"
            st.rerun()
        if c2.button("⏻  Matikan HP", key="k-poweroff", disabled=busy, use_container_width=True):
            st.session_state["k-power"] = "poweroff"
            st.rerun()


def render_kiosk_join():
    st.markdown('<div class="k-section">Gabung WiFi</div>', unsafe_allow_html=True)
    join = control({"cmd": "wifi_join"})
    if join.get("ok"):
        svg = kiosk_qr_svg(join["payload"])
        if svg:
            st.markdown('<div class="k-qr">%s</div>' % svg, unsafe_allow_html=True)
            st.caption("Pindai dengan kamera HP untuk langsung tersambung.")
        st.markdown("**SSID:** %s" % join["ssid"])
        if join["psk"]:
            if st.toggle("Tampilkan kata sandi", key="k-psk"):
                st.code(join["psk"], language=None)
        else:
            st.caption("WiFi terbuka (tanpa kata sandi).")


LINK_ICONS = {"youtube": "▶️", "google": "🔎", "whatsapp": "💬", "maps": "🗺️", "spotify": "🎧", "gmail": "✉️",
              "wikipedia": "📚", "netflix": "🎬", "facebook": "📘", "instagram": "📸", "tiktok": "🎵",
              "twitter": "🐦", "x": "✖️", "telegram": "✈️", "chatgpt": "🤖", "claude": "✳️", "berita": "📰"}


def render_web_links():
    """Pintasan aplikasi web (YouTube, dll). Di kiosk terbuka sebagai tab; VOL- menutup & kembali."""
    import html
    import json as _json
    status = control({"cmd": "status"})
    links = (status.get("config") or {}).get("web_links")
    if links is None:
        return
    st.markdown('<div class="k-section">Aplikasi web</div>', unsafe_allow_html=True)
    tiles = "".join(
        '<a class="k-link" href="%s" target="_blank" rel="noopener noreferrer"><span>%s</span>%s</a>' % (
            html.escape(url, quote=True), LINK_ICONS.get(name.lower(), "🌐"), html.escape(name))
        for name, url in links)
    st.markdown('<div class="k-links">%s</div>' % tiles, unsafe_allow_html=True)
    st.caption("Di layar HP situs terbuka sebagai tab: ketuk tab di atas untuk berpindah, VOL− untuk menutup.")
    with st.expander("✏️ Kelola pintasan"):
        for i, (name, url) in enumerate(links):
            c1, c2 = st.columns([4, 1])
            c1.markdown("**%s** · %s" % (html.escape(name), html.escape(url)))
            if c2.button("Hapus", key="link-del-%d" % i, use_container_width=True):
                show_result(control({"cmd": "set", "values": {"web_links": links[:i] + links[i + 1:]}}),
                            "Pintasan dihapus.")
                st.rerun()
        with st.form("link-add", clear_on_submit=True):
            c1, c2 = st.columns([1, 2])
            name = c1.text_input("Nama", max_chars=24, placeholder="mis. TikTok")
            url = c2.text_input("Alamat", placeholder="https://www.tiktok.com")
            if st.form_submit_button("➕ Tambah", use_container_width=True) and name and url:
                url = url.strip()
                if not url.startswith(("http://", "https://")):
                    url = "https://" + url
                show_result(control({"cmd": "set", "values": {"web_links": links + [[name.strip(), url]]}}),
                            "Pintasan ditambahkan.")
                st.rerun()
        flashed = st.session_state.pop("settings_flash", None)
        if flashed:
            getattr(st, flashed[0])(flashed[1])


def render_kiosk():
    st.markdown(KIOSK_CSS, unsafe_allow_html=True)
    page = st.radio("Halaman", KIOSK_PAGES, horizontal=True, key="k-page", label_visibility="collapsed")
    if page == KIOSK_PAGES[0]:
        render_kiosk_live()
        st.markdown('<div class="k-section">Suara</div>', unsafe_allow_html=True)
        render_volume("k-home")
        render_web_links()
        render_kiosk_join()
    elif page == "💻 Terminal":
        render_kiosk_terminal()
    elif page == "📷 Kamera":
        render_kiosk_camera()
    elif page == "🗺️ Peta":
        render_kiosk_map()
    elif page == "🎬 Media":
        render_kiosk_media()
    elif page == "✉️ SMS":
        render_sms_panel("k-sms")
    elif page == "🕒 Jam":
        render_kiosk_clock()
    else:
        status = control({"cmd": "status"})
        if not status.get("ok"):
            st.error(status.get("error", "POCO-TUI tidak berjalan"))
        elif not os.environ.get("DASHBOARD_PASSWORD"):
            st.warning("Mengubah pengaturan butuh DASHBOARD_PASSWORD di .env (lalu restart pocotui-dashboard).")
        else:
            busy = bool(status.get("busy")) or status["hotspot"]["state"] in ("starting", "stopping")
            kiosk_flash()
            if status.get("busy"):
                st.info("POCO-TUI sedang: %s" % status["busy"])
            kiosk_restart_hint(status, busy)
            if page == "📶 WiFi":
                render_kiosk_wifi(status, busy)
            elif page == "👥 Klien":
                render_kiosk_clients(status, busy)
            elif page == "🔆 Layar & daya":
                render_kiosk_device(status, busy)
            elif page == "📦 Paket":
                render_pkg_tab(busy, prefix="k-pkg")
            else:
                render_usb_tab(busy)
                st.divider()
                render_hid_tab(busy)
    st.markdown('<div class="k-section">Tampilan</div>', unsafe_allow_html=True)
    if st.button("Dashboard lengkap", key="k-full", use_container_width=True):
        st.query_params["view"] = "full"
        st.rerun()
    st.caption("Kembali ke TUI: tahan POWER ±3 detik · keyboard: VOL+")


if authenticated():
    if st.query_params.get("view") == "kiosk":
        render_kiosk()
        st.stop()
    logout_button()
    page = st.radio("Halaman", ["📊 Monitor", "⚙️ Pengaturan"], horizontal=True, label_visibility="collapsed")
    if page.endswith("Pengaturan"):
        render_settings()
    else:
        live_dashboard()
