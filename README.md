# POCO-TUI — Mini Hotspot Gateway + Dashboard TUI (3 tombol)

POCO-TUI mengubah HP Poco F1 (postmarketOS) menjadi **hotspot gateway kecil**: AP WiFi (hostapd),
DHCP/DNS (dnsmasq), dan NAT (nftables/iptables), lengkap dengan failover upstream WiFi → LTE.
Seluruh antarmuka di layar HP dikontrol hanya dengan **VOL+, VOL−, POWER**, cocok untuk layar
sentuh yang rusak atau tidak terbaca.

- TUI terminal memakai `curses` bawaan Python, tanpa dependensi pip.
- Dashboard web memakai Streamlit (opsional).
- Distro lain dengan Linux standar (hostapd, dnsmasq, iproute2, nftables/iptables, Python 3) juga bisa;
  `install.sh` mengenali `apk` (Alpine/postmarketOS) dan `apt` (Debian).

> **Baru pertama kali?** Ikuti [docs/TUTORIAL.md](docs/TUTORIAL.md): langkah demi langkah dari pemasangan
> sampai hotspot, upstream WiFi/LTE, dashboard, captive portal, bot Telegram, mode kiosk, dan auto-update.

## Daftar isi

- [Fitur](#fitur)
- [Mulai cepat](#mulai-cepat)
- [Pemasangan](#pemasangan)
- [Konfigurasi `.env`](#konfigurasi-env)
- [Kontrol tombol](#kontrol-tombol)
- [Tampilan dan menu](#tampilan-dan-menu)
- [Fitur lanjutan](#fitur-lanjutan): dashboard web, mode kiosk, captive portal, bot Telegram, GPS & Redis,
  webcam, auto-update
- [Cara kerja hotspot](#cara-kerja-hotspot)
- [Batasan `ap0`](#batasan-ap0-ap--klien-di-satu-chip)
- [Pemecahan masalah](#pemecahan-masalah)
- [Catatan keamanan](#catatan-keamanan)

## Fitur

| Area | Yang tersedia |
|---|---|
| Hotspot | AP WPA2 (sandi acak saat start pertama), DHCP/DNS, NAT, QR WiFi, kick/blokir klien, AP idle otomatis mati |
| Upstream | Mode auto: WiFi yang lolos probe internet → LTE backup → rute lain; wizard WiFi & profil LTE |
| Layar HP | TUI 3 tombol, tab Ringkasan/Jaringan/Klien/Trafik/Peta/Log, layar mati otomatis |
| Daya | Profil CPU Eco/Balanced/Performance, eco otomatis saat baterai ≤20%, shutdown aman saat ≤15% |
| Dashboard web | Streamlit read-only, login + HTTPS untuk akses jaringan, **mode kiosk** layar penuh di HP |
| Captive portal | Klien harus login/setuju dulu sebelum mendapat internet |
| Modem | Inbox SMS di TUI (baca/hapus, penanda pesan baru), status LTE |
| USB | HP sebagai flashdisk/CD-ROM berisi ISO (installer disk) dan sebagai keyboard & mouse USB; ISO bisa diunduh lewat bot Telegram |
| Monitoring | Snort/Suricata, GPS + peta jejak lokal, penyimpanan GPS ke Redis, webcam MJPEG |
| Bot Telegram | Status perangkat baca-saja, jawab pertanyaan umum tanpa LLM, LLM opsional |
| Pemeliharaan | Wizard `setup.sh`, `install.sh --update`, auto-update dari Git tiap jam |

## Mulai cepat

```sh
git clone https://github.com/nael-lilik/pocotui.git
cd pocotui
./pocotui.py --demo               # pratinjau di PC: data simulasi, tidak mengubah sistem
sudo ./setup.sh                   # di perangkat: wizard .env + pemasangan
sudo pocotui-tty                  # jalankan TUI di layar HP (atau `sudo pocotui` lewat SSH)
```

## Pemasangan

### Wizard `setup.sh` (disarankan)

Wizard menanyakan pengaturan penting, menulis `/etc/pocotui/.env` (mode 600), membuat sertifikat TLS
self-signed jika akses jarak jauh diaktifkan, membuat password acak untuk isian yang dikosongkan, menawarkan
auto-update, lalu menjalankan `install.sh`.

```sh
sudo ./setup.sh                   # wizard interaktif + install
sudo ./setup.sh -- --autostart    # argumen setelah -- diteruskan ke install.sh
sudo ./setup.sh --env-only        # hanya tulis .env
sudo ./setup.sh --yes             # non-interaktif, pakai nilai yang ada/default
```

Menjalankan ulang wizard aman: nilai lama menjadi default dan `.env` lama dicadangkan
(`/etc/pocotui/.env.bak.<waktu>`). Password acak yang dibuat hanya ditampilkan sekali di akhir.

### `install.sh` (manual)

| Perintah | Fungsi |
|---|---|
| `sudo ./install.sh` | Pasang paket + program, aktifkan dashboard web bila Streamlit ada |
| `sudo ./install.sh --autostart` | + tampilkan TUI otomatis di layar (tty1) saat boot |
| `sudo ./install.sh --update` | Pasang ulang program dari source lokal; paket & konfigurasi dipertahankan |
| `sudo ./install.sh --no-packages` | Lewati pemasangan paket (hanya salin file) |
| `sudo ./install.sh --kiosk` | + paket mode kiosk (`sway`, `wvkbd-mobintl`, `chromium`, `seatd`; bisa ratusan MB) |
| `sudo ./install.sh --auto-update` | Periksa Git tiap jam dan perbarui otomatis (default pada instalasi baru) |
| `sudo ./install.sh --no-auto-update` | Matikan auto-update |
| `sudo ./install.sh --uninstall` | Hapus program, service, auto-update; kembalikan autostart |

Program dipasang di `/usr/local/bin` (ubah dengan `PREFIX=`). Perintah yang tersedia: `pocotui`,
`pocotui-tty` (peluncur layar HP dengan font besar), `pocotui-dashboard`, `pocotui-kiosk`, `telegram-bot`,
dan `pocotui-update` (bila auto-update aktif).

**Dependensi otomatis**: fitur yang paketnya belum ada (mode kiosk, Streamlit untuk dashboard web, FFmpeg
untuk webcam, `qrencode` untuk kode QR, Snort, Suricata) menawarkan pemasangan otomatis saat dipakai dari TUI,
dengan konfirmasi dan nama paketnya (butuh internet). `install.sh --update`, termasuk lewat auto-update, juga
memasang dependensi yang baru dibutuhkan versi terbaru (mis. `seatd` untuk kiosk) tanpa memperbarui paket
yang sudah ada.

`--update` tidak mengambil perubahan dari Git; jalankan `git pull` dulu, atau pakai auto-update. Jika
dashboard berjalan, servicenya dimulai ulang. TUI yang sedang berjalan dimulai ulang otomatis ke versi baru setelah update selesai (ditunda bila sedang ada proses; hotspot tidak diputus). Bot Telegram yang berjalan manual perlu dimulai ulang.

Jika Streamlit terpasang, installer mengaktifkan service dashboard saat boot (`pocotui-dashboard` di OpenRC
atau `pocotui-dashboard.service` di systemd), bind ke `127.0.0.1:7890`. Kendalikan dengan
`rc-service pocotui-dashboard stop|start` atau `systemctl stop|start pocotui-dashboard.service`.

## Konfigurasi `.env`

> **`.env` vs `config.json`** — `/etc/pocotui/.env` berisi rahasia & infrastruktur (token Telegram, sandi
> dashboard/kamera, port, TLS, APN, Redis, GPS) dan hanya dibaca saat program mulai. `/etc/pocotui/config.json` berisi
> pengaturan yang diubah dari TUI/dashboard (WiFi/hotspot, kamera, CCTV, multi-guna, dll.) dan selalu menang.
> `HOTSPOT_SSID`, `HOTSPOT_PASSWORD`, `CAMERA_WIDTH/HEIGHT/FPS/QUALITY/BACKEND` di `.env` hanya **nilai awal** saat
> `config.json` belum punya pengaturan itu. Hanya **satu** `.env` yang dimuat (urutan: `POCOTUI_ENV_FILE`,
> `<folder program>/.env`, `/etc/pocotui/.env`, `./.env`). Lihat file yang benar-benar dipakai di TUI (Sistem >
> Sumber konfigurasi) atau dashboard (Pengaturan > Sistem & daya).

POCO-TUI membaca `.env` dari direktori program, `/etc/pocotui/.env`, lalu direktori kerja (yang terakhir
hanya jika milik root/pengguna sendiri dan tidak bisa ditulis orang lain). `POCOTUI_ENV_FILE` menunjuk file
lain. Contoh lengkap ada di [`.env.example`](.env.example). Batasi akses dengan `chmod 600` dan jangan
meng-commit file ini; jika token pernah masuk Git, cabut/rotasi token tersebut.

| Variabel | Default | Keterangan |
|---|---|---|
| `APN` | kosong | Nilai awal APN pada wizard profil LTE |
| `GPS_ENABLED` / `GPS_MODEM` | `1` / `0` | Baca GPS dari ModemManager / indeks modem |
| `REDIS_URL` | `redis://127.0.0.1:6379/0` | Simpan data GPS ke Redis; kosongkan untuk mematikan |
| `GPS_REDIS_INTERVAL` / `GPS_REDIS_RETENTION_DAYS` | `60` / `30` | Interval simpan (detik) / retensi (hari) |
| `DASHBOARD_HOST` / `DASHBOARD_PORT` | `127.0.0.1` / `7890` | Bind dashboard web |
| `DASHBOARD_PASSWORD` | kosong | Wajib untuk bind selain localhost |
| `DASHBOARD_TLS_CERT` / `DASHBOARD_TLS_KEY` | kosong | Wajib untuk bind selain localhost |
| `DASHBOARD_SESSION_FILE` | `~/.pocotui_dashboard_sessions.json` | Penyimpanan token login dashboard |
| `CAPTIVE_PORT` / `CAPTIVE_PASSWORD` | `8088` / kosong | Port portal / password portal (kosong = tombol "Setuju") |
| `CAMERA_HOST` / `CAMERA_PORT` | `127.0.0.1` / `8090` | Bind server webcam |
| `CAMERA_USER` / `CAMERA_PASSWORD` | `camera` / kosong | Login viewer webcam (bisa juga diatur dari menu TUI) |
| `CAMERA_TLS_CERT`, `CAMERA_TLS_KEY` | kosong | Wajib (bersama password) untuk bind selain localhost |
| `CAMERA_DEVICE`, `CAMERA_WIDTH/HEIGHT/FPS/QUALITY`, `CAMERA_INPUT_FORMAT` | `/dev/video0`, 640×480, 8 | Parameter capture FFmpeg |
| `KIOSK_BROWSER` | otomatis | `chromium`, `chromium-browser`, `firefox`, atau `firefox-esr` |
| `KIOSK_COMPOSITOR` | otomatis | `sway` (sentuh + keyboard virtual) atau `cage` (sentuh saja) |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | kosong | Wajib untuk bot Telegram |
| `TELEGRAM_ALLOWED_USER_ID` | kosong | ID akun yang diizinkan bila bot dipakai di grup |
| `TELEGRAM_API_URL` | `https://api.telegram.org` | Local Bot API Server untuk kiriman file sampai 2 GB |
| `BOT_LLM` | `auto` | `auto` (LLM hanya bila dikonfigurasi), `off`, `on` |
| `OLLAMA_URL` / `OLLAMA_MODEL` | — | LLM lokal (Ollama) |
| `REMOTE_URL` / `LLM_MODEL` / `LLM_API_KEY` | — | LLM remote (API kompatibel OpenAI) |

Pengaturan hotspot (SSID, sandi, band, subnet, dsb.) tidak ada di `.env`; diatur dari menu TUI dan
disimpan di `/etc/pocotui/config.json` (mode 600).

## Kontrol tombol

| Tombol | Dasbor | Menu / daftar | Mengetik teks |
|---|---|---|---|
| **VOL+** | tab kiri | naik | karakter sebelumnya |
| **VOL−** | tab kanan | turun | karakter berikutnya |
| **POWER** (singkat) | buka menu | pilih / OK | ketik karakter terpilih |
| **POWER** (tahan 0,7 dtk) | nyalakan/matikan hotspot | kembali | hapus 1 karakter |
| **POWER** (tahan 3 dtk, di mode kiosk) | — | — | kembali ke TUI |

Menahan VOL+/VOL− mengulang otomatis. Saat mengetik, putar sampai `[SIMPAN]` lalu tekan POWER; ada juga
`[HAPUS]`, `[KOSONGKAN]`, `[BATAL]`. Layar mati otomatis untuk hemat baterai; tekanan pertama hanya
membangunkan layar. Lewat SSH/keyboard: panah atau `j/k`, Enter, Esc/`q`.

## Tampilan dan menu

**Tab dasbor** (layout otomatis satu kolom di portrait, dua kolom di layar ≥100 kolom):

- **Ringkasan**: status hotspot, SSID/radio/gateway/upstream, internet, CPU, suhu, RAM, baterai, disk,
  panel GPS, dan mini-map.
- **Jaringan**: mode upstream, jalur aktif, probe WiFi, profil LTE backup, ping, info modem.
- **Klien**: nama, IP, MAC, sinyal, unduh/unggah, durasi.
- **Trafik**: grafik download/upload, puncak, total sesi.
- **Peta**: posisi dan jejak GPS sesi berjalan (lokal, tanpa tile/internet).
- **Log**: log aplikasi; layar Log penuh di menu juga membaca hostapd, dnsmasq, dmesg.

**Header dan navigasi**: baris atas menampilkan chip status (hotspot, jam, baterai, jumlah klien, upstream);
chip yang tidak muat dibuang otomatis di layar sempit. Di layar portrait bar tab ringkas (`< Klien  Trafik > 3/6`)
dan petunjuk tombol di bawah memendek otomatis. Menu dikelompokkan per bagian dan item yang dipilih punya
satu baris penjelasan di bawah layar.

**Menu utama**:

| Menu | Isi |
|---|---|
| Hotspot | Nyala/mati/restart, tampilkan kredensial, kode QR WiFi, info koneksi |
| Klien | Kick, blokir, daftar blokir |
| Inbox SMS | SMS masuk di modem (jumlah pesan baru tampil di menu), baca, hapus |
| Jaringan | Interface upstream, wizard upstream Wi-Fi, LTE backup, NAT, DNS klien, subnet, tes ping, daftar interface |
| Pengaturan > Hotspot / WiFi | SSID, sandi, band/channel, negara, maks klien, Mode AP, kunci BSSID, **captive portal** |
| Pengaturan > Tampilan & daya | Kecerahan, timeout layar, tema, ASCII/Unicode, interval data, **margin atas** (default 2 baris), profil CPU |
| Monitoring & layanan | Snort, Suricata, LTE, GPS (peta terminal penuh + zoom), web dashboard, webcam |
| Log | Log aplikasi dan layanan |
| Sistem | Hotspot otomatis, AP idle, shutdown baterai, eco otomatis, info perangkat, **update POCO-TUI**, **mode kiosk**, keluar, reboot, matikan, reset |
| Update POCO-TUI | Cek update, update sekarang, mulai ulang TUI ke versi baru, riwayat update (juga ada di menu utama) |
| Bantuan | Peta tombol |

Perubahan pengaturan radio berlaku setelah *Restart hotspot* (ada pengingat di layar); captive portal
langsung me-restart hotspot yang sedang menyala.

**Profil CPU**: **Eco** membatasi frekuensi maksimum tiap policy ke sekitar 60% dan memilih governor hemat
daya; **Balanced** mengembalikan governor dan batas awal; **Performance** memakai governor `performance` dan
melepas pembatas. **Eco otomatis saat baterai ≤20%** aktif saat discharging dan kembali saat charger terpasang.
Kontrol CPU butuh akses tulis ke cpufreq (jalankan TUI sebagai root).

## Fitur lanjutan

### Multi-guna: smart router, server & NAS, monitoring

Menu > **Multi-guna** (juga di dashboard web > Pengaturan > Multi-guna):

| Bagian | Fitur |
|---|---|
| Smart router | **Blokir iklan & pelacak** lewat DNS hotspot (daftar StevenBlack, perbarui kapan saja); **batas kecepatan per klien** (unduh & unggah, 256 kbps sampai 10 Mbps, memakai `tc`) |
| Server & NAS | App sekali-klik di podman: File share web (port 8081), Samba `\\IP-HP\Data`, Syncthing (backup/sinkron, 8384), Jellyfin (8096), Home Assistant (8123), Uptime Kuma (3001). Semua berbagi folder `/var/lib/pocotui/share`; data app di `/var/lib/pocotui/apps` dan tidak ikut terhapus saat app dihapus |
| Monitoring | Pemakaian data harian/bulanan dari interface upstream, kuota bulanan, **notifikasi Telegram** (hotspot error, perangkat baru, kuota 80%/100%, update terpasang) |
| Akses jarak jauh | **Tailscale**: bekerja walau LTE di belakang CGNAT, tanpa port forward; bisa dijadikan exit node |

Paket `tc` (iproute2-tc), `podman`, dan `tailscale` dipasang otomatis oleh `install.sh` dan oleh update; bila masih
kurang, TUI menawarkan pemasangan saat fitur dibuka. Bot Telegram: `/usage`, `/apps`, `/remote`.

### Terminal web di kiosk

Mode kiosk punya tab **💻 Terminal**: terminal penuh (ttyd) di layar HP, dengan keyboard virtual (VOL+). Terminal hanya
mendengarkan di 127.0.0.1 (tidak terjangkau dari jaringan) dan dibuka lewat `login`, jadi tetap perlu user & sandi HP;
untuk root pakai `sudo`/`doas` setelah login. `ttyd` dipasang bersama paket kiosk dan saat update.

### Kamera & peta GPS di kiosk

- Tab **📷 Kamera**: nyalakan/matikan server kamera dan lihat live langsung di layar HP, lalu simpan foto. Dashboard
  membaca stream memakai user/sandi webcam, jadi tidak ada login kamera terpisah. Banyak viewer bisa menonton bersamaan.
- Tab **🗺️ Peta** (juga dashboard > Monitor > GPS & Peta): peta OpenStreetMap dengan lintasan dan posisi GPS. Tile yang
  pernah tampil **disimpan di HP** (`/var/lib/pocotui/tiles`) dan dipakai lagi saat offline; tombol **Simpan peta
  sekitar** mengunduh area 1/2/5/10/25/50 km (radius besar memakai zoom lebih rendah: 50 km = zoom 8–13, ±650 tile) untuk perjalanan tanpa sinyal. Opsi `.env`: `MAP_TILE_URL`,
  `MAP_ONLINE=0` (hanya cache), `MAP_CACHE_MB` (default 300), `MAP_TILE_DIR`.

### Perawatan & keamanan

Menu > Multi-guna > **Perawatan & keamanan** (juga dashboard > Pengaturan > Multi-guna):

- **Batas pengisian baterai** (60/70/80/85/90%): HP yang dicolok terus berhenti mengisi di batas itu dan lanjut
  mengisi saat turun 5%. Memakai `charge_control_end_threshold`, `charge_behaviour`, atau `input_suspend` sesuai
  dukungan kernel; bila tidak ada, ditampilkan "tidak didukung". **Kesehatan baterai**: kapasitas vs desain, siklus, suhu.
- **Perangkat asing**: MAC baru yang belum dikenal memicu notifikasi Telegram dengan tombol **✅ Izinkan / ⛔ Blokir**.
  Perangkat yang tersambung saat fitur pertama aktif dianggap milik sendiri; kelola di "Perangkat dikenal".
- **Perintah lewat SMS** (berguna saat tanpa internet): kirim `POCO <PIN> STATUS` ke nomor SIM HP. Perintah: `STATUS`,
  `HOTSPOT ON`, `HOTSPOT OFF`, `LOKASI`, `REBOOT`, `BANTUAN`. Wajib PIN (TUI/dashboard atau `SMS_COMMAND_PIN` di `.env`),
  opsional dibatasi ke nomor pemilik (`SMS_OWNER`). Balasan lewat SMS; SMS berisi PIN dihapus dari modem.

### Kamera HP (libcamera) & tampilan jarak jauh

Kamera Poco F1 (Qualcomm CAMSS) di kernel mainline umumnya tidak bisa dibaca langsung lewat V4L2/ffmpeg
(`VIDIOC_STREAMON: Broken pipe`); server kamera kini otomatis mencoba **V4L2 lalu libcamera** (GStreamer
`libcamerasrc`) dan mengingat yang berhasil. Paksa dengan `CAMERA_BACKEND=v4l2|libcamera`, pilih kamera dengan
`CAMERA_LIBCAMERA_NAME`. Paket `gstreamer-tools gst-plugins-good libcamera-gstreamer` dipasang otomatis.

**Gambar magenta bergaris** = data RAW sensor (Bayer) tanpa ISP, terjadi bila kamera HP dibaca lewat V4L2 langsung.
Mode otomatis kini mencoba **libcamera lebih dulu** (Soft ISP mengolah warna); bila plugin belum ada, dashboard
menampilkan tombol **Pasang libcamera**. Di dashboard (Webcam) dan kiosk (📷 Kamera) ada **⟳ Putar 90°** (portrait),
**⇋ Cermin**, dan **🎛️ Atur gambar**: rotasi, resolusi (320x240 s.d. 1920x1080), backend, kecerahan, kontras, dan
saturasi. Perubahan langsung diterapkan (kamera dimulai ulang). Juga tersedia di TUI (Webcam: Rotasi, Resolusi, Backend).

**Kamera depan/belakang, FPS, kualitas**: di Atur gambar (daftar kamera dari `cam -l`, paket `libcamera-tools`).

**Mode CCTV (deteksi gerakan)** — dashboard Webcam / kiosk 📷 Kamera / Telegram `/cctv on|off`: kamera tetap menyala,
frame dibandingkan dengan latar (Pillow, 64x48); setiap gerakan difoto, disimpan di `/var/lib/pocotui/cctv/TANGGAL/`
(7 hari, maks. 500 MB) dan dikirim ke Telegram (jeda 60 detik). Sensitivitas rendah/sedang/tinggi; galeri rekaman di
dashboard/kiosk, `/rekaman` mengirim foto terakhir. Mode CCTV menyala lagi otomatis setelah reboot. Lebih boros baterai.

Mengganti user/sandi webcam (TUI atau dashboard) langsung memulai ulang server kamera yang sedang berjalan, jadi sandi
baru langsung berlaku. Login langsung ke port kamera (`http://IP-HP:8090`) hanya bisa dari perangkat lain bila
`CAMERA_HOST` diatur ke alamat jaringan beserta `CAMERA_TLS_CERT`/`CAMERA_TLS_KEY`; tanpa itu server kamera hanya di
127.0.0.1 dan aksesnya lewat dashboard.

Melihat kamera dari jauh tanpa membuka port kamera:
- **Dashboard web** > Pengaturan > Webcam (dan tab 📷 Kamera di kiosk): live view lewat dashboard, ikut login/TLS
  dashboard; bisa dibuka lewat Tailscale.
- **Telegram**: `/foto` mengirim foto (kamera dinyalakan sebentar bila mati), `/kamera on|off`.

### Volume

Atur volume speaker/headset dari TUI (Pengaturan > Tampilan & daya > Volume), dashboard (Sistem & daya), kiosk (Layar &
daya dan tab Media), atau Telegram (`/volume 70`, `/volume up|down`, `/mute`, `/unmute`). Memakai PipeWire (`wpctl`),
PulseAudio (`pactl`), atau ALSA (`amixer`; kontrol bisa dipaksa dengan `ALSA_CONTROL` / `ALSA_CARD` di `.env`).
Tombol **−10 / Bisu / +10** dan **Output suara** (Speaker, Headphone, Earpiece, Bluetooth, HDMI — dari port/sink
PipeWire/PulseAudio) tersedia di Beranda kiosk, tab Layar & daya, tab Media, dan dashboard > Sistem & daya.

### Update macet ("update lain sedang berjalan")

`update.sh` kini dibatasi 25 menit total (`timeout`), `git fetch` 3 menit, dan setiap pemasangan paket 10 menit. PID
pemegang kunci dicatat; kunci dari proses yang sudah mati atau > 30 menit dianggap basi dan proses update lamanya
dihentikan otomatis. Paket opsional yang gagal dipasang tidak dicoba lagi selama 24 jam. TUI menjalankan updater di
process group sendiri sehingga tidak ikut macet. Manual: Menu > Update POCO-TUI > **Hentikan update yang macet**
(juga di dashboard > Update).

### Watchdog: restart otomatis bila hang

Service `pocotui-watchdog` (dipasang & diaktifkan otomatis oleh `install.sh` dan update) memeriksa tiap 30 detik:

| Komponen | Cara cek | Tindakan |
|---|---|---|
| TUI | `ping` lewat kanal kontrol, dijawab thread utama | 3x tidak menjawab (~90 dtk) → proses dihentikan, inittab/systemd menjalankannya lagi; hotspot tetap jalan dan diadopsi ulang |
| Dashboard web | `/_stcore/health` | 3x gagal → service dashboard dimulai ulang |
| Bot Telegram | heartbeat loop polling | > 3 menit tidak diperbarui atau proses mati → bot dijalankan ulang |

Maksimal 3 restart per jam per komponen (cegah loop). Setiap tindakan dicatat di `/var/log/pocotui-watchdog.log` dan
dikirim ke Telegram. TUI yang dijalankan manual dari SSH tidak dihentikan (tidak akan hidup lagi sendiri).

### Pintasan aplikasi web di kiosk

Beranda kiosk punya grid **Aplikasi web** (YouTube, Google, WhatsApp, Maps, Spotify, Gmail, Wikipedia, Netflix);
tambah/hapus lewat **✏️ Kelola pintasan** (URL http/https). Di layar HP situs terbuka sebagai tab sway: ketuk judul
tab untuk kembali ke dashboard, **VOL−** menutup situs yang sedang tampil (dashboard sendiri tidak ikut tertutup).

### Bot Telegram lanjutan

| Perintah | Fungsi |
|---|---|
| `/panel` | **Panel kendali live** (satu pesan yang diperbarui): status, tombol nyala/matikan/restart hotspot, blokir iklan, CCTV, klien, QR WiFi, foto, lokasi, daya |
| `/hotspot on\|off\|restart` | Kendali hotspot lewat TUI (firewall/failover tetap dijaga TUI) |
| `/klien` | Daftar perangkat dengan tombol **✂️ Putuskan / ⛔ Blokir / 🐢 batas kecepatan** per perangkat |
| `/wifi` | Gambar **QR WiFi** + SSID/sandi |
| `/lokasi` | Lokasi GPS sebagai peta Telegram |
| `/laporan` · `/laporan 07:00` · `/laporan off` | Laporan (status, data, server, SMS belum dibaca) sekarang / **tiap hari** pada jam itu |
| `/daya` | Reboot / matikan HP dengan konfirmasi tombol (token sekali pakai, 60 detik) |

Semua tombol divalidasi ulang dan hanya untuk pemilik bot (chat/pengirim yang diizinkan).

### Mode jam di kiosk

Tab **🕒 Jam**: jam besar dengan detik, tanggal, cuaca saat ini (Open-Meteo, tanpa API key; lokasi dari GPS atau
`WEATHER_LAT`/`WEATHER_LON`), baterai, dan jumlah klien. Cocok sebagai jam meja saat HP dicolok.

### SMS: terima & kirim

Inbox, **tulis SMS baru**, **balas**, dan riwayat **terkirim** tersedia di TUI (Menu > Inbox SMS), dashboard web
(Pengaturan > SMS & LTE), tab **✉️ SMS** di kiosk, dan bot Telegram (`/sms`, `/sendsms <nomor> <pesan>`). Nomor lokal
`08…` otomatis diubah ke `+62…`. Bila notifikasi Telegram aktif (Multi-guna), **SMS masuk diteruskan ke Telegram**.
Pengiriman memakai ModemManager (`mmcli`) dan pulsa SIM.

### Media player di kiosk

Tab **🎬 Media**: putar **video** (MP4/WebM/MKV), **musik** dengan playlist (lanjut otomatis, acak, ⏮/⏭), lihat **foto**,
dan dengarkan **radio internet** (preset atau URL sendiri). File diambil dari folder bersama `/var/lib/pocotui/share`
(isi lewat File share, Samba, Syncthing, atau `scp`), `/root/Media`, dan `~/Videos`, `~/Music`, `~/Pictures`; atau atur
`MEDIA_DIRS=/path1:/path2` di `.env`. Video/musik diputar dari server lokal 127.0.0.1 (mendukung seek, bertoken), jadi
hanya di layar HP; dari perangkat lain pakai Jellyfin. Suara keluar lewat speaker/headset HP bila audio (ALSA/PipeWire)
aktif di postmarketOS.

### Paket sistem

Cari, pasang, hapus, dan upgrade paket sistem (apk di postmarketOS, apt di Debian) dari Menu > **Paket sistem**,
dashboard web > Pengaturan > Paket, atau tab **📦 Paket** di kiosk. Paket inti sistem dan POCO-TUI (kernel/firmware,
jaringan, SSH, podman, dll.) tidak bisa dihapus dari sini.

### Update otomatis berkala

Instalasi baru dari clone Git memasang auto-update secara default (timer/cron tiap jam; matikan dengan
`--no-auto-update`). TUI juga memeriksa update tiap jam sebagai cadangan bila cron tidak berjalan
(Menu > Update POCO-TUI > Update otomatis berkala). Bila update berhasil: dashboard web dan bot Telegram dimulai ulang
saat itu juga, dan TUI memulai ulang dirinya begitu tidak sibuk (hotspot tetap berjalan). Selama mode kiosk tampil,
restart TUI ditunda sampai kiosk ditutup.

### Dashboard web

Dashboard web (Streamlit) punya dua halaman. **Monitor** menampilkan ringkasan perangkat, klien, route/interface, throughput, LTE,
GPS/peta, sumber daya, profil CPU, status service, ringkasan nftables, dan webcam; refresh tiap 5 detik.
Jalankan dari Menu > Monitoring & layanan > Web dashboard, atau sebagai service.

Default hanya `127.0.0.1:7890`. Untuk akses dari perangkat lain, isi `DASHBOARD_HOST=0.0.0.0`,
`DASHBOARD_PASSWORD`, `DASHBOARD_TLS_CERT`, dan `DASHBOARD_TLS_KEY` (wizard `setup.sh` bisa membuat
sertifikat), lalu restart `pocotui-dashboard`. Bind non-localhost ditolak tanpa password dan TLS.

Login memakai token sesi acak di URL (`?auth=`), berlaku 30 hari, disimpan di server sebagai hash, dan
dicabut lewat **Keluar** atau **Keluar dari semua perangkat**. Setelah 5 password salah, login dikunci 5 menit.
Jangan membagikan URL yang berisi token. Dashboard memuat koordinat GPS; jangan membukanya ke internet publik.

**Pengaturan dari web.** Halaman **⚙️ Pengaturan** bisa mengelola hampir semua yang ada di menu TUI. Pilih
bagian di baris pilihan; bagian yang dipilih tetap terbuka setelah menekan tombol, dan hanya bagian itu yang
dimuat (mis. `mmcli` hanya dipanggil saat bagian SMS & LTE dibuka):

| Tab | Isi |
|---|---|
| (atas) | Status hotspot, tombol Nyalakan / Matikan / Restart, "Terapkan sekarang" bila perubahan butuh restart |
| WiFi | SSID, kata sandi (atau WiFi terbuka), band, channel, maks. klien, kode negara, sembunyikan SSID, mode AP, captive portal |
| Jaringan | DNS klien, interface upstream, subnet, NAT |
| Klien | Putuskan / blokir klien yang terhubung, buka blokir |
| Sistem & daya | Profil CPU, eco otomatis, shutdown baterai, AP idle, hotspot otomatis, kecerahan/timeout/tema layar HP |
| SMS & LTE | Status modem (status, teknologi, sinyal, operator), inbox SMS: baca, tandai dibaca, hapus |
| Sistem & daya | (lanjutan) Mulai ulang TUI; reboot / matikan perangkat dengan konfirmasi |
| Webcam | Username dan password viewer |
| Update | Versi terpasang, cek update, update sekarang, riwayat update |
| Log | Log TUI langsung (terbaru di atas) dengan penyaring kata kunci |

Perubahan dikirim ke POCO-TUI lewat kanal kontrol lokal (`/run/pocotui/control.sock`, hanya root), lalu
TUI memvalidasinya dengan aturan yang sama seperti menu dan menerapkannya; kesalahan ditampilkan per kolom.
Karena itu **TUI harus sedang berjalan** (mis. `--autostart`). Halaman ini hanya aktif bila
`DASHBOARD_PASSWORD` diatur, agar hotspot tidak bisa diubah tanpa login. Kata sandi WiFi dan webcam tidak
pernah ditampilkan, hanya bisa diganti. Setiap perubahan dari web tercatat di Log TUI.

### Mode kiosk (dashboard layar penuh)

Menu **Sistem > Mode kiosk** menutup TUI dan menampilkan dashboard web layar penuh di layar HP. Hotspot tetap
berjalan. Kiosk membuka tampilan khusus layar sentuh (`?view=kiosk`): kartu status hotspot dengan tombol
besar Nyalakan/Matikan, kartu klien/baterai/upstream/sinyal LTE, daftar perangkat terhubung, dan **QR gabung
WiFi** (dibuat dengan `qrencode`; kata sandi tersembunyi sampai disentuh). Tombol **Dashboard lengkap**
beralih ke dashboard biasa. Tombol fisik diambil alih sejak awal sehingga POWER tidak memicu suspend/poweroff; layar sentuh
tidak pernah diambil alih.

| Di mode kiosk | Fungsi |
|---|---|
| Sentuh layar | Ketuk, gulir, dan pilih seperti biasa |
| Sentuh kolom teks | Keyboard virtual (`wvkbd`) muncul otomatis |
| **VOL+** | Buka/tutup keyboard virtual secara manual |
| **Tahan POWER ~3 detik** | Kembali ke TUI |

- Compositor: **`sway`** (disarankan: layar sentuh + keyboard virtual) atau `cage` sebagai cadangan (layar
  sentuh saja; `cage` tidak mendukung layer-shell sehingga keyboard virtual tidak bisa tampil). Pilih manual
  dengan `KIOSK_COMPOSITOR=sway|cage`.
- Paket (`sway`, `wvkbd-mobintl`, `chromium`, `font-noto`, `seatd`) ditawarkan untuk dipasang otomatis saat
  pertama kali memilih mode kiosk, atau pasang manual: `sudo ./install.sh --kiosk`. Pemasangan kiosk yang
  sudah ada dilengkapi otomatis oleh `install.sh --update`/auto-update.
- Login dashboard dilakukan otomatis dengan token sementara yang dicabut saat keluar dari kiosk.
- `cage`/`sway` memakai seat dari seatd (lewat `seatd-launch` bila service seatd tidak berjalan).
- Auto-update ditunda selama kiosk tampil. Log: `/run/pocotui/kiosk.log` (termasuk daftar perangkat input
  dan mana yang terdeteksi sebagai layar sentuh).

### USB installer disk (ISO)

HP bisa menjadi **flashdisk/CD-ROM berisi file ISO** untuk boot installer OS di PC (seperti DriveDroid),
memakai Linux USB gadget (`configfs`, fungsi `mass_storage`).

1. Taruh file `.iso`/`.img` di `/var/lib/pocotui/iso` (atau `/root/iso`, `/home/*/iso`; ubah dengan
   `ISO_DIR`), mis. `scp file.iso root@<IP-HP>:/var/lib/pocotui/iso/`, atau unduh lewat bot Telegram:
   `/iso <url> [nama.iso] [sha256]`.
2. Menu **USB installer (ISO)** (atau dashboard web > Pengaturan > USB installer) > pilih ISO dan mode:
   - **USB disk**: untuk ISO "hybrid" modern (Ubuntu, Fedora, Debian, ...) dan boot UEFI. Disarankan.
   - **CD-ROM** (`cdrom=1`): untuk ISO klasik/installer lama.
3. Colokkan HP ke PC lalu boot dari USB. ISO selalu hanya-baca. Ganti ISO dengan mode yang sama tanpa
   memutus USB; **Lepas dari USB** untuk mengakhiri.

Bila sudah ada gadget USB aktif (mis. jaringan USB postmarketOS untuk SSH lewat kabel), fungsi
`mass_storage` ditambahkan ke gadget itu; jaringan USB terputus sebentar saat ISO dipasang/dilepas. Bila
belum ada, POCO-TUI membuat gadget sendiri. Butuh kernel dengan `libcomposite` dan `usb_f_mass_storage`.

**Unduh ISO lewat Telegram**, dua cara:

- **Link**: `/iso <url> [nama.iso] [sha256]`. HP mengunduh langsung dari URL; cocok untuk ISO besar.
- **Kirim file** `.iso`/`.img` ke chat bot (caption opsional berisi SHA-256). Bot API resmi Telegram hanya
  mengizinkan bot mengunduh file **sampai 20 MB**. Untuk file sampai **2 GB**, jalankan
  [Local Bot API Server](https://github.com/tdlib/telegram-bot-api) (`telegram-bot-api --local`) dan atur
  `TELEGRAM_API_URL` (mis. `http://127.0.0.1:8081`); bot lalu menyalin file langsung dari disk server itu.
  File yang terlalu besar ditolak dengan penjelasan pilihannya.
 Perintah lain: `/iso list`, `/iso status`, `/iso batal`,
`/iso hapus <nama.iso>`. Unduhan disimpan sebagai `.part` dan baru dipindahkan bila lengkap (dan
checksum cocok); ruang kosong diperiksa sebelum mulai.

### Keyboard & mouse USB

HP bisa tampil di PC sebagai **keyboard dan mouse USB** standar (HID boot protocol: berfungsi tanpa driver,
termasuk di BIOS/UEFI), memakai USB gadget yang sama dengan USB installer (keduanya bisa aktif bersamaan).

- **Aktifkan**: Menu **Keyboard & mouse USB** di TUI, atau dashboard web > Pengaturan > Keyboard & mouse.
- **Dashboard web**: ketik teks (opsional tekan Enter), tombol khusus (Esc, Tab, Enter, panah, F2/F8/F10/F11/F12,
  Ctrl+Alt+Del, Alt+Tab, Alt+F4, Win, ...), kombinasi bebas (`ctrl+shift+esc`, `win+r`), mouse dengan tombol
  arah + langkah, klik kiri/kanan/ganda, dan scroll.
- **TUI**: ketik teks dengan tombol HP dan tombol cepat (Enter, Esc, Ctrl+Alt+Del, panah, F2, F12, Del).
- **Bot Telegram**: `/type <teks>`, `/key <kombinasi>`, `/mouse <dx> <dy>`, `/mouse click [right] [double]`.

Teks dikirim dengan tata letak keyboard US; karakter di luar tata letak itu ditolak. Jaringan USB (SSH lewat
kabel) putus sebentar saat fitur ini diaktifkan/dimatikan.

### Captive portal

Pengaturan > Hotspot / WiFi > **Captive portal** membuat klien harus login dulu sebelum mendapat internet.
Saat hotspot aktif, POCO-TUI menjalankan `captive_portal.py` di IP gateway, port `CAPTIVE_PORT` (8088).

- HTTP (port 80) dari klien yang belum login dialihkan ke portal; forwarding lainnya diblokir. DNS tetap
  normal agar deteksi captive portal di HP/laptop bekerja.
- Setelah login, IP klien diizinkan selama 12 jam (nftables dan iptables).
- `CAPTIVE_PASSWORD` mewajibkan password; jika kosong klien cukup menekan **Setuju**. Gunakan password yang
  berbeda dari password dashboard. Setelah 5 percobaan salah, IP tersebut dikunci 60 detik.
- Situs HTTPS tidak bisa dialihkan; buka situs `http://` jika halaman login tidak muncul otomatis.

### Bot Telegram

Isi `TELEGRAM_BOT_TOKEN` dan `TELEGRAM_CHAT_ID`, lalu jalankan `sudo telegram-bot` (atau
`python3 telegram_bot.py` dari source). Bot hanya menerima perintah dari chat pribadi pemilik; untuk grup,
atur `TELEGRAM_ALLOWED_USER_ID`.

**Menu tombol (inline keyboard)**: kirim `/menu` (atau `/start`) untuk menu bertombol: Status, Klien, LTE, SMS,
ISO, Keyboard & mouse (Esc/Tab/Enter, panah, Ctrl+Alt+Del, F2/F8/F10/F12, gerak & klik mouse), Scan WiFi,
Container, mode LLM, dan Bantuan. Tombol keyboard/mouse dan LLM membalas dengan notifikasi singkat agar chat
tidak penuh; hasil lain dikirim sebagai pesan dengan tombol **☰ Menu**. Tombol hanya menjalankan perintah yang
ada di menu, dengan pemeriksaan izin yang sama seperti pesan teks. Daftar perintah juga muncul di menu "/" Telegram.

| Perintah | Fungsi |
|---|---|
| `/menu` | Menu tombol |
| `/status` | Baterai, suhu, load, RAM, IP, internet |
| `/hotspot clients` | Klien yang terhubung |
| `/lte`, `/sms` | Status modem, daftar SMS |
| `/wifiscan`, `/btscan`, `/blescan` | Pindai WiFi / Bluetooth |
| `/containers`, `/docker ps [-a] \| images \| stats --no-stream` | Container (baca-saja) |
| `/type <teks>`, `/key <tombol>`, `/mouse <dx> <dy>` / `/mouse click [right] [double]` | Kendalikan PC lewat keyboard & mouse USB |
| `/iso <url> [nama.iso] [sha256]` | Unduh ISO ke HP untuk USB installer; `/iso list`, `status`, `batal`, `hapus` |
| `/ask <pertanyaan>` | Tanya (lokal dulu bila LLM mati) |
| `/llm [on\|off\|auto]` | Lihat/ubah mode LLM sampai bot dimulai ulang |

Bot **tidak bergantung pada LLM**: pertanyaan umum (baterai, suhu, internet, klien, LTE, IP, RAM, status)
dijawab langsung dari data perangkat. LLM hanya dipakai untuk pertanyaan lain; jika tidak bisa dihubungi,
bot membalas dengan status perangkat. Peringatan internet putus/pulih dan baterai lemah (sekali per
pengosongan) dikirim otomatis. Kontrol hotspot lewat Telegram sengaja dinonaktifkan.

### GPS dan Redis

`GPS_ENABLED=1` membaca lokasi dari ModemManager (`GPS_ENABLED=0` mencegah TUI mengaktifkan/membaca GPS;
tidak mematikan GNSS global). Sumber lokasi modem diaktifkan ulang tiap 5 menit agar pulih setelah modem reset.
Pembacaan berjalan di latar belakang sehingga TUI tetap responsif.

Dengan `REDIS_URL`, setiap `GPS_REDIS_INTERVAL` detik POCO-TUI menyimpan respons mentah `mmcli --location-get`
(termasuk saat belum fix), hasil parsing bila fix valid, serta konteks baterai, suhu, upstream, status hotspot,
dan jumlah klien ke Redis Stream `pocotui:location` dan key `pocotui:location:latest`. Data lebih tua dari
`GPS_REDIS_RETENTION_DAYS` dipangkas (Redis ≥6.2; versi lama hanya dibatasi ~50.000 record). `rediss://` dan
kredensial URL didukung. Installer standar memasang Redis lokal. Gangguan Redis tidak menghentikan TUI; retry
bertingkat sampai 15 menit. Data lokasi sensitif: jangan mengekspos port Redis ke internet.

### Webcam / CCTV portabel

Menu > Monitoring & layanan > **Webcam / CCTV > Jalankan camera stream** menyalakan server MJPEG on-demand
dari kamera V4L2 (FFmpeg). Capture hanya berjalan selama ada viewer (satu tangkapan dibagi ke banyak viewer), tanpa rekaman. Default hanya
`127.0.0.1`; akses jaringan butuh `CAMERA_HOST=0.0.0.0`, password, dan sertifikat TLS.
Username dan password viewer diatur di menu **Webcam / CCTV > Username viewer / Password viewer**
(disimpan di `config.json` dan menimpa `CAMERA_USER`/`CAMERA_PASSWORD` di `.env`; server yang sedang jalan
dimulai ulang agar langsung berlaku). **Hapus kredensial TUI** kembali memakai nilai `.env`. Log:
`/run/pocotui/camera.log`. Pada kernel Poco F1 yang pernah diuji, `/dev/video0` gagal dengan
`VIDIOC_STREAMON: Broken pipe`; streaming nyata bergantung pada driver/media pipeline kernel.

### Auto-update dari Git

```sh
sudo ./install.sh --auto-update      # atau jawab "y" di wizard setup.sh
sudo pocotui-update --check          # cek apakah ada update
sudo pocotui-update                  # perbarui sekarang
sudo ./install.sh --no-auto-update   # matikan
```

Dari layar HP: Menu > **Update POCO-TUI** > **Cek update** atau **Update sekarang** (dengan konfirmasi).
Setelah update terpasang, TUI **dimulai ulang otomatis** ke versi baru (hotspot tetap berjalan).
**Riwayat update** menampilkan isi log update.

Auto-update memakai salinan source terpisah di `/opt/pocotui` milik root, di-clone dari remote `origin`
lewat HTTPS (remote SSH otomatis diubah ke HTTPS; repo privat butuh akses HTTPS). Akun biasa tidak bisa
menyisipkan kode yang dijalankan root: update ditolak bila repo bisa ditulis akun lain, dan hook git tidak
dijalankan. Tiap jam (systemd timer, atau cron `/etc/periodic/hourly` di Alpine/postmarketOS) `update.sh`
menjalankan `git fetch`, lalu fast-forward dan `install.sh --update` bila ada commit baru. Update dilewati
bila ada perubahan lokal, riwayat bercabang, atau mode kiosk sedang tampil. Log: `/var/log/pocotui-update.log`.

## Cara kerja hotspot

1. **Interface WiFi induk tidak disentuh.** Dibuat interface virtual `ap0`
   (`iw dev <wifi> interface add ap0 type __ap`, MAC berbeda) dengan IP gateway (default `192.168.50.1/24`).
   Saat hotspot dimatikan hanya `ap0` yang dihapus. Mode AP langsung di interface induk tersedia di
   Pengaturan > Hotspot / WiFi > Mode AP.
2. `hostapd` membuat AP di `ap0` (WPA2-PSK CCMP, atau terbuka bila sandi kosong).
3. `dnsmasq` memberi DHCP (`.10–.110`) dan DNS (upstream Cloudflare/Google/Quad9/AdGuard, pilih di menu).
4. `ip_forward=1` dan firewall **nftables diprioritaskan** (iptables hanya bila `nft` tidak ada):
   - Tabel `ip pocotui` memuat NAT `postrouting` (masquerade dibatasi ke subnet hotspot dan interface egress),
     serta chain captive portal (`prerouting` redirect HTTP dan `forward` drop) bila captive portal aktif.
   - Aturan filter bertanda `comment "pocotui"` ditambahkan ke chain `inet filter input/forward`; tabel dan
     chain tersebut dibuat bila belum ada. Hanya aturan bertanda yang dihapus saat stop.
   - Forward dibatasi ke upstream terpilih (atau semua interface non-AP pada mode auto); bila NAT dimatikan,
     forwarding dari klien dijatuhkan (nftables dan iptables).
5. Trafik dari subnet klien diarahkan dengan `ip rule` prioritas `100` ke tabel route `202`, sebelum rule
   policy lain (mis. Tailscale); monitor memperbarui default route tabel itu saat failover. Saat hotspot
   dimatikan, rule/rute POCO-TUI dihapus dan `ip_forward` dikembalikan, juga setelah TUI di-restart
   (status disimpan di `/run/pocotui/state.json`).

**Upstream auto** memprioritaskan WiFi yang tersambung, punya default route, dan lolos probe internet
(ping `1.1.1.1` tiap 20 detik), lalu LTE aktif, lalu rute lain. Wizard WiFi menjeda AP (dengan konfirmasi),
memindai SSID, lalu menyimpan jaringan sebagai profil NetworkManager (sandi disimpan NetworkManager, dikirim
lewat stdin sehingga tidak terlihat di daftar proses). Pilihan **Smart** mempertahankan koneksi saat trafik
tinggi atau sinyal masih dekat yang terbaik. **Kunci BSSID upstream WiFi** (default aktif) mencegah roaming
yang memicu perpindahan channel. LTE backup dinyalakan saat WiFi tidak tersedia atau gagal probe dan dimatikan
saat WiFi pulih. Interface LTE berbeda antar-kernel (`rmnet_data0`, `rmnet_ipa0`, `wwan0`, ...).

**Otomasi daya**: shutdown baterai hanya pada perangkat nyata saat `Discharging`, ≤15%, tanpa charger,
bertahan 30 detik, lalu countdown 30 detik (dibatalkan bila charger tersambung). AP idle mati setelah 30
menit tanpa klien. Keduanya bisa diubah di Menu > Sistem; mode `--demo` tidak menjalankannya.

## Batasan `ap0` (AP + klien di satu chip)

- WiFi Poco F1 (WCN3990/ath10k) hanya punya **satu radio**: bila interface induk tersambung ke WiFi lain,
  `ap0` dipaksa memakai channel/band yang sama. Panel Radio menampilkan "(ikut wlan0)".
- Wizard WiFi meminta izin menjeda hotspot sebelum scan; klien terputus selama jeda. Bila upstream berpindah
  channel saat hotspot hidup, TUI hanya mencatat peringatan dan tidak me-restart AP otomatis.
- Jika `iw ... interface add` ditolak driver, pilih Mode AP > "wlan0 langsung" (wlan0 akan terputus dari
  WiFi lain). Interface `ap0` sisa versi lama dibersihkan otomatis tanpa menyentuh `wlan0`.

## Pemecahan masalah

| Gejala | Yang dicek |
|---|---|
| Tombol tidak bereaksi | Menu > Sistem > Info perangkat (baris *Tombol*); `sudo evtest`; coba `pocotui --no-grab` |
| POWER mematikan perangkat | TUI/kiosk mengambil alih tombol saat berjalan; di luar itu perilaku normal kembali. Tahan ±10 dtk = hard reset PMIC |
| WiFi tidak terdeteksi | Pengaturan > Hotspot / WiFi > Interface WiFi induk; Info perangkat (WiFi/rfkill); `rfkill list wifi`, `iw dev` |
| "AP tidak naik" / hostapd gagal | Log > hostapd: kode negara/channel (coba 1/6/11 atau 2.4 GHz), driver AP+STA, interface salah |
| dnsmasq gagal | Port 53 dipakai layanan lain (`systemd-resolved`, dnsmasq sistem) |
| Klien dapat IP tapi tanpa internet | Baris *Upstream* & *Internet* di Ringkasan; upstream harus punya default route; captive portal aktif? |
| LTE tidak jadi backup | Upstream `auto`, profil GSM + APN di Jaringan > LTE backup, ModemManager & layanan data aktif |
| Pesan error tidak terlihat | Pesan juga tercatat di tab Log |
| Login dashboard kembali ke form | Pastikan `DASHBOARD_SESSION_FILE` bisa ditulis (atau biarkan default) |
| Mode kiosk tidak mau masuk | Menu menyebut paket yang kurang; `sudo ./install.sh --kiosk`; lihat `/run/pocotui/kiosk.log` |
| Kiosk: `No backend was able to open a seat` | Pasang seatd: `apk add seatd` (kiosk memakai `seatd-launch`; logind hanya dipakai dari sesi login) |
| Kiosk: layar sentuh/keyboard tidak jalan | Pakai `sway` + `wvkbd-mobintl` (`sudo ./install.sh --update` melengkapinya); cek daftar input di `/run/pocotui/kiosk.log` |
| Auto-update tidak jalan | `sudo pocotui-update --check`; `/var/log/pocotui-update.log`; pasang ulang `--auto-update` |
| Redis `Connection refused` | `rc-service redis status` / `systemctl status redis-server`, cek `REDIS_URL` |
| Font terlalu kecil/besar | Ubah daftar font di `pocotui-tty`; karakter aneh: Pengaturan > Tampilan & daya > ASCII atau `--ascii` |
| Bentrok dengan UI grafis | Pakai UI `console` atau matikan display manager (`rc-update del tinydm`) |

## Catatan keamanan

- Program mengubah jaringan dan firewall sebagai root. WPA2 + sandi acak aman untuk penggunaan pribadi;
  jangan membuka hotspot tanpa sandi kecuali sengaja. Blokir klien memakai ACL MAC hostapd (bisa dipalsukan).
- `.env`, `config.json`, `hostapd.conf`, dan file sesi dashboard dibuat dengan izin 600. Jangan membagikan
  URL dashboard yang berisi token.
- Dashboard dan webcam hanya bisa dibuka ke jaringan dengan password + TLS. Jangan membukanya ke internet publik.
- Auto-update hanya menjalankan kode dari `/opt/pocotui` milik root.
