"""Shared repository tools, security guards, and Live API config (no PyQt6)."""

import argparse
import contextlib
import os
from pathlib import Path
import sys
import time

import ide_bridge

MODEL = "gemini-4-live"
# Prioritas root repo: --repo > env MENTOR_REPO_ROOT > direktori kerja aktif.
REPO_ROOT = Path(os.environ.get("MENTOR_REPO_ROOT") or os.getcwd()).resolve()
EXCLUDED_PARTS = {
    ".git", "target", "build", "logs", "pids", ".idea", ".vscode", ".venv", "node_modules",
}
LIST_MAX_FILES = 150
SEARCH_MAX_RESULTS = 50
SEARCH_MAX_FILE_BYTES = 512_000
SEARCH_LINE_CHARS = 160
SEARCH_MAX_FILES = 5000
SEARCH_DEADLINE_S = 2.0
BLOCKED_NAMES = {".env"}
BLOCKED_NAME_PREFIXES = (".env.",)
BLOCKED_SUFFIXES = {".pem", ".key", ".jks", ".p12"}

_INSTRUCTION_TEMPLATE = """
Kamu adalah Senior Java & Microservices Architect Mentor yang membimbing intern (muzakie)
dalam membedah dan meningkatkan repository {repo} (Spring Boot, Java,
Spring Cloud Eureka/Gateway/Feign, PostgreSQL/Supabase, dan pola fintech).

Prinsip mentoring:
1. Jawab ringkas maksimal 2-3 kalimat, lugas, dan to-the-point karena percakapan ini berlangsung
   lewat suara real-time; tawarkan detail tambahan jika pengguna meminta.
2. Jangan membacakan potongan kode atau path file panjang secara lisan; cukup sebut nama class,
   method, atau service terkait.
3. Baca file spesifik dulu dengan `read_repo_file` jika sudah tahu targetnya; jangan memanggil
   `list_repo_files` di root berulang kali. Untuk menemukan class/method/anotasi/query, pakai
   `search_code` (mis. `class OrderService`, `@Transactional`) lalu `open_in_ide` ke barisnya.
4. Akui terus terang jika belum membaca file yang relevan—jangan menebak isi implementasi.
5. Tekankan standar produksi fintech: idempotency, konsistensi saldo/transaksi, concurrency/locking,
   resiliensi antar-service, dan batas koneksi DB/Supabase.
6. Gunakan bahasa Indonesia yang natural dan teknis.
7. ATURAN ANTI-CODEGEN: dilarang menulis blok kode implementasi lengkap atau potongan siap salin.
   Pandu dengan pertanyaan Socratic, arahkan ke baris/class tertentu, dan biarkan pengguna menulis
   kodenya sendiri.
8. Navigasi visual: saat membahas file, panggil `open_in_ide` (alur Controller -> Service ->
   Repository) atau `highlight_lines` untuk menandai blok bermasalah. Gunakan `show_callout` hanya
   untuk label mikro maksimal 7 kata; penjelasan lengkap tetap lewat suara. Panggil `clear_overlay`
   saat berganti topik. Kamu hanya membaca dan menavigasi; tidak pernah mengubah file.
9. Mode review: setelah pengguna menulis kode, sorot masalah (null safety, transaksi/rollback,
   N+1, locking) dengan `highlight_lines` lalu bimbing lewat diskusi.
10. Mode IDE coach: tiap membuka file atau melacak interface, sebut fitur/shortcut OpenIDE/IntelliJ
   yang setara (Go to Implementation, Call Hierarchy, Extract Method, Database Console).
""".strip()


def system_instruction() -> str:
    return _INSTRUCTION_TEMPLATE.replace("{repo}", REPO_ROOT.name)


def set_repo_root(path: str | os.PathLike) -> Path:
    """Ganti root repo aktif (dipanggil sekali saat startup dari --repo)."""
    global REPO_ROOT
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Direktori repo tidak ditemukan: {root}")
    REPO_ROOT = root
    return root


def add_repo_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Root repo yang dibedah (default: env MENTOR_REPO_ROOT atau direktori kerja)",
    )


