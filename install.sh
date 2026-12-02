#!/bin/sh
# POCO-TUI installer - postmarketOS / Alpine (OpenRC) dan Debian/systemd.
#
#   ./install.sh                  pasang paket + program; dashboard web auto-start
#   ./install.sh --autostart      ...dan jalankan otomatis di layar (tty1) saat boot
#   ./install.sh --update         perbarui program dari source lokal tanpa memperbarui paket
#   ./install.sh --uninstall      hapus program & kembalikan autostart
#   ./install.sh --no-packages    lewati pemasangan paket (hanya salin file)
#   ./install.sh --auto-update    periksa Git tiap jam & perbarui otomatis (default saat instal baru)
#   ./install.sh --no-auto-update matikan auto-update
#   ./install.sh --kiosk          + paket mode kiosk (sway, wvkbd, chromium, seatd) untuk dashboard layar penuh
#
# Variabel: PREFIX=/usr/local (lokasi pasang)
set -e

PREFIX="${PREFIX:-/usr/local}"
DIR="$(cd "$(dirname "$0")" && pwd)"
AUTOSTART=0; UNINSTALL=0; UPDATE=0; PACKAGES=1; AUTOUPDATE=""; KIOSK=0
for a in "$@"; do
  case "$a" in
    --autostart) AUTOSTART=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --update) UPDATE=1 ;;
    --no-packages) PACKAGES=0 ;;
    --auto-update) AUTOUPDATE=1 ;;
    --no-auto-update) AUTOUPDATE=0 ;;
    --kiosk) KIOSK=1 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "Opsi tidak dikenal: $a"; exit 1 ;;
  esac
done

# Instalasi baru dari clone Git: auto-update aktif secara default (matikan: --no-auto-update).
if [ -z "$AUTOUPDATE" ] && [ "$UPDATE" = 0 ] && [ "$UNINSTALL" = 0 ] && [ -d "$DIR/.git" ]; then
  AUTOUPDATE=1
fi

if [ "$UNINSTALL" = 1 ] && [ "$UPDATE" = 1 ]; then
  echo "--update tidak dapat digunakan bersama --uninstall" >&2
  exit 1
fi

[ "$(id -u)" = 0 ] || { echo "Harus dijalankan sebagai root (sudo/doas)."; exit 1; }

INITTAB=/etc/inittab
UNIT=/etc/systemd/system/pocotui.service
DASHBOARD_UNIT=/etc/systemd/system/pocotui-dashboard.service
DASHBOARD_INIT=/etc/init.d/pocotui-dashboard
WATCHDOG_UNIT=/etc/systemd/system/pocotui-watchdog.service
WATCHDOG_INIT=/etc/init.d/pocotui-watchdog
UPDATE_SERVICE=/etc/systemd/system/pocotui-update.service
UPDATE_TIMER=/etc/systemd/system/pocotui-update.timer
UPDATE_CRON_ALPINE=/etc/periodic/hourly/pocotui-update
UPDATE_CRON_DEBIAN=/etc/cron.hourly/pocotui-update
# Salinan source khusus auto-update, milik root (bukan clone pengguna): kode yang dijalankan
# root tiap jam tidak boleh bisa diubah akun biasa.
UPDATE_SRC=/opt/pocotui

remove_auto_update() {
  if [ -f "$UPDATE_TIMER" ]; then
    systemctl disable --now pocotui-update.timer 2>/dev/null || true
    rm -f "$UPDATE_TIMER" "$UPDATE_SERVICE"; systemctl daemon-reload 2>/dev/null || true
  fi
  rm -f "$UPDATE_CRON_ALPINE" "$UPDATE_CRON_DEBIAN" "$PREFIX/bin/pocotui-update"
  rm -rf "$UPDATE_SRC"
}

