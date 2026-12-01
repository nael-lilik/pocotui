#!/bin/sh
# POCO-TUI setup wizard: membuat /etc/pocotui/.env secara interaktif, lalu memasang program.
#
#   sudo ./setup.sh               tanya pengaturan, tulis .env, jalankan install.sh
#   sudo ./setup.sh --yes         pakai nilai default/yang sudah ada tanpa bertanya
#   sudo ./setup.sh --env-only    hanya tulis .env, jangan jalankan install.sh
#   sudo ./setup.sh -- --autostart   argumen setelah -- diteruskan ke install.sh
#
# Variabel: ENV_FILE=/etc/pocotui/.env, TLS_DIR=/etc/pocotui/tls
set -e

DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="${ENV_FILE:-/etc/pocotui/.env}"
TLS_DIR="${TLS_DIR:-/etc/pocotui/tls}"
YES=0; ENV_ONLY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --yes|-y) YES=1 ;;
    --env-only) ENV_ONLY=1 ;;
    --) shift; break ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "Opsi tidak dikenal: $1" >&2; exit 1 ;;
  esac
  shift
done

[ "$(id -u)" = 0 ] || { echo "Harus dijalankan sebagai root (sudo/doas)." >&2; exit 1; }
[ "$YES" = 1 ] || [ -t 0 ] || { echo "Tidak ada terminal; gunakan --yes untuk mode non-interaktif." >&2; exit 1; }

umask 077
mkdir -p "$(dirname "$ENV_FILE")"
chmod 700 "$(dirname "$ENV_FILE")"

# --------------------------------------------------------------- helper .env
TMP="$(mktemp "$(dirname "$ENV_FILE")/.env.XXXXXX")"
trap 'stty echo 2>/dev/null; rm -f "$TMP" "$TMP.new"' EXIT
trap 'exit 130' INT TERM
if [ -f "$ENV_FILE" ]; then
  cp "$ENV_FILE" "$ENV_FILE.bak.$(date +%Y%m%d%H%M%S)"
  cp "$ENV_FILE" "$TMP"
  echo "[*] Memperbarui $ENV_FILE (cadangan dibuat)"
else
  cp "$DIR/.env.example" "$TMP"
  echo "[*] Membuat $ENV_FILE dari .env.example"
fi

# Nilai saat ini (tanpa tanda kutip) dari file kerja.
get() {
  raw="$(sed -n "s/^$1=//p" "$TMP" | tail -n 1)"
  case "$raw" in
    \'*\') printf '%s' "$raw" | sed "s/^'//; s/'\$//; s/'\\\\''/'/g" ;;
    \"*\") printf '%s' "$raw" | sed 's/^"//; s/"$//' ;;
    *) printf '%s' "$raw" ;;
  esac
}

# Tulis KEY='VALUE' (dikutip agar aman untuk parser shlex), ganti atau tambahkan.
set_kv() {
  quoted="'$(printf '%s' "$2" | sed "s/'/'\\\\''/g")'"
  if grep -q "^$1=" "$TMP"; then
    # Nilai lewat ENVIRON, bukan -v: awk -v menafsirkan backslash (\n jadi baris baru).
    SETKV_VALUE="$quoted" awk -v k="$1" \
      'index($0, k "=") == 1 { print k "=" ENVIRON["SETKV_VALUE"]; next } { print }' \
      "$TMP" > "$TMP.new" && mv "$TMP.new" "$TMP"
  else
    printf '%s=%s\n' "$1" "$quoted" >> "$TMP"
  fi
}

# ask KEY "Pertanyaan" DEFAULT  -> nilai lama dipakai sebagai default bila ada.
ask() {
  cur="$(get "$1")"; def="${cur:-$3}"
  if [ "$YES" = 1 ]; then val="$def"
  else
    printf '%s [%s]: ' "$2" "$def"; read -r val || val=""
    [ -n "$val" ] || val="$def"
  fi
  set_kv "$1" "$val"
}

# ask_secret KEY "Pertanyaan" [noauto] -> kosong = pertahankan nilai lama / buat acak
# (noauto: jangan buat acak, mis. token dari pihak luar).
ask_secret() {
  cur="$(get "$1")"
  if [ "$YES" = 1 ]; then val=""
  else
    if [ -n "$cur" ]; then hint="Enter = tetap"
    elif [ "$3" = noauto ]; then hint="Enter = kosong"
    else hint="Enter = buat acak"; fi
    printf '%s (%s): ' "$2" "$hint"
    stty -echo 2>/dev/null || true; read -r val || val=""; stty echo 2>/dev/null || true; echo
  fi
  if [ -z "$val" ]; then
    if [ -n "$cur" ]; then val="$cur"
    elif [ "$3" = noauto ]; then val=""
    else
      val="$(head -c 18 /dev/urandom | base64 | tr -d '/+=\n')"
      GENERATED="${GENERATED}  $1=$val\n"
    fi
  fi
  set_kv "$1" "$val"
}

yesno() {  # yesno "Pertanyaan" default(y/n)
  [ "$YES" = 1 ] && { [ "$2" = y ]; return; }
  printf '%s [%s]: ' "$1" "$2"; read -r a || a=""
  [ -n "$a" ] || a="$2"
  case "$a" in y|Y|ya|yes) return 0 ;; *) return 1 ;; esac
}

