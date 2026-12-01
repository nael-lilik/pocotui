# Tutorial POCO-TUI

Panduan langkah demi langkah dari HP kosong sampai hotspot gateway yang berjalan sendiri. Setiap bagian
bisa dibaca terpisah; referensi lengkap ada di [README](../README.md).

1. [Coba dulu di PC](#1-coba-dulu-di-pc)
2. [Pasang di perangkat](#2-pasang-di-perangkat)
3. [Menyalakan hotspot pertama](#3-menyalakan-hotspot-pertama)
4. [Upstream internet: WiFi dan LTE backup](#4-upstream-internet-wifi-dan-lte-backup)
5. [Membagikan hotspot ke orang lain](#5-membagikan-hotspot-ke-orang-lain)
6. [Dashboard web dari laptop/HP lain](#6-dashboard-web-dari-laptophp-lain)
7. [Mode kiosk di layar HP](#7-mode-kiosk-di-layar-hp)
8. [Captive portal untuk tamu](#8-captive-portal-untuk-tamu)
9. [Bot Telegram](#9-bot-telegram)
10. [Auto-update dan perawatan](#10-auto-update-dan-perawatan)
11. [Jika ada masalah](#11-jika-ada-masalah)

---

## 1. Coba dulu di PC

Mode demo memakai data simulasi dan tidak mengubah apa pun di sistem. Cocok untuk belajar tombol dan menu.

```sh
git clone https://github.com/nael-lilik/pocotui.git
cd pocotui
./pocotui.py --demo
```

Di PC, tombol HP diganti keyboard:

| HP | Keyboard |
|---|---|
| VOL+ / VOL− | panah atas/bawah atau `k` / `j` |
| POWER singkat | Enter |
| POWER tahan | Esc atau `q` |

Coba: Enter untuk membuka menu, pilih **Hotspot > Nyalakan hotspot**, lalu Esc untuk kembali dan lihat tab
**Ringkasan** berubah.

## 2. Pasang di perangkat

Kebutuhan: Poco F1 (atau perangkat Linux lain) dengan postmarketOS/Alpine atau Debian, akses root, dan
koneksi internet untuk memasang paket. Lakukan lewat SSH atau keyboard USB.

```sh
git clone https://github.com/nael-lilik/pocotui.git
cd pocotui
sudo ./setup.sh -- --autostart
```

Wizard akan bertanya:

| Pertanyaan | Saran |
|---|---|
| APN operator | Isi APN kartu SIM Anda (mis. `internet`), atau kosongkan |
| Aktifkan GPS | `1` jika modem punya GPS dan Anda ingin peta/log lokasi |
| Password dashboard | Tekan Enter untuk password acak (catat di akhir) |
| Akses dari perangkat lain | `y` jika ingin membuka dashboard dari laptop; sertifikat TLS dibuat otomatis |
| Password captive portal | `n` dulu; bisa diatur nanti |
| Bot Telegram | `n` dulu; lihat bagian 9 |
| Auto-update | `y` agar perangkat memperbarui dirinya tiap jam (lihat bagian 10) |

`-- --autostart` membuat TUI tampil otomatis di layar HP setiap boot. Setelah selesai, reboot atau jalankan
langsung:

```sh
sudo pocotui-tty      # di layar HP
sudo pocotui          # lewat SSH
```

> Jika memakai UI grafis (phosh/sxmo), matikan dulu agar tidak berebut layar:
> `sudo rc-update del tinydm`.

## 3. Menyalakan hotspot pertama

1. Di dasbor, **tahan POWER** (±1 detik) untuk menyalakan hotspot. Atau buka menu (POWER singkat) >
   **Hotspot > Nyalakan hotspot**.
2. Tunggu status di kanan atas berubah menjadi **● AKTIF**.
3. Buka **Hotspot > Tampilkan kredensial** untuk melihat SSID dan sandi. Sandi acak 10 karakter dibuat otomatis
   saat start pertama.
4. Sambungkan HP/laptop lain ke SSID tersebut. Klien muncul di tab **Klien**.

Ingin mengganti nama/sandi? **Pengaturan > Hotspot / WiFi > SSID (nama WiFi)** atau **Kata sandi**. Mengetik dengan tombol:
VOL+/VOL− memilih karakter, POWER singkat mengetik, tahan POWER menghapus, lalu pilih `[SIMPAN]`. Setelah
itu pilih **Terapkan (restart hotspot)**.

## 4. Upstream internet: WiFi dan LTE backup

Hotspot butuh sumber internet (upstream). Mode **auto** memilih sendiri: WiFi yang sehat dulu, lalu LTE.

**Menyambung ke WiFi rumah/kantor:**

1. Menu > **Jaringan > Tambah upstream Wi-Fi (wizard)**. Konfirmasi jeda hotspot (klien terputus sebentar).
2. Pilih SSID dari hasil pindai, atau **Smart** agar dipilih otomatis.
3. Ketik sandi WiFi, lalu `[SIMPAN]`. Hotspot menyala lagi dan upstream otomatis memakai WiFi ini.

**LTE sebagai cadangan:**

1. Pastikan kartu SIM aktif dan modem terlihat (`mmcli -L`).
2. Menu > **Jaringan > Atur LTE sebagai backup**. Pilih profil yang ada atau buat baru dengan APN.
3. Saat WiFi putus atau gagal ping, LTE dinyalakan otomatis; saat WiFi pulih, LTE dimatikan lagi.
   Perpindahan tercatat di tab **Log**.

Satu radio WiFi dipakai bersama: saat tersambung ke WiFi lain, hotspot mengikuti channel WiFi tersebut.

## 5. Membagikan hotspot ke orang lain

- **QR WiFi**: Menu > **Hotspot > Kode QR WiFi**, lalu pindai dari HP tamu.
- **Batasi pengguna**: Pengaturan > Hotspot / WiFi > Maks. klien.
- **Usir atau blokir**: tab **Klien**, pilih perangkat, lalu **Putuskan (kick)** atau **Blokir perangkat**. Daftar blokir ada di
  Menu > Klien.
- **Hemat baterai**: AP mati otomatis setelah 30 menit tanpa klien (Menu > Sistem untuk mengubah).

### Membaca SMS

Pesan dari operator (sisa kuota, kode OTP, dsb.) bisa dibaca langsung di HP:

1. Menu > **Inbox SMS**. Angka "N baru" di samping menu menunjukkan pesan yang belum dibuka.
2. Pesan terbaru ada di atas; tanda `*` berarti belum dibaca. Tekan POWER untuk membuka.
3. Di tampilan pesan, VOL+/VOL− menggulir; POWER lalu **YA, lanjutkan** menghapus pesan dari modem;
   tahan POWER untuk kembali.

Inbox dibaca dari ModemManager (`mmcli`), jadi modem harus terdeteksi (`mmcli -L`).

## 6. Dashboard web dari laptop/HP lain

Jika di wizard Anda menjawab `y` untuk akses dari perangkat lain:

1. Sambungkan laptop ke hotspot.
2. Buka `https://192.168.50.1:7890` (atau IP perangkat di jaringan Anda).
3. Browser memperingatkan sertifikat self-signed; percayai sertifikat tersebut untuk perangkat ini.
4. Masukkan password dashboard. Setelah login, URL berisi `?auth=...`; simpan sebagai bookmark untuk
   login otomatis 30 hari, tetapi jangan membagikannya.
5. Selesai? Tekan **Keluar**. Kehilangan laptop? Tekan **Keluar dari semua perangkat** dari perangkat lain.

**Mengatur dari web:** pilih **⚙️ Pengaturan** di bagian atas dashboard. Di sana Anda bisa menyalakan atau
mematikan hotspot, mengganti SSID/sandi/channel, DNS dan subnet, memutus atau memblokir klien, serta mengatur
profil CPU dan layar HP, membaca/menghapus SMS, melihat log, menjalankan update, memulai ulang TUI, serta
reboot/mematikan perangkat (dengan centang konfirmasi). Klik **Simpan** di tiap bagian; jika muncul
"Terapkan sekarang", klik untuk me-restart hotspot. Halaman ini butuh TUI yang sedang berjalan dan `DASHBOARD_PASSWORD` yang sudah diatur.

Belum mengaktifkannya? Jalankan lagi `sudo ./setup.sh`, jawab `y` pada akses dari perangkat lain, lalu
`sudo rc-service pocotui-dashboard restart` (atau `systemctl restart pocotui-dashboard`).

### Webcam dengan username dan password

1. Menu > **Monitoring & layanan > Webcam / CCTV**.
2. **Username viewer**: ketik username (huruf, angka, `. _ @ -`), lalu `[SIMPAN]`.
3. **Password viewer**: ketik minimal 8 karakter, lalu `[SIMPAN]`. Jika server kamera sedang jalan, server
   dimulai ulang otomatis dengan login baru.
4. Buka alamat viewer di browser; browser meminta username dan password tersebut.

Untuk akses dari perangkat lain, `CAMERA_HOST=0.0.0.0` dan sertifikat TLS juga diperlukan (wizard
`setup.sh` bisa menyiapkannya). **Hapus kredensial TUI** kembali memakai nilai di `.env`.

## 7. Mode kiosk di layar HP

Mode kiosk menampilkan dashboard web layar penuh langsung di layar HP, lengkap dengan layar sentuh dan
keyboard virtual.

1. Di TUI: Menu > **Sistem > Mode kiosk (dashboard layar penuh)**.
2. Saat pertama kali, TUI menawarkan memasang paket yang dibutuhkan (`sway`, `wvkbd-mobintl`, `chromium`,
   `font-noto`, `seatd`, lalu Streamlit; bisa ratusan MB, butuh internet). Pilih **YA, lanjutkan** dan tunggu
   sampai selesai. Alternatifnya, dari terminal: `sudo ./install.sh --kiosk`.
3. Konfirmasi untuk menampilkan dashboard. TUI tertutup dan dashboard tampil; login dilakukan otomatis dan
   hotspot tetap berjalan.
4. Gunakan layar sentuh seperti biasa. Keyboard virtual muncul sendiri saat kolom teks disentuh; tekan
   **VOL+** untuk membuka/menutupnya secara manual.
5. **Tahan POWER ±3 detik** untuk kembali ke TUI.

Layar sentuh tidak merespons? Lihat `/run/pocotui/kiosk.log`: di awal tercatat daftar perangkat input dan
mana yang dikenali sebagai layar sentuh. Keyboard tidak muncul? Pastikan `wvkbd-mobintl` terpasang dan
compositor yang dipakai `sway` (bukan `cage`).

## 8. Captive portal untuk tamu

Captive portal membuat tamu harus login atau menekan **Setuju** sebelum mendapat internet.

1. (Opsional) Wajibkan password: jalankan `sudo ./setup.sh`, jawab `y` pada password captive portal.
   Gunakan password yang berbeda dari password dashboard.
2. Di TUI: **Pengaturan > Hotspot / WiFi > Captive portal (login klien)**. Hotspot yang menyala langsung
   di-restart dengan portal aktif.
3. HP tamu biasanya menampilkan halaman login otomatis setelah tersambung. Jika tidak, buka situs `http://`
   apa pun (bukan `https://`).
4. Setelah login, perangkat tamu mendapat internet selama 12 jam.

Matikan dengan menu yang sama.

## 9. Bot Telegram

1. Buat bot lewat **@BotFather** di Telegram dan salin tokennya.
2. Cari ID akun Anda, mis. lewat **@userinfobot**.
3. Jalankan `sudo ./setup.sh`, jawab `y` pada bot Telegram, isi token dan chat ID.
4. Jalankan bot: `sudo telegram-bot`.
5. Kirim `/status` ke bot Anda.

Bot menjawab pertanyaan sehari-hari tanpa LLM:

```
baterai berapa?      -> 🔋 Battery : 83% (Discharging)
hp panas gak         -> 🌡 Temp    : 41.8°C
klien berapa         -> 👥 Klien   : 2 terhubung
internet nyala?      -> 📡 Net     : 🟢 ONLINE
```

Ingin bot bisa menjawab pertanyaan bebas? Isi `OLLAMA_URL`/`OLLAMA_MODEL` (LLM lokal) atau
`REMOTE_URL`/`LLM_MODEL`/`LLM_API_KEY` di `/etc/pocotui/.env`. Atur `BOT_LLM=off` untuk tidak pernah memakai
LLM, atau ketik `/llm off` di chat untuk sementara. Bot juga mengirim peringatan saat internet putus/pulih dan
saat baterai lemah.

## 10. Auto-update dan perawatan

**Auto-update** (jika belum diaktifkan di wizard):

```sh
sudo ./install.sh --auto-update
sudo pocotui-update --check      # pastikan perintah terpasang dan GitHub terjangkau
```

Atau langsung dari layar HP:

1. Menu > **Update POCO-TUI > Cek update** untuk melihat commit baru yang tersedia.
2. **Update sekarang**, lalu **YA, lanjutkan**. Tunggu sampai muncul "Update terpasang".
3. **Mulai ulang TUI (pakai versi baru)**. Hotspot tidak diputus.

Setiap jam perangkat mengambil commit baru dari GitHub ke salinan `/opt/pocotui` milik root, lalu memasang
ulang program. Hotspot tidak diputus; TUI memakai versi baru setelah dibuka ulang. Riwayat ada di
`/var/log/pocotui-update.log`. Matikan dengan `sudo ./install.sh --no-auto-update`.

**Update manual:**

```sh
cd ~/pocotui && git pull
sudo ./install.sh --update
```

**Cadangan konfigurasi:** simpan `/etc/pocotui/config.json` dan `/etc/pocotui/.env` (berisi rahasia, simpan
dengan aman).

**Copot pemasangan:** `sudo ./install.sh --uninstall` (konfigurasi di `/etc/pocotui` dibiarkan).

## 11. Jika ada masalah

1. Lihat tab **Log** di TUI: semua error dicatat di sana.
2. Menu > **Sistem > Info perangkat** menampilkan tombol, WiFi, rfkill, dan interface yang terdeteksi.
3. Cocokkan gejala di tabel [Pemecahan masalah](../README.md#pemecahan-masalah) pada README.
4. Log layanan: `/run/pocotui/hostapd.log`, `/run/pocotui/dnsmasq.log`, `/run/pocotui/captive.log`,
   `/run/pocotui/kiosk.log`, `/run/pocotui/camera.log`, `/var/log/pocotui-update.log`.