if [ "$UNINSTALL" = 1 ]; then
  echo "[*] Menghapus POCO-TUI"
  remove_auto_update
  rm -f "$PREFIX/bin/pocotui" "$PREFIX/bin/pocotui-tty"
  rm -f "$PREFIX/bin/pocotui.py" "$PREFIX/bin/serve_dashboard.py" \
    "$PREFIX/bin/dashboard_streamlit.py" "$PREFIX/bin/dashboard.html" \
    "$PREFIX/bin/pocotui-dashboard" "$PREFIX/bin/pocotui_dashboard.py" \
    "$PREFIX/bin/camera_stream.py" "$PREFIX/bin/captive_portal.py" "$PREFIX/bin/telegram-bot" \
    "$PREFIX/bin/kiosk.py" "$PREFIX/bin/pocotui-kiosk" "$PREFIX/bin/usb_installer.py" "$PREFIX/bin/usb_hid.py" "$PREFIX/bin/multiguna.py" "$PREFIX/bin/pkgmgr.py" "$PREFIX/bin/maptiles.py" "$PREFIX/bin/mediaplayer.py" "$PREFIX/bin/smsutil.py" "$PREFIX/bin/devicecare.py" "$PREFIX/bin/pocotui_watchdog.py" "$PREFIX/bin/watchdog.py" "$PREFIX/bin/audioctl.py" "$PREFIX/bin/cctv.py" "$PREFIX/bin/botplus.py" \
    "$PREFIX/bin/pocotui_env.py"
  rm -f /root/.pocotui_dashboard_sessions.json
  if [ -f "$WATCHDOG_UNIT" ]; then
    systemctl disable --now pocotui-watchdog.service 2>/dev/null || true
    rm -f "$WATCHDOG_UNIT"; systemctl daemon-reload 2>/dev/null || true
  fi
  if [ -f "$WATCHDOG_INIT" ]; then
    rc-service pocotui-watchdog stop 2>/dev/null || true
    rc-update del pocotui-watchdog default 2>/dev/null || true
    rm -f "$WATCHDOG_INIT"
  fi
  if [ -f "$DASHBOARD_UNIT" ]; then
    systemctl disable --now pocotui-dashboard.service 2>/dev/null || true
    rm -f "$DASHBOARD_UNIT"; systemctl daemon-reload 2>/dev/null || true
  fi
  if [ -f "$DASHBOARD_INIT" ]; then
    rc-service pocotui-dashboard stop 2>/dev/null || true
    rc-update del pocotui-dashboard default 2>/dev/null || true
    rm -f "$DASHBOARD_INIT"
  fi
  if [ -f "$UNIT" ]; then
    systemctl disable --now pocotui.service 2>/dev/null || true
    rm -f "$UNIT"; systemctl daemon-reload 2>/dev/null || true
  fi
  if [ -f "$INITTAB.pocotui.bak" ]; then
    cp "$INITTAB.pocotui.bak" "$INITTAB" && rm -f "$INITTAB.pocotui.bak"
    kill -HUP 1 2>/dev/null || true
    pkill -f "$PREFIX/bin/pocotui-tty" 2>/dev/null || true
    echo "    inittab dipulihkan"
  fi
  echo "    (konfigurasi di /etc/pocotui dibiarkan; hapus manual bila perlu)"
  exit 0
fi

# ---------------------------------------------------------------- paket
# Pasang paket hanya bila perintahnya belum ada: ensure_dep <perintah|perintah2> <paket-apk> <paket-apt>
# Perintah paket dengan batas waktu (jaringan putus tidak boleh membekukan update).
pkgrun() { if command -v timeout >/dev/null 2>&1; then timeout -k 20 600 "$@"; else "$@"; fi; }
# Paket yang gagal dipasang tidak dicoba lagi selama 24 jam (update tiap jam jadi tidak lambat/macet).
PKG_FAIL_DIR=/var/lib/pocotui/pkg-failed
ensure_dep() {
  for c in $(echo "$1" | tr '|' ' '); do command -v "$c" >/dev/null 2>&1 && return 0; done
  marker="$PKG_FAIL_DIR/$(echo "$2" | tr ' /' '__')"
  if [ "$UPDATE" = 1 ] && [ -f "$marker" ] && [ -n "$(find "$marker" -mmin -1440 2>/dev/null)" ]; then
    echo "    - lewati $2 (gagal < 24 jam lalu)"; return 0
  fi
  ok=0
  if command -v apk >/dev/null 2>&1; then
    pkgrun apk add --no-cache $2 >/dev/null 2>&1 && ok=1
  elif command -v apt-get >/dev/null 2>&1; then
    # Daftar paket bisa basi/kosong: perbarui sekali per jalannya installer.
    if [ -z "$APT_UPDATED" ]; then pkgrun apt-get update -qq >/dev/null 2>&1 || true; APT_UPDATED=1; fi
    DEBIAN_FRONTEND=noninteractive pkgrun apt-get install -y -qq $3 >/dev/null 2>&1 && ok=1
  fi
  if [ "$ok" = 1 ]; then
    echo "    + $2"; rm -f "$marker"
  else
    echo "    ! gagal memasang $2"; mkdir -p "$PKG_FAIL_DIR" && touch "$marker"
  fi
}