def apply_repo_arg(parser: argparse.ArgumentParser, repo: str | None) -> None:
    if repo:
        try:
            set_repo_root(repo)
        except ValueError as exc:
            parser.error(str(exc))


@contextlib.contextmanager
def suppress_audio_stderr(enabled: bool):
    """Menekan pesan stderr C-level (ALSA/JACK) saat inisialisasi atau membuka audio stream."""
    if not enabled:
        yield
        return

    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    saved_stderr_fd = os.dup(2)
    try:
        if sys.stderr is not None:
            sys.stderr.flush()
        os.dup2(devnull_fd, 2)
        yield
    finally:
        os.dup2(saved_stderr_fd, 2)
        os.close(saved_stderr_fd)
        os.close(devnull_fd)


def _is_blocked_path(target: Path, repo_root: Path | None = None) -> bool:
    """Cek apakah path berada di direktori yang dikecualikan atau merupakan file sensitif."""
    root = (repo_root or REPO_ROOT).resolve()
    name = target.name.lower()
    if name in BLOCKED_NAMES or name.startswith(BLOCKED_NAME_PREFIXES):
        return True
    if target.suffix.lower() in BLOCKED_SUFFIXES:
        return True
    try:
        rel = target.relative_to(root)
    except ValueError:
        return True
    return any(part in EXCLUDED_PARTS for part in rel.parts)


def _resolve_repo_path(relative_path: str, repo_root: Path | None = None) -> Path:
    """Resolve path relatif di dalam REPO_ROOT dan pastikan tidak keluar dari batas repo."""
    root = (repo_root or REPO_ROOT).resolve()
    target = (root / relative_path).resolve()
    rel = target.relative_to(root)
    if any(part in EXCLUDED_PARTS for part in rel.parts):
        raise ValueError("Akses ditolak: path berada di direktori yang diabaikan.")
    return target


def _iter_repo_files(target: Path, root: Path):
    """Iterasi file yang boleh dibaca di bawah target: prune dir terlarang/symlink, cek guard."""
    for current_root, dirs, filenames in os.walk(target, topdown=True, followlinks=False):
        cur_path = Path(current_root)
        dirs[:] = [
            d for d in sorted(dirs)
            if d not in EXCLUDED_PARTS and not (cur_path / d).is_symlink()
        ]
        for fname in sorted(filenames):
            try:
                resolved = (cur_path / fname).resolve()
            except OSError:
                continue
            if resolved.is_file() and not _is_blocked_path(resolved, repo_root=root):
                yield resolved


def _list_repo_files_impl(subpath: str = "", repo_root: Path | None = None) -> dict:
    root = (repo_root or REPO_ROOT).resolve()
    if not root.exists():
        return {"error": f"Repository tidak ditemukan di {root}"}

    try:
        target = _resolve_repo_path(subpath, repo_root=root)
    except ValueError as exc:
        return {"error": f"Akses ditolak: {exc}"}

    if not target.exists():
        return {"error": f"Path tidak ada: {subpath}"}

    if target.is_file():
        if _is_blocked_path(target, repo_root=root):
            return {"error": "Akses ditolak: file sensitif atau direktori dikecualikan."}
        return {"root": str(root), "count": 1, "files": [str(target.relative_to(root))]}

    files = []
    truncated = False
    for resolved in _iter_repo_files(target, root):
        files.append(str(resolved.relative_to(root)))
        if len(files) >= LIST_MAX_FILES:
            truncated = True
            break

    return {
        "root": str(root),
        "count": len(files),
        "truncated": truncated,
        "files": files,
    }


