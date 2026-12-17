"""Navigasi IDE (read & navigate only) + klien overlay visual (tanpa PyQt6)."""

import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import time

MAX_CALLOUT_WORDS = 7
MAX_CALLOUT_CHARS = 60
OVERLAY_SOCKET = os.environ.get(
    "VOICE_MENTOR_OVERLAY_SOCKET",
    str(Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "voice-mentor-overlay.sock"),
)


def send_overlay(message: dict, sock_path: str | None = None) -> bool:
    """Kirim satu pesan JSON ke overlay. Best-effort: False jika overlay tidak berjalan."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            s.connect(sock_path or OVERLAY_SOCKET)
            s.sendall((json.dumps(message) + "\n").encode("utf-8"))
        return True
    except OSError:
        return False


def clamp_label(text: str) -> str:
    words = str(text).split()[:MAX_CALLOUT_WORDS]
    return " ".join(words)[:MAX_CALLOUT_CHARS]


DEFAULT_IDE_CMD = "/usr/bin/openidea --cli"


def _ide_command() -> list[str]:
    return shlex.split(os.environ.get("OPENIDE_CMD") or DEFAULT_IDE_CMD)


def _validated_file(file_path: str) -> Path | dict:
    import tools  # lazy: hindari circular import dengan tools.py

    try:
        target = tools._resolve_repo_path(file_path, repo_root=tools.REPO_ROOT)
    except ValueError as exc:
        return {"error": f"Akses ditolak: {exc}"}
    if tools._is_blocked_path(target, repo_root=tools.REPO_ROOT):
        return {"error": "Akses ditolak: file sensitif atau direktori dikecualikan."}
    if not target.is_file():
        return {"error": f"File tidak ditemukan: {file_path}"}
    return target


def open_in_ide(file_path: str, line: int = 1) -> dict:
    """Buka file repo di IDE (OpenIDE/IntelliJ) pada baris tertentu. Hanya navigasi."""
    target = _validated_file(file_path)
    if isinstance(target, dict):
        return target
    line = max(1, int(line))
    cmd = [*_ide_command(), "--line", str(line), str(target)]
    try:
        # DEVNULL, bukan pipe: IDE yang di-fork akan mewarisi pipe dan menahan run() sampai timeout.
        subprocess.run(
            cmd, check=True, timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    except FileNotFoundError:
        return {"error": f"Perintah IDE tidak ditemukan: {cmd[0]} (set OPENIDE_CMD)."}
    except (subprocess.SubprocessError, OSError) as exc:
        return {"error": f"Gagal membuka IDE: {exc}"}
    return {"opened": target.name, "path": file_path, "line": line}


def show_callout(text: str, line: int | None = None) -> dict:
    """Tampilkan label singkat (maks 7 kata) di overlay layar; memudar otomatis."""
    label = clamp_label(text)
    if not label:
        return {"error": "Teks callout kosong."}
    shown = send_overlay({"type": "callout", "text": label, "line": line})
    return {"shown": shown, "text": label}


def highlight_lines(file_path: str, start_line: int, end_line: int, label: str = "") -> dict:
    """Lompat ke start_line di IDE dan tampilkan callout rentang baris di overlay."""
    start_line = max(1, int(start_line))
    end_line = max(start_line, int(end_line))
    res = open_in_ide(file_path, start_line)
    if "error" in res:
        return res
    text = clamp_label(label) or "Perhatikan bagian ini"
    send_overlay(
        {"type": "callout", "text": text, "line": start_line, "end_line": end_line}
    )
    return {**res, "end_line": end_line, "label": text}


def clear_overlay() -> dict:
    """Hapus semua callout dari overlay."""
    return {"cleared": send_overlay({"type": "clear"})}


def ensure_overlay() -> subprocess.Popen | None:
    """Jalankan overlay.py di background bila socket belum aktif. Kembalikan proses (atau None)."""
    if send_overlay({"type": "status", "state": "idle"}):
        return None
    script = Path(__file__).with_name("overlay.py")
    try:
        proc = subprocess.Popen([sys.executable, str(script)])
    except OSError as exc:
        print(f"Overlay tidak bisa dijalankan: {exc}", file=sys.stderr)
        return None
    for _ in range(20):
        if proc.poll() is not None:
            print("Overlay berhenti saat startup (PyQt6 terpasang?). Lanjut tanpa overlay.",
                  file=sys.stderr)
            return None
        if send_overlay({"type": "status", "state": "listening"}):
            return proc
        time.sleep(0.25)
    return proc


def stop_overlay(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