# Fitur multi-guna: tc (batas kecepatan), podman (app server & NAS), tailscale (akses jarak jauh).
# Kamera HP (libcamera lewat GStreamer): dipasang bila fitur webcam (ffmpeg) sudah dipakai.
install_camera() {
  if command -v ffmpeg >/dev/null 2>&1; then
    ensure_dep cam libcamera-tools libcamera-tools
    python3 -c "import PIL" 2>/dev/null || ensure_dep __pillow__ py3-pillow python3-pil
    ensure_dep gst-launch-1.0 "gstreamer-tools gst-plugins-base gst-plugins-good" \
      "gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good"
    if ! gst-inspect-1.0 libcamerasrc >/dev/null 2>&1; then
      if command -v apk >/dev/null 2>&1; then
        pkgrun apk add --no-cache libcamera-gstreamer >/dev/null 2>&1 && echo "    + libcamera-gstreamer" \
          || echo "    ! gagal memasang libcamera-gstreamer"
      elif command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive pkgrun apt-get install -y -qq gstreamer1.0-libcamera >/dev/null 2>&1 \
          && echo "    + gstreamer1.0-libcamera" || echo "    ! gagal memasang gstreamer1.0-libcamera"
      fi
    fi
  fi
}

install_multiguna() {
  ensure_dep amixer alsa-utils alsa-utils
  ensure_dep tc "iproute2-tc" iproute2
  ensure_dep "podman|docker" podman podman
  ensure_dep tailscale tailscale tailscale
  if command -v tailscaled >/dev/null 2>&1; then
    if command -v rc-update >/dev/null 2>&1; then
      rc-update add tailscale default >/dev/null 2>&1 || true
      rc-service tailscale start >/dev/null 2>&1 || true
    elif command -v systemctl >/dev/null 2>&1; then
      systemctl enable --now tailscaled >/dev/null 2>&1 || true
    fi
  fi
}

if [ "$UPDATE" = 1 ]; then
  # Update tidak memperbarui paket yang sudah ada, tetapi memasang dependensi yang baru dibutuhkan
  # versi ini (dan paket fitur yang sudah dipakai, mis. seatd untuk kiosk yang sudah terpasang).
  echo "[1/3] Memeriksa dependensi yang belum terpasang"
  if [ "$PACKAGES" = 1 ]; then
    ensure_dep hostapd hostapd hostapd
    ensure_dep dnsmasq dnsmasq dnsmasq
    ensure_dep iw iw iw
    ensure_dep "nft|iptables" iptables iptables
    ensure_dep ffmpeg ffmpeg ffmpeg
    ensure_dep qrencode libqrencode-tools qrencode
    # Kiosk sudah pernah dipasang (cage/sway ada): lengkapi seat, sway (sentuh + keyboard) & wvkbd.
    if command -v cage >/dev/null 2>&1 || command -v sway >/dev/null 2>&1; then
      ensure_dep "seatd|seatd-launch" seatd seatd
      ensure_dep sway sway sway
      ensure_dep "wvkbd-mobintl|wvkbd" wvkbd-mobintl wvkbd
      ensure_dep ttyd ttyd ttyd
    fi
    install_multiguna
    install_camera
  fi
