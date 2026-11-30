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

# Repo milik pengguna biasa, dijalankan sebagai root: izinkan secara eksplisit.
g() { git -c safe.directory="$REPO" -C "$REPO" "$@"; }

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
# Berkas hasil git pull dimiliki root bila dijalankan root; kembalikan ke pemilik repo.
owner="$(stat -c %u:%g "$REPO" 2>/dev/null || true)"
[ -n "$owner" ] && chown -R "$owner" "$REPO" 2>/dev/null || true

if "$REPO/install.sh" --update >> "$LOG" 2>&1; then
  log "update selesai: $(g rev-parse --short HEAD)"
else
  log "install.sh --update gagal; lihat $LOG"
  exit 1
fi
