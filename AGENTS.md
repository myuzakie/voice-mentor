# AGENTS.md — Voice Mentor (panduan maintenance untuk developer & agent)

Dokumen ini menjelaskan arsitektur hasil refactor performa (cabang `perf/lean-backend`), aturan
kode yang WAJIB diikuti, dan cara memverifikasi perubahan. Cakupan: `command-line/python/`.
Direktori lain (`gemini-live-*`) adalah contoh upstream; jangan diubah oleh pekerjaan di sini.

## 1. Peta modul

| File | Peran | Boleh import PyQt6? |
|---|---|---|
| `tools.py` | Root repo dinamis (`REPO_ROOT`, `set_repo_root`, `--repo`), guard keamanan path, `list_repo_files`/`read_repo_file`/`search_code`, `TOOL_MAP`, `build_config()`, `suppress_audio_stderr` | Tidak |
| `session_core.py` | `LiveSessionCore`: sesi Live API, loop mic, receive, thread speaker, settings. `main()` = entrypoint CLI tunggal + `shutdown()` | **Tidak** (dijaga test) |
| `ide_bridge.py` | Tool navigasi IDE + klien socket overlay (read/navigate only) | Tidak |
| `overlay.py` | Proses overlay terpisah (PyQt6), menerima JSON-lines lewat Unix socket | Ya (proses sendiri) |
| `floating_voice_mentor.py` | GUI. Hanya adapter: `LiveSessionWorker` membungkus core, callback -> sinyal Qt (`MentorBridge`) | Ya |
| `gui_theme.py` | Design tokens (warna/metrik), string UI Inggris (`STR`), font, cache bayangan, QSS. Tidak ada hex di luar sini | Ya |
| `gui_icons.py` | Ikon garis SVG inline (gaya Lucide, di-cache per nama/ukuran/warna/dpr) + mascot vektor bergaya state | Ya |
| `gui_widgets.py` | Widget presentasi: `IconButton`, `ChatView`/`ChatBubble`, `InputPill`, `PopoverMenu`, `DockWidget`, `MorphOverlay` | Ya |
| `gui_strings.py` | `STR`, `STATUS_LABEL`, `TOOL_ACTIVITY(_FULL)`: semua teks UI (Inggris), tanpa Qt (di-re-export `gui_theme`) | Tidak |
| `gui_context.py` | Logika GUI murni: `suggest_chips`, `tool_activity`, `curate_inputs` (kurasi mikrofon); diuji di `test_gui_context.py` | Tidak |
| `voice_mentor.py` | Pembungkus tipis: `session_core.main(mic_on=True)`. Tidak boleh punya loop audio sendiri | Tidak |
| `main.py`, `translate.py` | Contoh upstream, tidak disentuh | Tidak |
| `bench/` | Benchmark offline deterministik (`fake_live.py` = Live & PyAudio palsu), `budget.json`, `BASELINE.md` | Tidak |
| `test_*.py` | Test unit & regresi perilaku (`unittest`) | Tidak |

Satu pipeline audio untuk CLI dan GUI. Aliran: GUI/CLI -> `session_core.LiveSessionCore` -> `tools` (+ `ide_bridge` -> `overlay`).
Dependensi hanya boleh mengalir ke bawah pada tabel itu; `tools`/`session_core` tidak boleh
mengimpor GUI.

## 2. Aturan kode (konsisten, wajib)

### Arsitektur
1. **Core bebas PyQt6.** Logika sesi/audio/tool hidup di `session_core.py` dan `tools.py`. GUI hanya
   mengubah callback menjadi sinyal. Jangan memindahkan logika bisnis ke file GUI.
2. **Satu sumber kebenaran.** Konstanta, guard path, dan `TOOL_MAP` hanya didefinisikan di
   `tools.py`. File lain me-re-export, tidak menyalin.
3. **Core berkomunikasi lewat `SessionCallbacks`**, bukan memanggil UI langsung. Callback boleh
   `None`; selalu panggil lewat `_emit(...)`.

### Performa (alasan refactor ini)
4. **Idle harus nol kerja.** Tidak boleh ada polling/`sleep` periodik saat tidak ada sesi aktif.
   Tunggu dengan primitif blocking: `queue.get()`, `threading.Event.wait()`, `asyncio.Event.wait()`.
   Thread speaker memakai sentinel (`_SPEAKER_STOP/_FLUSH/_TURN_DONE`) untuk dibangunkan.