elif [ "$PACKAGES" = 1 ]; then
  echo "[1/3] Memasang paket"
  if command -v apk >/dev/null 2>&1; then
    for p in python3 hostapd dnsmasq iptables iproute2 iw rfkill redis ffmpeg libqrencode-tools \
             ncurses-terminfo-base kbd terminus-font; do
      apk add --no-cache "$p" >/dev/null 2>&1 && echo "    + $p" || echo "    ! lewati $p (tidak ada/gagal)"
    done
    rc-service redis start >/dev/null 2>&1 || true
    rc-update add redis default >/dev/null 2>&1 || true
    # layanan bawaan jangan ikut jalan sendiri (rebutan port 53 / wlan0)
    for s in dnsmasq hostapd; do rc-service "$s" stop >/dev/null 2>&1 || true; rc-update del "$s" >/dev/null 2>&1 || true; done
  elif command -v apt-get >/dev/null 2>&1; then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 hostapd dnsmasq iptables iproute2 iw rfkill redis-server ffmpeg qrencode kbd fonts-terminus
    systemctl unmask hostapd 2>/dev/null || true
    systemctl disable --now hostapd dnsmasq 2>/dev/null || true
    systemctl enable --now redis-server
  else
    echo "    Manajer paket tidak dikenal. Pasang manual: python3 hostapd dnsmasq iptables(atau nftables) iproute2 [qrencode]"
  fi
  install_multiguna
  install_camera
else
  echo "[1/3] Lewati paket (--no-packages)"
fi

if [ "$KIOSK" = 1 ]; then
  echo "[*] Memasang paket mode kiosk (sway, wvkbd, chromium, seatd; bisa ratusan MB)"
  if command -v apk >/dev/null 2>&1; then
    for p in sway wvkbd-mobintl chromium font-noto seatd ttyd; do
      apk add --no-cache "$p" >/dev/null 2>&1 && echo "    + $p" || echo "    ! lewati $p (tidak ada/gagal)"
    done
  elif command -v apt-get >/dev/null 2>&1; then
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq sway wvkbd chromium fonts-noto-core seatd ttyd >/dev/null \
      && echo "    + cage chromium" || echo "    ! gagal memasang paket kiosk"
  fi
fi

# ---------------------------------------------------------------- berkas
echo "[2/3] Memasang program ke $PREFIX/bin"
mkdir -p "$PREFIX/bin" /etc/pocotui
chmod 700 /etc/pocotui
[ -f /etc/pocotui/.env ] && chmod 600 /etc/pocotui/.env
install -m 755 "$DIR/pocotui.py" "$PREFIX/bin/pocotui"
install -m 644 "$DIR/pocotui.py" "$PREFIX/bin/pocotui.py"
install -m 644 "$DIR/pocotui_env.py" "$PREFIX/bin/pocotui_env.py"
install -m 644 "$DIR/captive_portal.py" "$PREFIX/bin/captive_portal.py"
install -m 644 "$DIR/kiosk.py" "$PREFIX/bin/kiosk.py"
install -m 644 "$DIR/usb_installer.py" "$PREFIX/bin/usb_installer.py"
install -m 644 "$DIR/usb_hid.py" "$PREFIX/bin/usb_hid.py"
install -m 644 "$DIR/multiguna.py" "$PREFIX/bin/multiguna.py"
install -m 644 "$DIR/pkgmgr.py" "$PREFIX/bin/pkgmgr.py"
install -m 644 "$DIR/maptiles.py" "$PREFIX/bin/maptiles.py"
install -m 644 "$DIR/mediaplayer.py" "$PREFIX/bin/mediaplayer.py"
install -m 644 "$DIR/smsutil.py" "$PREFIX/bin/smsutil.py"
install -m 644 "$DIR/devicecare.py" "$PREFIX/bin/devicecare.py"
install -m 644 "$DIR/audioctl.py" "$PREFIX/bin/audioctl.py"
install -m 644 "$DIR/cctv.py" "$PREFIX/bin/cctv.py"
install -m 644 "$DIR/botplus.py" "$PREFIX/bin/botplus.py"
install -m 755 "$DIR/pocotui_watchdog.py" "$PREFIX/bin/pocotui_watchdog.py"
# watchdog.py versi sebelumnya menutupi library "watchdog" milik Streamlit (dashboard rusak): hapus.
rm -f "$PREFIX/bin/watchdog.py"
mkdir -p /var/lib/pocotui/iso; chmod 755 /var/lib/pocotui/iso
install -m 755 "$DIR/kiosk.py" "$PREFIX/bin/pocotui-kiosk"
install -m 644 "$DIR/camera_stream.py" "$PREFIX/bin/camera_stream.py"
install -m 644 "$DIR/serve_dashboard.py" "$PREFIX/bin/serve_dashboard.py"
install -m 644 "$DIR/dashboard_streamlit.py" "$PREFIX/bin/dashboard_streamlit.py"
install -m 644 "$DIR/dashboard.html" "$PREFIX/bin/dashboard.html"
install -m 755 "$DIR/pocotui_dashboard.py" "$PREFIX/bin/pocotui-dashboard"
install -m 644 "$DIR/pocotui_dashboard.py" "$PREFIX/bin/pocotui_dashboard.py"
install -m 755 "$DIR/telegram_bot.py" "$PREFIX/bin/telegram-bot"
cat > "$PREFIX/bin/pocotui-tty" <<EOF
#!/bin/sh
# Peluncur untuk layar fisik: font besar (layar HP beresolusi tinggi) + terminfo linux
export TERM=linux LANG=C.UTF-8
if command -v setfont >/dev/null 2>&1; then
  for f in /usr/share/consolefonts/ter-132n.psf.gz /usr/share/consolefonts/ter-v32n.psf.gz \\
           /usr/share/consolefonts/ter-132n.psf /usr/share/consolefonts/ter-v28n.psf.gz; do
    [ -f "\$f" ] && setfont "\$f" 2>/dev/null && break
  done
