# Baseline Benchmark — Voice Mentor (Fase A)

Pengukuran dilakukan sebelum optimasi apa pun menggunakan sesi Live & PyAudio palsu deterministik ([`fake_live.py`](fake_live.py) & [`bench.py`](bench.py)) pada cabang `perf/lean-backend`.

## Kondisi Mesin & Lingkungan

- **Python:** 3.14.4 (`.venv`)
- **CPU:** AMD Ryzen 5 7530U with Radeon Graphics (12 cores)
- **RAM:** 15,176,500 kB (~14.47 GiB)
- **OS:** Linux 7.0.0-48-generic x86_64
- **Konfigurasi Benchmark:** 5 putaran per skenario, `S2_idle` = 60 detik, `S3_mic_active` = 60 detik, `S4_conversation` = 5 giliran dengan tool call `read_repo_file` + audio sintetis 24 kHz, `QT_QPA_PLATFORM=offscreen` untuk target GUI.

---

## Ringkasan Angka Mentah (Median `[min..max]`, 5 putaran)

### 1. Target GUI (`floating_voice_mentor.py`)

| Skenario | RSS Peak (MB) | RSS End (MB) | CPU Avg (%) | CPU Peak (%) | Threads | Wakeup/s | Startup / Latensi (ms) | Underrun |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `S1_startup` | 108.18 `[108.05..108.23]` | 103.33 `[103.20..103.54]` | 64.33 `[64.27..65.93]` | 99.24 `[99.08..103.99]` | 9 `[9..11]` | 75.8 `[72.6..112.1]` | 417.2 `[411.4..425.9]` | 0 |
| `S2_idle` | 108.81 `[108.70..108.86]` | 103.30 `[102.86..103.51]` | 8.66 `[8.51..8.75]` | 99.27 `[94.27..103.97]` | 11 `[11..11]` | 50.4 `[49.8..324.6]` | — | 0 |
| `S3_mic_active` | 108.84 `[108.82..108.91]` | 102.30 `[0.00..103.60]` | 23.34 `[22.92..23.52]` | 94.35 `[94.21..99.22]` | 12 `[12..12]` | 166.7 `[164.5..167.0]` | — | 0 |
| `S4_conversation` | 110.66 `[110.57..110.80]` | 105.25 `[0.00..105.45]` | 39.05 `[38.71..41.42]` | 98.86 `[98.64..103.84]` | 12 `[12..12]` | 1055.0 `[255.5..1070.8]` | 98.3 `[64.7..109.5]` | 0 |

### 2. Target CLI (`voice_mentor.py`)

| Skenario | RSS Peak (MB) | RSS End (MB) | CPU Avg (%) | CPU Peak (%) | Threads | Wakeup/s | Startup / Latensi (ms) | Underrun |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `S1_startup` | 62.32 `[62.21..62.43]` | 62.32 `[59.27..62.43]` | 85.88 `[85.82..88.06]` | 99.24 `[99.22..104.25]` | 1 `[1..1]` | 0.0 `[0.0..0.0]` | 323.3 `[319.8..324.0]` | 0 |
| `S2_idle` | 62.57 `[62.47..62.74]` | 62.48 `[51.57..62.74]` | 0.53 `[0.51..0.61]` | 94.36 `[94.32..94.39]` | 2 `[2..2]` | 0.1 `[0.1..0.3]` | — | 0 |
| `S3_mic_active` | 62.71 `[62.64..62.79]` | 62.71 `[0.00..62.79]` | 1.42 `[1.27..1.45]` | 94.30 `[94.16..94.36]` | 3 `[3..3]` | 18.7 `[18.2..67.1]` | — | 0 |
| `S4_conversation` | 63.00 `[62.86..63.08]` | 63.00 `[62.86..63.08]` | 9.54 `[8.60..10.13]` | 94.36 `[94.33..99.31]` | 3 `[3..4]` | 58.4 `[56.3..60.2]` | 0.8 `[0.8..0.9]` | 0 |

### Selisih Beban Qt (GUI vs CLI)