5. **Mic mati = stream ditutup.** Jangan membaca/menjaga stream mic terbuka saat `_mic_enabled`
   False. Pembukaan stream dilakukan lewat `asyncio.to_thread` dan harus dicek ulang
   (`_stop_event`/`_mic_enabled`) setelah selesai.
6. **Hot path audio (per chunk ~16 Hz) bebas alokasi berlebih**: pakai `array`, `memoryview`,
   `math.sumprod`, `struct`; tanpa `numpy`/`audioop` (tidak ada dependensi baru, `audioop` sudah
   dihapus di Python 3.13+). Jangan membuat list per sample.
7. **UI di-throttle di sisi penerima.** Widget hanya menggambar ulang & mengubah tooltip bila nilai
   yang terlihat (persen bulat) berubah (`IconButton.set_level`: ring mic ~30 fps, tanpa timer).
8. **I/O tool dipangkas sedini mungkin.** Telusur direktori pakai `os.walk(topdown=True)` dengan
   `dirs[:]` memangkas `EXCLUDED_PARTS` dan symlink; baca file dengan batas karakter
   (`fh.read(limit+1)`), jangan `read_text()` penuh. Batas: 150 file, 500–20000 karakter.
9. **Import berat bersifat opsional di jalur yang tidak membutuhkannya** (mis. `PyQt6` hanya di GUI;
   `ide_bridge` meng-import `tools` secara lazy untuk menghindari siklus).
10. **Bekerja dulu, optimasi berdasarkan data.** Ubah performa hanya dengan angka sebelum/sesudah
    dari `bench/` dan tulis target di pesan commit (lihat §5).

### Keamanan (tidak boleh turun karena optimasi)
11. Semua akses file lewat `_resolve_repo_path` + `_is_blocked_path` (setelah `resolve()`, jadi
    symlink tidak bisa keluar dari `REPO_ROOT`). `.env*`, `*.pem|key|jks|p12`, dan
    `EXCLUDED_PARTS` selalu ditolak.
12. Tool IDE hanya **membaca & menavigasi**; tidak pernah menulis file. Argumen dari model
    divalidasi sebelum dipakai (path lewat guard di atas, callout dibatasi 7 kata/60 karakter).
13. Root repo: `--repo` > env `MENTOR_REPO_ROOT` > direktori kerja. Jangan menulis path proyek
    di kode. `search_code`/`list_repo_files` memakai walker yang sama (`_iter_repo_files`) sehingga
    guard (`EXCLUDED_PARTS` termasuk build/.venv/node_modules, symlink, `.env*`, kunci) tidak
    bisa terlewat; keluaran dibatasi (150 file, 50 hasil, 160 karakter/baris, file <512 KB, biner dilewati).
14. Jangan mencetak/mencatat `GEMINI_API_KEY`. Jangan membaca `.env*` di repo ini.

### Konkurensi & shutdown
15. Shutdown harus bersih tanpa `os._exit`. Urutan wajib (`session_core.shutdown`): abaikan
    SIGINT/SIGTERM -> `core.stop()` (set event, sentinel, `join`, stream ditutup, lalu
    `pa.terminate()`) -> `ide_bridge.stop_overlay()`. `used_force_exit` harus `False` di jalur
    normal. Dua aturan PortAudio (penyebab segfault saat Ctrl+C):
    - Jangan `close()` stream mic selagi thread lain di dalam `stream.read` -> semua read/close
      lewat `_mic_stream_lock`.
    - Jangan `pa.terminate()` selagi thread speaker hidup (`_terminate_pya` melewatinya).
    GUI: SIGINT/SIGTERM -> `app.quit()`, `_cleanup` mengabaikan sinyal berikutnya.
16. Error di thread/loop dilaporkan lewat `on_error`/`on_bubble`, tidak ditelan diam-diam, kecuali
    cleanup best-effort (`except Exception: pass` hanya di blok cleanup stream/socket).

### Gaya
17. Python 3.12+ (butuh `math.sumprod`; dev: 3.14; README contoh upstream masih menyebut 3.11), type hint modern (`X | None`), `from __future__` tidak perlu.
18. Teks UI, system prompt, pesan error, docstring, dan komentar kode dalam bahasa Inggris; jangan
    campur dalam satu file. Komentar hanya untuk "mengapa", bukan "apa".