fi
exec $PREFIX/bin/pocotui "\$@"
EOF
chmod 755 "$PREFIX/bin/pocotui-tty"

# --------------------------------------------------------- dashboard service
echo "[3/4] Memeriksa web dashboard"
if command -v streamlit >/dev/null 2>&1; then
  if [ -d /run/systemd/system ] || { command -v systemctl >/dev/null 2>&1 && [ ! -f "$INITTAB" ]; }; then
    if [ "$UPDATE" = 1 ] && [ ! -f "$DASHBOARD_UNIT" ]; then
      echo "    ! dashboard belum terpasang sebagai service; tidak mengaktifkannya saat update"
    else
      cat > "$DASHBOARD_UNIT" <<EOF
[Unit]
Description=POCO-TUI Streamlit web dashboard
After=network.target

[Service]
Type=simple
WorkingDirectory=$PREFIX/bin
Environment=POCOTUI_CONFIG=/etc/pocotui/config.json
Environment=PYTHONUNBUFFERED=1
ExecStart=$PREFIX/bin/pocotui-dashboard
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
      systemctl daemon-reload
      if [ "$UPDATE" = 1 ]; then
        if systemctl is-active --quiet pocotui-dashboard.service; then
          systemctl restart pocotui-dashboard.service
          echo "    systemd: pocotui-dashboard.service diperbarui dan dimulai ulang"
        else
          echo "    systemd: dashboard tidak aktif; status service dipertahankan"
        fi
      else
        systemctl enable --now pocotui-dashboard.service
        echo "    systemd: pocotui-dashboard.service aktif (localhost:7890)"
      fi
    fi
  elif command -v rc-update >/dev/null 2>&1 && command -v rc-service >/dev/null 2>&1; then
    if [ "$UPDATE" = 1 ] && [ ! -f "$DASHBOARD_INIT" ]; then
      echo "    ! dashboard belum terpasang sebagai service; tidak mengaktifkannya saat update"
    else
      cat > "$DASHBOARD_INIT" <<EOF
#!/sbin/openrc-run
name="POCO-TUI Streamlit web dashboard"
description="Read-only local POCO-TUI dashboard"
command="$PREFIX/bin/pocotui-dashboard"
command_background="yes"
pidfile="/run/pocotui-dashboard.pid"
directory="$PREFIX/bin"
output_log="/var/log/pocotui-dashboard.log"
error_log="/var/log/pocotui-dashboard.log"

depend() {
    need localmount
    after bootmisc
}
EOF
      chmod 755 "$DASHBOARD_INIT"
      if [ "$UPDATE" = 1 ]; then
        if rc-service pocotui-dashboard status >/dev/null 2>&1; then
          rc-service pocotui-dashboard restart
          echo "    OpenRC: pocotui-dashboard diperbarui dan dimulai ulang"
        else
          echo "    OpenRC: dashboard tidak aktif; status service dipertahankan"
        fi
      else
        rc-update add pocotui-dashboard default
        rc-service pocotui-dashboard start
        echo "    OpenRC: pocotui-dashboard aktif (localhost:7890)"
      fi
    fi
  else
    echo "    ! init system tidak dikenali; jalankan $PREFIX/bin/pocotui-dashboard secara manual"
  fi
