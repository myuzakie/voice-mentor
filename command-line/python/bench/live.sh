#!/usr/bin/env bash
# Benchmark sesi nyata (2 menit) untuk backend headless voice-mentor.
# Membaca GEMINI_API_KEY dari ~/.config/voice-mentor/env tanpa pernah mencetaknya.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd "$PYTHON_DIR/../.." && pwd)"

ENV_FILE="${VOICE_MENTOR_ENV:-$HOME/.config/voice-mentor/env}"
DURATION="${LIVE_BENCH_SECONDS:-120}"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "File env tidak ditemukan: $ENV_FILE" >&2
  echo "Buat file berisi GEMINI_API_KEY=... lalu jalankan ulang skrip ini." >&2
  exit 1
fi

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

if [[ -z "${GEMINI_API_KEY:-}" && -z "${GOOGLE_API_KEY:-}" ]]; then
  echo "GEMINI_API_KEY kosong di $ENV_FILE." >&2
  exit 1
fi

if [[ -x "$REPO_ROOT/../.venv/bin/python3" ]]; then
  PYTHON="$REPO_ROOT/../.venv/bin/python3"
elif [[ -x "$REPO_ROOT/.venv/bin/python3" ]]; then
  PYTHON="$REPO_ROOT/.venv/bin/python3"
else
  PYTHON="python3"
fi

echo "Menjalankan backend headless (session_core.py) selama ${DURATION} detik..."
echo "Tips: bicaralah seperti biasa untuk menguji audio nyata, echo, dan interupsi."

"$PYTHON" "$PYTHON_DIR/session_core.py" --no-noise --mic-on "$@" &
APP_PID=$!

cleanup() {
  if kill -0 "$APP_PID" 2>/dev/null; then
    kill -TERM "$APP_PID" 2>/dev/null || true
    wait "$APP_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

"$PYTHON" - "$APP_PID" "$DURATION" <<'PY'
import os, statistics, sys, time
from pathlib import Path

pid = int(sys.argv[1])
duration = int(sys.argv[2])
clk = os.sysconf(os.sysconf_names["SC_CLK_TCK"])

def read_proc(p: int):
    try:
        st = Path(f"/proc/{p}/status").read_text(encoding="utf-8", errors="ignore")
        stat = Path(f"/proc/{p}/stat").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    rss_kb = hwm_kb = 0
    threads = 1
    for line in st.splitlines():
        if line.startswith("VmRSS:"):
            rss_kb = int(line.split()[1])
        elif line.startswith("VmHWM:"):
            hwm_kb = int(line.split()[1])
        elif line.startswith("Threads:"):
            threads = int(line.split()[1])
    vol = 0
    try:
        for t in Path(f"/proc/{p}/task").iterdir():
            try:
                for line in (t / "status").read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("voluntary_ctxt_switches:"):
                        vol += int(line.split()[1])
                        break
            except OSError:
                continue
    except OSError:
        pass
    fields = stat[stat.rfind(")") + 2:].split()
    ticks = int(fields[11]) + int(fields[12])
    return rss_kb / 1024.0, hwm_kb / 1024.0, threads, ticks, vol

rss_samples, cpu_samples = [], []
rss_peak = 0.0
threads_max = 1
max_vol = 0

t0 = time.perf_counter()
first = prev = read_proc(pid)
prev_t = t0
end_t = t0 + duration

while time.perf_counter() < end_t:
    time.sleep(1.0)
    cur = read_proc(pid)
    now = time.perf_counter()
    if cur is None:
        print("Proses berhenti sebelum durasi selesai.", file=sys.stderr)
        break
    rss, hwm, th, ticks, vol = cur
    rss_samples.append(rss)
    rss_peak = max(rss_peak, rss, hwm)
    threads_max = max(threads_max, th)
    max_vol = max(max_vol, vol)
    if prev is not None and now > prev_t:
        dcpu = (ticks - prev[3]) / float(clk)
        cpu_samples.append((dcpu / (now - prev_t)) * 100.0)
    prev, prev_t = cur, now

elapsed = max(0.001, time.perf_counter() - t0)
wk = max(0.0, (max_vol - (first[4] if first else 0)) / elapsed)
cpu_med = statistics.median(cpu_samples) if cpu_samples else 0.0
cpu_max = max(cpu_samples) if cpu_samples else 0.0
rss_med = statistics.median(rss_samples) if rss_samples else 0.0

print("\n=== HASIL BENCHMARK LIVE ===")
print(f"Durasi        : {elapsed:.1f} s")
print(f"RSS Median    : {rss_med:.2f} MB")
print(f"RSS Peak      : {rss_peak:.2f} MB")
print(f"CPU Median    : {cpu_med:.2f} %")
print(f"CPU Peak      : {cpu_max:.2f} %")
print(f"Threads Max   : {threads_max}")
print(f"Wakeups/sec   : {wk:.1f} /s")
PY