19. Jalan pintas yang sengaja diambil diberi komentar `shortcut: <batas>, <kapan di-upgrade>`.
20. Jangan refactor di luar lingkup tugas; jangan menambah dependensi untuk beberapa baris kode.

## 3. Verifikasi (jalankan sebelum commit)

```bash
bash scripts/check.sh
```

Isinya: `ruff` (bila ada) + `py_compile`, seluruh `unittest` (`test_*.py`), lalu bench headless
ringkas dengan validasi `bench/budget.json`. Cepat (~1 menit), tanpa jaringan/mic/API key karena
memakai `bench/fake_live.py`.

Perubahan di area tertentu minimal harus menambah/menjalankan test terkait:

| Area diubah | Test yang relevan |
|---|---|
| Loop mic / speaker / interupsi / shutdown / cap tool call | `test_session_core.py` |
| Tool, guard path, `search_code`, `--repo`, urutan shutdown | `test_voice_mentor.py` |
| Navigasi IDE / overlay | `test_ide_bridge.py` |
| Widget GUI | Smoke manual: `QT_QPA_PLATFORM=offscreen` + bench `--target gui` |

Benchmark penuh (60 detik/skenario, 5 putaran) untuk klaim performa:

```bash
python command-line/python/bench/bench.py --target both            # GUI & headless (CLI = headless)
python command-line/python/bench/bench.py --target headless --budget command-line/python/bench/budget.json
command-line/python/bench/live.sh                                  # sesi nyata (butuh GEMINI_API_KEY)
```

### Budget (`bench/budget.json`, target `headless`)
- `max_rss_peak_mb` 70, `max_s2_idle_wakeups_per_sec` 2.
- `max_s2_idle_cpu_pct` 3.0 untuk mode `--quick` (jendela 12 dtk; lantai noise ukur ~1–2%).
  Klaim idle < 1% hanya sah dari bench penuh 60 dtk.
- Mengetatkan/melonggarkan budget harus disertai alasan di pesan commit.

## 4. Hasil refactor (acuan perbandingan, mesin dev Ryzen 5 7530U, Python 3.14)

| Metrik | Sebelum | Sesudah | Sumber perubahan |
|---|---:|---:|---|
| RSS headless idle | ~109 MB (GUI) | ~63 MB | `session_core`/`tools` tanpa PyQt6 |
| Wakeup idle | 50–76/s | ~0–0.8/s | stream mic ditutup saat mati, queue blocking + sentinel |
| `list_repo_files` | 47.9 ms | 6.4 ms | `os.walk` + pruning |
| `_compute_pcm16_level` (1024 sampel) | 108 µs | 68 µs | `memoryview` + `math.sumprod` |
| Redraw level mic | tiap chunk | hanya saat persen berubah | `MicLevelBar` |

Angka lengkap & metodologi: `command-line/python/bench/BASELINE.md`. Perbarui tabel ini hanya
dengan hasil bench yang bisa direproduksi.

## 5. Alur kerja perubahan performa

1. Ukur baseline (`bench.py`), catat metrik yang disasar.
2. Satu perubahan = satu hipotesis = satu commit. Format Conventional Commits:
   `perf(scope): apa yang berubah (target: metrik A -> B)`.
3. Tambahkan test perilaku bila jalur konkurensi/audio berubah (perilaku tidak boleh bergeser).
4. `bash scripts/check.sh` harus hijau; sertakan angka sebelum/sesudah di deskripsi.
5. Jangan commit file cadangan (`*.bak`), `__pycache__`, atau berkas pengaturan IDE lokal.

## 6. Jebakan yang sudah diketahui

- **Bench `--quick` berisik.** Window pendek memuat ekor startup; jangan menyimpulkan regresi
  dari satu run. Ulangi 3x atau jalankan bench penuh.
- **Tes yang mengubah root** harus memakai `patch.object(tools, "REPO_ROOT", ...)`; `set_repo_root` mengubah global.
- **Hindari `git stash`/`git clean` di sandbox**: ada placeholder file (`.bashrc`, `.idea`, dst.)
  yang bukan milik proyek. Stage file dengan nama eksplisit.