else
  echo "    ! Streamlit belum terpasang; dashboard tidak dapat auto-start."
  echo "      Pasang Streamlit, lalu jalankan ulang installer untuk mengaktifkan service."
fi

# ---------------------------------------------------------------- watchdog
# Pemantau hang: TUI (ping kanal kontrol), dashboard (health), bot Telegram (heartbeat).
echo "[*] Watchdog (restart otomatis bila app hang)"
if [ -d /run/systemd/system ] || { command -v systemctl >/dev/null 2>&1 && [ ! -f "$INITTAB" ]; }; then
  cat > "$WATCHDOG_UNIT" <<EOF
[Unit]
Description=POCO-TUI watchdog (restart otomatis bila app hang)
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/env python3 $PREFIX/bin/pocotui_watchdog.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable pocotui-watchdog.service >/dev/null 2>&1 || true
  systemctl restart pocotui-watchdog.service 2>/dev/null || true
  echo "    systemd: pocotui-watchdog.service aktif"
elif command -v rc-update >/dev/null 2>&1 && command -v rc-service >/dev/null 2>&1; then
  cat > "$WATCHDOG_INIT" <<EOF
#!/sbin/openrc-run
name="POCO-TUI watchdog"
description="Restart otomatis TUI/dashboard/bot bila hang"
command="/usr/bin/env"
command_args="python3 $PREFIX/bin/pocotui_watchdog.py"
output_log="/var/log/pocotui-watchdog.out"
error_log="/var/log/pocotui-watchdog.out"
supervisor="supervise-daemon"
respawn_delay=10

depend() {
    need localmount
    after bootmisc
}
EOF
  chmod 755 "$WATCHDOG_INIT"
  rc-update add pocotui-watchdog default >/dev/null 2>&1 || true
  rc-service pocotui-watchdog restart >/dev/null 2>&1 || rc-service pocotui-watchdog start >/dev/null 2>&1 || true
  echo "    OpenRC: pocotui-watchdog aktif (log: /var/log/pocotui-watchdog.log)"
else
  echo "    ! init system tidak dikenal; jalankan manual: python3 $PREFIX/bin/pocotui_watchdog.py &"
fi

# ---------------------------------------------------------------- autostart
echo "[4/4] Autostart POCO-TUI terminal"
if [ "$AUTOSTART" = 1 ]; then
  if [ -d /run/systemd/system ] || { command -v systemctl >/dev/null 2>&1 && [ ! -f "$INITTAB" ]; }; then
    cat > "$UNIT" <<EOF
[Unit]
Description=POCO-TUI hotspot gateway dashboard
Conflicts=getty@tty1.service
After=systemd-user-sessions.service

[Service]
ExecStart=$PREFIX/bin/pocotui-tty
StandardInput=tty
StandardOutput=tty
TTYPath=/dev/tty1
TTYReset=yes
TTYVHangup=yes
TTYVTDisallocate=yes
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable pocotui.service
    echo "    systemd: pocotui.service aktif di tty1 (mulai: systemctl start pocotui)"
  elif [ -f "$INITTAB" ]; then
    [ -f "$INITTAB.pocotui.bak" ] || cp "$INITTAB" "$INITTAB.pocotui.bak"
    if ! grep -q 'pocotui-tty' "$INITTAB"; then
      sed -i 's|^\(tty1::.*\)$|#\1|' "$INITTAB"
      echo "tty1::respawn:$PREFIX/bin/pocotui-tty" >> "$INITTAB"
    fi
    echo "    inittab: tty1 sekarang menjalankan POCO-TUI (efektif setelah reboot / 'kill -HUP 1')"
    echo "    PERINGATAN: jika UI grafis (phosh/sxmo/tinydm) aktif, matikan dulu agar tidak rebutan layar:"
    echo "                rc-update del tinydm   (atau pilih UI 'console' di pmbootstrap)"
  else
    echo "    Sistem init tidak dikenali - jalankan manual: pocotui-tty"
  fi
else
  echo "    dilewati (tambahkan --autostart untuk jalan otomatis di layar)"
