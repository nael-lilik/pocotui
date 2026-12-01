#!/bin/sh
# POCO-TUI auto-update: ambil commit baru dari Git lalu pasang ulang program.
#
#   sudo ./update.sh            periksa & perbarui sekarang
#   sudo ./update.sh --check    hanya periksa, tidak mengubah apa pun
#
# Dijalankan berkala oleh timer/cron jika dipasang dengan `install.sh --auto-update`.
# Pembaruan hanya fast-forward dari branch upstream saat ini; jika working tree punya
# perubahan lokal atau riwayat bercabang, pembaruan dilewati (tidak ada yang ditimpa).
set -e

DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
REPO="${POCOTUI_REPO:-$DIR}"
LOG="${POCOTUI_UPDATE_LOG:-/var/log/pocotui-update.log}"
CHECK=0
[ "$1" = "--check" ] && CHECK=1

log() {
  msg="$(date '+%Y-%m-%d %H:%M:%S') $*"
  echo "$msg"
  [ "$CHECK" = 1 ] || echo "$msg" >> "$LOG" 2>/dev/null || true
}

[ "$(id -u)" = 0 ] || { echo "Harus dijalankan sebagai root (sudo/doas)." >&2; exit 1; }
[ -d "$REPO/.git" ] || { log "bukan repo Git: $REPO"; exit 1; }

# Dijalankan root: repo harus milik root dan tidak bisa ditulis akun lain, kalau tidak
# akun biasa bisa menyisipkan kode (update.sh, hook git, .git/config) yang dijalankan root.
for path in "$REPO" "$REPO/.git" "$REPO/.git/config" "$REPO/update.sh" "$REPO/install.sh"; do
  perm="$(stat -c '%u %a' "$path" 2>/dev/null || echo '? ?')"
  uid="${perm%% *}"; mode="${perm#* }"
  case "$mode" in *[2367]?|*[2367]) bad=1 ;; *) bad=0 ;; esac
  if [ "$uid" != 0 ] || [ "$bad" = 1 ]; then
    log "tidak aman: $path harus milik root & tidak bisa ditulis grup/lainnya (pasang ulang dengan install.sh --auto-update)"
    exit 1
  fi
done
# Hook & fsmonitor dimatikan: tidak ada perintah dari konfigurasi repo yang ikut dijalankan.
g() { git -c core.hooksPath=/dev/null -c core.fsmonitor=false -C "$REPO" "$@"; }

# Satu proses update pada satu waktu.
if command -v flock >/dev/null 2>&1; then
  exec 9>"/run/pocotui-update.lock" 2>/dev/null || exec 9>"/tmp/pocotui-update.lock"
  flock -n 9 || { log "update lain sedang berjalan"; exit 0; }
fi

branch="$(g symbolic-ref --short -q HEAD || true)"
[ -n "$branch" ] || { log "HEAD tidak di branch (detached); lewati"; exit 0; }
upstream="$(g rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)"
[ -n "$upstream" ] || { log "branch $branch tidak punya upstream; lewati"; exit 0; }

if ! out="$(g fetch --quiet 2>&1)"; then
  log "git fetch gagal: $out"; exit 1
fi

# Mode kiosk tidak menunda update: dashboard tersambung lagi sendiri setelah restart, dan TUI
# memulai ulang dirinya begitu kiosk ditutup.

local_rev="$(g rev-parse HEAD)"
remote_rev="$(g rev-parse '@{u}')"
if [ "$local_rev" = "$remote_rev" ]; then
  [ "$CHECK" = 1 ] && echo "Sudah versi terbaru ($(g rev-parse --short HEAD))."
  exit 0
fi
if ! g merge-base --is-ancestor HEAD '@{u}'; then
  log "riwayat lokal bercabang dari $upstream; update otomatis dilewati"
  exit 0
fi

new="$(g log --oneline HEAD..'@{u}')"
if [ "$CHECK" = 1 ]; then
  echo "Update tersedia dari $upstream:"; echo "$new"; exit 0
fi
if [ -n "$(g status --porcelain --untracked-files=no)" ]; then
  log "ada perubahan lokal yang belum di-commit; update otomatis dilewati"
  exit 0
fi

log "memperbarui $(g rev-parse --short HEAD) -> $(g rev-parse --short '@{u}'):"
echo "$new" | sed 's/^/    /' | tee -a "$LOG" 2>/dev/null || true
g merge --ff-only --quiet '@{u}'

if "$REPO/install.sh" --update >> "$LOG" 2>&1; then
  log "update selesai: $(g rev-parse --short HEAD)"
  # Minta TUI yang sedang berjalan memulai ulang dirinya ke versi baru (hotspot tetap jalan).
  if [ -d /run/pocotui ]; then
    date +%s > /run/pocotui/restart-requested 2>/dev/null || true
  fi
  # Bot Telegram yang sedang berjalan dimulai ulang ke versi baru.
  bot="$(command -v telegram-bot || true)"
  if [ -n "$bot" ] && pgrep -f "$bot" >/dev/null 2>&1; then
    pkill -f "$bot" 2>/dev/null || true
    sleep 2
    setsid nohup "$bot" >> /var/log/pocotui-telegram.log 2>&1 < /dev/null &
    log "bot Telegram dimulai ulang"
  fi
else
  log "install.sh --update gagal; lihat $LOG"
  exit 1
fi
