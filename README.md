# Smart Micro-Irrigation: EPANET 2.2 + Dual-Core ESP32-S3 Closed-Loop PID-PWM

[![License: MIT](https://img.shields.io/badge/License-MIT-teal.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-blue.svg)](https://www.python.org/)
[![PlatformIO ESP32-S3](https://img.shields.io/badge/ESP32--S3-FreeRTOS%20Dual--Core-orange.svg)](https://platformio.org/)

Repositori resmi kode sumber (*open-source*) untuk penelitian dan buku monograf:
**"Integrasi Pemodelan Hidrolika EPANET dengan Kendali Closed-Loop PID-PWM Berbasis ESP32-S3 Dual-Core untuk Irigasi Mikro Presisi Hemat Energi"**  
*(Coupling EPANET Hydraulic Modeling with Dual-Core ESP32-S3 Closed-Loop PID-PWM Control for Energy-Efficient Precision Micro-Irrigation)*

## Fitur Utama
* **Pemodelan Hidrolika EPANET 2.2 (`epanet_engine.py`):** Simulasi jaringan pipa lateral PVC (Darcy–Weisbach, 1–5 *nozzle*, kurva pompa 12 V DC 3,5 A) untuk menentukan *setpoint* tekanan optimal (3,0 bar, 2,9 L/menit) serta menghitung *head loss* ($h_f$), $CU$, dan $DU$.
* **Dashboard Terpadu 24/7 (`dashboard.py`):** Antarmuka web lokal berbasis **NiceGUI** dengan 4 tab (*Simulasi EPANET*, *Live Telemetry, PID Tuner & Jadwal RTC*, *Validasi Benchmark*, dan *PlatformIO CLI Flasher*), dilengkapi Mode Simulasi Virtual, klien WebSocket *asynchronous*, dan pencatatan *batch* otomatis ke **MySQL**.
* **Firmware Dual-Core FreeRTOS (`firmware/src/main.cpp`):** Memisahkan *loop* kendali deterministik 10 Hz pada **Core 1** (`QuickPID`, ADS1115 16-bit + filter EMA, YF-S201, LEDC PWM 20 kHz, jadwal mandiri RTC DS3231, *Hardware Watchdog Timer* 10 dtk, dan *failsafe* penyumbatan/kebocoran) dari layanan Wi-Fi, WebSocket (`:81`), NTP, dan OTA pada **Core 0**.
* **Analisis Data Otomatis (`analisis_eksperimen.py`):** Mengolah ekspor CSV MySQL menjadi metrik statistik (*mean ± SD*) dan grafik 300 DPI siap publikasi.

## Struktur Repositori
```text
epanet-esp32s3-precision-irrigation/
├── dashboard.py                  # Aplikasi utama NiceGUI (EPANET + WebSocket + Auto-MySQL)
├── epanet_engine.py              # Mesin simulasi hidrolika EPANET 2.2 (WNTR)
├── analisis_eksperimen.py        # Skrip pengolah CSV MySQL -> Tabel & Grafik 300 DPI
├── requirements.txt              # Dependensi Python 3.12
├── LICENSE                       # Lisensi MIT
├── README.md                     # Dokumentasi repositori
├── firmware/
│   ├── platformio.ini            # Konfigurasi PlatformIO ESP32-S3-DevKitC-1
│   └── src/
│       └── main.cpp              # Firmware FreeRTOS Dual-Core ESP32-S3
└── scripts/
    └── install_nssm_service.ps1  # Deployment Windows Service 24/7 (NSSM)
```

## Peta Pengkabelan (*Pinout Mapping*) ESP32-S3
| Komponen | Pin Komponen | Koneksi ESP32-S3 / Daya | Pengondisian Sinyal |
| :--- | :--- | :--- | :--- |
| **RTC DS3231** | `VCC, GND, SDA, SCL` | `3V3, GND, GPIO 8, GPIO 9` | I2C `0x68`, baterai CR2032 |
| **ADC ADS1115** | `VDD, GND/ADDR, SDA, SCL, A0` | `3V3, GND, GPIO 8, GPIO 9, Divider` | I2C `0x48`, `GAIN_ONE` (±4,096 V) |
| **Transduser 0–10 bar** | `VCC, GND, OUT` | `5V (Buck), GND, A0 ADS1115` | *Divider* 10 kΩ / 10 kΩ (0,25–2,25 V) |
| **YF-S201 (Flow)** | `VCC, GND, SIGNAL` | `5V (Buck), GND, GPIO 4` | *Divider* 1 kΩ / 2 kΩ (5 V → 3,33 V) |
| **Driver MOSFET** | `PWM, GND, VIN+/-, OUT+/-` | `GPIO 5, GND, 12V 5A, Pompa 12V` | PWM 20 kHz, dioda *flyback* 1N5408 |

## Cara Menjalankan Cepat

### 1. Jalankan Dashboard Python (Windows / Linux)
```powershell
py -3.12 -m venv venv312
.\venv312\Scripts\python.exe -m pip install -r requirements.txt
.\venv312\Scripts\python.exe dashboard.py
```
Buka browser ke **`http://localhost:8080`**. *(Pastikan layanan MySQL aktif di port 3306 dan sesuaikan `MYSQL_CONFIG` di `dashboard.py`)*.

### 2. Unggah Firmware ESP32-S3 (PlatformIO)
Edit `WIFI_SSID` dan `WIFI_PASS` pada `firmware/src/main.cpp`, lalu jalankan:
```powershell
cd firmware
pio run -t upload
```

### 3. Deployment 24/7 di Windows (NSSM)
Jalankan `scripts/install_nssm_service.ps1` melalui PowerShell (Administrator).

## Sitasi & Lisensi
Proyek ini dirilis di bawah lisensi **MIT** (lihat file [LICENSE](LICENSE)). Jika Anda menggunakan kode ini untuk riset akademik, silakan sitasi:
> Wisesa, A. D., & Suhartono. (2026). *Integrasi Pemodelan Hidrolika EPANET dengan Kendali Closed-Loop PID-PWM Berbasis ESP32-S3 Dual-Core untuk Irigasi Mikro Presisi Hemat Energi*. Politeknik Negeri Malang & UIN Maulana Malik Ibrahim Malang.