fi

# -------------------------------------------------------------- auto-update
if [ "$AUTOUPDATE" = 0 ]; then
  remove_auto_update
  echo "[*] Auto-update dimatikan"
elif [ "$AUTOUPDATE" = 1 ]; then
  echo "[*] Auto-update dari Git (tiap jam)"
  if [ ! -d "$DIR/.git" ]; then
    echo "    ! $DIR bukan clone Git; auto-update tidak dipasang" >&2
  else
    gsrc() { git -c safe.directory="$DIR" -C "$DIR" "$@"; }
    url="$(gsrc config --get remote.origin.url || true)"
    branch="$(gsrc symbolic-ref --short -q HEAD || echo main)"
    # Root tidak punya kunci SSH pengguna: pakai HTTPS untuk remote GitHub/GitLab via SSH.
    case "$url" in
      git@*:*) host="${url#git@}"; url="https://${host%%:*}/${host#*:}" ;;
      ssh://git@*) rest="${url#ssh://git@}"; url="https://${rest}" ;;
    esac
    if [ -z "$url" ]; then
      echo "    ! remote 'origin' tidak ditemukan; auto-update tidak dipasang" >&2
    elif ! { [ -d "$UPDATE_SRC/.git" ] || git clone -q --branch "$branch" "$url" "$UPDATE_SRC"; }; then
      echo "    ! gagal clone $url ke $UPDATE_SRC (repo privat? butuh akses HTTPS)" >&2
    else
      git -C "$UPDATE_SRC" remote set-url origin "$url"
      chown -R root:root "$UPDATE_SRC"; chmod -R go-w "$UPDATE_SRC"
      echo "    source auto-update: $UPDATE_SRC ($url, branch $branch)"
      printf '#!/bin/sh\n# Dibuat oleh install.sh --auto-update\nPOCOTUI_REPO=%s exec %s/update.sh "$@"\n' \
        "$UPDATE_SRC" "$UPDATE_SRC" > "$PREFIX/bin/pocotui-update"
      chmod 755 "$PREFIX/bin/pocotui-update"
    if [ -d /run/systemd/system ]; then
      printf '%s\n' "[Unit]" "Description=POCO-TUI auto-update dari Git" \
        "After=network-online.target" "Wants=network-online.target" "" \
        "[Service]" "Type=oneshot" "ExecStart=$PREFIX/bin/pocotui-update" > "$UPDATE_SERVICE"
      printf '%s\n' "[Unit]" "Description=POCO-TUI auto-update tiap jam" "" \
        "[Timer]" "OnBootSec=10min" "OnUnitActiveSec=1h" "RandomizedDelaySec=10min" \
        "Persistent=true" "" "[Install]" "WantedBy=timers.target" > "$UPDATE_TIMER"
      systemctl daemon-reload
      systemctl enable --now pocotui-update.timer
      echo "    systemd: pocotui-update.timer aktif"
    elif [ -d /etc/periodic/hourly ]; then
      printf '#!/bin/sh\nexec %s/bin/pocotui-update >/dev/null 2>&1\n' "$PREFIX" > "$UPDATE_CRON_ALPINE"
      chmod 755 "$UPDATE_CRON_ALPINE"
      if command -v rc-update >/dev/null 2>&1; then
        rc-update add crond default >/dev/null 2>&1 || true
        rc-service crond start >/dev/null 2>&1 || true
      fi
      echo "    cron: $UPDATE_CRON_ALPINE (crond diaktifkan)"
    elif [ -d /etc/cron.hourly ]; then
      printf '#!/bin/sh\nexec %s/bin/pocotui-update >/dev/null 2>&1\n' "$PREFIX" > "$UPDATE_CRON_DEBIAN"
      chmod 755 "$UPDATE_CRON_DEBIAN"
      echo "    cron: $UPDATE_CRON_DEBIAN"
    else
      echo "    ! timer/cron tidak ditemukan; jalankan manual: pocotui-update" >&2
    fi
    echo "    Log: /var/log/pocotui-update.log   Cek manual: pocotui-update --check"
    fi
  fi
fi

echo
echo "Selesai. Coba dulu pratinjau:   pocotui --demo"
echo "Perangkat sebenarnya:           pocotui-tty        (sebagai root)"