GENERATED=""

# ------------------------------------------------------------------ jaringan
echo
echo "== Jaringan / LTE =="
ask APN "APN operator (kosong = tanya di wizard LTE)" ""
ask GPS_ENABLED "Aktifkan GPS (1/0)" "1"

# ----------------------------------------------------------------- dashboard
echo
echo "== Dashboard web =="
ask_secret DASHBOARD_PASSWORD "Password dashboard"
if yesno "Izinkan akses dashboard/kamera dari perangkat lain (butuh TLS)?" n; then
  set_kv DASHBOARD_HOST "0.0.0.0"
  set_kv CAMERA_HOST "0.0.0.0"
  ask CAMERA_USER "Username kamera" "camera"
  ask_secret CAMERA_PASSWORD "Password kamera"
  cert="$(get DASHBOARD_TLS_CERT)"; key="$(get DASHBOARD_TLS_KEY)"
  if [ -z "$cert" ] || [ ! -f "$cert" ]; then
    command -v openssl >/dev/null 2>&1 || { echo "openssl belum terpasang; pasang dulu lalu ulangi." >&2; exit 1; }
    mkdir -p "$TLS_DIR"; chmod 700 "$TLS_DIR"
    cert="$TLS_DIR/cert.pem"; key="$TLS_DIR/key.pem"
    host="$(hostname 2>/dev/null || echo pocotui)"
    # SAN: IP gateway hotspot (dari config.json bila ada) + nama host + loopback.
    gw="$(python3 -c 'import ipaddress,json,sys
try: print(next(ipaddress.ip_network(json.load(open(sys.argv[1]))["subnet"], strict=False).hosts()))
except Exception: pass' /etc/pocotui/config.json 2>/dev/null)"
    gw="${gw:-192.168.50.1}"
    san="subjectAltName=DNS:$host,DNS:localhost,IP:$gw,IP:127.0.0.1"
    # Lewat file config (bukan -addext) agar jalan juga di OpenSSL < 1.1.1 / LibreSSL.
    sslcnf="$TLS_DIR/openssl.cnf"
    printf '[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=%s\n[ext]\n%s\n' \
      "$host" "$san" > "$sslcnf"
    if ! out="$(openssl req -x509 -newkey rsa:2048 -nodes -days 825 -keyout "$key" -out "$cert" \
        -config "$sslcnf" 2>&1)"; then
      echo "Gagal membuat sertifikat TLS:" >&2; echo "$out" >&2; exit 1
    fi
    rm -f "$sslcnf"
    chmod 600 "$key"; chmod 644 "$cert"
    echo "    sertifikat self-signed dibuat: $cert"
  fi
  set_kv DASHBOARD_TLS_CERT "$cert"; set_kv DASHBOARD_TLS_KEY "$key"
  set_kv CAMERA_TLS_CERT "$cert"; set_kv CAMERA_TLS_KEY "$key"
else
  set_kv DASHBOARD_HOST "127.0.0.1"
  set_kv CAMERA_HOST "127.0.0.1"
fi
ask DASHBOARD_PORT "Port dashboard" "7890"

# ------------------------------------------------------------ captive portal
echo
echo "== Captive portal (opsional, diaktifkan dari menu WiFi di TUI) =="
if yesno "Wajibkan password di captive portal?" n; then
  ask_secret CAPTIVE_PASSWORD "Password captive portal (jangan sama dengan password dashboard)"
else
  set_kv CAPTIVE_PASSWORD ""
fi
ask CAPTIVE_PORT "Port captive portal" "8088"

# ------------------------------------------------------------------ telegram
echo
echo "== Bot Telegram (opsional) =="
if yesno "Konfigurasi bot Telegram?" n; then
  ask_secret TELEGRAM_BOT_TOKEN "Token bot dari @BotFather" noauto
  ask TELEGRAM_CHAT_ID "Chat ID pemilik" ""
  ask TELEGRAM_ALLOWED_USER_ID "User ID yang diizinkan di grup (kosong = hanya chat pribadi)" ""
fi

# --------------------------------------------------------------------- tulis
chmod 600 "$TMP"
mv "$TMP" "$ENV_FILE"
trap - EXIT
echo
echo "[*] Tersimpan: $ENV_FILE (mode 600)"
if [ -n "$GENERATED" ]; then
  echo "    Password acak yang dibuat (catat sekarang, tidak ditampilkan lagi):"
  printf "$GENERATED"
fi

if [ "$ENV_ONLY" = 1 ]; then
  echo "Lewati install.sh (--env-only)."
  exit 0
fi
echo
if [ -d "$DIR/.git" ]; then
  case " $* " in
    *" --auto-update "*|*" --no-auto-update "*) ;;
    *) if yesno "Aktifkan auto-update dari Git (cek tiap jam, pasang otomatis)?" y; then
         set -- "$@" --auto-update
       else
         set -- "$@" --no-auto-update
       fi ;;
  esac
fi
echo "[*] Menjalankan install.sh $*"
exec "$DIR/install.sh" "$@"