- **RSS Idle (`S2_idle`):** `108.81 MB` vs `62.57 MB` (**+46.24 MB / +73.9%**).
- **CPU Idle (`S2_idle`):** `8.66%` vs `0.53%` (**16.3x** lebih tinggi).
- **Wakeup/s Idle (`S2_idle`):** `50.4/s` vs `0.1/s` (**504x** lebih banyak).
- **CPU Mic Aktif (`S3_mic_active`):** `23.34%` vs `1.42%` (**16.4x** lebih tinggi).

---

## Top 15 Import Terberat (`python -X importtime`)

### GUI (`floating_voice_mentor`) — Total ~352.48 ms
1. `floating_voice_mentor`: 352.48 ms (self 1.02 ms)
2. `google.genai`: 279.19 ms (self 0.20 ms)
3. `google.genai.types`: 242.21 ms (self 165.68 ms)
4. `google.genai.client`: 34.92 ms (self 2.99 ms)
5. `asyncio`: 29.35 ms (self 0.21 ms)
6. `httpx2`: 27.44 ms (self 0.19 ms)
7. `asyncio.base_events`: 26.24 ms (self 0.74 ms)
8. `google.genai._api_client`: 21.16 ms (self 1.40 ms)
9. `pydantic.types`: 17.44 ms (self 4.39 ms)
10. `pydantic`: 16.92 ms (self 0.22 ms)
11. `PyQt6.QtCore`: 16.14 ms (self 15.35 ms)
12. `httpx2._api`: 15.54 ms (self 0.16 ms)
13. `httpx2._client`: 15.39 ms (self 0.65 ms)
14. `concurrent.futures`: 14.52 ms (self 0.13 ms)
15. `concurrent.futures._base`: 14.10 ms (self 0.40 ms)

### CLI (`voice_mentor`) — Total ~309.45 ms
1. `voice_mentor`: 309.45 ms (self 0.25 ms)
2. `google.genai`: 268.62 ms (self 0.21 ms)
3. `google.genai.types`: 226.19 ms (self 152.28 ms)
4. `google.genai.client`: 39.14 ms (self 2.86 ms)
5. `asyncio`: 29.51 ms (self 0.19 ms)
6. `asyncio.base_events`: 26.48 ms (self 0.71 ms)
7. `httpx2`: 26.22 ms (self 0.18 ms)
8. `pydantic.types`: 17.27 ms (self 4.16 ms)
9. `google.genai._api_client`: 17.26 ms (self 1.25 ms)
10. `pydantic`: 17.18 ms (self 0.22 ms)
11. `httpx2._api`: 14.96 ms (self 0.14 ms)
12. `httpx2._client`: 14.82 ms (self 0.58 ms)
13. `concurrent.futures`: 14.78 ms (self 0.16 ms)
14. `concurrent.futures._base`: 14.34 ms (self 0.39 ms)
15. `logging`: 13.95 ms (self 1.25 ms)

---

## Rencana Optimasi Berurutan (Berdasarkan Data)

1. **Tutup stream mic & hentikan polling saat mic mati (`S2_idle`)**
   - **Hipotesis:** Pada GUI `S2_idle`, CPU `8.66%` dan `50.4` wakeups/s disebabkan oleh `_mic_loop` yang tetap memanggil `stream.read(1024)` + `asyncio.sleep(0.02)` (50 Hz) serta `_speaker_thread_fn` yang melakukan polling `queue.get(timeout=0.04)` (25 Hz) dan `mic_level_changed.emit(0.0, ...)` berulang kali saat idle.
   - **Bagian kode:** `LiveSessionWorker._mic_loop` dan `LiveSessionWorker._speaker_thread_fn` di `floating_voice_mentor.py` (gunakan `threading.Event` / `queue.get()` blocking tanpa timeout saat tidak ada `pre_roll`, dan tutup/jeda `stream` saat `_mic_enabled == False`, hanya emit `mic_level_changed` sekali saat state berubah).
   - **Metrik target:** `S2_idle` CPU avg (`8.66%` → `< 1.0%`), `S2_idle` wakeups/s (`50.4/s` → `< 2/s`).
   - **Risiko perilaku:** Jeda singkat (~20–50 ms) saat membuka stream mic ketika tombol mic diklik; lampu indikator mic OS padam saat mic mati (perilaku yang diinginkan).

