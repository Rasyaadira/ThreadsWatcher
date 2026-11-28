# Threads Keyword Alert

Pemantau pencarian **Recent (Terbaru)** di Threads secara global berdasarkan keyword, lengkap dengan Web Dashboard untuk mengatur filter dan notifikasi instan ke **Telegram Bot**. Dirancang agar ringan berjalan 24/7 di server CLI **Arch Linux** (4 GB RAM).

---

## 1. Membuat Telegram Bot & Mendapatkan Chat ID

1. Buka Telegram, cari **@BotFather**, kirim `/newbot`, ikuti instruksi sampai mendapatkan **Bot Token** (contoh: `123456789:ABCdef...`).
2. Cari **@userinfobot** (atau `@getmyid_bot`) lalu tekan **Start** untuk melihat angka **Chat ID** kamu.
3. Jangan lupa buka chat bot yang baru kamu buat di Telegram lalu klik **Start** agar bot bisa mengirim pesan kepadamu.

---

## 2. Mengambil `session.json` Sekali di PC / Windows

Karena halaman pencarian global + filter *Recent* di Threads mewajibkan login, kamu perlu membuat file sesi satu kali di PC yang memiliki tampilan layar:

> **Penting:** Gunakan **akun Threads cadangan**, jangan akun utama.

```powershell
# Di folder project pada PC Windows
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\playwright install chromium
.\.venv\Scripts\python login_helper.py
```

1. Browser Chromium akan terbuka ke `https://www.threads.com/login`.
2. Login seperti biasa sampai feed Threads tampil.
3. Kembali ke terminal dan tekan **Enter** — file `data/session.json` akan tersimpan.

---

## 3. Instalasi & Menjalankan 24/7 di Arch Linux CLI

### A. Install Python & Chromium Sistem
```bash
sudo pacman -Syu --needed python chromium git
```

### B. Siapkan Folder & Virtual Environment
Misalnya di `/opt/threads-keyword-alert` (salin seluruh folder project ini ke server):

```bash
cd /opt/threads-keyword-alert
python -m venv .venv
PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 .venv/bin/pip install -r requirements.txt
```

### C. Konfigurasi `.env`
```bash
cp .env.example .env
nano .env
```
Isi `ADMIN_PASSWORD` dengan password pilihanmu dan pastikan `CHROMIUM_PATH=/usr/bin/chromium`.
*(Jika `ADMIN_PASSWORD` dikosongkan, aplikasi akan otomatis membuat password acak di `data/.admin_password` dan mencetaknya di log saat pertama kali dijalankan.)*

### D. Uji Jalan Manual
```bash
.venv/bin/uvicorn app:app --host 0.0.0.0 --port 3000
```
Buka dashboard di browser: `http://IP-SERVER:3000`
- Jika server hanya dibuka lewat SSH tunnel (lebih aman tanpa membuka port ke publik):
  ```bash
  ssh -L 3000:127.0.0.1:3000 user@ip-server
  ```
  Lalu buka `http://localhost:3000`.

### E. Upload Sesi & Jalankan di Background dengan `systemd`
Upload `data/session.json` lewat kartu **Sesi Threads** di Web Dashboard (atau `scp` ke `/opt/threads-keyword-alert/data/session.json`).

Untuk menjalankan otomatis 24 jam via `systemd`:
```bash
sudo cp threads-alert.service /etc/systemd/system/threads-alert.service
# Edit WorkingDirectory / User jika berbeda dari /opt/threads-keyword-alert
sudo nano /etc/systemd/system/threads-alert.service
sudo systemctl daemon-reload
sudo systemctl enable --now threads-alert
sudo systemctl status threads-alert
```

---

## 4. Tips & Troubleshooting

- **Interval aman:** Pertahankan `Interval >= 60-90 detik` dan `Jitter >= 20-30 detik` agar tidak mudah memicu pembatasan Meta.
- **Jika muncul pesan `Dijeda: Login/Verifikasi` atau peringatan checkpoint di Telegram:** Aplikasi sengaja berhenti otomatis (tidak melakukan bypass verifikasi/CAPTCHA). Login ulang secara manual dengan `login_helper.py` lalu upload `session.json` baru.
- **Jika Chromium sistem Arch Linux bermasalah dengan versi Playwright:**
  ```bash
  .venv/bin/playwright install chromium
  ```
  Lalu hapus/kosongkan baris `CHROMIUM_PATH` di `.env` agar memakai browser bawaan Playwright.