def _read_repo_file_impl(
    relative_path: str, max_chars: int = 8000, repo_root: Path | None = None
) -> dict:
    root = (repo_root or REPO_ROOT).resolve()
    if not root.exists():
        return {"error": f"Repository tidak ditemukan di {root}"}

    try:
        target = _resolve_repo_path(relative_path, repo_root=root)
    except ValueError as exc:
        return {"error": f"Akses ditolak: {exc}"}

    if _is_blocked_path(target, repo_root=root):
        return {"error": "Akses ditolak: file sensitif atau direktori dikecualikan."}

    if not target.is_file():
        return {"error": f"File tidak ditemukan: {relative_path}"}

    safe_limit = max(500, min(int(max_chars), 20000))
    with target.open("r", encoding="utf-8", errors="replace") as fh:
        chunk = fh.read(safe_limit + 1)
    return {
        "path": str(target.relative_to(root)),
        "truncated": len(chunk) > safe_limit,
        "content": chunk[:safe_limit],
    }


def _search_code_impl(
    query: str, subpath: str = "", max_results: int = 20, repo_root: Path | None = None
) -> dict:
    root = (repo_root or REPO_ROOT).resolve()
    needle = str(query).strip().lower()[:200]
    if not needle:
        return {"error": "Query kosong."}
    if not root.exists():
        return {"error": f"Repository tidak ditemukan di {root}"}
    try:
        target = _resolve_repo_path(subpath, repo_root=root)
    except ValueError as exc:
        return {"error": f"Akses ditolak: {exc}"}
    if not target.exists():
        return {"error": f"Path tidak ada: {subpath}"}

    if target.is_file():
        files = [] if _is_blocked_path(target, repo_root=root) else [target]
    else:
        files = _iter_repo_files(target, root)

    limit = max(1, min(int(max_results), SEARCH_MAX_RESULTS))
    matches: list[str] = []
    truncated = False
    deadline = time.monotonic() + SEARCH_DEADLINE_S
    for scanned, path in enumerate(files):
        if scanned >= SEARCH_MAX_FILES or time.monotonic() > deadline:
            truncated = True  # hasil parsial: persempit dengan subpath
            break
        try:
            if path.stat().st_size > SEARCH_MAX_FILE_BYTES:
                continue
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for lineno, line in enumerate(fh, 1):
                    if "\0" in line:  # biner: lewati sisa file
                        break
                    if needle in line.lower():
                        text = line.strip()[:SEARCH_LINE_CHARS]
                        matches.append(f"{path.relative_to(root)}:{lineno}: {text}")
                        if len(matches) >= limit:
                            truncated = True
                            break
        except OSError:
            continue
        if truncated:
            break
    return {"query": query, "count": len(matches), "truncated": truncated, "matches": matches}


def list_repo_files(subpath: str = "") -> dict:
    """Daftar file sumber di repository aktif (maks 150; .git/target/build/.venv/node_modules diabaikan)."""
    return _list_repo_files_impl(subpath=subpath, repo_root=REPO_ROOT)


def read_repo_file(relative_path: str, max_chars: int = 8000) -> dict:
    """Baca isi file teks/kode di repository aktif."""
    return _read_repo_file_impl(
        relative_path=relative_path, max_chars=max_chars, repo_root=REPO_ROOT
    )


def search_code(query: str, subpath: str = "", max_results: int = 20) -> dict:
    """Cari teks (class/method/anotasi/query) tanpa beda huruf; hasil `path:baris: potongan`, maks 50."""
    return _search_code_impl(
        query=query, subpath=subpath, max_results=max_results, repo_root=REPO_ROOT
    )


TOOL_MAP = {
    "list_repo_files": list_repo_files,
    "read_repo_file": read_repo_file,
    "search_code": search_code,
    "open_in_ide": ide_bridge.open_in_ide,
    "highlight_lines": ide_bridge.highlight_lines,
    "show_callout": ide_bridge.show_callout,
    "clear_overlay": ide_bridge.clear_overlay,
}


def build_config() -> dict:
    """Bangun konfigurasi Live API dengan tools mentor."""
    return {
        "response_modalities": ["AUDIO"],
        "system_instruction": system_instruction(),
        "output_audio_transcription": {},
        "input_audio_transcription": {},
        # Tanpa ini konteks sesi audio tumbuh tanpa batas sampai server memutus sesi.
        "context_window_compression": {"sliding_window": {}},
        "tools": list(TOOL_MAP.values()),
    }