- Menutup stream mic menambah jeda ~20–50 ms saat mic dinyalakan; ini trade-off yang diterima.

## 7. Backlog (hasil audit kesiapan harian, 2026-12-16)

Selesai setelah audit:
- CLI keluar sendiri (exit 1) bila thread core mati; Ctrl+C/SIGTERM tetap exit 0. Cleanup
  (`shutdown`) selalu jalan di kedua jalur.
- Hard cap `MAX_TOOL_CALLS_PER_TURN = 6` di `_receive_loop`: call ke-7+ dalam satu giliran tidak
  dieksekusi tetapi tetap dibalas error agar model tidak menggantung. Counter reset di
  `turn_complete` dan `interrupted`.

Selesai setelah audit (GUI): `on_input_transcript`/`on_speaking` di `SessionCallbacks`, `stop_speaking()`
(membuang sisa audio giliran terbuka; server tetap menyelesaikan giliran).

Selesai 2026-12-17 (seluruh backlog):
- `context_window_compression` (sliding window) di `tools.build_config()`.
- Auto-reconnect di `_main_async`: hanya setelah pernah tersambung, jeda `RECONNECT_DELAYS`
  (1-16 dtk), memakai handle session resumption; handle yang ditolak diganti sesi baru.
- `send_overlay` lewat `asyncio.to_thread`; `open_in_ide` memakai `DEVNULL`; `stop_overlay`
  `wait()` setelah `kill()`; `search_code` dibatasi 5000 file / 2 dtk (`truncated`).
- CLI mencetak transkripsi pengguna; `google.genai` di-import lazy; resample rasio bulat tanpa loop.

Terverifikasi di mesin dev (2026-12-17):
- Gemini asli (input dari audio sintetis, tanpa mic): config diterima, transkripsi input/output,
  `stop_speaking`, sambung ulang dengan konteks bertahan, shutdown bersih.
- Ctrl+C dengan mic & speaker asli: 10/10 exit 0, tanpa segfault/force exit.
- xcb (XWayland): bentuk jendela (mask) dan snap tepi; kurasi nama mikrofon; 5x siklus overlay;
  `openidea --cli` saat IDE sudah berjalan (0,06 dtk).

Masih terbuka:
- Perilaku server: setelah `stop_speaking`, teks mentor tetap mengalir sampai giliran selesai
  (~40 dtk untuk jawaban panjang); hanya audio yang dibuang.
- Belum diuji: klik mouse sungguhan menembus jendela, fokus WM, `openidea --cli` saat IDE tertutup
  (bila launcher tetap di foreground, timeout 10 dtk akan mematikannya), echo lewat speaker.

## 8. Konteks GUI (hasil sesi redesign UI, branch `perf/lean-backend`)

Bacalah sebelum mengubah UI. Sesi ini mengganti GUI lama (segitiga merah, ikon gambar tangan, chat
polos) dengan dock bergaya "OpenBot": mascot gumdrop + panel gelap `#0D0D0D`.

### 8.1 Arsitektur jendela
- `FloatingMentorWindow` = jendela `Tool` frameless-translusen dengan geometri anak manual:
  `PanelFrame` (bayangan ter-cache, margin = `METRICS["shadow"]`), `DockWidget`, `MorphOverlay`.
- Ukuran jendela hanya berubah di ujung animasi (`_apply_mode`), selalu menjaga tepi kanan + titik
  tengah vertikal agar dock tidak melompat. Drag hanya dari `HeaderBar`/dock (`startSystemMove`).
  Wayland dipaksa ke xcb di `main()`.
- Morph dock<->panel: snapshot panel (`snapshot()` = `render(..., DrawChildren)` agar alpha utuh),
  skala 0.35->1 dari pusat mascot, 280 ms OutCubic, dijalankan `QParallelAnimationGroup` bersama
  `DockWidget.transition()` (dock menyusut jadi handle ~6 px saat panel terbuka). Saat panel terbuka
  `setMask` membuat area dock lain tembus klik.
- Dock: menempel tepi = sudut siku di kanan; tidak menempel = membulat penuh (`dock_path(rect, r, attached)`).
  Snap magnetik (<=32 px, `_snap_to_edge`) memakai single-shot 160 ms yang dimulai ulang di `moveEvent`
  dan menunggu mouse dilepas. Bukan timer periodik.