2. **Pisahkan inti backend (`backend.py` / `tools.py`) dari import `PyQt6`**
   - **Hipotesis:** Mode headless/CLI tidak perlu memuat `PyQt6` (+46.24 MB RSS pada `S2_idle`, +2 thread Qt). Memisahkan `LiveSessionWorker` / core session & tools ke modul tanpa `PyQt6` memungkinkan backend headless berjalan pada ~62 MB RSS dan < 1% CPU idle.
   - **Bagian kode:** Ekstrak `tools.py` + `session_core.py` dari `voice_mentor.py` dan `floating_voice_mentor.py`.
   - **Metrik target:** RSS headless (`108.81 MB` → `~62–65 MB`), startup headless (`417 ms` → `~320 ms`).
   - **Risiko perilaku:** Rendah; pastikan `floating_voice_mentor.py` tetap memakai API yang sama lewat adapter sinyal Qt.

3. **Kurangi overhead `S3_mic_active` & `S4_conversation` pada GUI (level meter & alokasi per chunk)**
   - **Hipotesis:** Pada `S3_mic_active`, GUI memakai `23.34%` CPU & `166.7` wakeups/s (vs CLI `1.42%` & `18.7/s`) karena `mic_level_changed.emit()` memicu `setToolTip()` + `repaint()` Qt setiap 64 ms, serta `_compute_pcm16_level` / `_resample_pcm16` membuat list/loop Python per sample.
   - **Bagian kode:** `FloatingMentorWindow._on_mic_level` (throttle update UI ke ~15 Hz, hindari `setToolTip` berulang saat nilai sama) dan `_compute_pcm16_level` / `_resample_pcm16` (`struct.iter_unpack` / `memoryview`, tanpa `audioop` atau `numpy`).
   - **Metrik target:** `S3_mic_active` CPU avg (`23.34%` → `< 5%`), wakeups/s (`166.7/s` → `< 40/s`).
   - **Risiko perilaku:** Indikator bar level diperbarui 15x/detik alih-alih 16x/detik (tidak terasa oleh mata); tidak mengubah audio yang dikirim ke Gemini.

4. **Optimasi `list_repo_files` dengan `os.walk` + pemangkasan direktori**
   - **Hipotesis:** `target.rglob("*")` menelusuri seluruh isi direktori `.git` dan `target/` sebelum menyaring `EXCLUDED_PARTS`. Menggantinya dengan `os.walk(target, topdown=True)` yang memangkas `dirs[:] = [d for d in dirs if d not in EXCLUDED_PARTS]` menghindari I/O berlebih saat tool dipanggil.
   - **Bagian kode:** `list_repo_files` di `voice_mentor.py` (atau `tools.py`).
   - **Metrik target:** Durasi eksekusi tool `list_repo_files` pada repo besar dan latensi giliran `S4_conversation` saat tool dipanggil.
   - **Risiko perilaku:** Pastikan symlink dan `BLOCKED_NAMES`/`BLOCKED_SUFFIXES` tetap diperiksa setelah `resolve()` agar keamanan tidak berkurang.

5. **Catatan tentang import `google.genai` (~270 ms) dan `numpy`**
   - **Temuan data:** `google.genai` (`google.genai.types` + `pydantic` + `httpx2`) menyumbang ~79–87% waktu import (`279 ms` GUI / `269 ms` CLI). `numpy` tidak dipakai sama sekali.
   - **Rekomendasi:** Lazy import `google.genai` tidak akan memangkas RSS setelah terhubung, tetapi dapat mempercepat tampilnya UI awal jika koneksi ditunda ke background; `array`/`struct` sudah cukup tanpa `numpy`.