- Chat: `ChatView` melayout manual `ChatBubble`/`ToolChip`/`TypingDots`/`ChipRow`. Bubble mentor =
  markdown (`QTextDocument`), user = teks polos; tombol salin per code block (`ChatBubble._copy_hit`).
  Flush streaming di-throttle 50 ms; auto-scroll hanya bila dalam 48 px dari bawah.
- Status: satu sumber (`_conv_state`/`_refresh_state`) -> header `StatusIndicator` (label pendek + tooltip),
  mascot, mic. Status core berbahasa Inggris dan menjadi kontrak bench/tes; GUI memetakan lewat `STATUS_LABEL`.
- Fitur konteks: chip aksi cepat dibangun dari berkas yang ADA di repo aktif (bukan hardcode),
  badge repo (`RepoBadge`), chip aktivitas tool (`ActivityChip`, muncul saat tool jalan),
  transkripsi suara pengguna langsung (bubble user di-commit saat giliran mentor mulai), tombol mic
  menjadi "Berhenti" saat mentor bicara (`stop_speaking`), kurasi mikrofon via `QMediaDevices`
  (hanya output/monitor yang terbukti disembunyikan; sisanya tampil, label netral "Perangkat N").

### 8.2 Perubahan di `session_core.py` (satu-satunya di luar GUI)
`SessionCallbacks.on_input_transcript(text, interim)` dan `on_speaking(bool)`; `_is_playing_audio`
jadi property yang memancarkan `on_speaking` hanya saat berubah; `stop_speaking()` membuang sisa audio
giliran TERBUKA saja (`_turn_open`/`_drop_turn_audio`; tidak membisukan giliran berikutnya). Ditutup
oleh `SpeakingAndTranscriptTests` dan `StopSpeakingThenMicTests` (mic kembali aktif di kedua mode duplex).

### 8.3 Aturan UI (tambahan)
- Tanpa hex di luar `gui_theme.TOKENS`; tanpa `QGraphicsDropShadowEffect` pada subtree yang sering digambar
  (satu-satunya efek opasitas: sementara selama animasi dock, dilepas di `_finish`).
- Idle = 0 timer/animasi aktif (dijaga `test_gui_smoke.py`). Animasi `DeleteWhenStopped`; timer hanya single-shot.
- Cincin fokus hanya untuk Tab/Backtab, bukan klik mouse. Popover mengembalikan fokus ke jendela.
- Item chat yang dibuang harus `hide()` sebelum `deleteLater()` (sisa gambar bila tidak).
- String baru masuk `gui_strings.py`; logika tanpa Qt masuk `gui_context.py` agar bisa diuji murni.
- `gui_theme` tidak boleh mengimpor `gui_widgets` (arah dependensi: strings -> theme -> icons -> widgets -> window).
- Nama yang dipakai bench GUI dan harus dipertahankan: `FloatingMentorWindow(worker, bridge)`, `MentorBridge`,
  `LiveSessionWorker`, `DEFAULT_MODEL`.

### 8.4 Verifikasi & jebakan sesi ini
- `bash scripts/check.sh`: 63 tes OK, `[BUDGET OK]` (ruff tidak terpasang -> hanya `py_compile`).
- `test_gui_smoke.py` menjalankan skrip di subprocess (`QT_QPA_PLATFORM=offscreen`, `GEMINI_API_KEY` palsu);
  skip PyQt6 lewat `importlib.util.find_spec`, JANGAN `import PyQt6` di proses tes (merusak `test_no_pyqt6_imported_by_core`).
- `QScrollArea.setWidget` menyalakan autofill: matikan + QSS `#qt_scrollarea_viewport` transparan.
- `QWidget.grab()` mengisi latar palet (merusak morph translusen): pakai `snapshot()`.
- Bench GUI quick berisik (idle 0,3%-2,4% antar run tanpa perubahan kode); jangan simpulkan regresi dari satu run.
  Jalankan bench dengan keluaran ke `$TMPDIR` (menulis ke `/tmp/claude-1000/` langsung gagal diam-diam di sandbox).
- Bench penuh (60 dtk x 5) untuk GUI baru belum dijalankan (ditunda selama fase development).

### 8.5 Ide lanjutan
`interim_input_transcription` (server saat ini tidak mengirimnya); QML/gooey bila morph perlu efek
lebih lanjut (saat ini QPainter).
